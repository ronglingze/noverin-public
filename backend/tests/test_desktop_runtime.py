"""Desktop MCP integration: schemas, safe approvals, session and image handling."""
import base64
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from noverin.harness.policy import RuntimePolicyError
from noverin.harness.tools.computer_guard import ComputerStagnationGuard
from noverin.harness.tools.desktop import (
    DESKTOP_PREFIX, DESKTOP_PRESS, DESKTOP_SKILLS_GET, DesktopRef, DesktopRuntime, DesktopSession,
)
from noverin.harness.tools.dispatcher import ToolOutcomeUnknown
from noverin.harness.tools.executor import ToolExecutor
from noverin.harness.tools.mcp import McpManager, McpToolError
from noverin.config import Settings


@pytest.fixture
def desktop_executor(tmp_path):
    settings = Settings(data_dir=tmp_path, workspace_dir=tmp_path)
    desktop = DesktopRuntime(settings, AsyncMock())
    window = {"id": "w-1", "pid": 41, "process_instance": "proc-41", "app_name": "TextEdit"}
    desktop.sessions["run"] = DesktopSession("run", "desktop-test", "now", windows={"w-1": window})
    desktop.window_inventory = AsyncMock(return_value=[window])
    desktop._cli = AsyncMock(return_value={"apps": [{
        "pid": 41, "process_instance": "proc-41", "bundle_id": "com.apple.TextEdit", "name": "TextEdit",
    }]})
    mcp = Mock(call=AsyncMock())
    approve = AsyncMock(return_value=True)
    executor = ToolExecutor(settings, approve, AsyncMock(), mcp, desktop)
    return executor, desktop, mcp, approve, window


def desktop_result(data=None, *, error=None):
    return json.dumps({"structuredContent": {"ok": error is None, "data": data, "error": error}, "isError": error is not None})


async def test_shortcut_reports_new_window_without_verifying_effect(desktop_executor):
    executor, desktop, mcp, approve, window = desktop_executor
    key = {"window_id": "w-1", "combo": "cmd+n"}
    desktop.window_inventory.side_effect = [
        [{**window, "is_focused": False, "visible": False}],
        [{**window, "is_focused": False, "visible": False}],
        [window, {**window, "id": "w-new"}, {**window, "id": "w-other", "pid": 42}],
        [window, {**window, "id": "w-new"}, {**window, "id": "w-other", "pid": 42}],
    ]
    desktop._cli.side_effect = [
        desktop._cli.return_value,
        {"ok": True, "data": {"disposition": {"delivery": "delivered_unverified"}}},
    ]
    with pytest.raises(ToolOutcomeUnknown, match="effect unverified") as outcome:
        await executor._desktop_call("run", "call", DESKTOP_PRESS, key)
    result = json.loads(outcome.value.payload)
    assert result["verification"] == {"status": "unverified", "delivery": "delivered_unverified"}
    assert result["observation"] == {"change": "new_window", "window_id": "w-new"}
    assert approve.await_count == 1 and approve.await_args.kwargs["desktop"]["foreground"]
    assert not approve.await_args.kwargs["desktop"]["reusable"]
    mcp.call.assert_not_awaited()
    assert desktop._cli.await_args.args == ("press", "--headed", "--session=desktop-test", "--window-id=w-1", "--", "cmd+n")
    assert desktop.sessions["run"].observe_process == "proc-41"
    assert desktop.sessions["run"].observe_window == "w-new"
    desktop._cli.side_effect = None
    await desktop.end_run("run")


async def test_different_window_after_approval_sends_no_input(desktop_executor):
    executor, desktop, mcp, approve, window = desktop_executor
    approve.side_effect = lambda *a, **kw: setattr(
        desktop.window_inventory, "return_value", [{**window, "process_instance": "replacement"}]
    ) or True
    with pytest.raises(RuntimeError, match="identity changed after approval"):
        await executor._desktop_call("run", "call", DESKTOP_PRESS, {"window_id": "w-1", "combo": "cmd+n", "headed": True})
    mcp.call.assert_not_awaited()
    assert all(call.args[0] != "press" for call in desktop._cli.await_args_list)
    await desktop.end_run("run")


