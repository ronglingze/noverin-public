"""Project and user memory and project Wiki APIs."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..harness.memory.service import MemoryService
from ..harness.memory.retrieval import KnowledgeRetriever, MemoryPolicy, budget_lines, index_line
from ..config import Settings
from ..llm.embeddings import EmbeddingClient
from ..harness.memory.wiki import WikiService
from ..api.protocol import RpcFault, required
from ..database.session import Database


class KnowledgeService:
    """Project and user memory and project Wiki APIs."""

    def __init__(
        self, db: Database, user_memory: MemoryService,
        require_project: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        settings: Settings | None = None,
    ):
        self.db, self.user_memory, self.require_project = db, user_memory, require_project
        settings = settings or Settings()
        client = (EmbeddingClient(model=settings.memory_embedding_model,
                                  base_url=settings.memory_embedding_base_url,
                                  api_key=settings.memory_embedding_api_key)
                  if settings.memory_embedding_model and settings.memory_embedding_base_url else None)
        self.retriever = KnowledgeRetriever(db, client.embed if client else None,
            f"{settings.memory_embedding_base_url}|{settings.memory_embedding_model}")

    def memory_for_project(self, project_id: str) -> MemoryService:
        return MemoryService(self.db, project_id=project_id)

    async def search_memory(self, project_id: str, query: str, policy: MemoryPolicy,
                            limit: int | None = None, *, include_user: bool = True) -> tuple[list[dict], list[str]]:
        limit = max(1, min(limit or policy.top_k, 100))
        project = self.memory_for_project(project_id)
        scopes = [(project.repository, f"memory:{project_id}")]
        if include_user:
            scopes.append((self.user_memory.repository, "memory:user"))
        results = await asyncio.gather(*(self.retriever.search(repository, query, scope=scope,
            policy=policy, limit=limit) for repository, scope in scopes))
        lists = [items for items, _ in results]
        ordered = [items[index] for index in range(limit) for items in lists if index < len(items)]
        return ordered[:limit], [mode for _, mode in results]

    async def search_wiki(self, wiki: WikiService, query: str, policy: MemoryPolicy,
                          limit: int | None = None) -> tuple[list[dict], str]:
        return await self.retriever.search(wiki.repository, query, scope=f"wiki:{wiki.project_id}",
                                           policy=policy, limit=limit)

    async def context_knowledge(
        self, project_id: str, wiki: WikiService, query: str, policy: MemoryPolicy, count: Callable[[str], int],
    ) -> tuple[dict[str, str], dict]:
        empty = {"core_memory": "", "memory_index": "", "wiki_index": ""}
        stats = {"policy": policy.__dict__, "memory_ids": [], "wiki_ids": [], "tokens": 0, "modes": []}
        if not policy.enabled:
            return empty, stats
        memory = self.memory_for_project(project_id)
        if policy.retrieval == "legacy":
            context = {"core_memory": await memory.render_core(),
                       "memory_index": "\n".join(filter(None, (await memory.index(), await self.user_memory.index()))),
                       "wiki_index": await wiki.index()}
            return context, {**stats, "tokens": sum(count(value) for value in context.values()), "modes": ["legacy"]}
        (memories, modes), (entries, wiki_mode) = await asyncio.gather(
            self.search_memory(project_id, query, policy), self.search_wiki(wiki, query, policy))
        core = budget_lines([f"- {key}: {value}" for key, value in (await memory.core_entries()).items()],
                            policy.tokens, count)
        available = max(0, policy.tokens - count(core))
        memory_lines, wiki_lines = [], []
        # Share one token and top-k budget across the ranked lists.
        selected = 0
        for index in range(policy.top_k):
            for items, output, ids in ((memories, memory_lines, stats["memory_ids"]),
                                       (entries, wiki_lines, stats["wiki_ids"])):
                if selected >= policy.top_k or index >= len(items):
                    continue
                item = items[index]
                line = index_line(item)
                other = wiki_lines if output is memory_lines else memory_lines
                if count("\n".join([*output, line])) + count("\n".join(other)) <= available:
                    output.append(line)
                    ids.append(item["id"])
                    selected += 1
        context = {"core_memory": core, "memory_index": "\n".join(memory_lines), "wiki_index": "\n".join(wiki_lines)}
        stats.update(tokens=sum(count(value) for value in context.values()), modes=[*modes, wiki_mode])
        return context, stats

    async def _memory_for_params(self, params: dict[str, Any]) -> MemoryService:
        scope = params.get("scope", "project")
        if scope == "user":
            return self.user_memory
        if scope != "project":
            raise RpcFault(-32602, "Memory scope must be project or user")
        return self.memory_for_project((await self.require_project(params))["id"])

    async def _wiki_for_params(self, params: dict[str, Any]) -> WikiService:
        project = await self.require_project(params)
        return WikiService(self.db, Path(project["workspace"]), project_id=project["id"])

    async def memory_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return await (await self._memory_for_params(params)).list()

    async def memory_propose(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"memory": await (await self._memory_for_params(params)).create(
            title=str(required(params, "title")), summary=str(required(params, "summary")),
            content=str(required(params, "content")), source_ref=str(required(params, "source_ref")),
            applicability=str(required(params, "applicability")), source_type="manual",
        )}

    async def memory_revise(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"memory": await (await self._memory_for_params(params)).update(
            str(required(params, "memory_id")), title=str(required(params, "title")),
            summary=str(required(params, "summary")), content=str(required(params, "content")),
            reason="human_revision", source_ref=str(required(params, "source_ref")), source_type="manual",
        )}

    async def memory_approve(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"memory": await (await self._memory_for_params(params)).approve(
            str(required(params, "memory_id")), reviewer="local_user", checks=dict(required(params, "checks")),
        )}

    async def memory_quarantine(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"memory": await (await self._memory_for_params(params)).quarantine(
            str(required(params, "memory_id")), reason=str(required(params, "reason")),
        )}

    async def memory_history(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"versions": await (await self._memory_for_params(params)).history(str(required(params, "memory_id")))}

    async def wiki_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"entries": await (await self._wiki_for_params(params)).list(status=params.get("status"))}

    async def wiki_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"entry": await (await self._wiki_for_params(params)).get(str(required(params, "entry_id")))}

    async def wiki_propose(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"entry": await (await self._wiki_for_params(params)).propose(
            title=str(required(params, "title")), summary=str(required(params, "summary")),
            content=str(required(params, "content")), source_type=str(required(params, "source_type")),
            source_ref=str(required(params, "source_ref")), applicability=str(required(params, "applicability")),
            supersedes_id=str(params["supersedes_id"]) if params.get("supersedes_id") else None,
        )}

    async def wiki_approve(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"entry": await (await self._wiki_for_params(params)).approve(
            str(required(params, "entry_id")), reviewer="local_user", checks=dict(required(params, "checks")),
        )}

    async def wiki_quarantine(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"entry": await (await self._wiki_for_params(params)).quarantine(
            str(required(params, "entry_id")), reason=str(required(params, "reason")),
        )}

    async def wiki_history(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"versions": await (await self._wiki_for_params(params)).history(str(required(params, "entry_id")))}
