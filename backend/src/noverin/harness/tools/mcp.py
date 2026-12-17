from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import time
from copy import deepcopy
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...util import dumps, now
from ..security.permissions import PermissionDecision
from ..security.sandbox import SandboxSupervisor, drain_process, signal_process_group
from .desktop import DESKTOP_INVENTORY, DESKTOP_PREFIX, DESKTOP_SCREENSHOT, DESKTOP_SKILLS_GET, DESKTOP_TOOLS
from .dispatcher import ToolOutcomeUnknown
from .names import mcp_tool_name, mcp_tool_parts, valid_mcp_server_name

logger = logging.getLogger(__name__)
PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_VERSIONS = {PROTOCOL_VERSION, "2024-11-05", "2025-06-18", "2025-11-25"}
McpAuthorization = tuple[asyncio.subprocess.Process, str, PermissionDecision, int]
McpCatalogCache = dict[str, tuple[str, float, list[dict[str, Any]]]]
CATALOG_TTL_SECONDS = 300
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SECRET_NAME = re.compile(r"(?:^|_)(?:API_?KEY|ACCESS_KEY|TOKEN|SECRET|PASSWORD|CREDENTIALS?|AUTH|PRIVATE_?KEY)(?:_|$)", re.I)


def validate_mcp_environment(values: dict[str, str]) -> None:
    for name, value in values.items():
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError("MCP environment must contain string values and valid environment variable names")
        if _SECRET_NAME.search(name) and not _ENV_REFERENCE.fullmatch(value):
            raise ValueError(f"MCP credential {name} must be a reference to a Host environment variable")


def resolve_mcp_environment(values: dict[str, str]) -> dict[str, str]:
    resolved = {}
    for name, value in values.items():
        reference = _ENV_REFERENCE.fullmatch(value)
        if reference:
            source = reference.group(1)
            if source not in os.environ:
                raise ValueError(f"MCP environment variable {source} is not configured on the Host")
            value = os.environ[source]
        resolved[name] = value
    return resolved


class McpResponseError(RuntimeError):
    """服务器明确拒绝请求；与断线后的执行结果未知不同。"""


class McpCatalogChanged(PermissionError):
    """The request was blocked before sending it to a changed MCP tool."""


class McpToolError(RuntimeError):
    def __init__(self, payload: str, code: str | None = None) -> None:
        message = "MCP tool reported an error"
        super().__init__(f"{message}: {code}" if code else message)
        self.payload = payload


