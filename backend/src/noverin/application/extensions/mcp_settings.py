from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ...harness.tools.mcp import McpCatalogCache, McpManager, McpProcess, validate_mcp_environment
from ...harness.tools.names import valid_mcp_server_name
from ...api.extensions import McpAddParams
from ...api.protocol import RpcFault, required
from ...config import Settings
from ...database.repositories.extensions import ExtensionRepository


class McpSettings:
    """Persist MCP settings and track their applied host configuration."""

    def __init__(self, settings: Settings, repository: ExtensionRepository) -> None:
        self.settings = settings
        self.repository = repository
        self.mcp_configs: list[dict[str, Any]] = []
        self.running: dict[str, McpManager] = {}
        self.recent: dict[Path, dict[str, dict]] = {}
        self.catalogs: dict[Path, McpCatalogCache] = {}
        self._mcp_lock = asyncio.Lock()

    async def load_mcp(self) -> None:
        async with self._mcp_lock:
            self.mcp_configs = (await self._mcp())["servers"]
            self.recent.clear()
            self.catalogs.clear()

    def catalog_for(self, workspace: Path) -> McpCatalogCache:
        workspace = workspace.resolve()
        if workspace not in self.catalogs and len(self.catalogs) >= 32:
            del self.catalogs[next(iter(self.catalogs))]
        return self.catalogs.setdefault(workspace, {})

    async def discover(self, workspace: Path) -> None:
        manager = McpManager(workspace)
        manager.catalog_cache = self.catalog_for(workspace)
        try:
            await manager.start(self.mcp_configs)
        finally:
            await self.close_runtime(manager)

    async def close_runtime(self, manager: McpManager, run_id: str | None = None) -> None:
        try:
            status = {
                name: self._runtime_status(server, idle=True)
                for name, server in manager.servers.items() if not server.config.get("desktop_runtime")
            }
            if status:
                workspace = manager.supervisor.workspace
                self.recent.pop(workspace, None)
                self.recent[workspace] = status
                if len(self.recent) > 32:
                    del self.recent[next(iter(self.recent))]
        finally:
            try:
                await manager.close()
            finally:
                if run_id is not None:
                    self.running.pop(run_id, None)

    @staticmethod
    def _runtime_status(server: McpProcess, *, idle: bool = False) -> dict:
        return {
            "state": "failed" if server.error else "running" if (
                not idle and server.process and server.process.returncode is None
            ) else "idle",
            "tool_names": [tool["name"] for tool in server.tools] if (
                server.catalog_revision == server.published_revision
            ) else [],
            "error": server.error,
            "started_at": server.started_at,
            "last_call_at": server.last_call_at,
            "restart_count": server.restart_count,
        }

    async def mcp_restart_required(self) -> bool:
        return (await self._mcp())["servers"] != self.mcp_configs

    async def _mcp(self) -> dict[str, Any]:
        return {"servers": await self.repository.mcp_servers()}

    async def _save_mcp(self, data: dict[str, Any]) -> None:
        try:
            for item in data["servers"]:
                validate_mcp_environment(item.get("env", {}))
        except ValueError as exc:
            raise RpcFault(-32602, str(exc)) from exc
        await self.repository.save_mcp_servers(data["servers"])

    def _mcp_view(self, item: dict[str, Any], *, workspace: Path | None = None) -> dict[str, Any]:
        enabled = item.get("enabled", True) and item.get("permission") != "forbidden"
        applied = item in self.mcp_configs
        state = ("idle" if applied else "restart_required") if enabled else "stopped"
        error = None
        runtime = {}
        if enabled and applied:
            workspace = workspace or self.settings.workspace_dir
            name = item["name"]
            for manager in reversed(self.running.values()):
                if manager.supervisor.workspace == workspace and name in manager.servers:
                    runtime = self._runtime_status(manager.servers[name])
                    break
            if not runtime:
                runtime = self.recent.get(workspace, {}).get(name, {})
        sandbox = item.get("sandbox") or {}
        filesystem = sandbox.get("filesystem", "workspace")
        network = sandbox.get("network", "denied")
        host_mode = filesystem == "host" and network == "allowed"
        native_sandbox = sys.platform == "darwin" and not host_mode
        supported = host_mode or (
            native_sandbox and network in {"allowed", "denied"}
            and filesystem in {"workspace", "readonly"}
        )
        supported = supported and not any(sandbox.get(key) for key in ("readable_roots", "writable_roots", "allowed_domains"))
        if enabled and not supported and not runtime:
            state = "unavailable"
            error = "所选沙箱策略在此平台不可用，进程不会启动"
        return {
            **{key: value for key, value in item.items() if key != "env"},
            "env_names": sorted(item.get("env", {}).keys()),
            "state": state,
            "tool_names": [],
            "error": error,
            "started_at": None,
            "last_call_at": None,
            "restart_count": 0,
            "sandboxed": native_sandbox,
            "sandbox_backend": "macos-seatbelt" if native_sandbox and supported else ("host" if host_mode and supported else "unavailable"),
            **runtime,
        }

    @staticmethod
    def _mcp_config(params: dict[str, Any]) -> dict[str, Any]:
        try:
            config = McpAddParams.model_validate(params)
        except ValidationError as exc:
            raise RpcFault(-32602, "Invalid MCP server configuration") from exc
        if not valid_mcp_server_name(config.name):
            raise RpcFault(-32602, "Invalid MCP server name")
        if config.name == "agent_desktop":
            raise RpcFault(-32602, "agent_desktop is reserved for Noverin's trusted desktop MCP runtime")
        return config.model_dump(mode="json")

    async def _add_mcp_servers(self, configs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        incoming = [self._mcp_config(config) for config in configs]
        async with self._mcp_lock:
            data = await self._mcp()
            known = {item["name"] for item in data["servers"]}
            for item in incoming:
                if item["name"] in known:
                    raise RpcFault(-32001, "MCP server already exists")
                known.add(item["name"])
            data["servers"].extend(incoming)
            await self._save_mcp(data)
        return [self._mcp_view(item) for item in incoming]

    async def mcp_add(self, params: dict[str, Any]) -> dict[str, Any]:
        (server,) = await self._add_mcp_servers([params])
        return {
            "server": server,
            "restart_required": True,
            "config_path": str(self.settings.database),
        }

    async def mcp_set_enabled(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(required(params, "name"))
        async with self._mcp_lock:
            data = await self._mcp()
            item = next((s for s in data["servers"] if s["name"] == name), None)
            if not item:
                raise RpcFault(-32000, "MCP server not found")
            item["enabled"] = bool(params.get("enabled"))
            await self._save_mcp(data)
        return {"server": self._mcp_view(item)}

    async def mcp_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(required(params, "name"))
        async with self._mcp_lock:
            data = await self._mcp()
            before = len(data["servers"])
            data["servers"] = [s for s in data["servers"] if s["name"] != name]
            if len(data["servers"]) == before:
                raise RpcFault(-32000, "MCP server not found")
            await self._save_mcp(data)
        return {"deleted": True, "restart_required": True}