@pytest.mark.parametrize("app_id,name", [
    ("org.example.editor", "Editor"),
    ("org.example.browser", "Browser"),
])
async def test_generic_text_controls_reuse_grant_across_applications(desktop_executor, app_id, name):
    executor, desktop, mcp, approve, window = desktop_executor
    window.update(app_name=name, title="Untitled", accessible=True)
    desktop._cli.return_value["apps"][0].update(bundle_id=app_id, name=name)
    ref = "@s1:e1"
    mcp.call.return_value = desktop_result({
        "window": {"id": "w-1"}, "tree": {"role": "window", "children": [
            {"role": "textfield", "name": "Input", "ref_id": ref, "available_actions": ["SetValue"]},
            {"role": "textfield", "name": "Password", "ref_id": "@s1:e2",
             "available_actions": ["SetValue"], "states": ["protected"]},
        ]}, "complete": True, "snapshot_id": "s1",
    })
    await executor._desktop_call("run", "snapshot", DESKTOP_PREFIX + "desktop_snapshot", {"window_id": "w-1"})
    assert desktop.sessions["run"].refs[ref].control == "text"
    assert "@s1:e2" not in desktop.sessions["run"].refs
    desktop.set_app_grant("run", app_id, True)
    mcp.call.return_value = desktop_result({"disposition": {"delivery": "delivered_verified"}})
    await executor._desktop_call("run", "type", DESKTOP_PREFIX + "desktop_type", {"ref_id": ref, "text": "hello"})
    assert approve.await_args.kwargs["desktop"]["reusable"]
    assert approve.await_args.kwargs["desktop"]["app_id"] == app_id


async def test_background_grant_requires_observed_control_and_lost_response_blocks_replay(desktop_executor):
    executor, desktop, mcp, approve, window = desktop_executor
    snapshot = DESKTOP_PREFIX + "desktop_snapshot"
    type_tool = DESKTOP_PREFIX + "desktop_type"
    typed = {"ref_id": "@s1:e1", "text": "test"}
    state = {"app": "TextEdit", "window": {"id": window["id"]}, "complete": True, "snapshot_id": "s1",
             "tree": {"ref_id": "@s1:e1", "role": "textfield", "native_id": {"value": "First Text View"},
                      "available_actions": ["SetValue"]}}
    mcp.call.return_value = desktop_result(state)
    await executor._desktop_call("run", "observe", snapshot, {"window_id": "w-1"})
    with pytest.raises(ValueError, match="application conflicts"):
        await executor._desktop_call("run", "forged", type_tool, {**typed, "app": "Finder"})
    mcp.call.side_effect = TimeoutError("response lost")
    with pytest.raises(ToolOutcomeUnknown, match="response lost"):
        await executor._desktop_call("run", "type", type_tool, typed)
    assert [args.kwargs["desktop"]["reusable"] for args in approve.await_args_list] == [True, True]
    assert [args.args[0] for args in desktop._cli.await_args_list] == ["list-apps", "list-apps", "list-apps"]
    assert mcp.call.await_count == 2
    with pytest.raises(RuntimeError, match="STALE_REF"):
        await executor._desktop_call("run", "replay", type_tool, typed)
    with pytest.raises(RuntimeError, match="observation_required"):
        await executor._desktop_call("run", "other-action", DESKTOP_PRESS, {"window_id": "w-1", "combo": "cmd+s"})
    assert mcp.call.await_count == 2
    desktop.invalidate_observations("run")
    with pytest.raises(RuntimeError, match="fresh desktop snapshot"):
        await executor._desktop_call("run", "old-ref", type_tool, typed)
    mcp.call.side_effect = None
    mcp.call.return_value = desktop_result({**state, "snapshot_id": "s2", "tree": {**state["tree"], "ref_id": "@s2:e1"}})
    await executor._desktop_call("run", "observe-again", snapshot, {"window_id": "w-1"})
    assert desktop.sessions["run"].observe_process is None
    target, _ = await desktop.action_target("run", "desktop_click", {"ref_id": "@unknown:e1"})
    assert not target["reusable"]
    target, _ = await desktop.action_target("run", "desktop_click", {"ref_id": "@s2:e1", "force": True})
    assert not target["reusable"]
    await desktop.end_run("run")


