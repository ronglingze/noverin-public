import asyncio
import json
import os
import socket
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
import httpx
from jsonschema import Draft202012Validator

from noverin.harness.tools import ToolDispatcher
from noverin.harness.tools.desktop import DesktopRuntime, DesktopSession
from noverin.harness.tools.executor import ToolExecutor
from noverin.harness.tools.registry import BUILTIN_TOOLS
from noverin.config import Settings
from noverin.harness.security.sandbox import ProcessResult, SandboxError


def test_concurrent_executors_keep_workspaces_separate(tmp_path):
    async def check():
        a, b = tmp_path / "a", tmp_path / "b"
        a.mkdir()
        b.mkdir()
        mcp = Mock()
        mcp.tool_definitions.return_value = []
        computer = Mock()
        computer.tool_definitions.return_value = []
        approve = AsyncMock(return_value=True)
        executors = [
            ToolExecutor(replace(Settings(), workspace_dir=path), approve, AsyncMock(), mcp, computer)
            for path in (a, b)
        ]
        writes = await asyncio.gather(*[
            executor.execute(f"run-{index}", "write", {"path": "result.txt", "content": content}, f"call-{index}")
            for index, (executor, content) in enumerate(zip(executors, ("A", "B"), strict=True))
        ])
        assert writes[0].change.path == "result.txt"
        assert "+A" in writes[0].change.diff
        assert (a / "result.txt").read_text() == "A"
        assert (b / "result.txt").read_text() == "B"
        results = await asyncio.gather(*[
            executor.execute(f"run-{index}", "read", {"path": "result.txt"}, f"read-{index}")
            for index, executor in enumerate(executors)
        ])
        assert results == ["A", "B"]
        replacement = await executors[0].execute("run-0", "write", {"path": "result.txt", "content": "updated"}, "new")
        assert "-A\n" in replacement.change.diff
        assert "+updated\n" in replacement.change.diff
        with pytest.raises(SandboxError):
            await executors[0].execute("run-0", "read", {"path": "../b/result.txt"}, "escape")
    asyncio.run(check())


