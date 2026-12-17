"""Exercise Noverin's MCP client against a real stdio subprocess."""

import asyncio
import json
import os
import re
import signal
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from noverin.config import Settings
from noverin.harness.tools.dispatcher import ToolDispatcher, ToolOutcomeUnknown
from noverin.harness.tools.executor import ToolExecutor
from noverin.harness.tools.mcp import McpManager, McpResponseError
from noverin.harness.tools.names import mcp_tool_name, mcp_tool_parts, model_tool_name

SERVER = """
import json
import subprocess
import sys
from pathlib import Path

for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "notifications/initialized":
        initialized = True
        continue
    response = {"jsonrpc": "2.0", "id": request["id"]}
    if method == "initialize":
        initialized = False
        response["result"] = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                              "serverInfo": {"name": "fixture", "version": "1"}}
    elif method == "ping":
        response["result"] = {}
    elif method == "tools/list" and initialized:
        cursor = request["params"].get("cursor")
        if cursor is None:
            response["result"] = {"tools": [{"name": "record", "inputSchema": {"type": "object"}}],
                                  "nextCursor": "next-page"}
        else:
            assert cursor == "next-page"
            response["result"] = {"tools": [{"name": name, "inputSchema": {"type": "object"}}
                                           for name in ("second", "admin.tools", "admin_tools", "A" * 128)]}
    elif method == "tools/call":
        assert request["params"]["name"] in ("record", "admin.tools", "admin_tools", "A" * 128)
        value = request["params"]["arguments"]["value"]
        with Path("calls").open("a") as calls:
            calls.write(value + "\\n")
        if value == "exit":
            sys.exit(1)
        if value == "timeout":
            continue
        if value == "announce":
            print(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}), flush=True)
        if value == "ping":
            print(json.dumps({"jsonrpc": "2.0", "id": "peer-ping", "method": "ping"}), flush=True)
            assert json.loads(sys.stdin.readline()) == {"jsonrpc": "2.0", "id": "peer-ping", "result": {}}
        if value == "descendant":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
            value = child.pid
        if value == "checked":
            value = request["params"]["name"]
        if value == "invalid":
            response["error"] = {"code": -32602, "message": "bad input"}
        else:
            sys.stderr.write("diagnostic" * 20000)
            sys.stderr.flush()
            response["result"] = {"structuredContent": {"value": value}, "isError": value == "tool-error"}
    print(json.dumps(response), flush=True)
"""
TOOL = "mcp__fixture__record"