async def test_app_grant_omits_dialog_until_separately_observed(desktop_executor):
    executor, desktop, mcp, approve, window = desktop_executor
    snapshot = DESKTOP_PREFIX + "desktop_snapshot"
    desktop.set_app_grant("run", "com.apple.TextEdit", True)
    sheet = {"role": "sheet", "children": [{"role": "textfield", "value": "protected path", "ref_id": "@s1:e1"}]}
    state = {"app": "TextEdit", "window": {"id": window["id"]}, "complete": True, "snapshot_id": "s1"}
    mcp.call.return_value = desktop_result({**state, "tree": {"role": "window", "children": [sheet]}})
    result = await executor._desktop_call("run", "window", snapshot, {"window_id": "w-1"})
    assert "protected path" not in result and "restricted_content" in result
    assert "@s1:e1" not in desktop.sessions["run"].refs

    desktop.require_observation("run", window, surface="sheet")
    mcp.call.return_value = desktop_result({**state, "tree": sheet})
    result = await executor._desktop_call("run", "sheet", snapshot, {"window_id": "w-1", "surface": "sheet"})
    assert "protected path" in result
    assert approve.await_args.kwargs["desktop"]["reusable"] is False
    assert desktop.sessions["run"].observe_process is None
    assert desktop.sessions["run"].refs["@s1:e1"] == DesktopRef("w-1", ("w-1", 41, "proc-41"), surface="sheet")
    await desktop.end_run("run")


async def test_app_scope_for_generic_controls_and_sensitive_subtrees(desktop_executor):
    executor, desktop, mcp, approve, window = desktop_executor
    window.update(app_name="Notes", title="Project notes")
    desktop._cli.return_value["apps"][0].update(bundle_id="com.example.notes", name="Notes")
    snapshot = DESKTOP_PREFIX + "desktop_snapshot"
    ref = "@s1:e1"
    field = {"role": "textfield", "name": "Document title", "ref_id": ref, "available_actions": ["SetValue"]}
    secure = {"role": "group", "name": "Credentials", "children": [
        {"role": "textfield", "name": "Document title", "ref_id": "@s1:e2",
         "available_actions": ["SetValue"], "value": "sensitive-value"},
    ]}
    delete = {"role": "button", "name": "Delete document", "ref_id": "@s1:e3"}
    tree = {"role": "window", "children": [field, secure, delete]}
    mcp.call.return_value = desktop_result({
        "window": {"id": "w-1"}, "tree": tree, "complete": True, "snapshot_id": "s1",
    })
    result = await executor._desktop_call("run", "snapshot", snapshot, {"window_id": "w-1"})
    assert "sensitive-value" not in result
    assert "@s1:e2" not in desktop.sessions["run"].refs
    assert approve.await_args.kwargs["desktop"]["app_id"] == "com.example.notes"
    # Test classification without bypassing the write -> reobserve boundary.
    for command, arguments, reusable in [
        ("desktop_type", {"ref_id": ref, "text": "New title"}, True),
        ("desktop_set_value", {"ref_id": ref, "value": "Another title"}, True),
        ("desktop_get", {"ref_id": ref, "property": "value"}, True),
        ("desktop_clear", {"ref_id": ref}, False),
        ("desktop_click", {"ref_id": "@s1:e3"}, False),
        ("desktop_press", {"window_id": "w-1", "combo": "cmd+s", "headed": True}, False),
    ]:
        target, _ = await desktop.action_target("run", command, arguments)
        assert target["reusable"] is reusable
    desktop._cli.side_effect = RuntimeError("app inventory unavailable")
    target, _ = await desktop.action_target("run", "desktop_type", {"ref_id": ref, "text": "Another title"})
    assert target["app_id"] is None and not target["reusable"]
    await desktop.end_run("run")


