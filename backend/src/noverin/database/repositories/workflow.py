from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...util import dumps, loads
from ..models.execution import RunModel
from ..models.workflow import ApprovalModel, ArtifactModel
from ..session import Database


def _approval_record(item: dict) -> dict:
    arguments = item.get("arguments") or {}
    tool_name = item.get("tool_name")
    # Command text, document text, edits, URLs and opaque MCP payloads can all
    # contain credentials. Keep only the metadata needed to identify the action.
    permitted = {"tool_name", "path"} if tool_name in {"write", "edit", "write_file", "edit_file"} else {"tool_name"}
    summary = {key: value for key, value in arguments.items() if key in permitted}
    return {**item, "arguments": summary, "arguments_redacted": (
        item.get("arguments_redacted", False) or len(summary) != len(arguments)
    )}


class WorkflowRepository:
    def __init__(self, database: Database):
        self.database = database

    async def cancel_pending_approvals(self, resolved_at: str) -> None:
        async with self.database.write_session() as session:
            await session.execute(update(ApprovalModel).where(ApprovalModel.status == "pending").values(
                status="cancelled",
                data_json=func.json_set(ApprovalModel.data_json, "$.status", "cancelled", "$.resolved_at", resolved_at),
            ))

    async def create_approval(self, item: dict) -> None:
        async with self.database.sessions.begin() as session:
            session.add(ApprovalModel(
                id=item["id"], run_id=item["run_id"], data_json=dumps(_approval_record(item)),
                status=item["status"], created_at=item["created_at"],
            ))

    async def approval(self, approval_id: str, session: AsyncSession | None = None) -> dict | None:
        if session is None:
            async with self.database.sessions() as active:
                return await self.approval(approval_id, active)
        row = await session.get(ApprovalModel, approval_id)
        return _approval_record(loads(row.data_json, {})) if row else None

    async def resolve_approval(self, item: dict, session: AsyncSession) -> None:
        await session.execute(update(ApprovalModel).where(ApprovalModel.id == item["id"]).values(
            status=item["status"], data_json=dumps(_approval_record(item)),
        ))

    async def approvals(
        self, *, project_id: str | None, conversation_id: str | None, status: str | None, limit: int,
    ) -> list[dict]:
        query = select(ApprovalModel.data_json)
        if status:
            query = query.where(ApprovalModel.status == status)
        if project_id:
            query = query.join(RunModel).where(RunModel.project_id == project_id)
        if conversation_id:
            query = query.where(func.json_extract(ApprovalModel.data_json, "$.conversation_id") == conversation_id)
        query = query.order_by(ApprovalModel.created_at.desc(), ApprovalModel.id).limit(limit)
        async with self.database.sessions() as session:
            return [_approval_record(loads(payload, {})) for payload in await session.scalars(query)]

    async def create_artifact(self, item: dict) -> None:
        async with self.database.sessions.begin() as session:
            session.add(ArtifactModel(
                id=item["id"], run_id=item["run_id"], data_json=dumps(item), created_at=item["created_at"],
            ))

    async def artifact(self, artifact_id: str) -> dict | None:
        async with self.database.sessions() as session:
            row = await session.get(ArtifactModel, artifact_id)
            return loads(row.data_json, {}) if row else None

    async def artifacts(
        self, *, project_id: str | None, conversation_id: str | None, run_id: str | None, limit: int,
    ) -> list[dict]:
        query = select(ArtifactModel.data_json)
        if project_id:
            query = query.join(RunModel).where(RunModel.project_id == project_id)
        if conversation_id:
            query = query.where(func.json_extract(ArtifactModel.data_json, "$.conversation_id") == conversation_id)
        if run_id:
            query = query.where(ArtifactModel.run_id == run_id)
        query = query.order_by(ArtifactModel.created_at.desc(), ArtifactModel.id).limit(limit)
        async with self.database.sessions() as session:
            return [loads(payload, {}) for payload in await session.scalars(query)]