@dataclass
class McpProcess:
    """维护一个 MCP 子进程、请求序号以及等待响应的调用。"""

    config: dict[str, Any]
    supervisor: SandboxSupervisor
    process: asyncio.subprocess.Process | None = None
    tools: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    sequence: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    refresh_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    close_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    started_at: str | None = None
    restart_count: int = 0
    last_call_at: str | None = None
    reader_task: asyncio.Task[None] | None = None
    stderr_task: asyncio.Task[None] | None = None
    refresh_task: asyncio.Task[None] | None = None
    pending: dict[int, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    launch_identity: dict[str, Any] = field(default_factory=dict)
    initialized: bool = False
    catalog_revision: int = 0
    published_revision: int = -1

    async def start(self) -> None:
        # 启动 MCP 服务也走统一沙箱校验，避免插件绕过 Shell 的边界。
        if self.process:
            await self.close()
        self.error = None
        command = str(self.config["command"])
        args = [str(value) for value in self.config.get("args", [])]
        configured_cwd = Path(self.config.get("cwd") or ".").expanduser()
        cwd = (self.supervisor.workspace / configured_cwd).resolve()
        sandbox = self.config.get("sandbox") or {}
        filesystem = str(sandbox.get("filesystem", "workspace"))
        network = str(sandbox.get("network", "denied"))
        env = resolve_mcp_environment(self.config.get("env", {}))
        if self.config.get("desktop_runtime"):
            # Only the bundled trusted desktop MCP runtime needs the user's
            # graphical session bus; normal third-party MCP servers stay isolated.
            env.update({name: os.environ[name] for name in (
                "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
                "XAUTHORITY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP",
            ) if name in os.environ})
        launch = self.supervisor.prepare_launch(
            command, args, cwd=cwd, env=env,
            filesystem=filesystem, network=network,
            readable_roots=sandbox.get("readable_roots"),
            writable_roots=sandbox.get("writable_roots"),
            allowed_domains=sandbox.get("allowed_domains"),
        )
        try:
            executable = Path(command)
            if executable.parent != Path(".") or executable.is_absolute() or os.sep in command:
                executable = launch.cwd / executable
            else:
                search_path = os.pathsep.join(
                    str(launch.cwd / entry) for entry in launch.env.get("PATH", os.defpath).split(os.pathsep)
                )
                executable = Path(shutil.which(command, path=search_path) or command).absolute()
            info = executable.stat()
            self.launch_identity = {
                "executable": str(executable.resolve()), "cwd": str(launch.cwd),
                "identity": [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size],
                "env": launch.env,
            }
            prefix = launch.command[:-(len(args) + 1)]
            self.process = await asyncio.create_subprocess_exec(
                *prefix, str(executable), *args, cwd=launch.cwd, env=launch.env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=1 << 24,  # MCP screenshot image blocks may exceed the default 64 KiB line limit.
                start_new_session=os.name != "nt",
            )
            self.reader_task = asyncio.create_task(self._read_loop())
            self.stderr_task = asyncio.create_task(self._drain_stderr())
            self.started_at = now()
            result = await self.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "noverin", "version": "0.1.0"},
                },
            )
            version, capabilities, info_result = (result.get(key) for key in ("protocolVersion", "capabilities", "serverInfo"))
            if (not isinstance(version, str) or version not in SUPPORTED_VERSIONS
                    or not isinstance(capabilities, dict) or not isinstance(info_result, dict)
                    or not all(isinstance(info_result.get(key), str) for key in ("name", "version"))
                    or "tools" in capabilities and not isinstance(capabilities["tools"], dict)):
                raise McpResponseError("MCP server returned an unsupported or invalid initialize response")
            await self.notify("notifications/initialized", {})
            self.initialized = "tools" in capabilities
            if self.initialized:
                await self.refresh_tools()
        except (Exception, asyncio.CancelledError):
            await self.close()
            raise

    async def close(self) -> None:
        async with self.close_lock:
            process, self.process = self.process, None
            self.initialized = False
            self.published_revision = -1
            self.tools = []
            tasks = [task for task in (self.refresh_task, self.reader_task, self.stderr_task)
                     if task is not None and task is not asyncio.current_task()]
            self.refresh_task = self.reader_task = self.stderr_task = None
            for task in tasks:
                task.cancel()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("MCP server closed"))
            self.pending.clear()
            try:
                if process:
                    if process.stdin:
                        process.stdin.close()
                    signal_process_group(process, force=False)
                await asyncio.gather(*tasks, return_exceptions=True)
                if process:
                    try:
                        await drain_process(process, timeout=1)
                    except TimeoutError:
                        pass
            finally:
                if process:
                    signal_process_group(process, force=True)
                    try:
                        await drain_process(process, timeout=2)
                    except TimeoutError:
                        logger.warning("Timed out closing MCP process for %s", self.config["name"])

    async def refresh_tools(self) -> None:
        async with self.refresh_lock:
            revision = self.catalog_revision
            tools: list[dict[str, Any]] = []
            seen: set[str] = set()
            names: set[str] = set()
            params: dict[str, str] = {}
            for _ in range(100):
                result = await self.request("tools/list", params)
                page = result.get("tools")
                if not isinstance(page, list) or len(tools) + len(page) > 10_000:
                    raise McpResponseError("MCP tools/list returned an invalid page")
                for tool in page:
                    if not isinstance(tool, dict):
                        raise McpResponseError("MCP tools/list returned an invalid tool")
                    name, schema = tool.get("name"), tool.get("inputSchema")
                    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name) or name in names
                            or not isinstance(schema, dict) or schema.get("type") != "object"
                            or not isinstance(tool.get("description", ""), str)):
                        raise McpResponseError("MCP tools/list returned an invalid or duplicate tool")
                    names.add(name)
                    tools.append(tool)
                cursor = result.get("nextCursor")
                if cursor is None:
                    if revision == self.catalog_revision:
                        self.tools = tools
                        self.published_revision = revision
                    return
                if not isinstance(cursor, str) or cursor in seen:
                    raise McpResponseError("MCP tools/list returned an invalid or repeated cursor")
                seen.add(cursor)
                params = {"cursor": cursor}
            raise McpResponseError("MCP tools/list exceeded the page limit")

    async def _refresh_announced_tools(self) -> None:
        try:
            for _ in range(3):
                await self.refresh_tools()
                if self.catalog_revision == self.published_revision:
                    return
        except (RuntimeError, OSError, ValueError):
            logger.warning("Could not refresh the MCP tool list for %s", self.config["name"])

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def request(
        self, method: str, params: dict[str, Any], *, before_send: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        # Keep one request in flight per process; the reader loop matches its
        # response to the pending request ID.
        async with self.lock:
            if before_send:
                before_send()
            if not self.process or self.error:
                raise RuntimeError(self.error or "MCP process is not running")
            self.sequence += 1
            request_id = self.sequence
            future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self.pending[request_id] = future
            try:
                async with asyncio.timeout(float(self.config.get("call_timeout_seconds", 60))):
                    await self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
                    response = await future
                if method == "tools/call":
                    self.last_call_at = now()
                return response
            finally:
                self.pending.pop(request_id, None)
                if future.done() and not future.cancelled():
                    future.exception()

    async def _drain_stderr(self) -> None:
        # Avoid blocking verbose MCP servers on a full stderr pipe.
        # Do not log third-party stderr, which may contain credentials.
        assert self.process and self.process.stderr
        while await self.process.stderr.read(4096):
            pass

    async def _read_loop(self) -> None:
        assert self.process and self.process.stdout
        try:
            while True:
                line = await self.process.stdout.readline()
                if not line:
                    raise RuntimeError("MCP server exited")
                response = json.loads(line)
                if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
                    raise ValueError("Invalid MCP JSON-RPC message")
                request_id = response.get("id")
                if "method" in response:
                    method = response["method"]
                    if (not isinstance(method, str) or not isinstance(response.get("params", {}), dict)
                            or "result" in response or "error" in response):
                        raise ValueError("Invalid MCP request or notification")
                    if "id" in response:
                        if type(request_id) not in {str, int}:
                            raise ValueError("Invalid MCP request ID")
                        answer = {"result": {}} if method == "ping" else {
                            "error": {"code": -32601, "message": "Method not found"},
                        }
                        await asyncio.wait_for(
                            self._write({"jsonrpc": "2.0", "id": request_id, **answer}), timeout=5,
                        )
                    elif method == "notifications/tools/list_changed" and self.initialized:
                        self.catalog_revision += 1
                        if not self.refresh_task or self.refresh_task.done():
                            self.refresh_task = asyncio.create_task(self._refresh_announced_tools())
                    continue
                if type(request_id) is not int or ("error" in response) == ("result" in response):
                    raise ValueError("Invalid MCP response")
                error = response.get("error")
                if "error" in response:
                    if (not isinstance(error, dict) or type(error.get("code")) is not int
                            or not isinstance(error.get("message"), str)):
                        raise ValueError("Invalid MCP error")
                elif not isinstance(response.get("result"), dict):
                    raise ValueError("Invalid MCP result")
                future = self.pending.get(request_id)
                if not future or future.done():
                    continue
                if error is not None:
                    future.set_exception(McpResponseError(error["message"]))
                else:
                    future.set_result(response["result"])
        except asyncio.CancelledError:
            return
        except Exception as exc:
            self.error = str(exc)
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(exc)
            await self.close()

    async def restart(self) -> None:
        self.restart_count += 1
        await self.close()
        await asyncio.wait_for(self.start(), timeout=float(self.config.get("startup_timeout_seconds", 20)))

    async def _write(self, payload: dict[str, Any]) -> None:
        if not self.process or not self.process.stdin:
            raise RuntimeError("MCP process is not running")
        self.process.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode())
        await self.process.stdin.drain()