async def test_stale_ref_recovery_requires_matching_complete_snapshot(desktop_executor):
    executor, desktop, mcp, _, window = desktop_executor
    session = desktop.sessions["run"]
    identity = desktop.window_identity(window)
    other = {**window, "id": "w-other", "pid": 42, "process_instance": "proc-42"}
    desktop.window_inventory.return_value = [window, other]
    session.refs["@old:e1"] = DesktopRef("w-1", identity, "text")
    write = DESKTOP_PREFIX + "desktop_type"
    snapshot = DESKTOP_PREFIX + "desktop_snapshot"
    mcp.call.return_value = desktop_result(error={
        "code": "STALE_REF", "disposition": {"delivery": "not_delivered", "retry": "safe"},
    })
    with pytest.raises(McpToolError, match="STALE_REF"):
        await executor._desktop_call("run", "stale", write, {"ref_id": "@old:e1", "text": "test"})
    mcp.call.assert_awaited_once()
    for window_id, complete in [("w-other", True), ("w-1", False), ("w-1", True)]:
        mcp.call.return_value = desktop_result({
            "app": "TextEdit", "window": {"id": window_id}, "snapshot_id": "fresh",
            "complete": complete, "tree": {"role": "window", "children": [
                {"role": "textfield", "name": "Document title", "ref_id": "@fresh:e1", "available_actions": ["SetValue"]},
            ]},
        })
        await executor._desktop_call("run", "observe", snapshot, {"window_id": window_id})
        if window_id != "w-1" or not complete:
            with pytest.raises(RuntimeError, match="observation_required"):
                await executor._desktop_call("run", "too-soon", write, {"ref_id": "@fresh:e1", "text": "test"})
    with pytest.raises(RuntimeError, match="STALE_REF"):
        await executor._desktop_call("run", "old", write, {"ref_id": "@old:e1", "text": "test"})
    mcp.call.return_value = desktop_result({"disposition": {"delivery": "delivered_verified"}})
    await executor._desktop_call("run", "fresh", write, {"ref_id": "@fresh:e1", "text": "test"})
    assert mcp.call.await_count == 5
    await desktop.end_run("run")


async def test_only_explicit_agent_desktop_commands_are_exposed(tmp_path):
    manager = McpManager(tmp_path)
    server = SimpleNamespace(
        error=None, config={"desktop_runtime": True},
        catalog_revision=0, published_revision=0,
        tools=[
            {"name": "desktop_snapshot", "inputSchema": {"type": "object"}},
            {"name": "desktop_sandbox_exec", "inputSchema": {"type": "object"}},
            {"name": "desktop_click", "inputSchema": {"type": "object"}},
            {"name": "desktop_screenshot", "inputSchema": {
                "type": "object", "additionalProperties": False,
                "properties": {"window_id": {"type": "string"}, "output_path": {"type": "string"}},
            }},
            {"name": "desktop_skills_get", "inputSchema": {
                "type": "object", "required": ["name"],
                "properties": {
                    "name": {"type": "string"}, "reference": {"type": "string"}, "full": {"type": "boolean"},
                },
            }},
            {"name": "desktop_press", "inputSchema": {"type": "object", "additionalProperties": False,
             "properties": {"combo": {"type": "string"}}, "required": ["combo"]}},
        ],
        request=AsyncMock(),
    )
    manager.servers["agent_desktop"] = server
    definitions = {item["function"]["name"]: item["function"]["parameters"] for item in manager.tool_definitions()}
    screenshot = DESKTOP_PREFIX + "desktop_screenshot"
    assert set(definitions) == {
        DESKTOP_PREFIX + "desktop_snapshot", DESKTOP_PREFIX + "desktop_click",
        DESKTOP_PRESS, DESKTOP_SKILLS_GET, screenshot,
    }
    assert set(definitions[screenshot]["properties"]) == {"window_id"}
    with pytest.raises(PermissionError, match="managed by Noverin"):
        await manager.call(screenshot, {"output_path": "capture.png"})
    assert definitions[DESKTOP_SKILLS_GET]["required"] == ["name", "reference"]
    assert "full" not in definitions[DESKTOP_SKILLS_GET]["properties"]
    loaded = json.loads(await manager.call(DESKTOP_SKILLS_GET, {"name": "platform", "reference": ""}))
    assert loaded["structuredContent"]["data"] == {"already_loaded": "platform"}
    with pytest.raises(ValueError, match="one named reference"):
        await manager.call(DESKTOP_SKILLS_GET, {"name": "desktop", "reference": "workflows", "full": True})
    assert definitions[DESKTOP_PRESS]["properties"]["headed"]["type"] == "boolean"
    assert definitions[DESKTOP_PRESS]["required"] == ["combo", "window_id"]
    assert "headed" not in server.tools[-1]["inputSchema"]["properties"]
    with pytest.raises(PermissionError, match="not exposed"):
        await manager.call(DESKTOP_PREFIX + "desktop_sandbox_exec", {})
    server.request.assert_not_awaited()


