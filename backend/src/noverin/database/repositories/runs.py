from __future__ import annotations

from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from ..models.execution import AutomationOccurrenceModel, RunModel
from ..models.knowledge import DocumentModel
from ..session import Database


class RunRepository:
    def __init__(self, database: Database):
        self.database = database

    async def get(self, run_id: str) -> dict | None:
        async with self.database.engine.connect() as connection:
            row = (await connection.execute(
                select(RunModel.__table__).where(RunModel.id == run_id),
            )).mappings().one_or_none()
            return dict(row) if row else None

    async def list(
        self, *, project_id: str | None, conversation_id: str | None, status: str | None, limit: int,
    ) -> list[dict]:
        query = select(RunModel.__table__).order_by(RunModel.created_at.desc(), RunModel.id).limit(limit)
        for column, value in ((RunModel.project_id, project_id), (RunModel.conversation_id, conversation_id), (RunModel.status, status)):
            if value:
                query = query.where(column == value)
        async with self.database.engine.connect() as connection:
            return [dict(row) for row in (await connection.execute(query)).mappings()]

    async def has_active(self, conversation_id: str, transaction: AsyncConnection | None = None) -> bool:
        if transaction is None:
            async with self.database.engine.connect() as active:
                return await self.has_active(conversation_id, active)
        query = select(RunModel.id).where(
            RunModel.conversation_id == conversation_id, RunModel.status.in_(("pending", "running")),
        ).limit(1)
        result = await transaction.execute(query)
        return result.scalar_one_or_none() is not None

    async def has_recovery(self, run_id: str) -> bool:
        async with self.database.sessions() as session:
            return await session.scalar(select(RunModel.id).where(RunModel.recovered_from_run_id == run_id).limit(1)) is not None

    async def belongs_to_project(self, run_id: str, project_id: str) -> bool:
        async with self.database.sessions() as session:
            return await session.scalar(select(RunModel.id).where(RunModel.id == run_id, RunModel.project_id == project_id)) is not None

    async def interrupted_by_restart(self) -> list[dict]:
        model = RunModel
        query = select(model.__table__).where(or_(
            model.status == "running",
            and_(model.status == "pending", or_(model.source.is_(None), model.source != "automation")),
        ))
        async with self.database.engine.connect() as connection:
            return [dict(row) for row in (await connection.execute(query)).mappings()]

    async def pending_memory_learning(self, limit: int = 20) -> list[dict]:
        """Resume an extracted but not yet consolidated Run after Host restart."""
        query = select(RunModel.__table__).join(
            DocumentModel, DocumentModel.key == "memory_learning:" + RunModel.id,
        ).where(RunModel.status.in_(("completed", "failed")),
                func.json_extract(DocumentModel.value_json, "$.done") == 0
        ).order_by(RunModel.created_at, RunModel.id).limit(limit)
        async with self.database.engine.connect() as connection:
            return [dict(row) for row in (await connection.execute(query)).mappings()]

    async def pending_automations(self) -> list[dict]:
        async with self.database.engine.connect() as connection:
            result = await connection.execute(select(RunModel.__table__).where(
                RunModel.source == "automation", RunModel.status == "pending",
            ))
            return [dict(row) for row in result.mappings()]

    @staticmethod
    async def insert(transaction: AsyncConnection, run: dict) -> None:
        await transaction.execute(insert(RunModel.__table__).values(run))

    @staticmethod
    async def transition(transaction: AsyncConnection, run: dict, previous: str) -> bool:
        query = update(RunModel.__table__).where(RunModel.id == run["id"], RunModel.status == previous).values({
            key: run[key] for key in ("status", "started_at", "updated_at", "completed_at", "error", "stop_reason")
        })
        result = await transaction.execute(query)
        if result.rowcount != 1:
            return False
        if run.get("source") == "automation":
            await transaction.execute(
                update(AutomationOccurrenceModel.__table__).where(
                    AutomationOccurrenceModel.run_id == run["id"],
                ).values(state=run["status"])
            )
        return True
