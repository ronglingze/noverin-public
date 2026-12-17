from __future__ import annotations

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from ...util import dumps, loads
from ..models.execution import AutomationModel, AutomationOccurrenceModel, RunModel
from ..session import Database


class AutomationRepository:
    def __init__(self, database: Database):
        self.database = database

    async def list(self, project_id: str | None = None) -> list[dict]:
        query = select(AutomationModel.data_json).order_by(AutomationModel.updated_at.desc())
        if project_id:
            query = query.where(AutomationModel.project_id == project_id)
        async with self.database.sessions() as session:
            return [loads(payload, {}) for payload in await session.scalars(query)]

    async def due(self, stamp: str) -> list[dict]:
        query = select(AutomationModel.data_json).where(
            AutomationModel.status == "active", AutomationModel.next_run_at <= stamp,
        ).order_by(AutomationModel.next_run_at, AutomationModel.id)
        async with self.database.sessions() as session:
            return [loads(payload, {}) for payload in await session.scalars(query)]

    async def create(self, item: dict) -> None:
        async with self.database.sessions.begin() as session:
            session.add(AutomationModel(
                id=item["id"], data_json=dumps(item), project_id=item["project_id"],
                status=item["status"], next_run_at=item["next_run_at"], updated_at=item["updated_at"],
            ))

    async def get(self, automation_id: str, transaction: AsyncConnection | None = None) -> dict | None:
        if transaction is None:
            async with self.database.engine.connect() as active:
                return await self.get(automation_id, active)
        result = await transaction.execute(select(AutomationModel.data_json).where(AutomationModel.id == automation_id))
        value = result.scalar_one_or_none()
        return loads(value, {}) if value is not None else None

    async def save(self, item: dict, transaction: AsyncConnection) -> None:
        await transaction.execute(update(AutomationModel.__table__).where(AutomationModel.id == item["id"]).values(
            data_json=dumps(item), status=item["status"], next_run_at=item["next_run_at"], updated_at=item["updated_at"],
        ))

    async def has_active_run(self, automation_id: str, transaction: AsyncConnection) -> bool:
        result = await transaction.execute(select(RunModel.id).where(
            RunModel.source == "automation", RunModel.source_id == automation_id,
            RunModel.status.in_(("pending", "running")),
        ).limit(1))
        return result.scalar_one_or_none() is not None

    async def has_occurrence(self, automation_id: str, scheduled_for: str, transaction: AsyncConnection) -> bool:
        model = AutomationOccurrenceModel
        result = await transaction.execute(select(model.trigger_id).where(
            model.automation_id == automation_id, model.scheduled_for == scheduled_for,
        ))
        return result.scalar_one_or_none() is not None

    async def add_occurrence(self, trigger_id: str, run: dict, transaction: AsyncConnection) -> None:
        await transaction.execute(insert(AutomationOccurrenceModel.__table__).values(
            trigger_id=trigger_id, automation_id=run["source_id"], scheduled_for=run["scheduled_for"],
            run_id=run["id"], state=run["status"], created_at=run["created_at"],
        ))