async def test_registry_dispatches_only_visible_valid_and_approved_tools(tmp_path):
    names = ("desktop_snapshot", "desktop_click", "desktop_type", "desktop_press",
             "desktop_list_windows", "desktop_get", "desktop_wait")
    mcp = Mock()
    mcp.tool_definitions.return_value = [
        {"function": {"name": f"mcp__agent_desktop__{name}", "parameters": {
            "type": "object", "properties": {
                "ref_id": {"type": "string"}, "text": {"type": "string"},
                "app": {"type": "string"}, "combo": {"type": "string"}, "headed": {"type": "boolean"},
            },
            "required": (["ref_id", "text"] if name == "desktop_type"
                         else ["ref_id"] if name == "desktop_click" else []),
        }}} for name in names
    ] + [{"function": {"name": "mcp__demo__read", "parameters": {"type": "object"}}}]
    mcp.permission_default.side_effect = lambda name: "allow" if name.endswith("desktop_list_windows") else "ask"
    mcp.call = AsyncMock(return_value=json.dumps({"structuredContent": {"ok": True,
        "data": {"disposition": {"delivery": "delivered_verified"}}}}))
    computer = DesktopRuntime(replace(Settings(), data_dir=tmp_path), AsyncMock())
    window = {"id": "w-1", "pid": 1, "process_instance": "p1", "app_name": "TextEdit"}
    computer.sessions["run"] = DesktopSession("run", "upstream", "now", windows={"w-1": window})
    computer.window_inventory = AsyncMock(return_value=[window])
    computer._cli = AsyncMock(return_value={"apps": []})
    computer.press_headed = AsyncMock(return_value=mcp.call.return_value)
    approve = AsyncMock(side_effect=lambda *args, **kwargs: kwargs.get("default") == "allow")
    executor = ToolExecutor(replace(Settings(), workspace_dir=tmp_path),
                            approve, AsyncMock(), mcp, computer)
    dispatcher = ToolDispatcher(executor, AsyncMock(), AsyncMock())

    async def call(name, arguments):
        return await dispatcher.dispatch("run", 1, {"id": name, "name": name, "arguments": arguments}, "normal")

    assert not (await call("unregistered_tool", {})).success
    assert not (await call("mcp__agent_desktop__desktop_click", {"ref_id": "@s1:e1"})).success
    press_name = "mcp__agent_desktop__desktop_press"
    shortcut = {"app": "TextEdit", "window_id": "w-1", "combo": "cmd+s", "headed": True}
    assert not (await call(press_name, shortcut)).success
    assert "Invalid tool input" in (await call("write", {"path": 1})).error
    assert not (await call("write", {"path": "denied.txt", "content": "fixture"})).success
    assert not (tmp_path / "denied.txt").exists()

    activated = (await executor.activate_tools("computer", "normal"))["activated"]
    assert {
        "mcp__agent_desktop__desktop_list_windows", "mcp__agent_desktop__desktop_get",
        "mcp__agent_desktop__desktop_wait",
    } <= set(activated)
    await executor.activate_tools("mcp__demo__read", "normal")
    assert (await call("mcp__agent_desktop__desktop_list_windows", {})).success
    assert computer.owner == "run"
    assert not (await call("mcp__agent_desktop__desktop_snapshot", {"app": "TextEdit"})).success
    assert not (await call("mcp__agent_desktop__desktop_click", {"ref_id": "@s1:e1"})).success
    assert "approval_denied" in (await call(press_name, shortcut)).error
    computer.press_headed.assert_not_awaited()
    assert not (await call("mcp__demo__read", {})).success
    assert mcp.call.await_count == 1

    approve.side_effect = None
    approve.return_value = True
    assert (await call("mcp__agent_desktop__desktop_type", {"ref_id": "@s1:e2", "text": "test"})).success
    mcp.call.assert_awaited_with("mcp__agent_desktop__desktop_type", {"ref_id": "@s1:e2", "text": "test"})
    assert not (await call(press_name, {"combo": "cmd+s", "headed": True})).success
    blocked = await call(press_name, shortcut)
    assert not blocked.success and "observation_required" in blocked.error
    # A complete observation, not a manual state reset, permits the next write.
    mcp.call.return_value = json.dumps({"structuredContent": {"ok": True, "data": {
        "window": {"id": "w-1"}, "snapshot_id": "fresh", "complete": True, "tree": {"role": "window"},
    }}})
    assert (await call("mcp__agent_desktop__desktop_snapshot", {"window_id": "w-1"})).success
    assert (await call(press_name, shortcut)).success
    computer.press_headed.assert_awaited_once_with("run", {"window_id": "w-1", "combo": "cmd+s", "headed": True})
    assert approve.await_args.args[2] == {**shortcut, "tool_name": press_name}
    assert (await call("mcp__demo__read", {})).success
    await computer.end_run("run")


@pytest.fixture
def coding_tools(tmp_path):
    approve = AsyncMock(return_value=True)
    external = Mock()
    external.tool_definitions.return_value = []
    services = Mock()
    services.tool_call = AsyncMock(return_value={"memory": {"id": "candidate", "status": "candidate"}})
    services.publish_url_artifact = AsyncMock(return_value={"id": "url-artifact"})
    publish = AsyncMock(return_value={"id": "file-artifact"})
    executor = ToolExecutor(replace(Settings(), workspace_dir=tmp_path), approve, publish, external, external,
                            services.tool_call, publish_url=services.publish_url_artifact)
    dispatcher = ToolDispatcher(executor, AsyncMock(), AsyncMock())

    async def call(name, arguments, mode="normal"):
        return await dispatcher.dispatch("run", 1, {"id": name, "name": name, "arguments": arguments}, mode)

    return executor, approve, call


async def test_write_refuses_a_replaced_file_after_approval(tmp_path, coding_tools):
    _, approve, call = coding_tools
    target = tmp_path / "target.txt"
    target.write_text("original")

    async def replace_target(*args, **kwargs):
        target.rename(tmp_path / "original.txt")
        target.write_text("replacement")
        return True

    approve.side_effect = replace_target
    result = await call("write", {"path": target.name, "content": "approved"})
    assert not result.success and "changed after authorization" in result.error
    assert target.read_text() == "replacement"
    assert (tmp_path / "original.txt").read_text() == "original"