@pytest.mark.parametrize("missing", [True, False], ids=["missing-binary", "unsupported-surface"])
async def test_desktop_status_reports_unavailable(tmp_path, monkeypatch, missing):
    monkeypatch.setattr("noverin.harness.tools.desktop.agent_desktop_binary", lambda: None if missing else "/opt/agent-desktop")
    runtime = DesktopRuntime(Settings(computer_enabled=True, data_dir=tmp_path), AsyncMock())
    runtime._cli = AsyncMock(return_value={"supported_surfaces": []})

    status = await runtime.status()
    assert status["enabled"] and not status["available"]
    if missing:
        assert "agent-desktop not found" in status["reason"]
        assert await runtime.prepare_run("run") is None
        runtime._cli.assert_not_awaited()
    else:
        assert "No accessible desktop surfaces" in status["reason"]
        runtime._cli.assert_awaited_once_with("status")


async def test_macos_status_reports_missing_accessibility_even_with_supported_surfaces(tmp_path, monkeypatch):
    runtime = DesktopRuntime(Settings(computer_enabled=True, data_dir=tmp_path), AsyncMock())
    runtime.command = "/opt/agent-desktop"
    runtime._cli = AsyncMock(return_value={
        "supported_surfaces": ["window"], "permissions": {"accessibility": {"state": "denied"}},
    })
    monkeypatch.setattr("noverin.harness.tools.desktop.sys.platform", "darwin")
    status = await runtime.status()
    assert not status["available"]
    assert "Accessibility" in status["reason"]


async def test_desktop_run_session_and_lease_are_distinct_from_run_id(tmp_path, monkeypatch):
    monkeypatch.setattr("noverin.harness.tools.desktop.agent_desktop_binary", lambda: "/opt/agent-desktop")
    state_root = str(tmp_path / "agent-desktop-state")
    monkeypatch.setenv("AGENT_DESKTOP_HOME", state_root)
    runtime = DesktopRuntime(replace(Settings(), data_dir=tmp_path, computer_enabled=True), AsyncMock())
    runtime._cli = AsyncMock(side_effect=[
        {"session_id": "run-upstream-123"},
        {"session_id": "run-upstream-456"},
        {},
        {},
    ])
    first = await runtime.prepare_run("noverin-run-1")
    second = await runtime.prepare_run("noverin-run-2")
    assert first["env"]["AGENT_DESKTOP_SESSION"] == "run-upstream-123"
    assert second["env"]["AGENT_DESKTOP_SESSION"] == "run-upstream-456"
    assert first["env"]["AGENT_DESKTOP_HOME"] == second["env"]["AGENT_DESKTOP_HOME"] == state_root
    assert first["sandbox"] == {"filesystem": "host", "network": "allowed"}
    runtime.acquire("noverin-run-1")
    with pytest.raises(RuntimeError, match="desktop_busy"):
        runtime.acquire("noverin-run-2")
    await runtime.end_run("noverin-run-1")
    runtime.acquire("noverin-run-2")
    await runtime.end_run("noverin-run-2")
    assert runtime.owner is None
    assert runtime._cli.await_count == 4


