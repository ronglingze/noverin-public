from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from ...util import dumps, loads, uid
from ..models.knowledge import McpServerModel, SkillCandidateModel, SkillModel, SkillVersionModel
from ..session import Database


class ExtensionRepository:
    def __init__(self, database: Database):
        self.database = database

    async def skills(self) -> list[dict]:
        async with self.database.sessions() as session:
            return [loads(row.data_json, {}) for row in await session.scalars(select(SkillModel).order_by(SkillModel.name))]

    async def save_skill(self, item: dict, transaction: AsyncConnection | None = None) -> None:
        project_id = item.get("project_id") if item["scope"] == "project" else None
        statement = sqlite_insert(SkillModel.__table__).values(
            id=uid(), name=item["name"], project_id=project_id, data_json=dumps(item),
        )
        upsert = statement.on_conflict_do_update(set_={"data_json": statement.excluded.data_json})
        if transaction is not None:
            await transaction.execute(upsert)
            return
        async with self.database.engine.begin() as connection:
            await connection.execute(upsert)

    async def delete_skill(self, item: dict) -> None:
        project_id = item.get("project_id") if item["scope"] == "project" else None
        async with self.database.sessions.begin() as session:
            await session.execute(delete(SkillModel).where(
                SkillModel.name == item["name"], SkillModel.project_id == project_id,
            ))

    async def mcp_servers(self) -> list[dict]:
        async with self.database.sessions() as session:
            return [loads(row.data_json, {}) for row in await session.scalars(select(McpServerModel).order_by(McpServerModel.id))]

    async def save_mcp_servers(self, items: list[dict]) -> None:
        async with self.database.sessions.begin() as session:
            await session.execute(delete(McpServerModel))
            session.add_all(McpServerModel(id=item["name"], data_json=dumps(item)) for item in items)

    async def latest_skill_version(self, name: str, scope: str) -> int:
        async with self.database.sessions() as session:
            result = await session.scalar(select(func.max(SkillVersionModel.version)).where(
                SkillVersionModel.name == name, SkillVersionModel.scope == scope,
            ))
            return result or 0

    async def add_skill_version(
        self, name: str, scope: str, version: dict, stamp: str, transaction: AsyncConnection, *, if_missing: bool = False,
    ) -> None:
        statement = sqlite_insert(SkillVersionModel.__table__).values(
            id=uid(), name=name, scope=scope, version=version["version"], data_json=dumps(version), created_at=stamp,
        )
        if if_missing:
            statement = statement.on_conflict_do_nothing(
                index_elements=[SkillVersionModel.name, SkillVersionModel.scope, SkillVersionModel.version],
            )
        await transaction.execute(statement)

    async def skill_versions(self, name: str, scope: str, version: int | None = None) -> list[dict]:
        query = select(SkillVersionModel).where(SkillVersionModel.name == name, SkillVersionModel.scope == scope)
        if version is not None:
            query = query.where(SkillVersionModel.version == version)
        async with self.database.sessions() as session:
            return [
                {**loads(row.data_json, {}), "created_at": row.created_at}
                for row in await session.scalars(query.order_by(SkillVersionModel.version.desc()))
            ]

    async def promote_candidate(self, item: dict, transaction: AsyncConnection) -> None:
        result = await transaction.execute(update(SkillCandidateModel.__table__).where(
            SkillCandidateModel.id == item["id"], SkillCandidateModel.status == "approved",
        ).values(status=item["status"], data_json=dumps(item), updated_at=item["updated_at"]))
        if result.rowcount != 1:
            raise ValueError("Skill candidate is no longer approved")