async def test_http_pins_connections_and_limits_redirect_and_response_data(coding_tools, monkeypatch):
    executor, _, _ = coding_tools
    resolved = []
    requests = []
    addresses = {"first.example": "8.8.8.8", "second.example": "1.1.1.1"}

    async def resolve(host, port, **kwargs):
        resolved.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (addresses[host], port))]

    class FixtureBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(32):
                yield b"x" * (64 * 1024)

    async def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(302, headers={"location": "https://second.example/next", "set-cookie": "private=value"})
        return httpx.Response(200, headers={"content-type": "text/plain"}, stream=FixtureBody())

    async_client = httpx.AsyncClient

    def transport(**kwargs):
        assert kwargs["trust_env"] is False
        return async_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(httpx, "AsyncClient", transport)
    response = json.loads(await executor.builtin._http_request("GET", {
        "url": "https://first.example/", "headers": {"authorization": "fixture", "host": "ignored.example"},
    }))
    assert resolved == ["first.example", "second.example"]
    assert [request.url.host for request in requests] == ["8.8.8.8", "1.1.1.1"]
    assert [request.headers["host"] for request in requests] == resolved
    assert [request.extensions["sni_hostname"] for request in requests] == resolved
    assert "authorization" not in requests[1].headers and "cookie" not in requests[1].headers
    assert response["truncated"] is True and len(response["body"]) == 50_000


async def test_edit_is_exact_atomic_and_produces_file_evidence(tmp_path, coding_tools):
    _, approve, call = coding_tools
    target = tmp_path / "source.txt"
    original = b"unique\r\nrepeat repeat\r\nunmodified"
    target.write_bytes(original)
    edits = [{"oldText": "unique", "newText": "updated"}]

    for bad in [
        {"oldText": "absent", "newText": "nothing"},
        {"oldText": "unique ", "newText": "fuzzy matches must fail"},
        {"oldText": "repeat", "newText": "nothing"},
        {"oldText": "unique\r\n", "newText": "overlap"},
    ]:
        result = await call("edit", {"path": "source.txt", "edits": [*edits, bad]})
        assert not result.success
        assert target.read_bytes() == original
    assert not (await call("edit", {"path": "source.txt", "edits": [{"oldText": "", "newText": "invalid"}]})).success
    args = {"path": "source.txt", "edits": [*edits, {"oldText": "unmodified", "newText": ""}]}
    approve.return_value = False
    assert not (await call("edit", args)).success
    assert target.read_bytes() == original

    approve.return_value = True
    result = await call("edit", args)
    assert result.success and result.file_change.path == "source.txt"
    assert "+updated" in result.file_change.diff and "-unique" in result.file_change.diff
    assert target.read_bytes() == b"updated\r\nrepeat repeat\r\n"
    assert not list(tmp_path.glob(".noverin-edit-*"))
    assert [call.args[2]["tool_name"] for call in approve.await_args_list] == ["edit"] * 6


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
async def test_ls_read_and_search_contracts(tmp_path, coding_tools, newline):
    _, _, call = coding_tools
    docs = tmp_path / "docs"
    docs.mkdir()
    (tmp_path / ".gitignore").write_text("*.log\nignored/\n!keep.log\n", encoding="utf-8")
    (tmp_path / "ignore.log").write_text("needle", encoding="utf-8")
    (tmp_path / "keep.log").write_text("needle", encoding="utf-8")
    (docs / ".ignore").write_text("private.txt\n", encoding="utf-8")
    (docs / "private.txt").write_text("needle", encoding="utf-8")
    visible = newline.join(["first", "Needle content", "third"]).encode("utf-8")
    (docs / "visible.txt").write_bytes(visible)
    (docs / "binary.txt").write_bytes(b"needle\x00")
    (docs / "long.md").write_text("A" * 70_000, encoding="utf-8")
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "no.txt").write_text("needle", encoding="utf-8")

    result = await call("read", {"path": "docs/visible.txt", "offset": 2, "limit": 1})
    assert result.success, result.error
    # Pi preserves the input line endings. Compare the logical lines, not the host newline convention.
    output = result.output.replace("\r\n", "\n")
    assert output.startswith("Needle content\n") and "offset=3" in output and "third" not in output
    assert (docs / "visible.txt").read_bytes() == visible
    assert len((await call("read", {"path": "docs/long.md"})).output) < 64_100
    assert "docs/" in (await call("ls", {})).output.splitlines()
    assert "docs/visible.txt" not in (await call("ls", {})).output
    assert "docs/visible.txt" in (await call("ls", {"path": "docs"})).output.splitlines()
    findings = json.loads((await call("find", {"pattern": "**/*.txt"})).output)
    assert set(findings["matches"]) == {"docs/visible.txt", "docs/binary.txt"}
    hits = json.loads((await call("grep", {"pattern": "needle", "case_sensitive": False, "glob": "*.txt"})).output)
    assert hits == {"matches": [{"path": "docs/visible.txt", "line": 2, "text": "Needle content", "line_truncated": False}], "truncated": False}
    assert json.loads((await call("grep", {"pattern": "needle", "path": "ignored"})).output)["matches"] == []
    hits = json.loads((await call("grep", {"pattern": "needle", "case_sensitive": False, "limit": 1})).output)
    assert len(hits["matches"]) == 1 and hits["truncated"]
    assert "Invalid tool input" in (await call("grep", {"pattern": "needle", "limit": 0})).error