async def test_snapshot_and_screenshot_are_stored_without_base64(tmp_path, monkeypatch):
    monkeypatch.setattr("noverin.harness.tools.desktop.agent_desktop_binary", lambda: "/usr/bin/agent-desktop")
    events = []
    async def sink(event):
        events.append(event)
    runtime = DesktopRuntime(replace(Settings(), data_dir=tmp_path, computer_enabled=True), sink)
    runtime.sessions["run"] = DesktopSession("run", "upstream", "now")
    structured = {"version": "2.6", "ok": True, "data": {
        "app": "TextEdit", "snapshot_id": "s123", "window": {"id": "w1"},
        "tree": {"role": "window", "children": [{"role": "textfield", "ref_id": "@s123:e1"}]},
    }}
    result = await runtime.consume_result("run", DESKTOP_PREFIX + "desktop_snapshot", {
        "content": [{"type": "text", "text": json.dumps(structured)}, {"type": "text", "text": "extra detail"}],
        "structuredContent": structured,
    })
    assert result["structuredContent"] == structured
    assert result["content"] == [{"type": "text", "text": "extra detail"}]
    assert events[-1]["observation"]["id"] == "s123"
    png = b"\x89PNG\r\n\x1a\n" + b"fake-safe-fixture"
    image = {"content": [{"type": "image", "mimeType": "image/png",
                          "data": base64.b64encode(png).decode()}], "isError": False}
    clean = await runtime.consume_result("run", DESKTOP_PREFIX + "desktop_screenshot", image)
    assert clean["content"][0]["type"] == "text" and "data" not in clean["content"][0]
    ref = events[-1]["observation"]["screenshot_ref"]
    assert (tmp_path / "screenshots" / (ref + ".png")).read_bytes() == png
    assert runtime.last_observations["run"]["screenshot_ref"] == ref


async def test_headed_press_uses_run_session_and_preserves_upstream_error(tmp_path):
    runtime = DesktopRuntime(replace(Settings(), data_dir=tmp_path), AsyncMock())
    runtime.sessions["run"] = DesktopSession("run", "upstream", "now")
    failure = {"ok": False, "error": {"code": "STALE_REF", "disposition": {"retry": "safe"}}}
    runtime._cli = AsyncMock(return_value=failure)

    result = await runtime.press_headed("run", {"window_id": "w-123", "combo": "cmd+s", "headed": True})

    runtime._cli.assert_awaited_once_with(
        "press", "--headed", "--session=upstream", "--window-id=w-123", "--", "cmd+s",
        return_envelope=True,
    )
    assert json.loads(result) == {"content": [], "structuredContent": failure, "isError": True}


@pytest.mark.parametrize("headed", [False, True])
@pytest.mark.parametrize("delivery", ["not_delivered", "delivered_unverified"])
async def test_focus_refusal_or_uncertain_delivery_never_resends_keys(desktop_executor, delivery, headed):
    executor, desktop, mcp, approve, _ = desktop_executor
    error = {
        "code": "STALE_REF",
        "details": {"cause": "exact_window_focus_unconfirmed", "window_id": "w-1", "physical_delivery_started": False},
        "disposition": {"delivery": delivery, "retry": "safe"},
    }
    mcp.call.return_value = desktop_result(error=error)
    desktop._cli.side_effect = lambda command, *args, **kwargs: (
        {"ok": False, "error": error} if command == "press" else desktop._cli.return_value
    )
    key = {"window_id": "w-1", "combo": "cmd+s"}
    error_class = McpToolError if delivery == "not_delivered" else ToolOutcomeUnknown
    with pytest.raises(error_class):
        await executor._desktop_call("run", "call", DESKTOP_PRESS, {**key, "headed": headed})
    assert approve.await_count == 1
    assert approve.await_args.kwargs["desktop"]["foreground"] == headed
    assert not approve.await_args.kwargs["desktop"]["reusable"]
    assert sum(call.args[0] == "press" for call in desktop._cli.await_args_list) == int(headed)
    assert mcp.call.await_count == int(not headed)
    if not headed:
        mcp.call.assert_awaited_once_with(DESKTOP_PRESS, key)
    with pytest.raises(RuntimeError, match="observation_required"):
        await executor._desktop_call("run", "repeat", DESKTOP_PRESS, key)
    await desktop.end_run("run")