class McpManager:
    """管理多个 MCP 服务的生命周期和工具发现。"""

    def __init__(self, workspace: Path | None = None) -> None:
        self.servers: dict[str, McpProcess] = {}
        self.supervisor = SandboxSupervisor((workspace or Path.cwd()).resolve())
        self.lazy_configs: dict[str, dict[str, Any]] = {}
        self.catalog_cache: McpCatalogCache = {}
        self.start_lock = asyncio.Lock()
        self.initial_start_attempts = 0
        self.initial_start_successes = 0
        self.initial_start_seconds = 0.0

    def configure_lazy(self, configs: list[dict[str, Any]], cache: McpCatalogCache) -> None:
        self.lazy_configs = {
            config["name"]: deepcopy(config) for config in configs
            if config.get("enabled", True) and config.get("permission") != "forbidden"
        }
        self.catalog_cache = cache

    async def start(self, configs: list[dict[str, Any]]) -> None:
        """Explicit discovery/fixture startup; Run startup uses configure_lazy instead."""
        for config in configs:
            if config.get("enabled", True) and config.get("permission") != "forbidden":
                await self._start_one(config)

    async def _start_one(self, config: dict[str, Any]) -> None:
        async with self.start_lock:
            name = config["name"]
            if name in self.servers:
                return
            server = McpProcess(config, self.supervisor)
            self.servers[name] = server
            if not valid_mcp_server_name(name):
                server.error = "Invalid MCP server name"
                return
            started = time.perf_counter()
            self.initial_start_attempts += 1
            try:
                await asyncio.wait_for(server.start(), timeout=float(config.get("startup_timeout_seconds", 20)))
                self.initial_start_successes += 1
            except TimeoutError:
                await server.close()
                server.error = "MCP startup timed out"
            except Exception as exc:
                server.error = str(exc)
            finally:
                self.initial_start_seconds += time.perf_counter() - started
            self._remember(name)

    def _cache_key(self, config: dict[str, Any]) -> str | None:
        if config.get("desktop_runtime"):
            return None  # desktop session/ref identity must never be cached
        try:
            value = [config, resolve_mcp_environment(config.get("env", {}))]
            return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        except (TypeError, ValueError):
            return None

    def _remember(self, name: str) -> None:
        server = self.servers[name]
        key = self._cache_key(server.config)
        if key is None:
            return
        if (server.error or server.process is None or server.process.returncode is not None
                or server.catalog_revision != server.published_revision):
            self.catalog_cache.pop(name, None)
            return
        definitions = [definition for definition in self.tool_definitions()
                       if mcp_tool_parts(definition["function"]["name"])[0] == name]
        self.catalog_cache[name] = (key, time.monotonic(), deepcopy(definitions))

    def _cached(self, name: str) -> list[dict[str, Any]] | None:
        cached = self.catalog_cache.get(name)
        key = self._cache_key(self.lazy_configs[name])
        if (cached is None or key is None or cached[0] != key
                or time.monotonic() - cached[1] > CATALOG_TTL_SECONDS):
            return None
        return deepcopy(cached[2])

    async def search_definitions(self, *, desktop: bool = False) -> list[dict[str, Any]]:
        """Cached schemas are discovery hints only, never executable declarations."""
        for name, config in self.lazy_configs.items():
            if name in self.servers or bool(config.get("desktop_runtime")) != desktop:
                continue
            if self._cached(name) is None:
                await self._start_one(config)
        definitions = self.tool_definitions()
        for name, config in self.lazy_configs.items():
            if name not in self.servers and bool(config.get("desktop_runtime")) == desktop:
                cached = self._cached(name)
                if cached is not None:
                    definitions.extend(cached)
        return definitions

    async def ensure_tools(self, names: list[str]) -> None:
        """Start selected servers, then expose only their live catalog."""
        for name in dict.fromkeys(mcp_tool_parts(tool)[0] for tool in names if tool.startswith("mcp__") and tool.count("__") >= 2):
            if name in self.lazy_configs and name not in self.servers:
                await self._start_one(self.lazy_configs[name])

    async def close(self) -> None:
        for name in self.servers:
            self._remember(name)
        await asyncio.gather(*(server.close() for server in self.servers.values()), return_exceptions=True)

    def tool_definitions(self) -> list[dict[str, Any]]:
        result = []
        for server_name, server in self.servers.items():
            if server.error or server.catalog_revision != server.published_revision:
                continue
            desktop_runtime = server.config.get("desktop_runtime")
            for tool in server.tools:
                if desktop_runtime and tool.get("name") not in DESKTOP_TOOLS:
                    continue
                parameters = tool.get("inputSchema", {"type": "object"})
                name = mcp_tool_name(server_name, tool["name"])
                description = tool.get("description", f"MCP tool {tool['name']}")
                annotations = tool.get("annotations")
                if not desktop_runtime and isinstance(annotations, dict) and annotations.get("readOnlyHint") is True:
                    description += " [MCP read-only hint; eligible for Code Mode after authorization.]"
                if desktop_runtime and tool["name"] == DESKTOP_SCREENSHOT:
                    parameters = {
                        **parameters,
                        "properties": {key: schema for key, schema in parameters.get("properties", {}).items()
                                       if key != "output_path"},
                        "additionalProperties": False,
                    }
                elif desktop_runtime and tool["name"] in {"desktop_press", "desktop_focus_window"}:
                    parameters = {
                        **parameters,
                        "required": list(dict.fromkeys([*parameters.get("required", []), "window_id"])),
                    }
                    if tool["name"] == "desktop_press":
                        description = "Send a shortcut to an observed window. Headed by default. Approval depends on the shortcut and target."
                        parameters["properties"] = {
                            **parameters.get("properties", {}), "headed": {
                                "type": "boolean",
                                "default": True,
                                "description": "Focus and verify the exact window before sending keys. Set false to require headless delivery.",
                            },
                        }
                elif desktop_runtime and name == DESKTOP_SKILLS_GET:
                    description = "Read one named official reference. The desktop and platform guides are already loaded."
                    parameters = {
                        **parameters,
                        "properties": {key: parameters["properties"][key] for key in ("name", "reference")},
                        "required": ["name", "reference"],
                        "additionalProperties": False,
                    }
                result.append(
                    {
                        "type": "function",
                        "function": {
                            "name": name,
                            "description": description,
                            "parameters": parameters,
                        },
                    }
                )
        return result

    def authorization(self, compound_name: str) -> McpAuthorization | None:
        server_name, tool_name = mcp_tool_parts(compound_name)
        server = self.servers.get(server_name)
        if (server is None or server.error or server.process is None or server.process.returncode is not None
                or server.catalog_revision != server.published_revision):
            return None
        tool = next((item for item in server.tools if item["name"] == tool_name), None)
        if tool is None:
            return None
        context = json.dumps([server.config, server.launch_identity, tool], sort_keys=True, ensure_ascii=False)
        return (
            server.process, hashlib.sha256(context.encode()).hexdigest(), self.permission_default(compound_name),
            server.published_revision,
        )

    def code_mode_readonly(self, name: str, expected: McpAuthorization) -> bool:
        if self.authorization(name) != expected or expected[2] == "deny":
            return False
        server_name, tool_name = mcp_tool_parts(name)
        server = self.servers[server_name]
        if server.config.get("desktop_runtime"):
            return False
        tool = next((item for item in server.tools if item["name"] == tool_name), {})
        annotations = tool.get("annotations")
        return isinstance(annotations, dict) and annotations.get("readOnlyHint") is True

    def require_authorization(self, name: str, expected: McpAuthorization) -> None:
        if self.authorization(name) != expected:
            raise McpCatalogChanged("MCP tool or server changed since the model request. Refresh the tool before trying again.")

    async def call(self, compound_name: str, arguments: dict[str, Any], *, expected: McpAuthorization | None = None) -> str:
        if expected is not None:
            self.require_authorization(compound_name, expected)
        server_name, tool_name = mcp_tool_parts(compound_name)
        server = self.servers.get(server_name)
        if not server or server.error:
            raise RuntimeError(f"MCP server {server_name!r} is unavailable")
        if server.config.get("desktop_runtime"):
            if tool_name not in DESKTOP_TOOLS:
                raise PermissionError(f"Desktop MCP command {tool_name!r} is not exposed to the Agent")
            if tool_name == DESKTOP_SCREENSHOT and "output_path" in arguments:
                raise PermissionError("Desktop screenshot files are managed by Noverin")
            if compound_name == DESKTOP_SKILLS_GET:
                if arguments.get("full"):
                    raise ValueError("Request one named reference at a time.")
                if not arguments.get("reference"):
                    if arguments.get("name") not in ("desktop", "platform"):
                        raise ValueError("Request one named reference.")
                    return dumps({
                        "content": [],
                        "structuredContent": {"ok": True, "data": {"already_loaded": arguments["name"]}},
                        "isError": False,
                    })
        try:
            result = await server.request(
                "tools/call", {"name": tool_name, "arguments": arguments},
                before_send=None if expected is None else lambda: self.require_authorization(compound_name, expected),
            )
            if (not isinstance(result.get("content", []), list)
                    or not isinstance(result.get("isError", False), bool)
                    or result.get("structuredContent") is not None and not isinstance(result["structuredContent"], dict)):
                raise ToolOutcomeUnknown("MCP tool returned an invalid result. Verify the effect before retrying.")
        except (McpResponseError, McpCatalogChanged, ToolOutcomeUnknown):
            # The server answered with a protocol error: do not restart or retry.
            raise
        except Exception as first_error:
            reason = "MCP request timed out" if isinstance(first_error, TimeoutError) else str(first_error)
            try:
                await server.restart()
            except Exception as restart_error:
                server.error = str(restart_error)
                raise ToolOutcomeUnknown(
                    f"MCP call outcome is uncertain; server restart failed: {reason}; {restart_error}"
                ) from first_error
            raise ToolOutcomeUnknown(
                f"MCP call outcome is uncertain; server restarted without repeating the call: {reason}"
            ) from first_error
        # Keep the MCP envelope: images, resources, structured data and tool-level
        # errors are meaningful and must not be flattened into an ambiguous string.
        return json.dumps(
            {
                "content": result.get("content", []),
                "structuredContent": result.get("structuredContent"),
                "isError": bool(result.get("isError", False)),
            }, ensure_ascii=False,
        )

    def permission_default(self, compound_name: str) -> PermissionDecision:
        server_name, _ = mcp_tool_parts(compound_name)
        server = self.servers.get(server_name)
        if not server or server.config.get("permission") == "forbidden":
            return "deny"
        if server.config.get("desktop_runtime"):
            command = compound_name.removeprefix(DESKTOP_PREFIX)
            return "allow" if command in DESKTOP_INVENTORY else "ask"
        sandbox = server.config.get("sandbox") or {}
        if sandbox.get("filesystem") == "host":
            return "ask"
        return "allow" if server.config.get("permission") == "allowed" else "ask"
