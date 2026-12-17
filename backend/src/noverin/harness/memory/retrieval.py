"""Scoped lexical / optional semantic memory retrieval and budgeted context selection."""

from __future__ import annotations

import asyncio
import hashlib
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .storage import KnowledgeRepositoryPort, KnowledgeStorage
from .wiki import scan_knowledge

from ..ranking import Embed as Embed, cosine as cosine, fuse as fuse


@dataclass(frozen=True)
class MemoryPolicy:
    enabled: bool = True
    retrieval: str = "hybrid"
    extraction: str = "trajectory"
    consolidation: bool = True
    review_mode: str = "selective"
    top_k: int = 8
    tokens: int = 2048
    trace_chars: int = 24000
    vector_candidates: int = 256
    min_similarity: float = 0.25
    skill_learning: bool = True

    def __post_init__(self) -> None:
        if self.review_mode not in {"manual", "selective", "automatic"}:
            raise ValueError("memory review mode must be manual, selective or automatic")
        if self.retrieval not in {"legacy", "lexical", "semantic", "hybrid"}:
            raise ValueError("memory retrieval must be legacy, lexical, semantic or hybrid")
        if self.extraction not in {"off", "dialogue", "trajectory"}:
            raise ValueError("memory extraction must be off, dialogue or trajectory")
        if min(self.top_k, self.tokens, self.trace_chars, self.vector_candidates) <= 0:
            raise ValueError("memory budgets must be positive")
        if not 0 <= self.min_similarity <= 1:
            raise ValueError("memory minimum similarity must be between zero and one")

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any]) -> MemoryPolicy:
        return cls(**{key: snapshot[f"memory_{key}"] for key in cls.__dataclass_fields__
                      if f"memory_{key}" in snapshot})


def budget_lines(lines: list[str], tokens: int, count: Callable[[str], int]) -> str:
    selected: list[str] = []
    for line in lines:
        candidate = "\n".join([*selected, line])
        if count(candidate) <= tokens:
            selected.append(line)
    return "\n".join(selected)


def index_line(item: dict) -> str:
    provenance = " [auto-learned; verify]" if (item.get("review") or {}).get("method") == "automatic" else ""
    return f"- {item['id']}: {str(item.get('title') or '')[:160]} — {str(item.get('summary') or '')[:600]}{provenance}"


def preview(item: dict) -> dict:
    result = {key: item[key] for key in ("id", "title", "summary", "status", "memory_kind",
                                       "source_ref", "applicability") if key in item}
    if item.get("review"):
        result["review_method"] = item["review"].get("method", "manual")
    return result


class KnowledgeRetriever:
    """The repositories enforce scope/status; vectors are an optional derived cache."""

    def __init__(self, storage: KnowledgeStorage, embed: Embed | None = None, namespace: str = ""):
        self.storage = storage
        self.embed = embed
        self.namespace = namespace

    async def search(
        self, repository: KnowledgeRepositoryPort, query: str, *, scope: str,
        policy: MemoryPolicy, limit: int | None = None,
    ) -> tuple[list[dict], str]:
        limit = max(1, min(limit if limit is not None else policy.top_k, 100))
        if not policy.enabled or not query.strip():
            return [], "disabled" if not policy.enabled else "empty"
        semantic_only = policy.retrieval == "semantic"
        if semantic_only and self.embed is None:
            raise ValueError("Embedding-only retrieval requires an embedding backend")
        lexical = [] if semantic_only else await repository.search(query, limit=max(limit, min(100, policy.top_k * 3)))
        if policy.retrieval not in {"hybrid", "semantic"} or self.embed is None:
            return lexical[:limit], "lexical"
        try:
            async with asyncio.timeout(12):
                semantic = await self._semantic(repository, query, scope, policy)
        except Exception:
            if semantic_only:
                raise
            return await repository.search(query, limit=limit), "lexical_fallback"
        semantic_ids = [item["id"] for item in semantic]
        ids = semantic_ids if semantic_only else fuse([item["id"] for item in lexical], semantic_ids)
        # Recheck scope and active status after the asynchronous embedding calls.
        result = []
        for key in ids:
            item = await repository.get(key)
            if item and item["status"] == "active":
                result.append(item)
            if len(result) >= limit:
                break
        return result, "semantic" if semantic_only else "hybrid"

    async def _semantic(self, repository: KnowledgeRepositoryPort, query: str, scope: str,
                        policy: MemoryPolicy) -> list[dict]:
        assert self.embed is not None
        items = await repository.list("active", limit=min(policy.vector_candidates, 1000))
        items = [item for item in items if not any(scan_knowledge(
            "\n".join(str(item.get(key) or "") for key in ("title", "summary", "content"))
        ).values())]
        if not items or any(scan_knowledge(query).values()):
            return []
        cache_key = f"memory_vectors:{scope}"
        saved = await self.storage.get_json(cache_key, {})
        cache = saved.get("vectors", {}) if isinstance(saved, dict) and saved.get("namespace") == self.namespace else {}
        current: dict[str, dict] = {}
        pending = []
        for item in items:
            content = "\n".join(str(item.get(key) or "") for key in ("title", "summary", "content"))[:6000]
            digest = hashlib.sha256(content.encode()).hexdigest()
            old = cache.get(item["id"], {})
            if old.get("digest") == digest and isinstance(old.get("vector"), list):
                current[item["id"]] = old
            else:
                pending.append((item["id"], digest, content))
        query_vector, = await self.embed([query[:2000]])
        if not query_vector or not all(math.isfinite(x) for x in query_vector):
            raise ValueError("Invalid query embedding")
        for start in range(0, len(pending), 32):
            batch = pending[start:start + 32]
            vectors = await self.embed([entry[2] for entry in batch])
            if len(vectors) != len(batch):
                raise ValueError("Embedding response length mismatch")
            for (key, digest, _), vector in zip(batch, vectors, strict=True):
                if len(vector) != len(query_vector) or not all(math.isfinite(x) for x in vector):
                    raise ValueError("Invalid embedding vector")
                current[key] = {"digest": digest, "vector": vector}
        if pending or len(current) != len(cache):
            await self.storage.set_json(cache_key, {"namespace": self.namespace, "vectors": current})
        ranked = [(cosine(query_vector, current[item["id"]]["vector"]), item) for item in items]
        # Reject non-positive similarity; never interpret similarity as factual confidence.
        return [item for score, item in sorted(ranked, key=lambda pair: (-pair[0], pair[1]["id"]))
                if score > 0 and score >= policy.min_similarity][:max(1, policy.top_k * 3)]
