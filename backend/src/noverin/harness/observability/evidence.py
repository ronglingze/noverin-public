from __future__ import annotations

import hashlib
from typing import Any, Protocol

from ...util import dumps, now, uid


class EvidenceRepositoryPort(Protocol):
    async def save(self, item: dict, retain: int) -> None: ...

    async def get(self, evidence_id: str) -> dict | None: ...

    async def search(self, *, run_id: str | None, kind: str | None, project_id: str | None) -> list[dict]: ...


class RunLookup(Protocol):
    async def get(self, run_id: str) -> dict | None: ...


class EvidenceStore:
    """保存工具结果的证据记录，并用哈希辅助核对原始输出。"""

    def __init__(self, repository: EvidenceRepositoryPort, runs: RunLookup, *, max_records: int = 10_000):
        self.repository = repository
        self.runs = runs
        self.max_records = max_records

    async def record(self, run_id: str, kind: str, data: dict[str, Any]) -> dict[str, Any]:
        # 证据与 Run、会话和工具调用关联，便于事后追溯结论来源。
        run = await self.runs.get(run_id)
        raw = str(data.get("output") or "")
        item = {
            "id": uid(), "run_id": run_id, "conversation_id": run["conversation_id"] if run else None,
            "kind": kind, "tool_call_id": data.get("tool_call_id"),
            "task_id": data.get("task_id"), "task_step": data.get("task_step"),
            "content_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "data": data, "created_at": now(),
        }
        await self.repository.save(item, self.max_records)
        return item

    async def get(self, evidence_id: str) -> dict[str, Any]:
        item = await self.repository.get(evidence_id)
        if item is None:
            raise KeyError("evidence not found")
        return item

    async def search(self, query: str, *, run_id: str | None = None, kind: str | None = None, limit: int = 20, project_id: str | None = None) -> list[dict[str, Any]]:
        items = await self.repository.search(run_id=run_id, kind=kind, project_id=project_id)
        terms = {part.lower() for part in query.split() if part}
        if terms:
            items = [item for item in items if terms & set(dumps(item).lower().split()) or all(term in dumps(item).lower() for term in terms)]
        return items[:max(1, min(limit, 100))]
