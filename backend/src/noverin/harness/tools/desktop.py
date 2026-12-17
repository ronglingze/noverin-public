"""Noverin's run-scoped desktop lease and UI status.

Desktop actions use agent-desktop. Its MCP tools are the default transport,
with the CLI used for explicit foreground shortcuts.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...config import Settings
from ...util import dumps, now, uid

ObservationSink = Callable[[dict[str, Any]], Awaitable[None]]

DESKTOP_READ_ONLY = frozenset({
    "desktop_snapshot", "desktop_find", "desktop_get", "desktop_is",
    "desktop_screenshot", "desktop_list_apps", "desktop_list_windows",
    "desktop_list_displays", "desktop_list_surfaces", "desktop_status",
    "desktop_wait", "desktop_skills_get",
})
# Deliberately smaller than agent-desktop's full MCP surface.
DESKTOP_TOOLS = DESKTOP_READ_ONLY | {
    "desktop_click", "desktop_double_click", "desktop_type",
    "desktop_set_value", "desktop_clear", "desktop_press",
    "desktop_scroll", "desktop_scroll_to", "desktop_launch",
    "desktop_focus_window", "desktop_select", "desktop_toggle",
}
DESKTOP_SERVER = "agent_desktop"
DESKTOP_PREFIX = f"mcp__{DESKTOP_SERVER}__"
DESKTOP_PRESS = DESKTOP_PREFIX + "desktop_press"
DESKTOP_SKILLS_GET = DESKTOP_PREFIX + "desktop_skills_get"
DESKTOP_SCREENSHOT = "desktop_screenshot"
DESKTOP_INVENTORY = DESKTOP_READ_ONLY - {
    "desktop_snapshot", "desktop_find", "desktop_get", "desktop_is", "desktop_screenshot", "desktop_wait",
}
WINDOW_SNAPSHOT_ARGS = frozenset({
    "window_id", "app", "surface", "compact", "interactive_only", "include_bounds",
    "max_depth", "skeleton", "timeout_ms",
})
RESTRICTED_ROLES = frozenset({
    "alert", "dialog", "menu", "menubar", "menuitem", "popover", "sheet", "passwordfield", "securetextfield",
})
RESTRICTED_STATES = frozenset({"protected", "secure", "password"})
SENSITIVE_LABEL = re.compile(
    r"password|passphrase|passcode|credential|keychain|secret|access.?token|api.?key|secure.?text|"
    r"verification.?code|one.?time.?code|credit.?card|密[码钥]|钥匙串|验证码|令牌|银行卡",
    re.IGNORECASE,
)


def _node_labels(node: dict[str, Any]) -> str:
    native_id = node.get("native_id")
    return " ".join(str(value) for value in (
        node.get("name"), node.get("description"), node.get("title"), node.get("subrole"),
        native_id.get("value") if isinstance(native_id, dict) else native_id,
    ) if value)


def _restricted_node(node: dict[str, Any]) -> bool:
    return bool(
        node.get("role") in RESTRICTED_ROLES
        or RESTRICTED_STATES.intersection(node.get("states") or ())
        or SENSITIVE_LABEL.search(f"{_node_labels(node)}\n{node.get('value') or ''}")
    )


def _ordinary_control(node: dict[str, Any]) -> str | None:
    role = node.get("role")
    if role == "scrollarea":
        return "scroll"
    if role not in {"textfield", "textarea", "searchfield"}:
        return None
    if {"disabled", "readonly"}.intersection(node.get("states") or ()):
        return None
    editable = {"SetValue", "TypeText"}.intersection(node.get("available_actions") or ())
    if editable:
        return "text"
    return None


def _ordinary_action(name: str, arguments: dict[str, Any], control: str | None) -> bool:
    if control == "text":
        if name == "desktop_type":
            return set(arguments) <= {"ref_id", "text", "timeout_ms"} and str(arguments.get("text", "")).isprintable()
        if name in {"desktop_click", "desktop_set_value"}:
            return set(arguments) <= {"ref_id", "value", "timeout_ms"}
        if name == "desktop_get":
            return (set(arguments) <= {"ref_id", "property"}
                    and arguments.get("property", "text") in {"text", "value", "title", "role", "states", "bounds"})
        if name == "desktop_is":
            return (set(arguments) <= {"ref_id", "property"}
                    and arguments.get("property", "visible") in {"visible", "enabled", "focused"})
    return (control == "scroll" and name in {"desktop_scroll", "desktop_scroll_to"}
            and set(arguments) <= {"ref_id", "timeout_ms", "amount", "direction"})


def _target_ref(arguments: dict[str, Any]) -> Any:
    return arguments.get("ref_id") or arguments.get("root") or arguments.get("element")


def desktop_foreground(name: str, arguments: dict[str, Any]) -> bool:
    return (
        name == "desktop_focus_window"
        or name == "desktop_press" and arguments.get("headed", True) is True
        or name == "desktop_launch" and arguments.get("activate") is True
    )


def desktop_tool(name: str) -> bool:
    return name.startswith(DESKTOP_PREFIX) and name.removeprefix(DESKTOP_PREFIX) in DESKTOP_TOOLS


def desktop_error_code(payload: Any) -> str | None:
    envelope = payload.get("structuredContent") if isinstance(payload, dict) else None
    error = envelope.get("error") if isinstance(envelope, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and code else None


def _absent_window_surface(
    name: str, arguments: dict[str, Any], envelope: dict[str, Any],
) -> dict[str, Any] | None:
    if name.removeprefix(DESKTOP_PREFIX) not in {"desktop_snapshot", "desktop_find"}:
        return None
    surface, window_id = arguments.get("surface"), arguments.get("window_id")
    if surface not in ("sheet", "alert") or not isinstance(window_id, str) or not window_id:
        return None
    error = envelope.get("error")
    if not isinstance(error, dict) or error.get("code") != "ELEMENT_NOT_FOUND":
        return None
    details = error.get("details")
    if details is None:
        # agent-desktop 1.3.1 on macOS also reports absence in this exact form.
        if error.get("message") != f"No open {surface} in window {window_id}":
            return None
    elif not (
        isinstance(details, dict) and details.get("kind") == "surface_absent"
        and details.get("complete") is True and details.get("surface") == surface
    ):
        return None
    return {"surface": surface, "window_id": window_id, "present": False}


def agent_desktop_binary() -> str | None:
    configured = os.getenv("NOVERIN_AGENT_DESKTOP_BIN", "").strip()
    if configured:
        path = Path(configured).expanduser()
        return str(path.resolve()) if path.is_file() and os.access(path, os.X_OK) else None
    found = shutil.which("agent-desktop")
    if found:
        return str(Path(found).resolve())
    # Finder-launched, packaged macOS apps often lack Homebrew's PATH.
    candidates = [
        Path("/opt/homebrew/bin/agent-desktop"),
        Path("/usr/local/bin/agent-desktop"),
        Path.home() / ".local" / "bin" / "agent-desktop",
    ]
    if sys.platform == "win32":
        candidates.append(Path(os.environ.get("APPDATA", "")) / "npm" / "agent-desktop.cmd")
    return next((str(p) for p in candidates if p.is_file()), None)


@dataclass
class DesktopRef:
    window_id: str | None
    process: tuple[Any, Any, Any] | None
    control: str | None = None
    surface: str | None = None


@dataclass
class DesktopSession:
    run_id: str
    upstream_id: str
    created_at: str
    windows: dict[str, dict] = field(default_factory=dict)
    refs: dict[str, DesktopRef] = field(default_factory=dict)
    target: dict[str, Any] | None = None
    app_grants: set[str] = field(default_factory=set)
    pause: asyncio.Event = field(default_factory=asyncio.Event)
    resume: asyncio.Event = field(default_factory=asyncio.Event)
    pause_reason: str | None = None
    paused: bool = False
    fresh_refs: bool = False
    observe_process: str | None = None
    observe_pid: int | None = None
    observe_window: str | None = None
    observe_app: str | None = None
    observe_surface: str | None = None
    observe_visual: bool = False


class DesktopRuntime:
    """Thin host integration: status, explicit OS permission requests and Run lease."""

    def __init__(self, settings: Settings, sink: ObservationSink):
        self.settings, self.sink = settings, sink
        self.command = agent_desktop_binary() if settings.computer_enabled else None
        self.sessions: dict[str, DesktopSession] = {}
        self.owner: str | None = None
        self.lease_file: Any = None
        self.lease_path = settings.data_dir / "computer.lock"
        self.last_observations: dict[str, dict[str, Any]] = {}

    async def start(self) -> None:
        # No implicit download, privilege request or platform subprocess.
        self.command = agent_desktop_binary() if self.settings.computer_enabled else None

    async def close(self) -> None:
        for run_id in list(self.sessions):
            await self.end_run(run_id)
        if self.owner:
            self._release(self.owner)

    async def _cli(
        self, *args: str, timeout: float = 15, return_envelope: bool = False,
    ) -> Any:
        if not self.command:
            raise RuntimeError("agent-desktop is not installed; run npm install -g agent-desktop@1.3.1")
        process = await asyncio.create_subprocess_exec(
            self.command, *args, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except (TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
            raise
        if len(stdout) > 1_048_576:
            raise RuntimeError("agent-desktop CLI response is too large")
        try:
            result = json.loads(stdout)
        except (ValueError, UnicodeError) as exc:
            raise RuntimeError("agent-desktop returned invalid JSON") from exc
        if return_envelope and isinstance(result, dict) and (
            (not process.returncode and result.get("ok") is True)
            or (result.get("ok") is False and isinstance(result.get("error"), dict))
        ):
            return result
        if process.returncode or not isinstance(result, dict) or not result.get("ok"):
            error = result.get("error", {}) if isinstance(result, dict) else {}
            raise RuntimeError(str(error.get("message") or stderr.decode(errors="replace")[:400] or "agent-desktop failed"))
        return result.get("data", {})

    async def press_headed(self, run_id: str, arguments: dict[str, Any]) -> str:
        session = self.sessions[run_id]
        # The pinned MCP schema cannot opt in to headed mode per call.
        args = ["press", "--headed", f"--session={session.upstream_id}"]
        args.append(f'--window-id={arguments["window_id"]}')
        result = await self._cli(*args, "--", arguments["combo"], return_envelope=True)
        return dumps({"content": [], "structuredContent": result, "isError": not result["ok"]})

    async def window_inventory(self) -> list[dict]:
        return await self._cli("list-windows")

    @staticmethod
    def window_identity(window: dict) -> tuple[Any, Any, Any]:
        return window.get("id"), window.get("pid"), window.get("process_instance")

    async def action_target(
        self, run_id: str, name: str, arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], dict | None]:
        session = self.sessions[run_id]
        ref = _target_ref(arguments)
        observed_ref = session.refs.get(ref) if isinstance(ref, str) else None
        ref_window = observed_ref.window_id if observed_ref else None
        window_id = arguments.get("window_id") or ref_window
        explicit_app = arguments.get("app")
        foreground = desktop_foreground(name, arguments)
        target = {"app": explicit_app, "window_id": window_id, "foreground": foreground, "reusable": False}
        if not isinstance(window_id, str):
            return target, None
        window = next((item for item in await self.window_inventory() if item.get("id") == window_id), None)
        previous = session.windows.get(window_id)
        identity = self.window_identity(window) if window else None
        expected = observed_ref.process if observed_ref and observed_ref.process else None
        if expected is None and previous:
            expected = self.window_identity(previous)
        if not window or expected and identity != expected:
            if previous and identity != self.window_identity(previous):
                session.windows.pop(window_id, None)
            if isinstance(ref, str) and observed_ref:
                session.refs.pop(ref, None)
                session.fresh_refs = True
            raise RuntimeError("WINDOW_NOT_FOUND: target window disappeared or changed identity; observe again")
        if ref_window and window_id != ref_window:
            raise ValueError("Target window conflicts with the observed element")
        pid, instance = window.get("pid"), window.get("process_instance")
        apps = []
        if pid and instance:
            try:
                apps = (await self._cli("list-apps")).get("apps", [])
            except (OSError, RuntimeError, TimeoutError):
                pass
        app: dict[str, Any] = next(
            (item for item in apps if item.get("pid") == pid and item.get("process_instance") == instance), {},
        )
        bundle_id, app_name = app.get("bundle_id"), window.get("app_name")
        # An exact process generation is also stable within this Run when the
        # platform does not expose a Bundle ID. A display name is never a grant key.
        app_id = bundle_id or (f"process:{pid}:{instance}" if app else None)
        if explicit_app and str(explicit_app).casefold() not in {
            str(value).casefold() for value in (bundle_id, app.get("name"), app_name) if value
        } and app:
            raise ValueError("Target application conflicts with the observed window")
        if explicit_app and not app and str(explicit_app).casefold() != str(app_name).casefold():
            raise ValueError("Target application conflicts with the observed window")
        # Reuse only ordinary, observed accessibility actions and verified focus.
        focus = (
            name == "desktop_focus_window"
            and set(arguments) <= {"window_id", "app"}
            and window.get("accessible") is not False
        )
        snapshot = (
            name == "desktop_snapshot"
            and arguments.get("surface") in (None, "window")
            and set(arguments) <= WINDOW_SNAPSHOT_ARGS
        )
        observed_control = bool(
            observed_ref
            and observed_ref.process == identity
            and _ordinary_action(name, arguments, observed_ref.control)
        )
        reusable = bool(
            app_id and identity and all(identity)
            and window.get("accessible") is not False
            and not SENSITIVE_LABEL.search(f"{app_id} {app_name or ''} {window.get('title') or ''}")
            and (focus or snapshot or observed_control)
        )
        return {
            **target, "app": app_name, "app_id": app_id, "window_title": window.get("title"),
            "reusable": reusable,
        }, {**window, "bundle_id": bundle_id}

    async def validate_window(self, window: dict) -> list[dict]:
        identity = self.window_identity(window)
        # The inventory includes off-Space windows. Focus is verified by
        # agent-desktop at delivery, never inferred from visibility here.
        windows = await self.window_inventory()
        if not any(self.window_identity(current) == identity for current in windows):
            raise RuntimeError("WINDOW_NOT_FOUND: target window identity changed after approval; observe again")
        return windows

    async def observe_new_window(self, window: dict, before: list[dict]) -> dict | None:
        known = {item.get("id") for item in before}
        process = self.window_identity(window)[1:]
        try:
            async with asyncio.timeout(3):
                while True:
                    current = await self.window_inventory()
                    candidates = [item for item in current if item.get("id") and item["id"] not in known
                                  and item.get("accessible") is not False and self.window_identity(item)[1:] == process]
                    if candidates:
                        return candidates[0] if len(candidates) == 1 else None
                    await asyncio.sleep(0.15)
        except (OSError, RuntimeError, TimeoutError):
            return None

    def require_observation(
        self, run_id: str, window: dict | None, *, app: str | None = None, new_window: bool = False,
        surface: str | None = None, visual: bool = False,
    ) -> None:
        session = self.sessions[run_id]
        if session.observe_process is not None:
            return
        session.observe_process = (window or {}).get("process_instance") or ""
        session.observe_pid = (window or {}).get("pid")
        session.observe_window = None if new_window else (window or {}).get("id")
        session.observe_app = app if not window else None
        session.observe_surface = surface
        session.observe_visual = visual and bool(session.observe_window)
        session.fresh_refs = True
        if window and not new_window:
            session.refs = {ref: record for ref, record in session.refs.items() if record.window_id != session.observe_window}
        else:
            session.refs.clear()

    def _observed_target(self, session: DesktopSession, window: dict, data: dict, arguments: dict) -> bool:
        if session.observe_process is None or not window.get("id"):
            return False
        if session.observe_window not in (None, window["id"]):
            return False
        if (session.observe_process not in ("", window.get("process_instance"))
                or session.observe_pid not in (None, window.get("pid"))):
            return False
        if session.observe_app and session.observe_app.casefold() not in {
            str(value).casefold() for value in (window.get("bundle_id"), window.get("app_name"), data.get("app")) if value
        }:
            return False
        surface = arguments.get("surface") or "window"
        if arguments.get("root") or surface not in ("window", session.observe_surface):
            return False
        if data.get("present") is False and surface != session.observe_surface:
            return False
        session.observe_process = session.observe_window = session.observe_app = None
        session.observe_pid = None
        session.observe_surface = None
        session.observe_visual = False
        return True

    def request_pause(self, run_id: str, reason: str) -> bool:
        session = self.sessions[run_id]
        if session.pause.is_set():
            return False
        session.pause_reason = reason
        session.pause.set()
        return True

    def app_grants(self, run_id: str) -> set[str]:
        session = self.sessions.get(run_id)
        return session.app_grants if session else set()

    def set_app_grant(self, run_id: str, app_id: str, allowed: bool) -> None:
        if session := self.sessions.get(run_id):
            if allowed:
                session.app_grants.add(app_id)
            else:
                session.app_grants.discard(app_id)

    def run_status(self, run_id: str) -> dict[str, Any] | None:
        if self.owner != run_id or not (session := self.sessions.get(run_id)):
            return None
        return {
            "state": "paused" if session.paused else "pausing" if session.pause.is_set() else "active",
            "reason": session.pause_reason, "target": session.target,
            "app_granted": bool(session.target and session.target.get("app_id") in session.app_grants),
        }

    def invalidate_observations(self, run_id: str) -> None:
        session = self.sessions[run_id]
        session.refs.clear()
        session.windows.clear()
        session.fresh_refs = True
        self.last_observations.pop(run_id, None)
        session.observe_process = None
        self.require_observation(run_id, None)

    def check_action(self, run_id: str, name: str, arguments: dict[str, Any]) -> None:
        session = self.sessions[run_id]
        if session.pause.is_set():
            raise RuntimeError("desktop_pausing: operation skipped for manual takeover")
        ref = _target_ref(arguments)
        if session.fresh_refs and ref and (not isinstance(ref, str) or ref not in session.refs):
            raise RuntimeError("STALE_REF: use a fresh desktop snapshot before reusing a control")
        if name not in DESKTOP_READ_ONLY and session.observe_process is not None:
            raise RuntimeError("desktop_observation_required: inspect the affected app window before acting again")

    async def load_skill(self) -> str:
        guides = []
        for name in ("desktop", "platform"):
            try:
                data = await self._cli("skills", "get", name)
            except (OSError, RuntimeError, TimeoutError) as exc:
                raise RuntimeError(f"Could not load agent-desktop's bundled {name} skill") from exc
            content = data.get("content") if isinstance(data, dict) else None
            if not isinstance(content, str) or not content.strip():
                raise RuntimeError(f"agent-desktop returned an empty {name} skill")
            guides.append(content.strip())
        return "\n\n".join([
            "The official desktop and platform guides are already loaded below. Use MCP tools for their "
            "CLI examples, including desktop_status. Read only the relevant named reference with desktop_skills_get. "
            "For a named app, scope desktop_list_windows to that app and use the matching window_id. "
            "Use AX tools headless for ordinary operations. desktop_press defaults to headed and requires an observed window_id. "
            "Run app authorization covers eligible ordinary controls and verified focus. Inspect the effect after shortcuts. Noverin reports confirmed sheet or alert "
            "absence as present: false. After an uncertain result or takeover, take a fresh target snapshot before acting.",
            *guides,
        ])

    async def status(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "enabled": self.settings.computer_enabled,
            "available": False, "platform": sys.platform, "runtime": "agent-desktop",
            "reason": None, "helper_path": self.command or "", "executable": self.command,
            "permissions": {"accessibility": "unknown", "screen_recording": "unknown"},
            "lease": self._lease_status(),
            "install_hint": "npm install -g agent-desktop@1.3.1",
        }
        if not self.settings.computer_enabled:
            base["reason"] = "NOVERIN_COMPUTER_ENABLED is false"
            return base
        if not self.command:
            base["reason"] = ("agent-desktop not found. Run npm install -g agent-desktop@1.3.1 "
                              "and agent-desktop status; or set NOVERIN_AGENT_DESKTOP_BIN.")
            return base
        try:
            data = await self._cli("status")
            states = data.get("permissions") or {}
            base["permissions"] = {
                key: (states.get(key, {}).get("state", "unknown") if isinstance(states.get(key), dict) else states.get(key, "unknown"))
                for key in ("accessibility", "screen_recording")
            }
            base["available"] = bool(data.get("supported_surfaces"))
            base["version"] = data.get("version")
            base["supported_surfaces"] = data.get("supported_surfaces", [])
            if not base["available"]:
                base["reason"] = "No accessible desktop surfaces; check OS permissions and graphical session"
            elif sys.platform == "darwin" and base["permissions"]["accessibility"] != "granted":
                base["available"] = False
                base["reason"] = "agent-desktop requires macOS Accessibility permission for desktop control"
        except TimeoutError:
            base["reason"] = "agent-desktop status timed out"
        except (RuntimeError, OSError) as exc:
            base["reason"] = str(exc)
        return base

    async def permission(self, name: str) -> dict[str, Any]:
        if name not in {"accessibility", "screen_recording"}:
            raise ValueError("Invalid permission")
        # This RPC is an explicit user action. The upstream permission flow may
        # request more than one missing macOS permission.
        await self._cli("permissions", "--request", timeout=35)
        return await self.status()

    async def prepare_run(self, run_id: str) -> dict[str, Any] | None:
        if not self.settings.computer_enabled or not self.command:
            return None
        # Upstream session IDs are NOT Noverin Run IDs. Each run gets its own
        # on-disk snapshot/ref namespace, even when no desktop tools are called.
        data = await self._cli("session", "start", "--name", "noverin", "--no-trace")
        upstream_id = str(data["session_id"])
        self.sessions[run_id] = DesktopSession(run_id, upstream_id, now(), fresh_refs=True)
        env = {"AGENT_DESKTOP_SESSION": upstream_id}
        if state_root := os.environ.get("AGENT_DESKTOP_HOME"):
            env["AGENT_DESKTOP_HOME"] = state_root
        return {
            "name": DESKTOP_SERVER, "command": self.command,
            "args": ["mcp"], "env": env,
            "sandbox": {"filesystem": "host", "network": "allowed"},
            "permission": "human_approval", "desktop_runtime": True,
            "call_timeout_seconds": 60,
        }

    def acquire(self, run_id: str) -> None:
        if run_id not in self.sessions:
            raise RuntimeError("Desktop session unavailable for this Run")
        if self.owner:
            if self.owner != run_id:
                raise RuntimeError("desktop_busy: another Run is controlling the desktop")
            return
        self.lease_path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.lease_path.open("a+b")
        try:
            if sys.platform == "win32":
                import msvcrt
                handle.seek(0, os.SEEK_END)
                if not handle.tell():
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError) as exc:
            handle.close()
            raise RuntimeError("desktop_busy: another Host is controlling the desktop") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()}\nrun_id={run_id}\n".encode())
        handle.flush()
        self.owner, self.lease_file = run_id, handle

    def _release(self, run_id: str) -> None:
        if self.owner != run_id:
            return
        handle, self.lease_file, self.owner = self.lease_file, None, None
        if handle:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def _lease_status(self) -> dict[str, Any]:
        session = self.sessions.get(self.owner or "")
        return {"busy": bool(self.owner), "owner_run_id": self.owner,
                "session_id": session.upstream_id if session else None}

    async def end_run(self, run_id: str) -> None:
        self.last_observations.pop(run_id, None)
        session = self.sessions.pop(run_id, None)
        try:
            if session and self.command:
                await self._cli("session", "end", session.upstream_id)
        except (OSError, RuntimeError, TimeoutError):
            pass
        finally:
            self._release(run_id)

    async def consume_result(
        self, run_id: str, name: str, payload: dict[str, Any], *, arguments: dict[str, Any] | None = None,
        scoped: bool = False,
    ) -> dict[str, Any]:
        """Persist screenshots outside model context; retain upstream MCP shape."""
        screenshot_ref = None
        if (
            name == DESKTOP_PREFIX + DESKTOP_SCREENSHOT and not payload.get("isError")
            and not any(item.get("type") == "image" for item in payload.get("content", []))
        ):
            raise RuntimeError("agent-desktop screenshot returned no inline PNG")
        for item in payload.get("content", []):
            if item.get("type") != "image":
                continue
            encoded = item.pop("data", "")
            try:
                binary = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise RuntimeError("agent-desktop returned invalid image data") from exc
            if not binary.startswith(b"\x89PNG\r\n\x1a\n") or len(binary) > 10_000_000:
                raise RuntimeError("agent-desktop screenshot is not a valid bounded PNG")
            screenshot_ref = uid()
            destination = self.settings.data_dir / "screenshots" / f"{screenshot_ref}.png"
            destination.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(binary)
            item.clear()
            item.update({"type": "text", "text": f"Screenshot stored in Noverin: screenshot_ref={screenshot_ref}"})
        structured = payload.get("structuredContent")
        # Upstream also sends the same JSON as a text block. Keep the structured
        # copy so Accessibility trees and error details only enter history once.
        if isinstance(structured, dict) and structured and payload.get("content"):
            def duplicates_structured(item: dict[str, Any]) -> bool:
                if item.get("type") != "text":
                    return False
                try:
                    return json.loads(item.get("text", "")) == structured
                except (TypeError, ValueError):
                    return False
            payload["content"] = [item for item in payload["content"] if not duplicates_structured(item)]
        query = arguments or {}
        if payload.get("isError") and isinstance(structured, dict):
            absent = _absent_window_surface(name, arguments or {}, structured)
            if absent is not None:
                structured = {key: value for key, value in structured.items() if key != "error"}
                payload["structuredContent"] = {**structured, "ok": True, "data": absent}
                payload["isError"] = False
                if (session := self.sessions.get(run_id)) and session.observe_window == absent["window_id"]:
                    observed = session.windows.get(absent["window_id"], {})
                    self._observed_target(session, observed, absent, query)
            # A missing surface or failed snapshot has no new accessibility tree.
            return payload
        data = structured.get("data", {}) if isinstance(structured, dict) else {}
        if scoped and name == DESKTOP_PREFIX + "desktop_snapshot":
            window = data.get("window") if isinstance(data, dict) else None
            if not (isinstance(window, dict) and window.get("id") == query.get("window_id") and data.get("snapshot_id")):
                raise RuntimeError("WINDOW_NOT_FOUND: snapshot did not identify the approved window")
        session = self.sessions[run_id]
        if name == DESKTOP_PREFIX + "desktop_list_windows" and isinstance(data, list):
            session.windows.update({item["id"]: item for item in data if isinstance(item, dict) and item.get("id")})
        if name == DESKTOP_PREFIX + "desktop_find" and isinstance(data, dict):
            found_window = query.get("window_id")
            found_window = found_window if isinstance(found_window, str) else None
            found_target = session.windows.get(found_window) if found_window else None
            ordinary_matches = []
            for match in data.get("matches", []):
                if not isinstance(match, dict) or not isinstance(ref := match.get("ref_id"), str):
                    continue
                control = _ordinary_control(match) if not _restricted_node(match) else None
                # Protected matches require a separate, explicitly approved observation.
                if not (scoped and _restricted_node(match)):
                    session.refs[ref] = DesktopRef(
                        found_window, self.window_identity(found_target) if found_target else None,
                        control, query.get("surface"),
                    )
                if control:
                    ordinary_matches.append(match)
            if scoped:
                data["matches"] = ordinary_matches
                payload["content"] = []
        if name == DESKTOP_PREFIX + "desktop_snapshot" and isinstance(data, dict) and data.get("snapshot_id"):
            window = data.get("window")
            window_id = window.get("id") if isinstance(window, dict) else None
            surface = query.get("surface")
            observed = session.windows.get(window_id, {}) if window_id else {}
            if window_id and not observed and self.command:
                try:
                    observed = next((item for item in await self.window_inventory() if item.get("id") == window_id), {})
                except (OSError, RuntimeError, TimeoutError):
                    pass
                if observed:
                    session.windows[window_id] = observed
            tree = data.get("tree") or {}
            if (data.get("complete") is True and isinstance(tree, dict) and tree.get("role")
                    and (surface in (None, "window") or surface in ("sheet", "alert") and tree.get("role") == surface)):
                self._observed_target(session, observed, data, query)
            identity = self.window_identity(observed) if observed else None
            elements: list[dict[str, Any]] = []
            def visit(node: Any, ordinary: bool) -> None:
                if not isinstance(node, dict):
                    return
                restricted = _restricted_node(node)
                if restricted and scoped:
                    data["restricted_content"] = "A protected control or overlay was omitted. Inspect it separately with approval."
                    # Keep only the handle so a separately approved drill-down
                    # can target the original element without exposing its data.
                    ref = node.get("ref_id")
                    node.clear()
                    node.update(role="restricted", **({"ref_id": ref} if ref else {}))
                ordinary = ordinary and not restricted
                if ref := node.get("ref_id"):
                    if not (scoped and restricted):
                        session.refs[ref] = DesktopRef(
                            window_id, identity, _ordinary_control(node) if ordinary else None, surface,
                        )
                if node.get("ref_id") and len(elements) < 300:
                    elements.append({
                        "ref": node["ref_id"], "role": node.get("role"),
                        "name": node.get("name"), "value": node.get("value"),
                    })
                children = node.get("children")
                if not isinstance(children, list):
                    return
                for child in children:
                    visit(child, ordinary)
            visit(tree, surface in (None, "window") and not query.get("root"))
            if scoped:
                payload["content"] = []
            observation = {
                "id": data.get("snapshot_id"), "session_id": self.sessions[run_id].upstream_id,
                "created_at": now(), "active_app": {"name": data.get("app")},
                "windows": [window] if isinstance(window, dict) else [],
                "elements": elements, "tree": data.get("tree"), "source": "agent-desktop",
                "screenshot_ref": None,
            }
            await self.sink({"run_id": run_id, "event_time": now(), "observation": observation})
            self.last_observations[run_id] = observation
        elif screenshot_ref:
            observed_window = query.get("window_id")
            if (name == DESKTOP_PREFIX + DESKTOP_SCREENSHOT and session.observe_visual
                    and isinstance(observed_window, str) and observed_window == session.observe_window):
                self._observed_target(session, session.windows.get(observed_window, {}), {}, query)
            # A screenshot is valid even before the first AX snapshot. Preserve
            # the ComputerObservation RPC shape used by the existing frontend.
            observation = {
                "id": screenshot_ref,
                "session_id": self.sessions[run_id].upstream_id,
                "created_at": now(), "elements": [], "windows": [],
                **self.last_observations.get(run_id, {}),
                "screenshot_ref": screenshot_ref, "source": "agent-desktop",
            }
            await self.sink({"run_id": run_id, "event_time": now(), "observation": observation})
            self.last_observations[run_id] = observation
        if screenshot_ref:
            # Small identifier only; the PNG stays on disk until a supported
            # vision model attaches it to its next request in memory.
            payload["screenshot_ref"] = screenshot_ref
        while len(session.refs) > 4096:
            del session.refs[next(iter(session.refs))]
        return payload