@pytest.fixture
async def manager(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(SERVER, encoding="utf-8")
    manager = McpManager(tmp_path)
    try:
        await manager.start([{
            "name": "fixture", "command": sys.executable, "args": [str(script)],
            "sandbox": {"filesystem": "host", "network": "allowed"}, "call_timeout_seconds": 1,
        }])
        assert [item["function"]["name"] for item in manager.tool_definitions()][:2] == [TOOL, "mcp__fixture__second"]
        yield manager
    finally:
        await manager.close()


async def test_stdio_call_preserves_protocol_and_tool_errors(manager, tmp_path):
    process = manager.servers["fixture"].process
    with pytest.raises(McpResponseError, match="bad input"):
        await manager.call(TOOL, {"value": "invalid"})
    failed = json.loads(await manager.call(TOOL, {"value": "tool-error"}))
    assert failed == {"content": [], "structuredContent": {"value": "tool-error"}, "isError": True}
    assert await manager.servers["fixture"].request("ping", {}) == {}
    assert json.loads(await manager.call(TOOL, {"value": "ping"}))["structuredContent"] == {"value": "ping"}
    assert manager.servers["fixture"].process is process
    assert (tmp_path / "calls").read_text().splitlines() == ["invalid", "tool-error", "ping"]


async def test_names_with_dots_and_max_length_are_distinct_and_delivered_verbatim(manager, tmp_path):
    assert mcp_tool_parts(mcp_tool_name("fixture_", "marker")) == ("fixture_", "marker")
    assert mcp_tool_name("fixture_", "marker") != mcp_tool_name("fixture", "_marker")
    names = [mcp_tool_name("fixture", name) for name in ("admin.tools", "admin_tools", "A" * 128)]
    aliases = [model_tool_name(name) for name in names]
    assert len(set(aliases)) == 3 and all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", alias) for alias in aliases)

    approval = AsyncMock(return_value=True)
    executor = ToolExecutor(Settings(workspace_dir=tmp_path), approval, AsyncMock(), manager, Mock())
    assert (await executor.activate_tools("admin.tools", "normal"))["activated"][0] == names[0]
    assert (await executor.activate_tools("A" * 128, "normal"))["activated"][0] == names[2]
    dispatch = ToolDispatcher(executor, AsyncMock(), AsyncMock())
    _, tools = dispatch.freeze("normal")
    definitions = {item["function"]["name"]: item["function"] for item in tools}
    for name in (names[0], names[2]):
        result = await dispatch.dispatch(
            "run", 1, {"id": name, "name": name, "arguments": {"value": "checked"}}, "normal", definitions=definitions,
        )
        assert result.success and json.loads(result.output)["structuredContent"]["value"] == mcp_tool_parts(name)[1]
    assert [args.args[2]["tool_name"] for args in approval.await_args_list] == [names[0], names[2]]
    assert approval.await_args_list[0].kwargs["permission_context"] != approval.await_args_list[1].kwargs["permission_context"]
    assert (tmp_path / "calls").read_text().splitlines() == ["checked", "checked"]


@pytest.mark.parametrize("change", ["catalog", "config"])
async def test_changes_during_approval_block_stdio_delivery(manager, tmp_path, change):
    server = manager.servers["fixture"]

    async def update_tool(*args, **kwargs):
        if change == "catalog":
            previous = server.published_revision
            await manager.call(TOOL, {"value": "announce"})
            async with asyncio.timeout(2):
                while server.published_revision == previous:
                    await asyncio.sleep(0.01)
        else:
            server.config = {**server.config, "env": {"FIXTURE_CHANGED": "true"}}
        return True

    executor = ToolExecutor(Settings(workspace_dir=tmp_path), update_tool, AsyncMock(), manager, Mock())
    executor.activated_tools.add(TOOL)
    dispatch = ToolDispatcher(executor, AsyncMock(), AsyncMock())
    _, tools = dispatch.freeze("normal")
    definitions = {item["function"]["name"]: item["function"] for item in tools}
    result = await dispatch.dispatch(
        "run", 1, {"id": "call", "name": TOOL, "arguments": {"value": "record"}}, "normal",
        definitions=definitions,
    )
    assert not result.success and not result.uncertain and "changed since the model request" in result.error
    if change == "catalog":
        assert (tmp_path / "calls").read_text().splitlines() == ["announce"]
    else:
        assert not (tmp_path / "calls").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
async def test_close_reaps_mcp_process_with_inherited_child_pipes(manager):
    server = manager.servers["fixture"]
    process = server.process
    result = json.loads(await manager.call(TOOL, {"value": "descendant"}))
    child_pid = result["structuredContent"]["value"]
    try:
        await asyncio.wait_for(manager.close(), timeout=4)
        assert process.returncode is not None
        assert await asyncio.wait_for(process.stdout.read(), timeout=1) == b""
        assert server.process is None and server.reader_task is None and server.stderr_task is None
    except BaseException:
        try:
            os.kill(child_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raise


async def test_invalid_pagination_preserves_the_last_complete_catalog(manager, monkeypatch):
    server = manager.servers["fixture"]
    published = server.tools
    request = AsyncMock(side_effect=[{"tools": [{"name": "replacement", "inputSchema": {"type": "object"}}], "nextCursor": "repeated"},
                                   {"tools": [], "nextCursor": "repeated"}])
    monkeypatch.setattr(server, "request", request)
    with pytest.raises(McpResponseError, match="repeated cursor"):
        await server.refresh_tools()
    assert server.tools is published
    assert request.await_count == 2


@pytest.mark.parametrize("value, reason", [("exit", "MCP server exited"), ("timeout", "timed out")])
async def test_stdio_recovers_without_replaying_uncertain_calls(manager, tmp_path, value, reason):
    process = manager.servers["fixture"].process
    with pytest.raises(ToolOutcomeUnknown, match=f"outcome is uncertain.*{reason}"):
        await manager.call(TOOL, {"value": value})
    assert process.returncode is not None
    assert manager.servers["fixture"].process is not process
    assert json.loads(await manager.call(TOOL, {"value": "next"}))["structuredContent"] == {"value": "next"}
    assert (tmp_path / "calls").read_text().splitlines() == [value, "next"]


async def test_tool_dispatch_preserves_unknown_outcome_in_the_execution_log():
    from types import SimpleNamespace

    runner = SimpleNamespace(
        tool_definitions=lambda mode: ([], []),
        execute=AsyncMock(side_effect=ToolOutcomeUnknown("Connection lost after the request")),
    )
    finish = AsyncMock()
    dispatch = ToolDispatcher(runner, AsyncMock(), finish)
    result = await dispatch.dispatch("run", 1, {"id": "call", "name": TOOL, "arguments": {}}, "normal")
    assert not result.success and result.uncertain
    finish.assert_awaited_once_with("run", 1, "call", "uncertain")


async def test_lazy_catalog_starts_only_selected_warm_server(tmp_path):
    script = tmp_path / "lazy.py"
    script.write_text(SERVER, encoding="utf-8")
    configs = [{"name": name, "command": sys.executable, "args": [str(script)],
                "sandbox": {"filesystem": "host", "network": "allowed"}}
               for name in ("alpha", "beta")]
    cache = {}
    cold = McpManager(tmp_path)
    cold.configure_lazy(configs, cache)
    try:
        assert not cold.servers
        assert cold.tool_definitions() == []
        discovered = await cold.search_definitions()
        assert len(discovered) == 10
        assert set(cold.servers) == {"alpha", "beta"}
    finally:
        await cold.close()
    warm = McpManager(tmp_path)
    warm.configure_lazy(configs, cache)
    try:
        assert len(await warm.search_definitions()) == 10
        assert not warm.servers
        assert warm.authorization("mcp__alpha__record") is None
        await warm.ensure_tools(["mcp__alpha__record"])
        assert set(warm.servers) == {"alpha"}
        assert warm.authorization("mcp__alpha__record") is not None
        assert not any(item["function"]["name"].startswith("mcp__beta__") for item in warm.tool_definitions())
    finally:
        await warm.close()


async def test_code_mode_readonly_hint_requires_current_authorization(manager):
    server = manager.servers["fixture"]
    tool = server.tools[0]
    original = manager.authorization(TOOL)
    assert original is not None and not manager.code_mode_readonly(TOOL, original)
    tool["annotations"] = {"readOnlyHint": True}
    current = manager.authorization(TOOL)
    assert current is not None and manager.code_mode_readonly(TOOL, current)
    assert not manager.code_mode_readonly(TOOL, original)
    server.catalog_revision += 1
    assert not manager.code_mode_readonly(TOOL, current)