async def test_workspace_paths_and_symlinks_are_checked(tmp_path, coding_tools):
    _, _, call = coding_tools
    outside = tmp_path.parent / f"{tmp_path.name}-external"
    outside.mkdir()
    (outside / "secret.txt").write_text("unique marker", encoding="utf-8")
    link = tmp_path / "shortcut"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        link = outside
    outside_file = str(link / "secret.txt")

    for name, args in [
        ("read", {"path": outside_file}),
        ("write", {"path": outside_file, "content": "changed"}),
        ("edit", {"path": outside_file, "edits": [{"oldText": "unique", "newText": "changed"}]}),
        ("ls", {"path": str(link)}),
        ("grep", {"path": str(link), "pattern": "marker"}),
        ("find", {"path": str(link), "pattern": "*"}),
    ]:
        result = await call(name, args)
        assert not result.success and "escapes the workspace" in result.error
    assert json.loads((await call("find", {"pattern": "**/*.txt"})).output)["matches"] == []
    assert json.loads((await call("grep", {"pattern": "marker"})).output)["matches"] == []
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "unique marker"


async def test_search_activation_plan_mode_and_merged_persistence(tmp_path, coding_tools):
    executor, approve, call = coding_tools
    legacy = {"read_file", "write_file", "list_files", "shell", "tool_catalog", "remember", "memory_create", "publish_file", "artifact_publish"}

    assert legacy.isdisjoint(BUILTIN_TOOLS)
    for entry in BUILTIN_TOOLS.values():
        Draft202012Validator.check_schema(entry.schema["function"]["parameters"])
    core, _ = executor.tool_definitions("plan")
    assert {"read", "ls", "grep", "find", "tool_search"} <= {item["function"]["name"] for item in core}
    result = await call("tool_search", {"query": "memory_propose publish_artifact edit write exec_command computer"}, "plan")
    assert set(json.loads(result.output)["activated"]).isdisjoint({"memory_propose", "publish_artifact", "edit", "write", "exec_command"})

    memory = {"title": "Fact", "summary": "Summary", "content": "Value"}
    assert not (await call("memory_propose", memory)).success
    assert not (await call("remember", memory)).success
    chosen = json.loads((await call("tool_search", {"query": "memory_propose publish_artifact"})).output)["activated"]
    assert {"memory_propose", "publish_artifact"} <= set(chosen)
    assert not (await call("memory_propose", memory, "plan")).success
    approve.return_value = False
    assert not (await call("memory_propose", memory)).success
    executor.call_service.assert_not_awaited()
    approve.return_value = True
    assert json.loads((await call("memory_propose", memory)).output)["memory"]["status"] == "candidate"
    executor.call_service.assert_awaited_once_with("memory_propose", memory, run_id="run", mode="normal")

    (tmp_path / "result.txt").write_text("content", encoding="utf-8")
    approve.reset_mock()
    assert "Invalid tool input" in (await call("publish_artifact", {"title": "Neither"})).error
    assert "Invalid tool input" in (await call("publish_artifact", {"title": "Both", "path": "result.txt", "url": "https://example.com"})).error
    assert not (await call("publish_artifact", {"title": "Private", "url": "http://127.0.0.1"})).success
    assert json.loads((await call("publish_artifact", {"title": "Report", "path": "result.txt"})).output)["artifact"]["id"] == "file-artifact"
    executor.builtin._validate_public_url = AsyncMock()
    assert json.loads((await call("publish_artifact", {"title": "Link", "url": "https://example.com"})).output)["artifact"]["id"] == "url-artifact"
    executor.builtin._validate_public_url.assert_awaited_once_with("https://example.com")
    assert [call.kwargs["default"] for call in approve.await_args_list] == ["allow"] * 3


