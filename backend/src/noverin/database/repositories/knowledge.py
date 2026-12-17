from __future__ import annotations

import re

from sqlalchemy import case, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...util import dumps, loads
from ..models.execution import RunEventModel, RunModel
from ..models.knowledge import MemoryModel, WikiEntryModel
from ..session import Database


class KnowledgeRepository:
    def __init__(self, database: Database, model: type[MemoryModel] | type[WikiEntryModel], project_id: str | None):
        self.database = database
        self.model = model
        self.project_id = project_id

    async def create(self, item: dict, session: AsyncSession | None = None) -> None:
        if session is None:
            async with self.database.sessions.begin() as active:
                await self.create(item, active)
            return
        session.add(self.model(
            id=item["id"], project_id=self.project_id, status=item["status"],
            data_json=dumps(item), updated_at=item["updated_at"],
        ))

    async def get(self, item_id: str, session: AsyncSession | None = None) -> dict | None:
        if session is None:
            async with self.database.sessions() as active:
                return await self.get(item_id, active)
        payload = await session.scalar(select(self.model.data_json).where(
            self.model.id == item_id, self.model.project_id == self.project_id,
        ))
        return loads(payload, {}) if payload else None

    async def list(self, *statuses: str, limit: int | None = None, candidates_first: bool = False) -> list[dict]:
        query = select(self.model.data_json).where(self.model.project_id == self.project_id)
        if statuses:
            query = query.where(self.model.status.in_(statuses))
        if candidates_first:
            query = query.order_by(case((self.model.status == "candidate", 0), else_=1))
        query = query.order_by(self.model.updated_at.desc(), self.model.id).limit(limit)
        async with self.database.sessions() as session:
            return [loads(payload, {}) for payload in await session.scalars(query)]

    async def search(self, query: str, limit: int = 20) -> list[dict]:
        """Rank active records in this scope; use substring fallback for short CJK terms."""
        terms = []
        for term in re.findall(r"[\u3400-\u9fff]+|[a-z0-9_]+", query.casefold()[:512]):
            if re.fullmatch(r"[\u3400-\u9fff]+", term) and len(term) > 3:
                terms.extend(term[i:i + 3] for i in range(len(term) - 2))
            else:
                terms.append(term)
        terms = list(dict.fromkeys(terms))[:32]
        if not terms:
            return []
        long_terms = [term for term in terms if len(term) >= 3]
        kind = "memory" if self.model is MemoryModel else "wiki"
        limit = max(1, min(limit, 100))
        scope = ("k.project_id IS NULL AND r.project_id IS NULL" if self.project_id is None else
                 "k.project_id = :project AND r.project_id = :project")
        params = {"kind": kind, "project": self.project_id, "limit": limit}
        table = self.model.__tablename__
        async with self.database.sessions() as session:
            if long_terms:
                match = " OR ".join('"' + term.replace('"', '""') + '"' for term in long_terms)
                result = await session.execute(text(
                    f"SELECT r.data_json FROM knowledge_fts k JOIN {table} r ON r.id=k.record_id "
                    f"WHERE knowledge_fts MATCH :match AND k.kind=:kind AND {scope} AND r.status='active' "
                    "ORDER BY bm25(knowledge_fts,0,0,0,3,2,1), r.id LIMIT :limit"
                ), {**params, "match": match})
                rows = [loads(payload, {}) for payload in result.scalars()]
                if rows:
                    return rows
            # Trigram MATCH cannot find a two-character Chinese word (or short identifier).
            short = [term for term in terms if len(term) == 2]
            if not short:
                return []
            expressions = ["instr(lower(k.title || ' ' || k.summary || ' ' || k.content), :t" + str(i) + ") > 0"
                           for i in range(len(short))]
            result = await session.execute(text(
                f"SELECT r.data_json FROM knowledge_fts k JOIN {table} r ON r.id=k.record_id "
                f"WHERE k.kind=:kind AND {scope} AND r.status='active' AND (" + " OR ".join(expressions)
                + ") ORDER BY r.updated_at DESC, r.id LIMIT :limit"
            ), {**params, **{f"t{i}": term for i, term in enumerate(short)}})
            return [loads(payload, {}) for payload in result.scalars()]

    async def save(self, item: dict, session: AsyncSession | None = None) -> None:
        if session is None:
            async with self.database.sessions.begin() as active:
                await self.save(item, active)
                return
        await session.execute(update(self.model).where(
            self.model.id == item["id"], self.model.project_id == self.project_id,
        ).values(status=item["status"], data_json=dumps(item), updated_at=item["updated_at"]))

    async def source_run_exists(self, run_id: str, session: AsyncSession | None = None) -> bool:
        if session is None:
            async with self.database.sessions() as active:
                return await self.source_run_exists(run_id, active)
        query = select(RunModel.id).where(RunModel.id == run_id)
        if self.project_id is not None:
            query = query.where(RunModel.project_id == self.project_id)
        return await session.scalar(query) is not None

    async def source_event(self, run_id: str, event_id: str, session: AsyncSession) -> dict | None:
        query = select(RunEventModel.data_json).join(RunModel, RunModel.id == RunEventModel.run_id).where(
            RunModel.id == run_id, RunEventModel.id == event_id,
            RunModel.project_id == self.project_id, RunModel.status.in_(("completed", "failed")),
        )
        payload = await session.scalar(query)
        return loads(payload, {}) if payload else None

    async def source_user_message(self, run_id: str, session: AsyncSession) -> str | None:
        return await session.scalar(select(RunModel.user_message).where(
            RunModel.id == run_id, RunModel.project_id == self.project_id,
            RunModel.status.in_(("completed", "failed")),
        ))
