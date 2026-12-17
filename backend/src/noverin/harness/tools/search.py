"""Hybrid search of the current tool catalog; no tool arguments or results are indexed."""

from __future__ import annotations

import asyncio
import math
import re
import sqlite3
from contextlib import closing
from typing import Any

from ..memory.wiki import scan_knowledge
from ..ranking import Embed, cosine, fuse
from .names import canonical_tool_name, mcp_tool_parts, model_tool_name

MAX_SEMANTIC_CANDIDATES = 256
MIN_SIMILARITY = 0.25


def _tokens(text: str) -> list[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text).lower()
    tokens: list[str] = []
    for word in re.findall(r"[\u3400-\u9fff]+|[^\W_]+", text):
        if re.fullmatch(r"[\u3400-\u9fff]+", word):
            tokens.extend(word[i:i + 2] for i in range(max(1, len(word) - 1)))
        else:
            tokens.append(word)
    return tokens


def _labels(name: str) -> tuple[str, ...]:
    return (name, mcp_tool_parts(name)[1], model_tool_name(name)) if name.startswith("mcp__") else (name,)


def _document(function: dict[str, Any]) -> str:
    return " ".join((*_labels(function["name"]), str(function.get("description", ""))[:2000]))


def _lexical(query: str, catalog: dict[str, dict]) -> list[str]:
    terms = list(dict.fromkeys(_tokens(query)))[:64]
    if not terms:
        return []
    # SQLite FTS5 is already a Noverin dependency (Memory uses the same BM25 engine).
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE VIRTUAL TABLE tools USING fts5(name UNINDEXED, labels, description)")
        db.executemany(
            "INSERT INTO tools VALUES (?, ?, ?)",
            [(name, " ".join(_tokens(" ".join(_labels(name)))),
              " ".join(_tokens(str(item.get("description", ""))[:2000]))) for name, item in catalog.items()],
        )
        match = " OR ".join('"' + term + '"' for term in terms)
        return [row[0] for row in db.execute(
            "SELECT name FROM tools WHERE tools MATCH ? ORDER BY bm25(tools, 0, 4, 1), name", (match,),
        )]


def _valid(vector: list[float], size: int | None = None) -> bool:
    return bool(vector) and (size is None or len(vector) == size) and all(
        math.isfinite(x) for x in vector
    ) and any(x != 0 for x in vector)


class ToolSearch:
    """Run-local vector cache. Catalog changes invalidate affected entries."""

    def __init__(self, embed: Embed | None = None):
        self.embed = embed
        self.cache: dict[str, tuple[str, list[float]]] = {}

    async def rank(self, query: str, functions: list[dict]) -> tuple[list[str], str]:
        catalog = {item["name"]: item for item in functions if item["name"] != "tool_search"}
        query = query.strip()[:2000]
        if not query:
            return [], "empty"
        exact = canonical_tool_name(query.lower())
        direct = [name for name in catalog if name.lower() == exact or model_tool_name(name).lower() == exact]
        if not direct:
            direct = [name for name in catalog if exact in {label.lower() for label in _labels(name)}]
        if direct:
            return sorted(direct), "exact"

        lexical = _lexical(query, catalog)
        if self.embed is None:
            return lexical, "bm25"
        if any(scan_knowledge(query).values()):
            return lexical, "bm25_fallback"
        try:
            async with asyncio.timeout(12):
                semantic = await self._semantic(query, catalog, lexical)
        except Exception:
            return lexical, "bm25_fallback"
        return fuse(lexical, semantic), "hybrid"

    async def _semantic(self, query: str, catalog: dict[str, dict], lexical: list[str]) -> list[str]:
        assert self.embed is not None
        candidates = list(dict.fromkeys([*lexical, *sorted(catalog)]))[:MAX_SEMANTIC_CANDIDATES]
        documents = {name: _document(catalog[name]) for name in candidates}
        documents = {name: text for name, text in documents.items() if not any(scan_knowledge(text).values())}
        if not documents:
            return []
        query_vector, = await self.embed([query])
        if not _valid(query_vector):
            raise ValueError("Invalid query embedding")
        current = {
            name: cached for name, text in documents.items()
            if (cached := self.cache.get(name)) is not None
            and cached[0] == text and _valid(cached[1], len(query_vector))
        }
        missing = [name for name in documents if name not in current]
        for start in range(0, len(missing), 32):
            batch = missing[start:start + 32]
            vectors = await self.embed([documents[name] for name in batch])
            if len(vectors) != len(batch):
                raise ValueError("Embedding response length mismatch")
            for name, vector in zip(batch, vectors, strict=True):
                if not _valid(vector, len(query_vector)):
                    raise ValueError("Invalid tool embedding")
                current[name] = (documents[name], vector)
        self.cache = current
        scores = [(cosine(query_vector, vector), name) for name, (_, vector) in current.items()]
        return [name for score, name in sorted(scores, key=lambda item: (-item[0], item[1]))
                if score >= MIN_SIMILARITY]