@pytest.mark.parametrize("command", [
    "printf 'hello world\\n' | grep hello",
    "printf 'hello world\\n' > check.txt && cat check.txt",
    "printf '%s\\n' 'a b' | grep 'a b'",
])
async def test_exec_command_sends_entire_shell_script_through_sandbox(tmp_path, command):
    external = Mock()
    external.tool_definitions.return_value = []
    approve = AsyncMock(return_value=True)
    executor = ToolExecutor(
        replace(Settings(), workspace_dir=tmp_path),
        approve, AsyncMock(), external, external,
    )
    executor.sandbox.run = AsyncMock(return_value=ProcessResult(0, "hello world", ""))
    dispatcher = ToolDispatcher(executor, AsyncMock(), AsyncMock())
    result = await dispatcher.dispatch(
        "run", 1, {"id": "shell", "name": "exec_command", "arguments": {"command": command}}, "normal",
    )
    assert result.success and "exit_code=0" in result.output
    expected = (("cmd.exe", ["/d", "/s", "/c", command]) if os.name == "nt"
                else ("/bin/sh", ["-c", command]))
    executor.sandbox.run.assert_awaited_once_with(
        *expected, timeout=120, filesystem="workspace", network="allowed",
    )
    approve.assert_awaited_once()


async def test_exec_command_rejects_empty_input_before_spawning(tmp_path):
    external = Mock()
    external.tool_definitions.return_value = []
    executor = ToolExecutor(
        replace(Settings(), workspace_dir=tmp_path),
        AsyncMock(return_value=True), AsyncMock(), external, external,
    )
    executor.sandbox.run = AsyncMock()
    dispatcher = ToolDispatcher(executor, AsyncMock(), AsyncMock())
    result = await dispatcher.dispatch(
        "run", 1, {"id": "blank", "name": "exec_command", "arguments": {"command": "  "}}, "normal",
    )
    assert not result.success and "non-empty shell command" in result.error
    executor.sandbox.run.assert_not_awaited()


async def test_web_search_delegates_to_ddgs(coding_tools, monkeypatch):
    import ddgs

    executor, _, _ = coding_tools
    executor.builtin.settings = replace(executor.builtin.settings, search_provider="duckduckgo")
    client = Mock()
    client.text.return_value = [
        {"title": "Example", "href": "https://example.com/", "body": "snippet"},
        {"title": "Invalid", "href": "file:///private", "body": "hidden"},
    ]
    monkeypatch.setattr(ddgs, "DDGS", Mock(return_value=client))
    output = json.loads(await executor.builtin._web_search("example", 2))
    client.text.assert_called_once_with("example", max_results=2, backend="duckduckgo")
    assert output == {
        "query": "example", "provider": "duckduckgo",
        "results": [{"title": "Example", "url": "https://example.com/", "snippet": "snippet"}],
    }


async def test_web_search_delegates_to_tavily(coding_tools, monkeypatch):
    import tavily

    executor, _, _ = coding_tools
    executor.builtin.settings = replace(
        executor.builtin.settings, search_provider="tavily", tavily_api_key="fixture",
    )
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.search.return_value = {
        "results": [{"title": "Example", "url": "https://example.com/", "content": "snippet", "score": 0.9}],
    }
    factory = Mock(return_value=client)
    monkeypatch.setattr(tavily, "AsyncTavilyClient", factory)
    output = json.loads(await executor.builtin._web_search("example", 1))
    factory.assert_called_once_with(api_key="fixture")
    client.search.assert_awaited_once_with(query="example", max_results=1, timeout=25)
    client.__aexit__.assert_awaited_once()
    assert output == {
        "query": "example", "provider": "tavily",
        "results": [{"title": "Example", "url": "https://example.com/", "snippet": "snippet", "score": 0.9}],
    }
