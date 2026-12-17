from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert

from ...util import dumps, loads
from ..models.execution import RunModel
from ..models.knowledge import DocumentModel, SkillCandidateModel
from ..session import Database


class SkillLearningRepository:
    def __init__(self, database: Database):
        self.database = database

    async def unprocessed_runs(self, limit: int) -> list[dict]:
        query = select(RunModel.__table__).outerjoin(
            DocumentModel, DocumentModel.key == "skill_learning_processed:" + RunModel.id,
        ).where(
            RunModel.status == "completed", RunModel.mode != "plan", DocumentModel.key.is_(None),
            func.coalesce(func.json_extract(RunModel.config_json, "$.memory_enabled"), 1) != 0,
            func.coalesce(func.json_extract(RunModel.config_json, "$.memory_skill_learning"), 1) != 0,
        ).order_by(RunModel.created_at, RunModel.id).limit(limit)
        async with self.database.engine.connect() as connection:
            return [dict(row) for row in (await connection.execute(query)).mappings()]

    async def get(self, candidate_id: str) -> dict | None:
        async with self.database.sessions() as session:
            row = await session.get(SkillCandidateModel, candidate_id)
            return loads(row.data_json, {}) if row else None

    async def list(self, *, status: str | None, project_id: str | None, limit: int) -> list[dict]:
        model = SkillCandidateModel
        query = select(model.data_json).order_by(model.updated_at.desc(), model.id).limit(limit)
        if status:
            query = query.where(model.status == status)
        if project_id is not None:
            query = query.where(func.json_extract(model.data_json, "$.project_id") == project_id)
        async with self.database.sessions() as session:
            return [loads(payload, {}) for payload in await session.scalars(query)]

    async def record_candidate(self, item: dict, processed_key: str) -> None:
        statement = insert(SkillCandidateModel).values(
            id=item["id"], status=item["status"], data_json=dumps(item), created_at=item["created_at"], updated_at=item["updated_at"],
        )
        async with self.database.write_session() as session:
            await session.execute(statement.on_conflict_do_update(
                index_elements=[SkillCandidateModel.id], set_={
                    "status": statement.excluded.status, "data_json": statement.excluded.data_json,
                    "updated_at": statement.excluded.updated_at,
                },
            ))
            document = insert(DocumentModel).values(key=processed_key, value_json=dumps(True))
            await session.execute(document.on_conflict_do_update(
                index_elements=[DocumentModel.key], set_={"value_json": document.excluded.value_json},
            ))

    async def change_status(self, item: dict, expected: str) -> None:
        model = SkillCandidateModel
        query = update(model).where(model.id == item["id"], model.status == expected).values(
            status=item["status"], data_json=dumps(item), updated_at=item["updated_at"],
        )
        async with self.database.sessions.begin() as session:
            if (await session.execute(query)).rowcount != 1:
                raise ValueError("Skill candidate status changed during review")
