from __future__ import annotations

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from ...util import dumps, loads
from ..models.execution import RunModel
from ..models.workflow import TaskModel
from ..models.workspace import ConversationModel
from ..session import Database


class TaskRepository:
    def __init__(self, database: Database):
        self.database = database

    async def list(
        self, *, limit: int, status: str | None, conversation_id: str | None, project_id: str | None,
        default_project_id: str | None,
    ) -> list[dict]:
        document = TaskModel.data_json
        owner = func.json_extract(document, "$.owner_conversation_id")
        query = select(document)
        if status is not None:
            query = query.where(func.json_extract(document, "$.status") == status)
        if conversation_id is not None:
            query = query.where(owner == conversation_id)
        if project_id is not None:
            conversation_project = select(ConversationModel.project_id).where(ConversationModel.id == owner)
            run_project = select(RunModel.project_id).where(RunModel.id == func.json_extract(document, "$.run_ids[0]"))
            query = query.where(func.coalesce(
                func.json_extract(document, "$.project_id"), conversation_project.scalar_subquery(),
                run_project.scalar_subquery(), default_project_id,
            ) == project_id)
        query = query.order_by(TaskModel.updated_at.desc(), TaskModel.id).limit(limit)
        async with self.database.sessions() as session:
            return [loads(payload, {}) for payload in await session.scalars(query)]

    async def get(self, task_id: str) -> dict | None:
        async with self.database.sessions() as session:
            record = await session.get(TaskModel, task_id)
            return loads(record.data_json, {}) if record else None

    async def create(self, task: dict, transaction: AsyncConnection | None = None) -> None:
        query = insert(TaskModel.__table__).values(id=task["id"], data_json=dumps(task), updated_at=task["updated_at"])
        if transaction is not None:
            await transaction.execute(query)
            return
        async with self.database.sessions.begin() as session:
            await session.execute(query)

    async def save(self, task: dict) -> None:
        async with self.database.sessions.begin() as session:
            await session.execute(update(TaskModel).where(TaskModel.id == task["id"]).values(
                data_json=dumps(task), updated_at=task["updated_at"],
            ))