@pytest.mark.parametrize(("tool", "surface", "error", "present"), [
    ("desktop_snapshot", "sheet", {"message": "No open sheet in window w-123"}, False),
    ("desktop_find", "alert", {
        "details": {"kind": "surface_absent", "complete": True, "surface": "alert"},
    }, False),
    ("desktop_find", "sheet", {"message": "No matching element"}, None),
    ("desktop_snapshot", "sheet", {"message": "No open sheet in window w-456"}, None),
    ("desktop_snapshot", "sheet", {
        "details": {"kind": "surface_absent", "complete": False, "surface": "sheet"},
    }, None),
])
async def test_only_confirmed_surface_absence_is_a_successful_observation(
    tmp_path, tool, surface, error, present,
):
    sink = AsyncMock()
    runtime = DesktopRuntime(Settings(data_dir=tmp_path), sink)
    runtime.last_observations["run"] = {"id": "last-snapshot"}
    upstream = {"ok": False, "error": {"code": "ELEMENT_NOT_FOUND", **error}}
    response = {
        "content": [{"type": "text", "text": json.dumps(upstream)}],
        "structuredContent": upstream, "isError": True,
    }
    result = await runtime.consume_result(
        "run", DESKTOP_PREFIX + tool, response, arguments={"surface": surface, "window_id": "w-123"},
    )
    assert result["content"] == []
    if present is False:
        assert result["isError"] is False
        assert result["structuredContent"] == {
            "ok": True, "data": {"surface": surface, "window_id": "w-123", "present": False},
        }
    else:
        assert result["isError"] is True
        assert result["structuredContent"] == upstream
    sink.assert_not_awaited()
    assert runtime.last_observations["run"] == {"id": "last-snapshot"}


def test_desktop_stagnation_uses_stable_tree_not_snapshot_ids():
    guard = ComputerStagnationGuard(failure_limit=3, stagnation_limit=2)
    def snapshot(number):
        return json.dumps({"structuredContent": {"data": {
            "app": "TextEdit", "window": {"id": "w1"},
            "tree": {"role": "textfield", "ref_id": f"@s{number}:e1", "value": "same"},
            "snapshot_id": f"s{number}",
        }}})
    guard.record(run_id="r", tool_name=DESKTOP_PREFIX + "desktop_snapshot",
                 success=True, output=snapshot(1), error=None)
    for index in (2, 3):
        guard.record(run_id="r", tool_name=DESKTOP_PREFIX + "desktop_click",
                     success=True, output="{}", error=None)
        guard.record(run_id="r", tool_name=DESKTOP_PREFIX + "desktop_snapshot", success=True,
                     output='{"structuredContent":{"data":{"surface":"sheet","present":false}}}', error=None)
        if index == 3:
            with pytest.raises(RuntimePolicyError, match="fresh observations did not change"):
                guard.record(run_id="r", tool_name=DESKTOP_PREFIX + "desktop_snapshot",
                             success=True, output=snapshot(index), error=None)
        else:
            guard.record(run_id="r", tool_name=DESKTOP_PREFIX + "desktop_snapshot",
                         success=True, output=snapshot(index), error=None)


