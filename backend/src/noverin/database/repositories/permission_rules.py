"""SQLAlchemy persistence for scoped tool permission rules."""

import json

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.workflow import PermissionRuleModel
from ..session import Database
from ...util import dumps


class PermissionRuleRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def list_for_tools(self, names: tuple[str, ...]) -> list[dict]:
        async with self.database.sessions() as session:
            rows = await session.scalars(select(PermissionRuleModel).where(
                PermissionRuleModel.tool_name.in_(names),
            ).order_by(PermissionRuleModel.created_at.desc()))
            result = []
            for row in rows:
                try:
                    matcher = json.loads(row.matcher_json or "{}")
                except ValueError:
                    continue
                result.append({
                    "id": row.id, "tool_name": row.tool_name, "effect": row.effect,
                    "scope": row.scope, "scope_id": row.scope_id,
                    "matcher": matcher,
                    "description": row.description,
                    "created_at": row.created_at,
                })
            return result

    async def list_rules(self, limit: int, offset: int) -> list[dict]:
        async with self.database.sessions() as session:
            rows = await session.scalars(select(PermissionRuleModel).order_by(
                PermissionRuleModel.created_at.desc(), PermissionRuleModel.id,
            ).offset(offset).limit(limit))
            return [
                {"id": row.id, "tool_name": row.tool_name, "effect": row.effect, "scope": row.scope,
                 "scope_id": row.scope_id, "created_at": row.created_at}
                for row in rows
            ]

    async def revoke(self, rule_id: str, session: AsyncSession | None = None) -> bool:
        if session is None:
            async with self.database.write_session() as active:
                return await self.revoke(rule_id, active)
        result = await session.execute(delete(PermissionRuleModel).where(PermissionRuleModel.id == rule_id))
        return result.rowcount == 1

    async def add(self, rule: dict, session: AsyncSession) -> None:
        session.add(PermissionRuleModel(
            id=rule["id"], tool_name=rule["tool_name"], effect=rule["effect"],
            scope=rule["scope"], scope_id=rule["scope_id"],
            matcher_json=dumps(rule["matcher"]), description=rule["description"],
            created_at=rule["created_at"],
        ))
