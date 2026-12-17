from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from ..api.protocol import RpcFault, required
from ..harness.security.permissions import (
    WORKSPACE_WRITE_RULE, WORKSPACE_WRITE_TOOLS, ApprovalDecision, PermissionDecision,
)
from ..harness.tools.desktop import desktop_tool
from ..util import now, uid


@dataclass
class PendingApproval:
    future: asyncio.Future[ApprovalDecision]
    arguments: dict[str, Any]
    matcher_arguments: dict[str, Any]
    workspace_write: str | None


class ApprovalService:
    def __init__(self, settings, db, workflow, policy, runs, get_run, event, broadcast, default_project_id,
                 *, desktop_grants=None, set_desktop_grant=None):
        self.settings = settings
        self.db = db
        self.workflow = workflow
        self.permission_rules = policy
        self.run_repository = runs
        self.run_get = get_run
        self._event = event
        self.broadcast = broadcast
        self._default_project_id = default_project_id
        self.desktop_grants = desktop_grants
        self.set_desktop_grant = set_desktop_grant
        self.pending: dict[str, PendingApproval] = {}
        self.rule_lock = asyncio.Lock()


    async def _request_approval(
        self, run_id: str, call_id: str, arguments: dict[str, Any], reason: str,
        *, desktop: dict[str, Any] | None = None, default: PermissionDecision = "ask",
        workspace_write: str | None = None,
        permission_context: dict[str, Any] | None = None,
    ) -> ApprovalDecision:
        stamp, aid = now(), uid()
        tool_name = str(arguments.get("tool_name") or ("computer" if reason.startswith("执行电脑操作") else "tool"))
        if desktop is not None or tool_name not in WORKSPACE_WRITE_TOOLS:
            workspace_write = None
        try:
            run = (await self.run_get({"run_id": run_id}))["run"]
        except RpcFault:
            run = {}
        conversation_id = run.get("conversation_id")
        project_id = run.get("project_id")
        app_id = desktop.get("app_id") if (
            desktop and desktop.get("reusable") and run.get("desktop")
        ) else None
        active_grant = app_id if app_id and self.desktop_grants and app_id in self.desktop_grants(run_id) else None
        matcher_arguments = (
            {"arguments": arguments, "target": permission_context} if permission_context is not None else arguments
        )
        async with self.rule_lock:
            verdict = await self.permission_rules.evaluate(
                tool_name=tool_name,
                conversation_id=conversation_id,
                run_id=run_id,
                arguments=matcher_arguments,
                project_id=project_id,
                default=default,
                desktop_app_granted=bool(active_grant),
                desktop=desktop is not None,
                workspace_write=workspace_write,
                legacy_arguments=arguments if permission_context is not None else None,
            )
        if verdict.effect == "deny":
            return False
        if verdict.effect == "allow":
            if active_grant:
                resolved = {
                    "id": aid, "run_id": run_id, "conversation_id": conversation_id, "project_id": project_id,
                    "tool_name": tool_name, "tool_call_id": call_id, "arguments": arguments,
                    "reason": reason, "ui_scope": "desktop", "status": "approved",
                    "created_at": stamp, "resolved_at": stamp, "matched_rule_id": verdict.rule_id,
                    "desktop_target": desktop, "resolution_scope": "run_app",
                }
                await self.workflow.create_approval(resolved)
                await self._event(run, "approval_matched", approval_id=aid, tool_name=tool_name,
                                  matched_rule_id=verdict.rule_id, desktop_target=desktop, resolution_scope="run_app")
            return True
        if self.settings.benchmark_container:
            return tool_name in {"exec_command", "write", "edit"}
        scopes = ["once"]
        if desktop is None and self.permission_rules.signing_key:
            scopes += ["run", "conversation", "global"]
            if workspace_write and run.get("id"):
                scopes.append("run_workspace_write")
        if app_id:
            scopes.append("run_app")
        approval = {
            "id": aid,
            "run_id": run_id,
            "conversation_id": conversation_id,
            "project_id": project_id,
            "tool_name": tool_name,
            "tool_call_id": call_id,
            "arguments": arguments,
            "reason": reason,
            "ui_scope": "desktop" if desktop_tool(tool_name) or tool_name.startswith("computer") else "sandbox",
            "status": "pending",
            "created_at": stamp,
            "resolved_at": None,
            "matched_rule_id": None,
            "available_scopes": scopes,
            "desktop_target": desktop,
        }
        future: asyncio.Future[ApprovalDecision] = asyncio.get_running_loop().create_future()
        self.pending[aid] = PendingApproval(future, arguments, matcher_arguments, workspace_write)
        try:
            await self.workflow.create_approval(approval)
            if not future.done() and (run_record := await self.run_repository.get(run_id)):
                await self._event(run_record, "approval_requested", approval_id=aid, tool_name=tool_name)
            if not future.done():
                await self.broadcast("approval.required", approval)
            return await future
        except asyncio.CancelledError:
            future.cancel()
            self.pending.pop(aid, None)
            await self._cancel_approval(aid)
            raise
        finally:
            self.pending.pop(aid, None)

    async def _cancel_approval(self, approval_id: str) -> None:
        async with self.db.write_session() as session:
            approval = await self.workflow.approval(approval_id, session)
            if not approval or approval["status"] != "pending":
                return
            approval.update(status="cancelled", resolved_at=now())
            await self.workflow.resolve_approval(approval, session)
        await self.broadcast("approval.resolved", approval)

    def _public_approval(self, approval: dict) -> dict:
        if approval["status"] == "pending":
            pending = self.pending.get(approval["id"])
            if pending and not pending.future.done():
                return {**approval, "arguments": pending.arguments, "arguments_redacted": False}
            return {**approval, "status": "cancelled", "available_scopes": []}
        return approval

    async def approval_list(self, params: dict[str, Any]) -> dict[str, Any]:
        approvals = await self.workflow.approvals(
            project_id=params.get("project_id"), conversation_id=params.get("conversation_id"),
            status=params.get("status"), limit=max(1, min(int(params.get("limit", 50)), 500)),
        )
        public = [self._public_approval(approval) for approval in approvals]
        status = params.get("status")
        return {"approvals": [item for item in public if not status or item["status"] == status]}

    async def approval_get(self, params: dict[str, Any]) -> dict[str, Any]:
        approval = await self.workflow.approval(str(required(params, "approval_id")))
        if approval is None:
            raise RpcFault(-32000, "Approval not found")
        return {"approval": self._public_approval(approval)}

    async def _resolve_approval(self, aid: str, decision: bool, *, scope: str = "once") -> dict[str, Any]:
        async with self.rule_lock:
            # A waiter can expire while SQLite commits. Finish or revoke its rule
            # before any concurrent tool checks the newly committed permission.
            write = asyncio.create_task(self._commit_approval(aid, decision, scope))
            try:
                approval = await asyncio.shield(write)
            except asyncio.CancelledError:
                await write
                raise
        await self.broadcast("approval.resolved", approval)
        if approval.get("run_id"):
            try:
                run_record = (await self.run_get({"run_id": approval["run_id"]}))["run"]
                await self._event(
                    run_record,
                    "approval_resolved",
                    message=None,
                    tool_call=None,
                    tool_result=None,
                    usage=None,
                    approval_id=aid,
                    tool_name=approval["tool_name"],
                    approval_status=approval["status"],
                    resolution_scope=scope,
                    desktop_target=approval.get("desktop_target"),
                )
            except RpcFault:
                pass
        return {"approval": approval}

    async def _commit_approval(self, aid: str, decision: bool, scope: str) -> dict[str, Any]:
        if scope not in {"once", "run", "run_app", "run_workspace_write", "conversation", "global"}:
            raise RpcFault(-32602, "Invalid approval scope")
        if scope in {"run", "run_workspace_write", "conversation", "global"} and self.permission_rules.signing_key is None:
            raise RpcFault(-32001, "Persistent approval rules require an OS-protected signing key")
        async with self.db.write_session() as session:
            approval = await self.workflow.approval(aid, session)
            if approval is None:
                raise RpcFault(-32000, "Approval not found")
            if approval["status"] != "pending":
                raise RpcFault(-32001, "Approval is already resolved")
            pending = self.pending.get(aid)
            if pending is None or pending.future.done():
                raise RpcFault(-32001, "Approval has expired")
            target = approval.get("desktop_target") or {}
            is_desktop = bool(target) or desktop_tool(approval["tool_name"])
            if (scope not in approval.get("available_scopes", ["once", "run", "conversation", "global"])
                    or is_desktop and scope not in {"once", "run_app"}):
                raise RpcFault(-32602, "Scope is unavailable for this operation")
            rule = None
            if scope == "run_app":
                run_id, app_id = approval.get("run_id"), target.get("app_id")
                if not (decision and target.get("reusable") and run_id and app_id):
                    raise RpcFault(-32602, "Run app authorization requires an eligible, verified app")
            elif scope == "run_workspace_write":
                run_id = approval.get("run_id")
                if not (decision and pending.workspace_write and run_id):
                    raise RpcFault(-32602, "Workspace write authorization requires an eligible Run operation")
                rule = await self.permission_rules.add(
                    tool_name=WORKSPACE_WRITE_RULE, effect="allow", scope="run", scope_id=run_id,
                    arguments={"run_id": run_id, "workspace": pending.workspace_write},
                    description="Modify ordinary workspace files", session=session,
                )
            elif scope != "once":
                # Persistent decisions are bound to the exact tool arguments and the
                # chosen scope; an edited command must be approved separately.
                scope_id = {
                    "run": str(approval.get("run_id") or ""),
                    "conversation": str(approval.get("conversation_id") or ""),
                    "global": str(approval.get("project_id") or self._default_project_id() or ""),
                }[scope]
                if not scope_id:
                    raise RpcFault(-32602, f"{scope} scope is unavailable for this approval")
                rule = await self.permission_rules.add(
                    tool_name=str(approval.get("tool_name") or "tool"),
                    effect="allow" if decision else "deny",
                    scope=scope,
                    scope_id=scope_id,
                    arguments=pending.matcher_arguments,
                    description=str(approval.get("reason") or "User decision"), session=session,
                )
            approval.update(
                status="approved" if decision else "denied",
                resolved_at=now(),
                resolution_scope=scope,
                created_rule_id=rule["id"] if rule else None,
            )
            await self.workflow.resolve_approval(approval, session)
            if pending.future.done():
                raise RpcFault(-32001, "Approval has expired")
        if pending.future.done():
            async with self.db.write_session() as session:
                if rule:
                    await self.permission_rules.repository.revoke(rule["id"], session)
                approval.update(status="cancelled", resolved_at=now(), resolution_scope=None, created_rule_id=None)
                await self.workflow.resolve_approval(approval, session)
            await self.broadcast("approval.resolved", approval)
            raise RpcFault(-32001, "Approval has expired")
        pending.future.set_result("run_app" if scope == "run_app" else decision)
        return approval

    async def permission_rule_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"rules": await self.permission_rules.repository.list_rules(
            int(params.get("limit", 50)), int(params.get("offset", 0)),
        )}

    async def permission_rule_revoke(self, params: dict[str, Any]) -> dict[str, Any]:
        rule_id = str(required(params, "rule_id"))
        return {"revoked": await self.permission_rules.repository.revoke(rule_id)}

    async def revoke_run_app(self, params: dict[str, Any]) -> dict[str, Any]:
        run_id, app_id = str(required(params, "run_id")), str(required(params, "app_id"))
        revoked = bool(self.desktop_grants and app_id in self.desktop_grants(run_id))
        if revoked and self.set_desktop_grant:
            self.set_desktop_grant(run_id, app_id, False)
        return {"revoked": revoked}

    async def approval_approve(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._resolve_approval(
            str(required(params, "approval_id")),
            True,
            scope=str(params.get("scope") or "once"),
        )

    async def approval_deny(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._resolve_approval(
            str(required(params, "approval_id")),
            False,
            scope=str(params.get("scope") or "once"),
        )
