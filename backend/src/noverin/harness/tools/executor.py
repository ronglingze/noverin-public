"""Route visible tools, enforce approval, and delegate to handlers."""
from __future__ import annotations

import asyncio
import json
import re
import stat
from collections.abc import Awaitable, Callable
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

from ...config import Settings
from ...util import dumps
from ..security.permissions import ApprovalDecision, PermissionDecision, WORKSPACE_WRITE_TOOLS
from ..security.sandbox import SandboxSupervisor
from ..state.recovery import workspace_snapshot
from .builtin import BuiltinOperations
from .code_mode import execute_code
from .desktop import (
    DESKTOP_PREFIX,
    DESKTOP_INVENTORY,
    DESKTOP_PRESS,
    DESKTOP_READ_ONLY,
    DESKTOP_SKILLS_GET,
    DesktopRuntime,
    desktop_error_code,
    desktop_tool,
)
from .dispatcher import FileWriteResult, ToolOutcomeUnknown, ToolResult
from .mcp import McpAuthorization, McpCatalogChanged, McpManager, McpToolError
from .names import canonical_tool_name, model_tool_name
from .registry import BUILTIN_TOOLS, ApprovalGate, builtin_tool_definitions
from .search import ToolSearch
from ..ranking import Embed


class ToolExecutor:
    """工具执行边界：先确认可见性与权限，再交给本地或外部实现。"""

    def __init__(
        self,
        settings: Settings,
        approve: ApprovalGate,
        publish: Callable[..., Awaitable[Any]],
        mcp: McpManager,
        computer: DesktopRuntime,
        call_service: Callable[..., Awaitable[Any]] | None = None,
        *, publish_url: Callable[..., Awaitable[Any]] | None = None,
        desktop_event: Callable[..., Awaitable[Any]] | None = None,
        workspace_identity: dict[str, Any] | None = None,
        embed: Embed | None = None,
    ):
        self.approve = approve
        self.mcp = mcp
        self.computer = computer
        self.call_service = call_service
        self.desktop_event = desktop_event
        self.sandbox = SandboxSupervisor(settings.workspace_dir)
        self.workspace_identity = workspace_identity or workspace_snapshot(self.sandbox.workspace)
        self.builtin = BuiltinOperations(settings, self.sandbox, publish, publish_url)
        self.memory_enabled = settings.memory_enabled and settings.ablation != "no-memory"
        self.optimize_tools = settings.ablation != "no-tools"
        self.code_mode_enabled = settings.ablation not in {"no-tools", "no-code-mode"}
        # Optional restricted tool profile; normal desktop Runs use the full catalog.
        self.allowed_builtins: frozenset[str] | None = None
        self.activated_tools: set[str] = set()
        self.search = ToolSearch(embed)
        self.request_tools: set[str] | None = None
        self.request_mcp: dict[str, McpAuthorization] = {}

    def freeze(self, mode: str) -> tuple[list[dict], list[dict]]:
        base, external = deepcopy(self.tool_definitions(mode))
        self.request_mcp = {}
        extra = []
        for definition in external:
            name = definition["function"]["name"]
            if authorization := self.mcp.authorization(name):
                self.request_mcp[name] = authorization
                extra.append(definition)
        self.request_tools = {item["function"]["name"] for item in (*base, *extra)}
        return base, extra

    def _allowed_builtin(self, name: str) -> bool:
        if self.allowed_builtins is not None and name not in self.allowed_builtins:
            return False
        if (name == "tool_search" and not self.optimize_tools) or (name == "execute_code" and not self.code_mode_enabled):
            return False
        return self.memory_enabled or not name.startswith(("memory_", "wiki_", "core_memory_"))

    def tool_definitions(self, mode: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        base = [
            tool.schema for name, tool in BUILTIN_TOOLS.items()
            if self._allowed_builtin(name) and (mode != "plan" or tool.plan) and (not self.optimize_tools or tool.core or name in self.activated_tools)
        ]
        extra = []
        if mode != "plan":
            extra = [definition for definition in self.mcp.tool_definitions()
                     if not self.optimize_tools or definition["function"]["name"] in self.activated_tools]
        return base, extra

    def _search_options(self, mode: str) -> list[dict[str, Any]]:
        options = [item for item in builtin_tool_definitions(mode) if self._allowed_builtin(item["function"]["name"])]
        if mode != "plan":
            options = [*options, *self.mcp.tool_definitions()]
        return options

    async def activate_tools(self, query: str, mode: str) -> dict[str, Any]:
        options = self._search_options(mode)
        terms = {canonical_tool_name(term) for term in re.findall(r"[\w.-]+", query.lower())}
        desktop_query = bool(terms & {"computer", "desktop", "gui"}) or desktop_tool(query.strip())
        if mode != "plan" and isinstance(self.mcp, McpManager):
            # Exact builtins (especially execute_code) need no MCP discovery.
            if canonical_tool_name(query.strip().lower()) not in BUILTIN_TOOLS:
                external = await self.mcp.search_definitions(desktop=desktop_query)
                options = [item for item in builtin_tool_definitions(mode)
                           if self._allowed_builtin(item["function"]["name"])] + external
        if terms & {"computer", "desktop", "gui"}:
            preferred = (
                "desktop_snapshot", "desktop_find", "desktop_click", "desktop_type",
                "desktop_set_value", "desktop_press", "desktop_launch", "desktop_screenshot",
                "desktop_list_windows", "desktop_get", "desktop_wait", "desktop_status", "desktop_skills_get",
            )
            discovered = {item["function"]["name"] for item in options}
            chosen = [DESKTOP_PREFIX + tool for tool in preferred if DESKTOP_PREFIX + tool in discovered]
            self.activated_tools.update(chosen)
            return {"activated": chosen, "matching_count": len(chosen),
                    "message": ("Activated tools are available on the next model step." if chosen
                                else "agent-desktop is unavailable; install agent-desktop@1.3.1 and check desktop permissions.")}
        snapshot = {item["function"]["name"]: item["function"] for item in options}
        ranked, strategy = await self.search.rank(query, list(snapshot.values()))
        # Start only selected cached servers; their live declaration must match the search snapshot.
        if mode != "plan" and isinstance(self.mcp, McpManager):
            await self.mcp.ensure_tools(ranked[:8])
        # MCP catalogs may change while the embedding endpoint is running.
        current = {item["function"]["name"]: item["function"] for item in self._search_options(mode)}
        matches = [name for name in ranked[:8] if name in current and current[name] == snapshot[name]]
        chosen = matches[:8]
        self.activated_tools.update(chosen)
        message = "Activated tools are available on the next model step."
        if len(matches) < min(8, len(ranked)):
            message += " Some MCP declarations changed or could not start; search again for live tools."
        aliases = {name: alias for name in chosen if (alias := model_tool_name(name)) != name}
        return {"activated": chosen, "matching_count": len(ranked), "retrieval": strategy, "message": message,
                **({"model_names": aliases} if aliases else {})}

    def resolve(self, raw: str) -> Path:
        return self.sandbox.resolve(raw)

    async def execute_code(
        self, run_id: str, arguments: dict, call_id: str, *, mode: str,
        dispatch_child: Callable[[dict], Awaitable[ToolResult]],
    ) -> str:
        result = await self.execute(
            run_id, "execute_code", arguments, call_id, mode=mode, dispatch_child=dispatch_child,
        )
        assert isinstance(result, str)
        return result

    async def execute(
        self, run_id: str, name: str, arguments: dict[str, Any], call_id: str, *, mode: str = "normal",
        dispatch_child: Callable[[dict], Awaitable[ToolResult]] | None = None,
        recovery_intent: Callable[[dict], Awaitable[None]] | None = None,
    ) -> str | FileWriteResult:
        registration = BUILTIN_TOOLS.get(name)
        if mode == "plan" and not (registration and registration.plan):
            raise PermissionError(f"Tool {name} is not available in plan mode")
        visible = self.request_tools
        if visible is None:
            visible = {definition["function"]["name"] for group in self.tool_definitions(mode) for definition in group}
        if name not in visible:
            raise PermissionError(f"Tool {name} is not active; call tool_search first")
        self._require_workspace()
        permission_context: dict[str, Any] = {"workspace": self.workspace_identity}
        handler: Callable[..., Awaitable[str | FileWriteResult]]
        workspace_write = None
        resolved_path = None
        file_identity = None
        if registration:
            if registration.service and self.call_service is None:
                raise ValueError(f"Service for tool {name} is unavailable")
            policy = registration.approval
            reason = policy(arguments) if callable(policy) else policy.format(name=name) if policy else None
            if name in WORKSPACE_WRITE_TOOLS:
                resolved_path = self.sandbox.resolve(arguments["path"])
                permission_context["path"] = str(resolved_path)
                file_identity = self._file_identity(resolved_path)
                permission_context["file_identity"] = file_identity
                if self._ordinary_workspace_file(Path(arguments["path"]), resolved_path):
                    workspace_write = dumps(self.workspace_identity)
            await self._require_approval(
                run_id, call_id, name, arguments, reason or f"调用内置工具 {name}", default="ask" if reason else "allow",
                workspace_write=workspace_write, permission_context=permission_context,
            )
            if registration.service:
                handler = self._service_tool
            elif name == "tool_search":
                handler = self._tool_search
            elif name == "execute_code":
                if dispatch_child is None:
                    raise PermissionError("Code Mode requires the Harness child-dispatch boundary")
                handler = self._execute_code
            else:
                handler = getattr(self.builtin, registration.handler)
        elif name.startswith("mcp__"):
            handler = self._mcp_tool
        else:
            raise ValueError(f"Unknown tool: {name}")
        self._require_workspace()
        if resolved_path is not None:
            current = self.sandbox.resolve(arguments["path"])
            if (current != resolved_path or self._file_identity(current) != file_identity
                    or workspace_write and not self._ordinary_workspace_file(Path(arguments["path"]), current)):
                raise PermissionError("Workspace write target changed after authorization")
        if name == "execute_code":
            assert dispatch_child is not None
            return await self._execute_code(arguments, call_id=call_id, dispatch_child=dispatch_child)
        return await cast(Callable[..., Awaitable[str | FileWriteResult]], handler)(
            arguments, name=name, run_id=run_id, call_id=call_id, mode=mode,
            resolved_path=resolved_path, workspace_identity=self.workspace_identity, file_identity=file_identity,
            recovery_intent=recovery_intent,
        )

    def _require_workspace(self) -> None:
        if workspace_snapshot(self.sandbox.workspace) != self.workspace_identity:
            raise PermissionError("Workspace directory changed after the Run started")

    @staticmethod
    def _file_identity(path: Path) -> tuple[int, int] | None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino

    def _ordinary_workspace_file(self, requested: Path, resolved: Path) -> bool:
        relative = resolved.relative_to(self.sandbox.workspace)
        protected = {".git", ".ssh", ".aws", ".agents", ".codex", ".env"}
        requested_relative = requested.relative_to(self.sandbox.workspace) if requested.is_relative_to(
            self.sandbox.workspace,
        ) else requested
        if not relative.parts or any(
            part.casefold() in protected or part.casefold().startswith(".env.")
            for part in (*requested_relative.parts, *relative.parts)
        ):
            return False
        try:
            info = resolved.stat()
        except FileNotFoundError:
            return True
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1

    async def _execute_code(
        self, arguments: dict[str, Any], *, call_id: str,
        dispatch_child: Callable[[dict], Awaitable[ToolResult]],
    ) -> str:
        # Only this request's authorized MCP declarations can be delegated to Monty.
        readonly_mcp = {
            model_tool_name(name): name for name, authorization in self.request_mcp.items()
            if self.mcp.code_mode_readonly(name, authorization)
        }
        readonly_mcp.update({name: name for name in tuple(readonly_mcp.values())})
        return await execute_code(arguments["code"], call_id, dispatch_child, readonly_mcp=readonly_mcp)

    async def _tool_search(self, arguments: dict[str, Any], *, mode: str, **_: Any) -> str:
        return json.dumps(await self.activate_tools(arguments["query"], mode), ensure_ascii=False)

    async def _mcp_tool(self, arguments: dict[str, Any], *, name: str, run_id: str, call_id: str, **_: Any) -> str:
        expected = self.request_mcp.get(name)
        default = expected[2] if expected else self.mcp.permission_default(name)
        if expected:
            self.mcp.require_authorization(name, expected)
        is_desktop = desktop_tool(name)
        command = name.removeprefix(DESKTOP_PREFIX)
        if is_desktop and command not in DESKTOP_INVENTORY and default != "deny":
            return await self._desktop_call(run_id, call_id, name, arguments)
        await self._require_approval(
            run_id, call_id, name, arguments, f"调用 MCP 工具 {name}",
            default=default, desktop={} if is_desktop else None,
            permission_context={"workspace": self.workspace_identity, "mcp_target": expected[1]} if expected else None,
        )
        if is_desktop and name != DESKTOP_SKILLS_GET:
            return await self._desktop_call(run_id, call_id, name, arguments)
        result = await self._call_mcp(name, arguments)
        if json.loads(result).get("isError"):
            raise McpToolError(result)
        return result

    async def _call_mcp(self, name: str, arguments: dict[str, Any]) -> str:
        self._require_workspace()
        if expected := self.request_mcp.get(name):
            return await self.mcp.call(name, arguments, expected=expected)
        return await self.mcp.call(name, arguments)

    async def _desktop_call(self, run_id: str, call_id: str, name: str, arguments: dict[str, Any]) -> str:
        self.computer.acquire(run_id)
        command = name.removeprefix(DESKTOP_PREFIX)
        session = self.computer.sessions[run_id]
        self.computer.check_action(run_id, command, arguments)
        if command not in DESKTOP_READ_ONLY and (arguments.get("force") or set(arguments) & {"xy", "x", "y", "coordinates"}):
            raise ValueError("Desktop actions cannot bypass target validation with force or screen coordinates")
        if name == DESKTOP_PRESS:
            arguments = {"headed": True, **arguments}
        target: dict[str, Any]
        windows_before: list[dict] = []
        decision: ApprovalDecision = True
        if command in DESKTOP_INVENTORY:
            target, window = {}, None
        else:
            target, window = await self.computer.action_target(run_id, command, arguments)
            if name == DESKTOP_PRESS or command == "desktop_focus_window":
                if not window or not all(self.computer.window_identity(window)) or window.get("id") not in session.windows:
                    raise ValueError("Keyboard input or focus requires an observed window_id with a verified process identity")
            if target != session.target:
                session.target = target
                if self.desktop_event:
                    await self.desktop_event("desktop_target", desktop_target=target)
            decision = await self._approve_desktop(run_id, call_id, name, arguments, target)
            if window:
                windows_before = await self.computer.validate_window(window)
                session.windows[window["id"]] = window
                if arguments.get("window_id"):
                    arguments = {key: value for key, value in arguments.items() if key != "app"}
        self.computer.check_action(run_id, command, arguments)
        payload = await self._send_desktop(run_id, name, arguments, window, target, windows_before)
        result = dumps(payload)
        if payload.get("isError"):
            raise McpToolError(result, desktop_error_code(payload))
        if decision == "run_app" and window and target.get("reusable") and not session.pause.is_set():
            envelope = payload.get("structuredContent")
            if isinstance(envelope, dict) and envelope.get("ok") is True:
                self.computer.set_app_grant(run_id, target["app_id"], True)
        return result

    async def _approve_desktop(
        self, run_id: str, call_id: str, name: str, arguments: dict, target: dict,
    ) -> ApprovalDecision:
        session = self.computer.sessions[run_id]
        reason = "授权桌面操作（需要时切换到目标窗口前台）" if target["foreground"] else "授权桌面操作"
        async with asyncio.TaskGroup() as group:
            pause = group.create_task(session.pause.wait())
            approval = group.create_task(self.approve(run_id, call_id, {**arguments, "tool_name": name}, reason, desktop=target))
            await asyncio.wait((pause, approval), return_when=asyncio.FIRST_COMPLETED)
            if not approval.done():
                approval.cancel()
            pause.cancel()
        if session.pause.is_set():
            raise RuntimeError("desktop_pausing: approval closed for manual takeover")
        decision = approval.result()
        if not decision:
            raise PermissionError("approval_denied: user denied the tool call")
        return decision

    async def _send_desktop(
        self, run_id: str, name: str, arguments: dict, window: dict | None, target: dict, windows_before: list[dict],
    ) -> dict:
        command = name.removeprefix(DESKTOP_PREFIX)
        read_only = command in DESKTOP_READ_ONLY
        ref_id = arguments.get("ref_id")
        ref = self.computer.sessions[run_id].refs.get(ref_id) if isinstance(ref_id, str) else None
        surface = ref.surface if ref else None
        app = target.get("app")
        self._require_workspace()
        if expected := self.request_mcp.get(name):
            self.mcp.require_authorization(name, expected)
        try:
            if name == DESKTOP_PRESS and arguments.get("headed"):
                result = await self.computer.press_headed(run_id, arguments)
            else:
                if name == DESKTOP_PRESS:
                    arguments = {key: value for key, value in arguments.items() if key != "headed"}
                result = await self._call_mcp(name, arguments)
            payload = await self.computer.consume_result(
                run_id, name, json.loads(result), arguments=arguments, scoped=bool(target.get("reusable")),
            )
        except McpCatalogChanged:
            raise
        except (TimeoutError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:
            if read_only:
                raise
            self.computer.require_observation(run_id, window, app=app, surface=surface, visual=True)
            raise ToolOutcomeUnknown(f"Desktop response lost. Observe the target before acting again: {exc}",
                                     payload=getattr(exc, "payload", "")) from exc
        code = desktop_error_code(payload)
        if read_only:
            if code in {"STALE_REF", "SNAPSHOT_NOT_FOUND"}:
                self.computer.require_observation(run_id, window, app=app)
            return payload
        envelope = payload.get("structuredContent")
        envelope = envelope if isinstance(envelope, dict) else {}
        failed = bool(payload.get("isError")) or envelope.get("ok") is False
        fields = envelope.get("error" if failed else "data")
        disposition = fields.get("disposition") if isinstance(fields, dict) else None
        disposition = disposition if isinstance(disposition, dict) else {}
        delivery = disposition.get("delivery")
        if delivery == "not_delivered" and failed:
            payload["isError"] = True
            if code in {"STALE_REF", "SNAPSHOT_NOT_FOUND", "WINDOW_NOT_FOUND", "AMBIGUOUS_TARGET"} or disposition.get("retry") != "safe":
                self.computer.require_observation(run_id, window, app=app)
            return payload
        if not failed and envelope.get("ok") is True and delivery == "delivered_verified":
            self.computer.require_observation(run_id, window, surface=surface)
            return payload
        if not failed and envelope.get("ok") is True:
            # Older upstream results may omit a delivery disposition.
            if command == "desktop_launch" and isinstance(fields, dict) and fields.get("pid"):
                if not arguments.get("activate") or (fields.get("window") or {}).get("id"):
                    return payload
            if command == "desktop_focus_window" and window:
                try:
                    current = await self.computer.validate_window(window)
                except (OSError, RuntimeError, TimeoutError):
                    current = []
                if any(item["id"] == window["id"] and item.get("is_focused") is True for item in current):
                    return payload
        observed = None
        if delivery == "delivered_unverified":
            payload["verification"] = {"status": "unverified", "delivery": delivery}
            if window and (observed := await self.computer.observe_new_window(window, windows_before)):
                payload["observation"] = {"change": "new_window", "window_id": observed["id"]}
        self.computer.require_observation(
            run_id, observed or window, app=app, surface=None if observed else surface, visual=True,
        )
        raise ToolOutcomeUnknown(
            "Desktop effect unverified. Observe the affected window before deciding what to do next.",
            payload=dumps(payload),
        )

    async def _service_tool(self, arguments: dict[str, Any], *, name: str, run_id: str, mode: str, **_: Any) -> str:
        assert self.call_service is not None
        result = await self.call_service(name, arguments, run_id=run_id, mode=mode)
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)

    async def _require_approval(
        self,
        run_id: str,
        call_id: str,
        name: str,
        arguments: dict[str, Any],
        reason: str,
        *,
        default: PermissionDecision,
        desktop: dict[str, Any] | None = None,
        workspace_write: str | None = None,
        permission_context: dict[str, Any] | None = None,
    ) -> None:
        allowed = await self.approve(run_id, call_id, {**arguments, "tool_name": name}, reason,
                                     default=default, desktop=desktop, workspace_write=workspace_write,
                                     permission_context=permission_context)
        if default == "deny" or not allowed:
            raise PermissionError("Tool is forbidden by policy" if default == "deny" else "Denied by permission policy")
