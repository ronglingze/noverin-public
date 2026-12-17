from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..harness.observability.events import Broadcast
from ..api.protocol import RpcFault, required
from ..database.repositories.conversations import ConversationRepository
from ..database.repositories.runs import RunRepository
from ..database.session import Database
from ..util import now, uid
from .projects import ProjectService


class WorkspaceService:
    """Project lifecycle and workspace validation."""

    def __init__(
        self, db: Database, projects: ProjectService, conversations: ConversationRepository,
        runs: RunRepository, *, default_project_id: Callable[[], str | None], broadcast: Broadcast,
        workspace_lock: asyncio.Lock, conversation_lock: asyncio.Lock,
        run_workspaces: dict[str, Path], skill_lock: asyncio.Lock,
    ):
        self.db, self.projects, self.conversations, self.run_repository = db, projects, conversations, runs
        self.default_project_id, self.broadcast = default_project_id, broadcast
        self.workspace_lock, self.conversation_lock = workspace_lock, conversation_lock
        self.run_workspaces, self.skill_lock = run_workspaces, skill_lock

    async def require_project(self, params: dict[str, Any]) -> dict[str, Any]:
        project_id = params.get("project_id") or self.default_project_id()
        if not project_id:
            raise RpcFault(-32001, "Application has not started")
        try:
            return await self.projects.get(str(project_id))
        except KeyError as exc:
            raise RpcFault(-32000, "Project not found") from exc

    async def project_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"projects": await self.projects.list(), "default_project_id": self.default_project_id()}

    async def project_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"project": await self.require_project(params)}

    def _check_running_workspaces(self, workspace: str) -> None:
        target = Path(ProjectService.normalize_workspace(workspace))
        if any(ProjectService.workspaces_overlap(target, root) for root in self.run_workspaces.values()):
            raise RpcFault(-32001, "Workspace is in use by an active run")

    async def project_create(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            async with self.workspace_lock:
                workspace = str(required(params, "workspace"))
                self._check_running_workspaces(workspace)
                project = await self.projects.create(str(required(params, "name")), workspace)
        except ValueError as exc:
            raise RpcFault(-32602, str(exc)) from exc
        return {"project": project}

    async def project_update(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            async with self.workspace_lock, self.skill_lock:
                current = await self.require_project({"project_id": required(params, "project_id")})
                workspace = params.get("workspace")
                if workspace is not None:
                    workspace = ProjectService.normalize_workspace(str(workspace))
                    if workspace != current["workspace"]:
                        self._check_running_workspaces(workspace)
                name = params.get("name")
                project = await self.projects.update(current["id"], name=str(name) if name is not None else None, workspace=workspace)
        except ValueError as exc:
            raise RpcFault(-32602, str(exc)) from exc
        return {"project": project}

    """Conversation lookup, search, movement and deletion."""

    async def conversation_list(self, params: dict[str, Any]) -> dict[str, Any]:
        limit = max(1, min(int(params.get("limit", 50)), 200))
        project = await self.require_project(params)
        return {"conversations": await self.conversations.list(project["id"], limit)}

    async def conversation_create(self, params: dict[str, Any]) -> dict[str, Any]:
        project = await self.require_project(params)
        title = str(params.get("title") or "新对话").strip()[:120]
        conversation = await self.conversations.create(uid(), project["id"], title, now())
        return {"conversation": conversation}

    async def context_boundary(self, conversation_id: str | None) -> int:
        return await self.conversations.context_boundary(conversation_id)

    async def conversation_get(self, params: dict[str, Any]) -> dict[str, Any]:
        cid = str(required(params, "conversation_id"))
        conversation = await self.require_conversation(cid)
        messages = await self.conversation_messages(cid)
        return {"conversation": {**conversation, "message_count": len(messages)}, "messages": messages}

    async def conversation_messages(self, cid: str, *, after: int = 0) -> list[dict[str, Any]]:
        return await self.conversations.messages(cid, after)

    async def conversation_search(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self.search_conversations(params)

    async def search_conversations(self, params: dict[str, Any], *, for_agent: bool = False) -> dict[str, Any]:
        query = str(required(params, "query")).strip()
        if not query:
            raise RpcFault(-32602, "Search query is empty")
        limit = max(1, min(int(params.get("limit", 20)), 100))
        project_id = (await self.require_project(params))["id"]
        return {"matches": await self.conversations.search(project_id, query, limit, for_agent=for_agent)}

    async def conversation_rename(self, params: dict[str, Any]) -> dict[str, Any]:
        cid, title = (
            str(required(params, "conversation_id")),
            str(required(params, "title")).strip()[:120],
        )
        await self.require_conversation(cid)
        await self.conversations.rename(cid, title, now())
        return (await self.conversation_get({"conversation_id": cid})) | {"messages": []}

    async def conversation_move(self, params: dict[str, Any]) -> dict[str, Any]:
        cid = str(required(params, "conversation_id"))
        target = (await self.require_project({"project_id": required(params, "project_id")}))["id"]
        async with self.conversation_lock, self.db.write_transaction() as transaction:
            source = await self.conversations.project_for(transaction, cid)
            if source is None:
                raise RpcFault(-32000, "Conversation not found")
            if source != target:
                if await self.run_repository.has_active(cid, transaction):
                    raise RpcFault(-32001, "Wait for the current run to finish before moving this conversation")
                await self.conversations.move(transaction, cid, source, target, now())
        result = await self.conversation_get({"conversation_id": cid})
        await self.broadcast("conversation.updated", {"conversation_id": cid, "project_id": target})
        return {"conversation": result["conversation"]}

    async def conversation_delete(self, params: dict[str, Any]) -> dict[str, bool]:
        cid = str(required(params, "conversation_id"))
        async with self.conversation_lock, self.db.write_transaction() as transaction:
            if await self.conversations.project_for(transaction, cid) is None:
                raise RpcFault(-32000, "Conversation not found")
            if await self.run_repository.has_active(cid, transaction):
                raise RpcFault(-32001, "Conversation already has an active run")
            await self.conversations.delete(transaction, cid)
        await self.broadcast("conversation.updated", {"conversation_id": cid})
        return {"deleted": True}

    async def require_conversation(self, cid: str) -> Any:
        row = await self.conversations.get(cid)
        if not row:
            raise RpcFault(-32000, "Conversation not found")
        return row