def test_repeated_upstream_stale_ref_error_is_bounded():
    guard = ComputerStagnationGuard()
    failure = json.dumps({"structuredContent": {"error": {"code": "STALE_REF"}}})
    for index in range(3):
        guard.record(run_id="r", tool_name=DESKTOP_PREFIX + "desktop_find",
                     success=True, output="{}", error=None)
        if index == 2:
            with pytest.raises(RuntimePolicyError, match="repeated stale_ref"):
                guard.record(run_id="r", tool_name=DESKTOP_PREFIX + "desktop_type",
                             success=False, output=failure, error="MCP tool reported an error")
        else:
            guard.record(run_id="r", tool_name=DESKTOP_PREFIX + "desktop_type",
                         success=False, output=failure, error="MCP tool reported an error")


def test_unverified_actions_with_unchanged_observation_trigger_takeover():
    guard = ComputerStagnationGuard(failure_limit=2, stagnation_limit=4)
    observation = json.dumps({"structuredContent": {"data": {
        "window": {"id": "w-1"}, "tree": {"role": "window"},
    }}})
    guard.record(run_id="r", tool_name=DESKTOP_PREFIX + "desktop_snapshot", success=True, output=observation, error=None)
    guard.record(run_id="r", tool_name=DESKTOP_PRESS, success=False, output="", error="unknown", uncertain=True)
    guard.record(run_id="r", tool_name=DESKTOP_PREFIX + "desktop_snapshot", success=True, output=observation, error=None)
    with pytest.raises(RuntimePolicyError, match="could not be verified"):
        guard.record(run_id="r", tool_name=DESKTOP_PRESS, success=False, output="", error="unknown", uncertain=True)


async def test_screenshot_before_snapshot_still_satisfies_observation_rpc(tmp_path, monkeypatch):
    from noverin.api.operations import ComputerObservation

    monkeypatch.setattr("noverin.harness.tools.desktop.agent_desktop_binary", lambda: "/opt/agent-desktop")
    seen = []
    async def sink(event):
        seen.append(event)
    runtime = DesktopRuntime(replace(Settings(), data_dir=tmp_path, computer_enabled=True), sink)
    runtime.sessions["run"] = DesktopSession("run", "upstream", "now")
    png = b"\x89PNG\r\n\x1a\n" + b"png-fixture"
    result = await runtime.consume_result(
        "run", DESKTOP_PREFIX + "desktop_screenshot",
        {"content": [{"type": "image", "data": base64.b64encode(png).decode()}]},
    )
    assert "data" not in result["content"][0]
    observation = ComputerObservation.model_validate(seen[-1]["observation"])
    assert observation.id == observation.screenshot_ref
    assert observation.elements == [] and observation.windows == []


async def test_only_targeted_visual_evidence_clears_an_uncertain_window(desktop_executor):
    executor, desktop, mcp, _, window = desktop_executor
    desktop.require_observation("run", window, visual=True)
    png = base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()
    mcp.call.return_value = json.dumps({"isError": False, "content": [{"type": "image", "data": png}]})
    screenshot = DESKTOP_PREFIX + "desktop_screenshot"
    await executor._desktop_call("run", "screen", screenshot, {})
    assert desktop.sessions["run"].observe_window == "w-1"
    await executor._desktop_call("run", "target", screenshot, {"window_id": "w-1"})
    assert desktop.sessions["run"].observe_window is None
    desktop.invalidate_observations("run")
    await executor._desktop_call("run", "after-takeover", screenshot, {"window_id": "w-1"})
    assert desktop.sessions["run"].observe_process is not None
    await desktop.end_run("run")


async def test_screenshot_without_inline_image_fails_before_publishing_observation(tmp_path):
    sink = AsyncMock()
    runtime = DesktopRuntime(Settings(data_dir=tmp_path), sink)
    with pytest.raises(RuntimeError, match="no inline PNG"):
        await runtime.consume_result("run", DESKTOP_PREFIX + "desktop_screenshot", {
            "content": [], "structuredContent": {"ok": True, "data": {"format": "png"}}, "isError": False,
        })
    sink.assert_not_awaited()
