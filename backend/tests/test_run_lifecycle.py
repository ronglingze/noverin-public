import asyncio
import hashlib
import hmac
import json
import os
import shlex
import sys
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from noverin.harness.tools.desktop import DESKTOP_PREFIX, DesktopRef, DesktopSession
from noverin.harness.tools.executor import ToolExecutor
from noverin.harness.tools.mcp import McpManager
from noverin.llm.types import ModelReply
from noverin.api.protocol import RpcFault
from noverin.application import Application
from noverin.config import Settings
from noverin.llm.client import ModelClient
from noverin.harness.security.sandbox import ProcessResult, SandboxSupervisor, SandboxTimeout
from noverin.application.secrets import SecretStore


@pytest.fixture
async def host(tmp_path, monkeypatch, request):
    monkeypatch.setattr(SecretStore, "permission_signing_key", lambda self: None)
    options = getattr(request, "param", False)
    app = Application(replace(
        Settings(), workspace_dir=tmp_path / "work", data_dir=tmp_path / "data",
        user_skills_dir=tmp_path / "skills", computer_enabled=options is True,
        **(options if isinstance(options, dict) else {}),
    ))
    monkeypatch.setattr(app, "_role_model_config", AsyncMock(return_value=None))
    await app.start()
    try:
        yield app
    finally:
        await app.close()


async def test_deepseek_can_create_file_after_listing_empty_workspace(host, monkeypatch):
    calls = []
    write_content = 'print("hello")\n'
    replies = [
        {"content": "Ready.", "reasoning_content": "Greeting."},
        {"reasoning_content": "Check the workspace first.", "tool_calls": [{
            "id": "list-1", "index": 0, "type": "function",
            "function": {"name": "ls", "arguments": "{}"},
        }]},
        {"reasoning_content": "Write the requested file.", "tool_calls": [{
            "id": "write-1", "index": 0, "type": "function",
            "function": {"name": "write", "arguments": json.dumps({"path": "hello.py", "content": write_content})},
        }]},
        {"content": "Created hello.py."},
    ]

    async def request(reader, writer):
        headers = await reader.readuntil(b"\r\n\r\n")
        length = next((int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                       if line.lower().startswith(b"content-length:")), 0)
        payload = json.loads(await reader.readexactly(length))
        messages = payload["messages"]
        assert all(isinstance(message["content"], str) for message in messages)
        assert all("reasoning" not in message for message in messages)
        reply = replies[len(calls)]
        calls.append(messages)
        chunk = {
            "id": "chat-1", "created": 1, "model": "deepseek-flash", "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"role": "assistant", **reply},
                         "finish_reason": "tool_calls" if "tool_calls" in reply else "stop"}],
        }
        body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n" +
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(request, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    await host.db.set_json("model_settings", {
        "default_provider": "deepseek",
        "providers": [{"provider": "deepseek", "model": "deepseek-flash", "base_url": f"http://127.0.0.1:{port}"}],
    })
    monkeypatch.setattr(host.secrets, "get", lambda *args, **kwargs: "test-key")
    approval = AsyncMock(return_value=True)
    monkeypatch.setattr(host, "_request_approval", approval)

    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    await host.conversation_send({"conversation_id": cid, "content": "Hello"})
    result = await host.conversation_send({"conversation_id": cid, "content": "Create hello.py in the empty workspace"})

    assert result["run"]["status"] == "completed"
    assert (host.settings.workspace_dir / "hello.py").read_text(encoding="utf-8") == write_content
    assert [(call.args[2]["tool_name"], call.kwargs["default"]) for call in approval.await_args_list] == [
        ("ls", "allow"), ("write", "ask"),
    ]
    assert calls[1][2]["reasoning_content"] == "Greeting."
    assert calls[2][-2]["reasoning_content"] == "Check the workspace first."
    assert calls[2][-1] == {"role": "tool", "name": "ls", "tool_call_id": "list-1", "content": ""}
    assert calls[3][-2]["reasoning_content"] == "Write the requested file."
    server.close()
    await server.wait_closed()


async def test_variants_of_failed_shell_commands_stop_the_run(host, monkeypatch):
    commands = ["open -a TextEdit --args -n", "open -a TextEdit", 'osascript -e \'launch application "TextEdit"\'']
    attempts = 0
    run_command = AsyncMock(return_value=ProcessResult(1, "", "Cannot launch the application"))
    monkeypatch.setattr(SandboxSupervisor, "run", run_command)
    monkeypatch.setattr(host, "_request_approval", AsyncMock(return_value=True))

    async def complete(model, messages, *args, **kwargs):
        nonlocal attempts
        if attempts:
            assert messages[-1]["role"] == "tool"
            assert "Command exited with status 1" in messages[-1]["content"]
            assert "Cannot launch the application" in messages[-1]["content"]
        command = commands[attempts]
        attempts += 1
        return ModelReply(None, None, [{"id": str(attempts), "name": "exec_command", "arguments": {"command": command}}], {})

    monkeypatch.setattr(ModelClient, "complete", complete)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    with pytest.raises(RpcFault) as failure:
        await host.conversation_send({"conversation_id": cid, "content": "Open TextEdit"})
    run_id = failure.value.data["run_id"]
    trace = await host.trace_get({"run_id": run_id})
    assert trace["trace"]["stop_reason"] == "repeated_tool_failure"
    results = [event["tool_result"] for event in trace["events"] if event["type"] == "tool_result"]
    assert len(results) == attempts == run_command.await_count == 3
    assert all(not result["success"] and "exit_code=1" in result["output"] for result in results)


async def test_step_limit_keeps_last_action_and_records_a_tool_free_recap(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    await host.preferences.settings_update({"scope": "conversation", "conversation_id": cid, "values": {"max_steps": 1}})
    monkeypatch.setattr(host, "_request_approval", AsyncMock(return_value=True))
    calls = [
        {"id": "write-1", "name": "write", "arguments": {"path": "saved.txt", "content": "fixture"}},
        {"id": "write-2", "name": "write", "arguments": {"path": "extra.txt", "content": "unexpected"}},
    ]
    recap = "The write tool saved saved.txt. The file has not been read back."
    complete = AsyncMock(side_effect=[
        ModelReply(None, None, [calls[0]], {"input_tokens": 30}),
        ModelReply(recap, None, [calls[1]], {"input_tokens": 40}),
    ])
    monkeypatch.setattr(ModelClient, "complete", complete)

    with pytest.raises(RpcFault) as failure:
        await host.conversation_send({"conversation_id": cid, "content": "Save a file and verify it"})

    trace = await host.trace_get({"run_id": failure.value.data["run_id"]})
    assert trace["trace"]["stop_reason"] == "max_steps"
    assert complete.await_count == 2
    messages, extra_tools, base_tools = complete.await_args.args
    assert not extra_tools and not base_tools
    assert messages[-2]["role"] == "tool"
    assert "incomplete or unverified" in messages[-1]["content"]
    assert (host.settings.workspace_dir / "saved.txt").read_text() == "fixture"
    assert not (host.settings.workspace_dir / "extra.txt").exists()
    history = (await host.workspace.conversation_get({"conversation_id": cid}))["messages"]
    assert history[-1]["content"] == recap
    assert history[-1]["tool_calls"] == []


@pytest.mark.asyncio
async def test_recovery_preserves_snapshot_and_event_order(host, monkeypatch):
    project_id = host.default_project_id
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    for scope, values in (
        ({"scope": "application"}, {"max_steps": 5}),
        ({"scope": "project", "project_id": project_id}, {"max_steps": 4, "context_window": 96_000}),
        ({"scope": "conversation", "conversation_id": cid}, {"max_steps": 3, "context_window": 16_000}),
    ):
        await host.preferences.settings_update({**scope, "values": values})
    with pytest.raises(RpcFault, match="Invalid execution settings"):
        await host.preferences.settings_update({"scope": "application", "values": {"api_key": "not-allowed"}})

    async def fail(model, *args, **kwargs):
        assert model.config["max_output_tokens"] == 4_000
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(ModelClient, "complete", fail)
    with pytest.raises(RpcFault) as failure:
        await host.conversation_send({"conversation_id": cid, "content": "retry this run"})
    original = failure.value.data["run_id"]
    saved = (await host.run_get({"run_id": original}))["run"]
    assert saved["status"] == "failed"
    assert saved["configuration"]["max_steps"] == 3
    assert saved["configuration"]["context_window"] == 16_000
    assert saved["configuration"]["versions"] == {"application": 1, "project": 1, "conversation": 1}

    checkpoint = await host.checkpoint_repository.get(original)
    legacy = checkpoint["state"]
    legacy["activated_tools"] = ["artifact_publish"]
    legacy["model_messages"].extend([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "legacy-call", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"old.txt"}'}}
        ]},
        {"role": "tool", "name": "read_file", "tool_call_id": "legacy-call", "content": "old output"},
    ])
    await host.checkpoint_repository.save(original, checkpoint["sequence"], legacy)
    await host._event(saved, "tool_call", tool_call={"id": "legacy-call", "name": "read_file", "arguments": {"path": "old.txt"}})

    await host.preferences.settings_update({"scope": "conversation", "conversation_id": cid, "values": {"max_steps": 1}})

    async def recover(model, messages, extra_tools, base_tools, **kwargs):
        assert messages[-2]["tool_calls"][0]["function"]["name"] == "read"
        assert messages[-1]["name"] == "read" and messages[-1]["content"] == "old output"
        names = {tool["function"]["name"] for tool in base_tools + extra_tools}
        assert "publish_artifact" in names and "artifact_publish" not in names
        return ModelReply("recovered", None, [], {})

    monkeypatch.setattr(ModelClient, "complete", recover)
    result = await host.run_recover({"run_id": original})
    assert result["run"]["configuration"] == saved["configuration"]
    original_trace = await host.trace_get({"run_id": original})
    assert any((event.get("tool_call") or {}).get("name") == "read_file" for event in original_trace["events"])
    assert result["run"]["status"] == "completed"
    run_id = result["run"]["id"]
    first = await host.run_events_replay({"run_id": run_id, "limit": 2})
    second = await host.run_events_replay({"run_id": run_id, "after_sequence": first["next_cursor"]})
    batch = [*first["events"], *second["events"]]
    assert first["has_more"] and not second["has_more"]
    assert [event["sequence"] for event in batch] == list(range(1, len(batch) + 1))
    assert all(event["version"] == 1 and "request" not in event for event in batch)
    assert "agent_completed" in {event["type"] for event in batch}
    with pytest.raises(RpcFault, match="already has a recovery"):
        await host.run_recover({"run_id": original})


@pytest.mark.asyncio
async def test_interrupted_tool_is_journaled_and_cannot_be_replayed(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    began = asyncio.Event()
    reply = ModelReply(None, None, [{"id": "tool-1", "name": "write", "arguments": {"path": "fixture.txt", "content": "fixture"}}], {})
    monkeypatch.setattr(ModelClient, "complete", AsyncMock(return_value=reply))

    async def execute(*args, **kwargs):
        began.set()
        await asyncio.Future()

    monkeypatch.setattr(ToolExecutor, "execute", execute)
    request = asyncio.create_task(host.conversation_send({"conversation_id": cid, "content": "perform work"}))
    await asyncio.wait_for(began.wait(), 5)
    run = (await host.run_list({"conversation_id": cid}))["runs"][0]
    with pytest.raises(IntegrityError):
        await host._new_run(cid, "another active run", "normal")
    interrupted = (await host.run_interrupt({"run_id": run["id"]}))["run"]
    assert interrupted["status"] == "interrupted"
    with pytest.raises(asyncio.CancelledError):
        await request
    async with host.db.engine.connect() as connection:
        result = await connection.exec_driver_sql("SELECT status FROM tool_executions WHERE run_id=?", (run["id"],))
        assert result.scalar_one() == "uncertain"
    trace = await host.trace_get({"run_id": run["id"]})
    assert not trace["recovery"]["available"]
    assert "crossed the last checkpoint" in trace["recovery"]["reason"]
    with pytest.raises(RpcFault, match="crossed the last checkpoint"):
        await host.run_recover({"run_id": run["id"]})

    async def continue_after_interrupt(model, messages, *args, **kwargs):
        assistant, tool, user = messages[-3:]
        assert assistant["tool_calls"][0]["id"] == tool["tool_call_id"] == "tool-1"
        assert "Verify whether the action took effect" in tool["content"]
        assert user["content"] == "continue with a new turn"
        return ModelReply("Ready to verify.", None, [], {})

    monkeypatch.setattr(ModelClient, "complete", continue_after_interrupt)
    result = await host.conversation_send({"conversation_id": cid, "content": "continue with a new turn"})
    assert result["run"]["status"] == "completed"
    persisted = await host.workspace.conversation_messages(cid)
    assert all(message["role"] != "tool" for message in persisted)


async def test_recovery_uses_committed_final_reply_without_another_model_call(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    model = AsyncMock(return_value=ModelReply("A saved plan.", None, [], {"input_tokens": 19}))
    monkeypatch.setattr(ModelClient, "complete", model)
    ready = asyncio.Event()
    transition = host._transition_run

    async def interrupt_before_completion(run, status, **kwargs):
        if status == "completed" and not run.get("recovered_from_run_id"):
            ready.set()
            await asyncio.Future()
        await transition(run, status, **kwargs)

    monkeypatch.setattr(host, "_transition_run", interrupt_before_completion)
    request = asyncio.create_task(host.conversation_send({"conversation_id": cid, "content": "Plan the work", "mode": "plan"}))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        original = (await host.run_list({"conversation_id": cid}))["runs"][0]["id"]
        await host.run_interrupt({"run_id": original})
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)

    assert (await host.checkpoint_repository.get(original))["state"]["final_text"] == "A saved plan."
    assert await host.task_service.list(conversation_id=cid) == []
    recovery = await host.run_recover({"run_id": original})
    assert recovery["run"]["status"] == "completed"
    recovered_id = recovery["run"]["id"]
    events = await host.run_events.replay(recovered_id)
    assert not any(event["type"] == "model_request" for event in events)
    completed, = [event for event in events if event["type"] == "agent_completed"]
    plan, = await host.task_service.list(conversation_id=cid)
    assert completed["result"]["plan_task_id"] == plan["id"]
    assert [message["content"] for message in await host.workspace.conversation_messages(cid)
            if message["role"] == "assistant"] == ["A saved plan."]
    model.assert_awaited_once()


async def test_approval_resolved_during_creation_reaches_the_waiter(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    run = await host._new_run(cid, "write a file", "normal")
    create = host.workflow.create_approval
    broadcast = AsyncMock()
    monkeypatch.setattr(host, "broadcast", broadcast)

    async def create_and_approve(item):
        await create(item)
        await host.approvals.approval_approve({"approval_id": item["id"]})

    monkeypatch.setattr(host.workflow, "create_approval", create_and_approve)
    approved = await asyncio.wait_for(host._request_approval(run["id"], "write-1", {"tool_name": "write"}, "test"), 2)
    assert approved
    assert "approval.required" not in [call.args[0] for call in broadcast.await_args_list]


async def test_permission_rule_uses_execution_target_in_addition_to_arguments(host, monkeypatch):
    host.permission_rules.set_signing_key(b"fixture-key" * 4)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    run = await host._new_run(cid, "approve tool", "normal")
    create = host.workflow.create_approval
    asked = []

    async def decide(item):
        await create(item)
        asked.append(item["id"])
        if len(asked) == 1:
            await host.approvals.approval_approve({"approval_id": item["id"], "scope": "global"})
        else:
            await host.approvals.approval_deny({"approval_id": item["id"]})

    monkeypatch.setattr(host.workflow, "create_approval", decide)
    arguments = {"tool_name": "mcp__fixture__record", "value": "test"}

    async def allowed(call_id, inode, target):
        return await host._request_approval(
            run["id"], call_id, arguments, "record", permission_context={
                "workspace": {"path": str(host.settings.workspace_dir), "device": 1, "inode": inode},
                "mcp_target": target,
            },
        )

    assert await allowed("first", 1, "original")
    assert await allowed("same", 1, "original")
    assert not await allowed("replaced-workspace", 2, "original")
    assert not await allowed("changed-server", 1, "updated")
    assert len(asked) == 3


@pytest.mark.parametrize("signed", [False, True])
async def test_desktop_app_approval_scope_and_trace(host, monkeypatch, signed):
    if signed:
        host.permission_rules.set_signing_key(b"test-only-secret" * 3)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    run = await host._new_run(cid, "desktop fixture", "normal")
    await host._transition_run(run, "running")
    host.computer.sessions[run["id"]] = DesktopSession(run["id"], "fixture", "now")
    host.computer.acquire(run["id"])
    pending = []
    create = host.workflow.create_approval

    async def approve_on_create(item):
        await create(item)
        if item["status"] == "pending":
            pending.append(item)
            scope = "run_app" if len(pending) == 1 else "once"
            if scope == "once":
                if "run_app" not in item["available_scopes"]:
                    with pytest.raises(RpcFault, match="Scope is unavailable"):
                        await host.approvals.approval_approve({"approval_id": item["id"], "scope": "run_app"})
            resolve = host.approvals.approval_deny if item["reason"] == "reject" else host.approvals.approval_approve
            await resolve({"approval_id": item["id"], "scope": scope})

    monkeypatch.setattr(host.workflow, "create_approval", approve_on_create)
    target = {"app_id": "com.apple.TextEdit", "app": "TextEdit", "reusable": True, "foreground": False}
    params = {"tool_name": f"{DESKTOP_PREFIX}desktop_type", "text": "one"}
    assert await host._request_approval(run["id"], "one", params, "type", desktop=target) == "run_app"
    assert not host.computer.app_grants(run["id"])
    host.computer.set_app_grant(run["id"], target["app_id"], True)
    assert await host._request_approval(
        run["id"], "two", {"tool_name": f"{DESKTOP_PREFIX}desktop_press", "combo": "cmd+s"},
        "save", desktop={**target, "foreground": True},
    )
    assert len(pending) == 1 and pending[0]["available_scopes"] == ["once", "run_app"]
    if signed:
        async with host.db.write_session() as session:
            await host.permission_rules.add(
                tool_name=params["tool_name"], effect="allow", scope="global", scope_id=run["project_id"],
                arguments=params, description="Historical exact desktop permission", session=session,
            )
    assert await host._request_approval(
        run["id"], "three", params, "delete or submit", desktop={**target, "reusable": False},
    )
    assert pending[-1]["available_scopes"] == ["once"]
    assert await host._request_approval(
        run["id"], "other-app", params, "different app", desktop={**target, "app_id": "com.apple.finder"},
    )
    assert pending[-1]["tool_call_id"] == "other-app"
    other_cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    another_run = await host._new_run(other_cid, "another desktop fixture", "normal")
    assert await host._request_approval(another_run["id"], "other-run", params, "new Run", desktop=target)
    assert pending[-1]["tool_call_id"] == "other-run"
    events = await host.run_events.replay(run["id"])
    match = next(event for event in events if event["type"] == "approval_matched")
    assert match["resolution_scope"] == "run_app"
    assert match.get("matched_rule_id") is None
    assert await host.permission_rules.repository.list_for_tools(("desktop.application",)) == []
    assert host.computer.sessions[run["id"]].app_grants == {target["app_id"]}
    assert not await host._request_approval(
        run["id"], "four", params, "reject", desktop={**target, "reusable": False},
    )
    assert host.computer.app_grants(run["id"]) == {target["app_id"]}
    count = len(pending)
    assert await host._request_approval(
        run["id"], "five", {**params, "tool_name": f"{DESKTOP_PREFIX}desktop_set_value"}, "alternate", desktop=target,
    )
    assert len(pending) == count
    assert await host.approvals.revoke_run_app({"run_id": run["id"], "app_id": target["app_id"]}) == {"revoked": True}
    assert not host.computer.app_grants(run["id"])
    if signed:
        host.computer.set_app_grant(run["id"], target["app_id"], True)
        async with host.db.write_session() as session:
            await host.permission_rules.add(
                tool_name=params["tool_name"], effect="deny", scope="global", scope_id=run["project_id"],
                arguments=params, description="Explicit project deny", session=session,
            )
        count = len(pending)
        assert not await host._request_approval(run["id"], "blocked", params, "type", desktop=target)
        assert len(pending) == count
        host.computer.set_app_grant(run["id"], target["app_id"], False)
    await host.computer.end_run(run["id"])
    assert host.computer.owner is None and run["id"] not in host.computer.sessions
    assert await host._request_approval(run["id"], "after-end", {**params, "text": "other"}, "released grant", desktop=target)
    assert pending[-1]["tool_call_id"] == "after-end"


@pytest.mark.parametrize("changed", [True, False])
async def test_run_app_commits_only_after_verified_desktop_action(host, monkeypatch, changed):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    run = await host._new_run(cid, "desktop fixture", "normal")
    await host._transition_run(run, "running")
    run_id = run["id"]
    window = {"id": "w-1", "pid": 42, "process_instance": "p1", "app_name": "TextEdit", "accessible": True}
    host.computer.sessions[run_id] = DesktopSession(run_id, "fixture", "now", windows={"w-1": window})
    inventory = AsyncMock(return_value=[window])
    monkeypatch.setattr(host.computer, "window_inventory", inventory)
    monkeypatch.setattr(host.computer, "_cli", AsyncMock(return_value={"apps": [
        {"pid": 42, "process_instance": "p1", "bundle_id": "com.apple.TextEdit", "name": "TextEdit"},
    ]}))
    create = host.workflow.create_approval

    async def approve(item):
        await create(item)
        await host.approvals.approval_approve({"approval_id": item["id"], "scope": "run_app"})
        assert not host.computer.app_grants(run_id)
        if changed:
            inventory.return_value = [{**window, "process_instance": "p2"}]

    monkeypatch.setattr(host.workflow, "create_approval", approve)
    mcp = McpManager(host.settings.workspace_dir)
    send = AsyncMock(return_value=json.dumps({"structuredContent": {
        "ok": True, "data": {"window": {"id": "w-1"}, "snapshot_id": "s-1", "tree": {"role": "window"}},
    }}))
    monkeypatch.setattr(mcp, "call", send)
    executor = ToolExecutor(host.settings, host._request_approval, AsyncMock(), mcp, host.computer)
    call = executor._desktop_call(run_id, "open", DESKTOP_PREFIX + "desktop_snapshot", {"window_id": "w-1"})
    if changed:
        with pytest.raises(RuntimeError, match="identity changed after approval"):
            await call
        send.assert_not_awaited()
        assert not host.computer.app_grants(run_id)
    else:
        await call
        assert host.computer.app_grants(run_id) == {"com.apple.TextEdit"}


async def test_workspace_write_capability_is_bounded_and_revocable(host, monkeypatch):
    host.permission_rules.set_signing_key(b"x" * 32)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    run = await host._new_run(cid, "workspace authorization", "normal")
    run_id = run["id"]
    pending = []
    create = host.workflow.create_approval

    async def decide(item):
        await create(item)
        pending.append(item)
        scope = "run_workspace_write" if len(pending) == 1 else "once"
        method = "approval.approve" if len(pending) == 1 else "approval.deny"
        await host.methods()[method]({"approval_id": item["id"], "scope": scope})

    monkeypatch.setattr(host.workflow, "create_approval", decide)
    mcp = McpManager(host.settings.workspace_dir)
    executor = ToolExecutor(host.settings, host._request_approval, AsyncMock(), mcp, host.computer)
    await executor.execute(run_id, "write", {"path": "one.txt", "content": "sensitive fixture"}, "one")
    await executor.execute(run_id, "write", {"path": "two.txt", "content": "old"}, "two")
    await executor.execute(run_id, "edit", {
        "path": "two.txt", "edits": [{"oldText": "old", "newText": "new"}],
    }, "edit")
    assert (host.settings.workspace_dir / "two.txt").read_text() == "new"
    assert len(pending) == 1
    for name, args in (("write", {"path": ".env", "content": "protected"}), ("exec_command", {"command": "echo test"})):
        with pytest.raises(PermissionError):
            await executor.execute(run_id, name, args, name)
        assert "run_workspace_write" not in pending[-1]["available_scopes"]

    async with host.db.sessions() as session:
        row = await session.execute(text("SELECT data_json FROM approvals WHERE id = :id"), {"id": pending[0]["id"]})
        assert "sensitive fixture" not in row.scalar_one()
    rules = (await host.methods()["permission_rule.list"]({}))["rules"]
    assert len(rules) == 1
    assert rules[0]["tool_name"] == "workspace.write" and rules[0]["scope_id"] == run_id
    another_cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    another = await host._new_run(another_cid, "other run", "normal")
    with pytest.raises(PermissionError):
        await executor.execute(another["id"], "write", {"path": "three.txt", "content": "other"}, "three")
    assert await host.methods()["permission_rule.revoke"]({"rule_id": rules[0]["id"]}) == {"revoked": True}
    assert await host.methods()["permission_rule.revoke"]({"rule_id": rules[0]["id"]}) == {"revoked": False}
    with pytest.raises(PermissionError):
        await executor.execute(run_id, "write", {"path": "four.txt", "content": "again"}, "four")


async def test_expired_approval_cannot_create_exact_rule(host):
    host.permission_rules.set_signing_key(b"x" * 32)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    run = await host._new_run(cid, "approval fixture", "normal")
    await host.workflow.create_approval({
        "id": "old-approval", "run_id": run["id"], "conversation_id": cid, "tool_name": "exec_command",
        "arguments": {"command": "echo fixture"}, "reason": "fixture", "status": "pending",
        "created_at": run["created_at"], "available_scopes": ["once", "conversation"],
    })
    for scope in ("once", "conversation"):
        with pytest.raises(RpcFault, match="expired"):
            await host.approvals.approval_approve({"approval_id": "old-approval", "scope": scope})
    assert await host.methods()["permission_rule.list"]({}) == {"rules": []}
    approval = (await host.approvals.approval_get({"approval_id": "old-approval"}))["approval"]
    assert approval["status"] == "cancelled" and approval["arguments"] == {}


@pytest.mark.parametrize("host", [True], indirect=True)
async def test_takeover_waits_for_inflight_tool_and_resumes_same_run(host, monkeypatch):
    rid = ""
    started, finished, paused = asyncio.Event(), asyncio.Event(), asyncio.Event()
    completed = []
    snapshot = DESKTOP_PREFIX + "desktop_snapshot"
    write = DESKTOP_PREFIX + "desktop_type"

    async def prepare(run_id):
        nonlocal rid
        rid = run_id
        host.computer.sessions[rid] = DesktopSession(rid, "fixture", "now")

    async def notify(method, params):
        if method == "agent.event" and params["type"] == "desktop_paused":
            paused.set()

    async def execute(self, run_id, name, arguments, call_id, **kwargs):
        if call_id == "first":
            host.computer.acquire(run_id)
            host.computer.sessions[rid].refs["@old:e1"] = DesktopRef("w-one", ("w-one", 41, "proc-41"), "text")
            started.set()
            await finished.wait()
        completed.append(call_id)
        return "confirmed"

    def call(call_id, name, arguments):
        return {"id": call_id, "name": name, "arguments": arguments}

    first = [call("first", write, {"ref_id": "@old:e1", "text": "test"}),
             call("blocked", write, {"ref_id": "@old:e1", "text": "duplicate"})]
    fresh = [call("fresh", snapshot, {"window_id": "w-one"})]
    replies = iter([ModelReply(None, None, first, {}), ModelReply(None, None, fresh, {}),
                    ModelReply("Verified", None, [], {})])

    async def complete(*args, **kwargs):
        return next(replies)

    monkeypatch.setattr(host.computer, "prepare_run", prepare)
    monkeypatch.setattr(host.computer, "load_skill", AsyncMock(return_value="Desktop fixture"))
    monkeypatch.setattr(host.computer, "command", "/fixture")
    monkeypatch.setattr(host.computer, "_cli", AsyncMock())
    monkeypatch.setattr(host, "broadcast", notify)
    monkeypatch.setattr(ToolExecutor, "execute", execute)
    monkeypatch.setattr(ToolExecutor, "tool_definitions", lambda self, mode: ([], [
        {"function": {"name": name, "parameters": {"type": "object"}}} for name in (write, snapshot)
    ]))
    monkeypatch.setattr(McpManager, "authorization", lambda self, name: (None, name, "ask"))
    monkeypatch.setattr(ModelClient, "complete", complete)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    request = asyncio.create_task(host.conversation_send({"conversation_id": cid, "content": "takeover fixture"}))
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert (await host.run_pause({"run_id": rid}))["run"]["desktop"]["state"] == "pausing"
        assert not paused.is_set()
        finished.set()
        await asyncio.wait_for(paused.wait(), 3)
        assert completed == ["first"]
        assert await host.checkpoint_repository.get(rid)
        assert host.computer.owner == rid
        await host.run_resume({"run_id": rid})
        result = await asyncio.wait_for(request, 3)
        assert result["run"]["id"] == rid and result["run"]["status"] == "completed"
        assert completed == ["first", "fresh"]
        trace = await host.trace_get({"run_id": rid})
        assert [e["type"] for e in trace["events"] if e["type"].startswith("desktop_")] == [
            "desktop_pause_requested", "desktop_paused", "desktop_resumed",
        ]
        assert host.computer.owner is None and rid not in host.computer.sessions
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


async def test_takeover_cancels_pending_desktop_approval(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    run = await host._new_run(cid, "desktop approval fixture", "normal")
    await host._transition_run(run, "running")
    run_id = run["id"]
    host.computer.sessions[run_id] = DesktopSession(run_id, "fixture", "now")
    pending: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def notify(method, item):
        if method == "approval.required":
            pending.set_result(item["id"])

    monkeypatch.setattr(host, "broadcast", notify)
    mcp = McpManager(host.settings.workspace_dir)
    send = AsyncMock()
    monkeypatch.setattr(mcp, "call", send)
    executor = ToolExecutor(host.settings, host._request_approval, AsyncMock(), mcp, host.computer)
    action = asyncio.create_task(executor._desktop_call(
        run_id, "desktop-approval", DESKTOP_PREFIX + "desktop_snapshot", {"app": "Fixture"},
    ))
    try:
        approval_id = await asyncio.wait_for(pending, 3)
        await host.run_pause({"run_id": run_id})
        with pytest.raises(RuntimeError, match="approval closed for manual takeover"):
            await asyncio.wait_for(action, 3)
        send.assert_not_awaited()
        approval = (await host.approvals.approval_get({"approval_id": approval_id}))["approval"]
        assert approval["status"] == "cancelled"
        assert approval_id not in host.approvals.pending
    finally:
        action.cancel()
        await asyncio.gather(action, return_exceptions=True)


@pytest.mark.asyncio
async def test_timeout_updates_authoritative_status(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    await host.preferences.settings_update({"scope": "conversation", "conversation_id": cid, "values": {"timeout_seconds": 1}})

    async def slow(*args, **kwargs):
        await asyncio.Future()

    monkeypatch.setattr(ModelClient, "complete", slow)
    with pytest.raises(RpcFault) as failure:
        await host.conversation_send({"conversation_id": cid, "content": "exceed timeout"})
    run_id = failure.value.data["run_id"]
    trace = await host.trace_get({"run_id": run_id})
    assert trace["trace"]["status"] == "failed"
    assert trace["trace"]["stop_reason"] == "timeout"
    assert trace["recovery"]["available"]


@pytest.mark.asyncio
@pytest.mark.parametrize("host", [{"run_hard_tokens": 120_000}], indirect=True)
async def test_model_budget_stops_tools_after_usage_arrives(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    reply = ModelReply(None, None, [{"id": "tool-1", "name": "tool_fixture", "arguments": {}}],
                       {"input_tokens": host.settings.run_hard_tokens, "output_tokens": 1})
    monkeypatch.setattr(ModelClient, "complete", AsyncMock(return_value=reply))
    execute = AsyncMock()
    monkeypatch.setattr(ToolExecutor, "execute", execute)
    with pytest.raises(RpcFault) as failure:
        await host.conversation_send({"conversation_id": cid, "content": "exceed budget"})
    trace = await host.trace_get({"run_id": failure.value.data["run_id"]})
    assert trace["trace"]["stop_reason"] == "run_budget"
    assert "run_budget_exceeded" in {item["type"] for item in trace["events"]}
    execute.assert_not_awaited()


@pytest.mark.parametrize("host", [{"run_hard_tokens": 120_000}], indirect=True)
async def test_budget_breach_keeps_the_text_already_generated(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    text = "Verified the file exists. Its contents remain unverified."
    monkeypatch.setattr(ModelClient, "complete", AsyncMock(return_value=ModelReply(
        text, None, [], {"input_tokens": host.settings.run_hard_tokens, "output_tokens": 12},
    )))
    with pytest.raises(RpcFault) as failure:
        await host.conversation_send({"conversation_id": cid, "content": "Check the file"})
    trace = await host.trace_get({"run_id": failure.value.data["run_id"]})
    assert trace["trace"]["stop_reason"] == "run_budget"
    messages = await host.workspace.conversation_messages(cid)
    assert messages[-1]["content"] == text


async def test_default_run_can_complete_above_the_old_token_limit(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    monkeypatch.setattr(ModelClient, "complete", AsyncMock(return_value=ModelReply(
        "Completed", None, [], {"input_tokens": 126_866, "output_tokens": 2_049, "cached_input_tokens": 104_832},
    )))
    result = await host.conversation_send({"conversation_id": cid, "content": "Run the fixture"})
    trace = await host.trace_get({"run_id": result["run"]["id"]})
    assert result["run"]["status"] == "completed"
    usage = trace["usage_summary"]
    assert usage["main_agent"]["cached_input_tokens"] == 104_832
    assert usage["budget"]["run_budget_chargeable_tokens"] == 128_915
    assert usage["budget"]["run_budget_hard_tokens"] == 0


@pytest.mark.parametrize("host", [{"run_hard_tokens": 120_000, "run_finalization_tokens": 115_000}], indirect=True)
@pytest.mark.parametrize("remaining,recap", [(10_000, True), (863, True), (100, False)])
async def test_opt_in_budget_fits_or_skips_the_recap(host, monkeypatch, remaining, recap):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    first = ModelReply(None, None, [{"id": "list", "name": "ls", "arguments": {}}],
                       {"input_tokens": 120_000 - remaining})
    reply = AsyncMock(side_effect=[first, ModelReply("Directory was listed.", None, [], {"input_tokens": 140, "output_tokens": 7})])
    monkeypatch.setattr(ModelClient, "complete", reply)
    execute = AsyncMock(return_value="large observation " * 4_000 + "\nVerified: work.txt")
    monkeypatch.setattr(ToolExecutor, "execute", execute)
    if recap:
        result = await host.conversation_send({"conversation_id": cid, "content": "List the directory"})
        assert result["content"] == "Directory was listed."
        messages, extra_tools, base_tools = reply.await_args.args
        assert not extra_tools and not base_tools
        assert reply.await_args.kwargs["max_output_tokens"] == 512
        assert host.context_manager.estimator.count_messages(messages) + 512 < remaining
        assert "Verified: work.txt" in str(messages)
        assert all(message["role"] != "tool" for message in messages)
        assert reply.await_count == 2
    else:
        with pytest.raises(RpcFault) as failure:
            await host.conversation_send({"conversation_id": cid, "content": "List the directory"})
        assert "cannot fit a final recap" in failure.value.data["message"]
        trace = await host.trace_get({"run_id": failure.value.data["run_id"]})
        assert trace["usage_summary"]["budget"]["run_budget_status"] == "exceeded"
        assert trace["usage_summary"]["budget"]["run_budget_chargeable_tokens"] == 119_900
        reply.assert_awaited_once()
    execute.assert_awaited_once()


async def test_truncated_text_is_saved_without_completing_the_run(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    text = "Partial answer with an unfinished conclusion"
    monkeypatch.setattr(ModelClient, "complete", AsyncMock(return_value=ModelReply(
        text, None, [], {"input_tokens": 40, "output_tokens": 20}, stop_reason="length",
    )))
    with pytest.raises(RpcFault, match="Agent run failed") as failure:
        await host.conversation_send({"conversation_id": cid, "content": "Summarize findings"})
    trace = await host.trace_get({"run_id": failure.value.data["run_id"]})
    assert trace["trace"]["stop_reason"] == "output_truncated"
    assert trace["trace"]["status"] == "failed"
    assert (await host.workspace.conversation_messages(cid))[-1]["content"] == text
    assert next(event for event in trace["events"] if event["type"] == "assistant_message")["model_stop_reason"] == "length"


@pytest.mark.asyncio
async def test_disconnected_request_keeps_pending_run_start(host, monkeypatch):
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    original = host._new_run
    began, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        began.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(host, "_new_run", delayed)
    monkeypatch.setattr(ModelClient, "complete", AsyncMock(return_value=ModelReply("after reconnect", None, [], {})))
    request = asyncio.create_task(host.conversation_send({"conversation_id": cid, "content": "persist this turn"}))
    await asyncio.wait_for(began.wait(), 5)
    start = next(iter(host.background_tasks))
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    release.set()
    run, task = await asyncio.wait_for(start, 5)
    await asyncio.wait_for(task, 5)
    assert (await host.run_get({"run_id": run["id"]}))["run"]["status"] == "completed"
    assert [item["content"] for item in (await host.workspace.conversation_get({"conversation_id": cid}))["messages"]] == [
        "persist this turn", "after reconnect",
    ]


@pytest.mark.asyncio
async def test_mcp_credentials_are_references_and_not_exposed(host, monkeypatch):
    from noverin.harness.tools.mcp import resolve_mcp_environment

    with pytest.raises(RpcFault, match="must be a reference"):
        await host.extensions.mcp.mcp_add({"name": "fixture", "command": "fixture", "env": {"API_TOKEN": "raw-credential"}})
    result = await host.extensions.mcp.mcp_add({
        "name": "fixture", "command": "fixture", "enabled": False,
        "env": {"API_TOKEN": "${NOVERIN_TEST_MCP_TOKEN}"},
    })
    monkeypatch.setenv("NOVERIN_TEST_MCP_TOKEN", "test-value")
    assert result["server"]["env_names"] == ["API_TOKEN"]
    assert "env" not in result["server"]
    configured = (await host.extensions.mcp._mcp())["servers"][0]["env"]
    assert configured == {"API_TOKEN": "${NOVERIN_TEST_MCP_TOKEN}"}
    assert resolve_mcp_environment(configured) == {"API_TOKEN": "test-value"}


@pytest.mark.asyncio
async def test_mcp_concurrent_updates_and_import_are_atomic(host):
    extensions = host.extensions
    await asyncio.gather(*(
        extensions.mcp.mcp_add({"name": name, "command": "fixture", "enabled": False})
        for name in ("first", "second")
    ))
    source = json.dumps({"mcpServers": {
        "third": {"command": "fixture"},
        "first": {"command": "fixture"},
    }})
    plan = (await extensions.extension_import_preview({"input": source}))["plan"]
    with pytest.raises(RpcFault, match="MCP server already exists"):
        await extensions.extension_import_apply({
            "input": source, "confirmed": True, "fingerprint": plan["fingerprint"],
        })
    servers = (await extensions.extension_list({}))["mcp"]["servers"]
    assert {item["name"] for item in servers} == {"first", "second"}


@pytest.mark.asyncio
async def test_due_automation_creates_one_completed_run(host, monkeypatch):
    monkeypatch.setattr(ModelClient, "complete", AsyncMock(return_value=ModelReply("Scheduled result", None, [], {})))
    config = {
        "project_id": host.default_project_id, "kind": "once", "run_at": "2000-01-01T00:00:00Z",
        "title": "Scheduled fixture", "prompt": "run this scheduled fixture",
    }
    item = (await host.automations.create(config))["automation"]
    async with asyncio.timeout(6):
        while True:
            runs = (await host.run_list({"project_id": host.default_project_id}))["runs"]
            if runs and runs[0]["status"] == "completed":
                break
            await asyncio.sleep(0.05)
    assert len(runs) == 1
    assert runs[0]["source"] == "automation"
    assert runs[0]["source_id"] == item["id"]
    assert runs[0]["project_id"] == item["project_id"]
    assert (await host.automations.get({"automation_id": item["id"]}))["automation"]["last_run_id"] == runs[0]["id"]
    assert await host.automations.claim(item["id"]) is None


async def test_model_can_use_all_coding_tools_and_publish_file(host, monkeypatch):
    workspace = host.settings.workspace_dir
    commands = AsyncMock(return_value=ProcessResult(0, "checked", ""))
    monkeypatch.setattr(SandboxSupervisor, "run", commands)
    approve = AsyncMock(return_value=True)
    monkeypatch.setattr(host, "_request_approval", approve)
    command = "python -V"
    calls = [
        ("ls", {}),
        ("write", {"path": "sample.txt", "content": "before\nkept\n"}),
        ("read", {"path": "sample.txt", "limit": 1}),
        ("edit", {"path": "sample.txt", "edits": [{"oldText": "before", "newText": "after"}]}),
        ("grep", {"pattern": "after", "glob": "*.txt"}),
        ("find", {"pattern": "*.txt"}),
        ("exec_command", {"command": command, "timeout_seconds": 20}),
        ("tool_search", {"query": "publish_artifact"}),
    ]

    async def complete(model, messages, extra_tools, base_tools, **kwargs):
        visible = {tool["function"]["name"] for tool in base_tools + extra_tools}
        if messages[-1]["role"] == "user":
            assert {name for name, _ in calls} <= visible
            assert "publish_artifact" not in visible
            return ModelReply(None, None, [
                {"id": f"call-{index}", "name": name, "arguments": args}
                for index, (name, args) in enumerate(calls)
            ], {})
        if messages[-1]["name"] == "tool_search":
            assert "publish_artifact" in visible
            return ModelReply(None, None, [
                {"id": "publish", "name": "publish_artifact", "arguments": {"path": "sample.txt", "title": "Sample"}}
            ], {})
        assert json.loads(messages[-1]["content"])["artifact"]["kind"] == "file"
        return ModelReply("The file is ready.", None, [], {})

    monkeypatch.setattr(ModelClient, "complete", complete)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    result = await host.conversation_send({"conversation_id": cid, "content": "Run the workspace fixture"})
    assert result["run"]["status"] == "completed"
    assert (workspace / "sample.txt").read_text(encoding="utf-8") == "after\nkept\n"
    assert [call.args[2]["tool_name"] for call in approve.await_args_list if call.kwargs["default"] == "ask"] == [
        "write", "edit", "exec_command",
    ]
    assert commands.await_count == 1
    executed = commands.await_args
    assert executed.args == (("cmd.exe", ["/d", "/s", "/c", command]) if os.name == "nt" else ("/bin/sh", ["-c", command]))
    assert executed.kwargs == {"timeout": 20, "filesystem": "workspace", "network": "allowed"}
    trace = await host.trace_get({"run_id": result["run"]["id"]})
    results = [event["tool_result"] for event in trace["events"] if event["type"] == "tool_result"]
    assert all(tool["success"] for tool in results)
    assert [tool["tool_name"] for tool in results] == [name for name, _ in calls] + ["publish_artifact"]
    assert any("+after" in (item["data"].get("file_change", {}).get("diff") or "") for item in trace["evidence"])


async def test_legacy_permission_rules_keep_their_original_scope_and_arguments(host):
    rules = host.permission_rules
    rules.set_signing_key(b"x" * 32)
    project_id = host.default_project_id
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    run = await host._new_run(cid, "permission fixture", "normal")
    checks = [
        ("write_file", "write", {"path": "note.txt", "content": "expected"}, "allow"),
        ("shell", "exec_command", {"command": "python -V"}, "deny"),
        ("memory_create", "memory_propose", {"title": "Fact", "summary": "Summary", "content": "Value"}, "allow"),
    ]
    async with host.db.write_session() as session:
        for old, _, arguments, effect in checks:
            await rules.add(tool_name=old, effect=effect, scope="conversation", scope_id=cid,
                            arguments={**arguments, "tool_name": old}, description="legacy rule", session=session)
        await rules.add(tool_name="remember", effect="allow", scope="conversation", scope_id=cid,
                        arguments={"title": "Unapproved", "tool_name": "remember"}, description="different policy", session=session)
    for _, new, arguments, effect in checks:
        according_to = {"tool_name": new, "run_id": run["id"], "project_id": project_id}
        assert (await rules.evaluate(**according_to, conversation_id=cid, arguments={**arguments, "tool_name": new})).effect == effect
        assert (await rules.evaluate(**according_to, conversation_id="other", arguments={**arguments, "tool_name": new})).effect == "ask"
        assert (await rules.evaluate(**according_to, conversation_id=cid, arguments={**arguments, "tool_name": new, "extra": True})).effect == "ask"
    assert (await rules.evaluate(
        tool_name="memory_propose", conversation_id=cid, run_id=run["id"],
        project_id=project_id, arguments={"title": "Unapproved", "tool_name": "memory_propose"},
    )).effect == "ask"


async def test_hard_deny_and_scoped_deny_take_priority_over_mcp_allows(host):
    rules = host.permission_rules
    rules.set_signing_key(b"x" * 32)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    run = await host._new_run(cid, "MCP rule fixture", "normal")
    name = "mcp__fixture__read"
    arguments = {"tool_name": name, "path": "note.txt"}
    request = dict(tool_name=name, run_id=run["id"], project_id=run["project_id"],
                   conversation_id=cid, arguments=arguments)
    assert (await rules.evaluate(**request, default="allow")).effect == "allow"
    async with host.db.write_session() as session:
        await rules.add(tool_name=name, effect="allow", scope="run", scope_id=run["id"],
                        arguments=arguments, description="Run allow", session=session)
    assert (await rules.evaluate(**request, default="ask")).effect == "allow"
    assert (await rules.evaluate(**request, default="deny")).effect == "deny"
    async with host.db.write_session() as session:
        await rules.add(tool_name=name, effect="deny", scope="global", scope_id=run["project_id"],
                        arguments=arguments, description="Project deny", session=session)
    assert (await rules.evaluate(**request, default="allow")).effect == "deny"


@pytest.mark.parametrize("field,replacement", [
    ("effect", "allow"), ("scope", "global"), ("scope_id", "new-scope"),
    ("tool_name", "mcp__fixture__other"), ("id", "new-id"), ("created_at", "2099-01-01"), ("description", "Changed"),
])
async def test_permission_signature_rejects_changed_rule_metadata(host, field, replacement):
    rules = host.permission_rules
    rules.set_signing_key(b"x" * 32)
    name = "mcp__fixture__tool"
    arguments = {"arguments": {"path": "note.txt"}, "target": {"mcp_target": "fixture"}}
    effect = "deny" if field == "effect" else "allow"
    async with host.db.write_session() as session:
        rule = await rules.add(tool_name=name, effect=effect, scope="run", scope_id="original-scope",
                               arguments=arguments, description="fixture", session=session)
    request = {"tool_name": name, "conversation_id": None, "run_id": "original-scope",
               "project_id": "original-scope", "arguments": arguments}
    assert (await rules.evaluate(**request)).rule_id == rule["id"]
    async with host.db.write_transaction() as transaction:
        await transaction.exec_driver_sql(f"UPDATE permission_rules SET {field} = ? WHERE id = ?", (replacement, rule["id"]))
    if field == "scope_id":
        request["run_id"] = replacement
    if field == "tool_name":
        request["tool_name"] = replacement
    assert (await rules.evaluate(**request)).effect == "ask"


async def test_arguments_only_permission_match_requires_reapproval(host):
    rules = host.permission_rules
    secret = b"x" * 32
    rules.set_signing_key(secret)
    name = "mcp__fixture__tool"
    arguments = {"tool_name": name, "path": "note.txt"}
    old_hmac = hmac.new(secret, json.dumps(arguments, sort_keys=True, separators=(",", ":")).encode(),
                        hashlib.sha256).hexdigest()
    async with host.db.write_session() as session:
        rule = await rules.add(tool_name=name, effect="deny", scope="run", scope_id="old-run",
                               arguments=arguments, description="old fixture", session=session)
    async with host.db.write_transaction() as transaction:
        await transaction.exec_driver_sql(
            "UPDATE permission_rules SET effect = ?, matcher_json = ? WHERE id = ?",
            ("allow", json.dumps({"version": 2, "arguments_hmac": old_hmac}), rule["id"]),
        )
    request = {"tool_name": name, "conversation_id": None, "run_id": "old-run", "arguments": arguments, "default": "allow"}
    assert (await rules.evaluate(**request)).effect == "ask"
    assert (await rules.evaluate(**{**request, "arguments": {**arguments, "path": "other.txt"}})).effect == "allow"


async def test_core_approval_and_quarantine_commit_in_order(host, monkeypatch):
    memory = host.knowledge.memory_for_project(host.default_project_id)
    candidate = await memory.create(title="Fact", summary="Summary", content="Original value", core_key="Fact")
    checks = dict.fromkeys(("relevance", "source", "applicability", "sensitive_information", "prompt_injection"), True)
    save = host.db.set_json
    paused = asyncio.Event()
    resume = asyncio.Event()

    async def pause_projection(key, value, session=None):
        if key.startswith("core_memory_entries:") and value:
            paused.set()
            await resume.wait()
        await save(key, value, session)

    monkeypatch.setattr(host.db, "set_json", pause_projection)
    approve = asyncio.create_task(memory.approve(candidate["id"], reviewer="tester", checks=checks))
    quarantine = None
    try:
        await asyncio.wait_for(paused.wait(), 5)
        assert (await memory.get(candidate["id"], touch=False))["status"] == "candidate"
        assert await memory.render_core() == ""
        quarantine = asyncio.create_task(memory.quarantine(candidate["id"], "Out of date"))
    finally:
        resume.set()
        await asyncio.gather(approve, *([quarantine] if quarantine else []))
    assert (await memory.get(candidate["id"], touch=False))["status"] == "quarantined"
    assert await memory.render_core() == ""


async def test_core_entry_is_removed_only_for_its_source_memory(host, monkeypatch):
    memory = host.knowledge.memory_for_project(host.default_project_id)
    checks = dict.fromkeys(("relevance", "source", "applicability", "sensitive_information", "prompt_injection"), True)
    old = await memory.create(title="Fact", summary="", content="Old value", core_key="Same Key")
    current = await memory.create(title="Fact", summary="", content="Current value", core_key="same_key")
    await memory.approve(old["id"], reviewer="tester", checks=checks)
    await memory.approve(current["id"], reviewer="tester", checks=checks)
    await memory.archive(old["id"])
    assert await memory.core_entries() == {"same_key": "Current value"}
    revision = await memory.create(title="Fact", summary="", content="Reviewed revision",
                                   core_key="revised_key", supersedes_id=current["id"])
    await memory.approve(revision["id"], reviewer="tester", checks=checks)
    assert await memory.core_entries() == {"revised_key": "Reviewed revision"}

    new = await memory.create(title="Other", summary="", content="New value", core_key="other")
    core_key = f"core_memory_entries:{host.default_project_id}"
    entries = await host.db.get_json(core_key)
    await host.db.set_json(core_key, {**entries, "other": {"value": "New value"}, "standalone": "Existing preference"})
    monkeypatch.setattr(host.db, "set_json", AsyncMock(side_effect=OSError("Core write failed")))
    with pytest.raises(OSError, match="Core write failed"):
        await memory.approve(new["id"], reviewer="tester", checks=checks)
    assert (await memory.get(new["id"], touch=False))["status"] == "candidate"
    assert await memory.core_entries() == {"revised_key": "Reviewed revision", "standalone": "Existing preference"}


async def test_memory_propose_uses_tool_approval_and_candidate_review(host, monkeypatch):
    decisions = iter([False, True])
    monkeypatch.setattr(host, "_request_approval", AsyncMock(
        side_effect=lambda *args, **kwargs: kwargs.get("default") == "allow" or next(decisions),
    ))
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    step = 0

    async def complete(model, messages, extra_tools, base_tools, **kwargs):
        nonlocal step
        step += 1
        if step == 1:
            return ModelReply(None, None, [{"id": "search", "name": "tool_search", "arguments": {"query": "memory_propose"}}], {})
        if step in {2, 3}:
            return ModelReply(None, None, [{"id": f"propose-{step}", "name": "memory_propose", "arguments": {
                "title": "Reports", "summary": "Use concise release notes", "content": "Release notes are brief.",
            }}], {})
        return ModelReply("Proposed for review.", None, [], {})

    monkeypatch.setattr(ModelClient, "complete", complete)
    result = await host.conversation_send({"conversation_id": cid, "content": "Save a project preference"})
    run_id = result["run"]["id"]
    trace = await host.trace_get({"run_id": run_id})
    proposals = [event["tool_result"] for event in trace["events"] if (event.get("tool_result") or {}).get("tool_name") == "memory_propose"]
    assert [item["success"] for item in proposals] == [False, True]
    memories = (await host.knowledge.memory_list({}))["candidates"]
    assert len(memories) == 1 and memories[0]["source_ref"] == run_id and memories[0]["source_type"] == "run"
    assert (await host.knowledge.memory_list({}))["active"] == []
    keys = ("relevance", "source", "applicability", "sensitive_information", "prompt_injection")
    reviewed = await host.knowledge.memory_approve({"memory_id": memories[0]["id"], "checks": dict.fromkeys(keys, True)})
    assert reviewed["memory"]["status"] == "active"


async def test_cancelled_run_recovers_after_completed_write_without_replaying_it(host, monkeypatch):
    approve = AsyncMock(return_value=True)
    monkeypatch.setattr(host, "_request_approval", approve)
    waiting = asyncio.Event()

    async def complete(model, messages, *args, **kwargs):
        if messages[-1]["role"] == "tool":
            waiting.set()
            await asyncio.Future()
        return ModelReply(None, None, [{
            "id": "write-1", "name": "write", "arguments": {"path": "note.txt", "content": "once"},
        }], {})

    monkeypatch.setattr(ModelClient, "complete", complete)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    request = asyncio.create_task(host.conversation_send({"conversation_id": cid, "content": "write a note"}))
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        run = (await host.run_list({"conversation_id": cid}))["runs"][0]
        assert run["status"] == "running"
        assert (await host.run_cancel({"run_id": run["id"]}))["run"]["status"] == "cancelled"
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        if not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)

    trace = await host.trace_get({"run_id": run["id"]})
    assert trace["events"][-1]["type"] == "agent_cancelled"
    assert trace["recovery"]["available"]

    async def recover(model, messages, *args, **kwargs):
        assert messages[-1]["role"] == "tool" and messages[-1]["tool_call_id"] == "write-1"
        assert "note.txt" in messages[-1]["content"]
        return ModelReply("Note ready.", None, [], {})

    monkeypatch.setattr(ModelClient, "complete", recover)
    resumed = (await host.run_recover({"run_id": run["id"]}))["run"]
    assert resumed["id"] != run["id"] and resumed["status"] == "completed"
    assert (host.settings.workspace_dir / "note.txt").read_text() == "once"
    approve.assert_awaited_once()
    resumed_trace = await host.trace_get({"run_id": resumed["id"]})
    assert all(event["type"] != "tool_call" for event in resumed_trace["events"])
    assert [event["type"] for event in resumed_trace["events"] if event["type"].startswith("agent_")] == [
        "agent_started", "agent_completed",
    ]


@pytest.mark.parametrize("failure", ["evidence", "checkpoint"])
async def test_write_result_fault_preserves_safe_recovery_boundary(host, monkeypatch, failure, caplog):
    approve = AsyncMock(return_value=True)
    monkeypatch.setattr(host, "_request_approval", approve)
    write = ModelReply(None, None, [{"id": "write", "name": "write", "arguments": {
        "path": "note.txt", "content": "once",
    }}], {})
    model = AsyncMock(side_effect=[write, ModelReply("Done.", None, [], {})])
    monkeypatch.setattr(ModelClient, "complete", model)
    if failure == "evidence":
        monkeypatch.setattr(host.evidence.repository, "save", AsyncMock(side_effect=OSError("evidence write failed")))
    else:
        save = host.checkpoint_repository.save

        failed_checkpoint = False
        async def fail_tool_checkpoint(run_id, step, state, transaction=None):
            nonlocal failed_checkpoint
            if not failed_checkpoint and "guard_step" not in state and state["model_messages"][-1]["role"] == "tool":
                failed_checkpoint = True
                raise OSError("checkpoint write failed")
            return await save(run_id, step, state, transaction)

        monkeypatch.setattr(host.checkpoint_repository, "save", fail_tool_checkpoint)

    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    request = {"conversation_id": cid, "content": "Save a note"}
    if failure == "evidence":
        assert (await host.conversation_send(request))["run"]["status"] == "completed"
        assert "Could not save tool Evidence" in caplog.text
        assert model.await_count == 2
    else:
        with pytest.raises(RpcFault, match="Agent run failed"):
            await host.conversation_send(request)
        assert model.await_count == 1

    assert (host.settings.workspace_dir / "note.txt").read_text() == "once"
    approve.assert_awaited_once()
    run, = (await host.run_list({"conversation_id": cid}))["runs"]
    trace = await host.trace_get({"run_id": run["id"]})
    assert trace["evidence"] == []
    results = [event for event in trace["events"] if event["type"] == "tool_result"]
    if failure == "evidence":
        assert results[0]["tool_result"]["success"] is True
    else:
        assert results == []
        assert trace["recovery"]["available"]
        recovered = await host.run_recover({"run_id": run["id"]})
        assert recovered["run"]["status"] == "completed"
        assert (host.settings.workspace_dir / "note.txt").read_text() == "once"
        recovered_trace = await host.trace_get({"run_id": recovered["run"]["id"]})
        assert all(event["type"] != "tool_call" for event in recovered_trace["events"])


async def test_recovery_reconciles_file_write_when_journal_finish_was_lost(host, monkeypatch):
    monkeypatch.setattr(host, "_request_approval", AsyncMock(return_value=True))
    original_execute = ToolExecutor.execute

    async def simulated_write(self, run_id, name, arguments, call_id, *, mode="normal", dispatch_child=None,
                              recovery_intent=None):
        if name == "read":
            return "existing file contents"
        if name != "write":
            return await original_execute(
                self, run_id, name, arguments, call_id, mode=mode, dispatch_child=dispatch_child,
                recovery_intent=recovery_intent,
            )
        target = self.sandbox.workspace / arguments["path"]
        payload = arguments["content"].encode("utf-8")
        before_hash = hashlib.sha256(target.read_bytes()).hexdigest() if target.exists() else None
        result_text = f"Wrote {len(payload)} bytes to {target.name}"
        assert recovery_intent is not None
        await recovery_intent({
            "kind": "workspace_file", "operation": "write", "path": arguments["path"],
            "before_sha256": before_hash, "after_sha256": hashlib.sha256(payload).hexdigest(),
            "result_text": result_text,
        })
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return result_text

    monkeypatch.setattr(ToolExecutor, "execute", simulated_write)
    original_finish = host.tool_executions.finish

    async def lose_success_record(run_id, step, call_id, status, **kwargs):
        if status == "succeeded" and call_id == "write-crash":
            raise OSError("simulated crash before success record")
        await original_finish(run_id, step, call_id, status, **kwargs)

    monkeypatch.setattr(host.tool_executions, "finish", lose_success_record)
    monkeypatch.setattr(ModelClient, "complete", AsyncMock(return_value=ModelReply(None, None, [
        {"id": "read-before-write", "name": "read", "arguments": {"path": "existing.txt"}},
        {"id": "write-crash", "name": "write", "arguments": {"path": "recovered.txt", "content": "written once"}},
    ], {})))
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    with pytest.raises(RpcFault, match="Agent run failed"):
        await host.conversation_send({"conversation_id": cid, "content": "Write a file"})

    run, = (await host.run_list({"conversation_id": cid}))["runs"]
    target = host.settings.workspace_dir / "recovered.txt"
    assert target.read_text(encoding="utf-8") == "written once"
    async with host.db.engine.connect() as connection:
        row = (await connection.exec_driver_sql(
            "SELECT status, recovery_json, result_json FROM tool_executions WHERE run_id=? AND call_id='write-crash'", (run["id"],),
        )).one()
        assert row.status == "started" and row.recovery_json and row.result_json is None

    trace = await host.trace_get({"run_id": run["id"]})
    assert trace["recovery"]["available"]
    checkpoint = await host.checkpoint_repository.get(run["id"])
    read_message = next(item for item in checkpoint["state"]["model_messages"]
                        if item.get("tool_call_id") == "read-before-write")
    assert "Repeat the read" in read_message["content"]
    assert checkpoint["state"]["model_messages"][-1]["tool_call_id"] == "write-crash"
    assert "Wrote" in checkpoint["state"]["model_messages"][-1]["content"]
    async with host.db.engine.connect() as connection:
        row = (await connection.exec_driver_sql(
            "SELECT status, reconciled_at, result_json FROM tool_executions WHERE run_id=? AND call_id='write-crash'", (run["id"],),
        )).one()
        assert row.status == "succeeded" and row.reconciled_at and row.result_json

    monkeypatch.setattr(ModelClient, "complete", AsyncMock(return_value=ModelReply("Recovered.", None, [], {})))
    recovered = await host.run_recover({"run_id": run["id"]})
    assert recovered["run"]["status"] == "completed"
    assert target.read_text(encoding="utf-8") == "written once"
    replay = await host.trace_get({"run_id": recovered["run"]["id"]})
    assert all(event["type"] != "tool_call" for event in replay["events"])


async def test_recovery_retries_file_write_when_preimage_is_unchanged(host, monkeypatch):
    monkeypatch.setattr(host, "_request_approval", AsyncMock(return_value=True))
    original_execute = ToolExecutor.execute
    attempts = 0

    async def simulated_write(self, run_id, name, arguments, call_id, *, mode="normal", dispatch_child=None,
                              recovery_intent=None):
        nonlocal attempts
        if name != "write":
            return await original_execute(
                self, run_id, name, arguments, call_id, mode=mode, dispatch_child=dispatch_child,
                recovery_intent=recovery_intent,
            )
        attempts += 1
        target = self.sandbox.workspace / arguments["path"]
        payload = arguments["content"].encode("utf-8")
        before_hash = hashlib.sha256(target.read_bytes()).hexdigest() if target.exists() else None
        result_text = f"Wrote {len(payload)} bytes to {target.name}"
        assert recovery_intent is not None
        await recovery_intent({
            "kind": "workspace_file", "operation": "write", "path": arguments["path"],
            "before_sha256": before_hash, "after_sha256": hashlib.sha256(payload).hexdigest(),
            "result_text": result_text,
        })
        if attempts == 1:
            raise RuntimeError("simulated interruption before file replacement")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return result_text

    monkeypatch.setattr(ToolExecutor, "execute", simulated_write)
    original_finish = host.tool_executions.finish
    failed_once = False

    async def lose_first_failure_record(run_id, step, call_id, status, **kwargs):
        nonlocal failed_once
        if status == "failed" and not failed_once:
            failed_once = True
            raise OSError("simulated crash before failure record")
        await original_finish(run_id, step, call_id, status, **kwargs)

    monkeypatch.setattr(host.tool_executions, "finish", lose_first_failure_record)
    monkeypatch.setattr(ModelClient, "complete", AsyncMock(side_effect=[
        ModelReply(None, None, [{
            "id": "write-first", "name": "write", "arguments": {"path": "retry.txt", "content": "retry safely"},
        }], {}),
        ModelReply(None, None, [{
            "id": "write-second", "name": "write", "arguments": {"path": "retry.txt", "content": "retry safely"},
        }], {}),
        ModelReply("Recovered.", None, [], {}),
    ]))
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    with pytest.raises(RpcFault, match="Agent run failed"):
        await host.conversation_send({"conversation_id": cid, "content": "Write a file"})

    run, = (await host.run_list({"conversation_id": cid}))["runs"]
    target = host.settings.workspace_dir / "retry.txt"
    assert not target.exists()
    trace = await host.trace_get({"run_id": run["id"]})
    assert trace["recovery"]["available"]
    checkpoint = await host.checkpoint_repository.get(run["id"])
    assert "safe to retry" in checkpoint["state"]["model_messages"][-1]["content"]

    recovered = await host.run_recover({"run_id": run["id"]})
    assert recovered["run"]["status"] == "completed"
    assert attempts == 2
    assert target.read_text(encoding="utf-8") == "retry safely"


async def test_shell_timeout_blocks_identical_retry_and_recovery_after_checkpoint(host, monkeypatch):
    monkeypatch.setattr(host, "_request_approval", AsyncMock(return_value=True))
    shell = AsyncMock(side_effect=SandboxTimeout("Process timed out"))
    monkeypatch.setattr(SandboxSupervisor, "run", shell)
    arguments = {"command": "fixture command", "timeout_seconds": 1}
    model = AsyncMock(side_effect=[
        ModelReply(None, None, [{"id": call_id, "name": "exec_command", "arguments": arguments}], {})
        for call_id in ("shell", "retry")
    ] + [RuntimeError("model fixture stopped")])
    monkeypatch.setattr(ModelClient, "complete", model)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    with pytest.raises(RpcFault, match="Agent run failed"):
        await host.conversation_send({"conversation_id": cid, "content": "Run the command"})

    shell.assert_awaited_once()
    run, = (await host.run_list({"conversation_id": cid}))["runs"]
    checkpoint = (await host.checkpoint_repository.get(run["id"]))["state"]
    assert not await host.tool_executions.crossed_checkpoint(run["id"], checkpoint["next_step"])
    trace = await host.trace_get({"run_id": run["id"]})
    timed_out, blocked = [event["tool_result"] for event in trace["events"] if event["type"] == "tool_result"]
    assert timed_out["outcome"] == "uncertain"
    assert "an identical call has an unresolved outcome" in blocked["error"]
    with pytest.raises(RpcFault, match="may have changed external state"):
        await host.run_recover({"run_id": run["id"]})
    shell.assert_awaited_once()


@pytest.mark.parametrize("pending_tool", ["read", "write"])
async def test_interrupted_batch_only_checkpoints_workspace_reads(host, monkeypatch, pending_tool):
    (host.settings.workspace_dir / "first.txt").write_text("confirmed fixture", encoding="utf-8")
    waiting = asyncio.Event()
    original = ToolExecutor.execute

    async def execute(self, run_id, name, arguments, call_id, **kwargs):
        if call_id == "pending-read":
            waiting.set()
            await asyncio.Future()
        return await original(self, run_id, name, arguments, call_id, **kwargs)

    monkeypatch.setattr(ToolExecutor, "execute", execute)
    monkeypatch.setattr(ModelClient, "complete", AsyncMock(return_value=ModelReply(None, None, [
        {"id": "completed-read", "name": "read", "arguments": {"path": "first.txt"}},
        {"id": "missing-read", "name": "read", "arguments": {"path": "missing.txt"}},
        {"id": "pending-read", "name": pending_tool, "arguments": (
            {"path": "second.txt", "content": "must not be written"} if pending_tool == "write"
            else {"path": "second.txt"}
        )},
    ], {"input_tokens": 50})))
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    request = asyncio.create_task(host.conversation_send({"conversation_id": cid, "content": "Read both files"}))
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        run = (await host.run_list({"conversation_id": cid}))["runs"][0]
        # Parallel reads can start before earlier results commit; cancel after the ordered prefix is durable.
        async with asyncio.timeout(5):
            while True:
                trace = await host.trace_get({"run_id": run["id"]})
                if {item["tool_call_id"] for item in trace["evidence"]} >= {"completed-read", "missing-read"}:
                    break
                await asyncio.sleep(0.01)
        await host.run_cancel({"run_id": run["id"]})
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        if not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)

    original_trace = await host.trace_get({"run_id": run["id"]})
    recovery = original_trace["recovery"]
    assert {item["tool_call_id"] for item in original_trace["evidence"]} == {"completed-read", "missing-read"}
    async with host.db.engine.connect() as connection:
        journal = await connection.exec_driver_sql(
            "SELECT call_id, status FROM tool_executions WHERE run_id=? ORDER BY call_id", (run["id"],),
        )
        assert journal.all() == [
            ("completed-read", "succeeded"), ("missing-read", "failed"), ("pending-read", "uncertain"),
        ]
    if pending_tool == "write":
        assert not recovery["available"]
        assert "crossed the last checkpoint" in recovery["reason"]
        assert not (host.settings.workspace_dir / "second.txt").exists()
        return
    assert recovery["available"]

    async def recover(model, messages, *args, **kwargs):
        assistant, completed, missing, pending = messages[-4:]
        assert [call["id"] for call in assistant["tool_calls"]] == ["completed-read", "missing-read", "pending-read"]
        assert "confirmed fixture" in completed["content"]
        assert "missing.txt" in missing["content"] and "no recorded result" not in missing["content"]
        assert "no recorded result" in pending["content"]
        return ModelReply("Only the first file was verified.", None, [], {})

    monkeypatch.setattr(ModelClient, "complete", recover)
    resumed = await host.run_recover({"run_id": run["id"]})
    assert resumed["run"]["status"] == "completed"
    trace = await host.trace_get({"run_id": resumed["run"]["id"]})
    assert not any(event["type"] == "tool_call" for event in trace["events"])
    inherited = next(event for event in trace["events"] if event["type"] == "run_recovered")
    assert inherited["inherited_usage"]["input_tokens"] == 50


@pytest.mark.skipif(os.name == "nt", reason="Fake desktop launcher is a POSIX shell script; covered on Ubuntu")
@pytest.mark.parametrize("host", [True], indirect=True, ids=["desktop-enabled"])
async def test_agent_round_trips_desktop_mcp_results_and_errors(host, tmp_path, monkeypatch):
    png_base64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jVn0AAAAASUVORK5CYII="
    preferences = await host.preferences.model_settings_update({
        "default_provider": "openai",
        "providers": [{"provider": "openai", "model": "vision-fixture", "base_url": "https://api.openai.com/v1",
                       "context_window": 32_000}],
    })
    assert next(item for item in preferences["providers"] if item["provider"] == "openai")["context_window"] == 32_000
    script = tmp_path / "fake_desktop.py"
    script.write_text("""
import json
import os
import sys

args = sys.argv[1:]
if args != ["mcp"]:
    if args in (["skills", "get", "desktop"], ["skills", "get", "platform"]):
        data = {"content": f"# Fixture agent-desktop {args[-1]} skill"}
    else:
        assert args in (["session", "start", "--name", "noverin", "--no-trace"], ["session", "end", "fixture-session"])
        data = {"session_id": "fixture-session"}
    print(json.dumps({"ok": True, "data": data}))
    sys.exit()

assert os.environ["AGENT_DESKTOP_SESSION"] == "fixture-session"
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    result = {}
    if request["method"] == "initialize":
        result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "fixture", "version": "1"}}
    elif request["method"] == "tools/list":
        result = {"tools": [
            {"name": "desktop_snapshot", "inputSchema": {
                "type": "object", "properties": {"app": {"type": "string"}}, "required": ["app"],
            }},
            {"name": "desktop_screenshot", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "desktop_click", "inputSchema": {
                "type": "object", "properties": {"ref_id": {"type": "string"}}, "required": ["ref_id"],
            }},
            {"name": "desktop_skills_get", "inputSchema": {
                "type": "object", "properties": {"name": {"type": "string"}, "reference": {"type": "string"}},
                "required": ["name"],
            }},
        ]}
    elif request["method"] == "tools/call":
        params = request["params"]
        if params["name"] == "desktop_snapshot":
            assert params["arguments"] == {"app": "Fixture"}
            result = {"structuredContent": {"ok": True, "data": {
                "app": "Fixture", "snapshot_id": "s1", "tree": {"role": "window", "ref_id": "@s1:e1"},
            }}}
        elif params["name"] == "desktop_skills_get":
            assert params["arguments"] == {"name": "desktop", "reference": "workflows"}
            result = {"structuredContent": {"ok": True, "data": {"content": "# Fixture reference"}}}
        elif params["name"] == "desktop_screenshot":
            result = {"content": [{"type": "image", "mimeType": "image/png", "data": "FIXTURE_PNG_DATA"}]}
        else:
            assert params == {"name": "desktop_click", "arguments": {"ref_id": "@s1:e1"}}
            result = {"isError": True, "structuredContent": {"ok": False, "error": {
                "code": "STALE_REF", "disposition": {"delivery": "not_delivered", "retry": "safe"},
            }}}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
""".replace("FIXTURE_PNG_DATA", png_base64), encoding="utf-8")
    launcher = tmp_path / "agent-desktop"
    launcher.write_text(f'#!/bin/sh\nexec {shlex.join([sys.executable, str(script)])} "$@"\n', encoding="utf-8")
    launcher.chmod(0o700)
    monkeypatch.setenv("NOVERIN_AGENT_DESKTOP_BIN", str(launcher))
    await host.computer.start()
    approve = AsyncMock(return_value=True)
    monkeypatch.setattr(host, "_request_approval", approve)
    load_skill = AsyncMock(wraps=host.computer.load_skill)
    monkeypatch.setattr(host.computer, "load_skill", load_skill)
    snapshot, click, skill_get, screenshot = (
        DESKTOP_PREFIX + name for name in ("desktop_snapshot", "desktop_click", "desktop_skills_get", "desktop_screenshot")
    )

    async def complete(model, messages, extra_tools, base_tools, **kwargs):
        visible = {tool["function"]["name"] for tool in extra_tools + base_tools}
        previous = messages[-1].get("name")
        skill_messages = [
            item["content"] for item in messages
            if item["role"] == "system" and "# Fixture agent-desktop desktop skill" in item["content"]
        ]
        assert "# Fixture agent-desktop" not in messages[0]["content"]
        if isinstance(messages[-1]["content"], list):
            assert messages[-2]["name"] == screenshot
            assert messages[-1]["content"][1]["image_url"]["url"] == f"data:image/png;base64,{png_base64}"
            return ModelReply("The observation was refreshed.", None, [], {})
        if previous is None:
            assert not {snapshot, click, skill_get} & visible
            assert not skill_messages
            load_skill.assert_not_awaited()
            return ModelReply(None, None, [
                {"id": "search", "name": "tool_search", "arguments": {"query": "computer"}},
                {"id": "early-desktop", "name": snapshot, "arguments": {"app": "Premature"}},
            ], {})
        assert len(skill_messages) == 1 and "# Fixture agent-desktop platform skill" in skill_messages[0]
        if messages[-1].get("tool_call_id") == "early-desktop":
            assert {snapshot, click, skill_get} <= visible
            assert "next step" in messages[-1]["content"]
            name, args = skill_get, {"name": "desktop", "reference": "workflows"}
        elif previous == skill_get:
            assert "# Fixture reference" in messages[-1]["content"]
            name, args = snapshot, {"app": "Fixture"}
        elif messages[-1].get("tool_call_id") == "after-failure":
            failed, skipped, observed = messages[-3:]
            assert failed["content"].startswith("MCP tool reported an error: STALE_REF\n")
            assert skipped["tool_call_id"] == "blocked-click" and "Not executed" in skipped["content"]
            assert json.loads(observed["content"])["structuredContent"]["data"]["snapshot_id"] == "s1"
            name, args = screenshot, {}
        elif previous == snapshot:
            reference = next(item for item in messages if item.get("name") == skill_get)
            assert reference["content"] == "[Official desktop reference was already provided.]"
            assert json.loads(messages[-1]["content"])["structuredContent"]["data"]["snapshot_id"] == "s1"
            return ModelReply(None, None, [
                {"id": click, "name": click, "arguments": {"ref_id": "@s1:e1"}},
                {"id": "blocked-click", "name": click, "arguments": {"ref_id": "@s1:e2"}},
                {"id": "after-failure", "name": snapshot, "arguments": {"app": "Fixture"}},
            ], {})
        else:
            raise AssertionError(f"Unexpected previous tool: {previous}")
        return ModelReply(None, None, [{"id": name, "name": name, "arguments": args}], {})

    monkeypatch.setattr(ModelClient, "complete", complete)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    result = await host.conversation_send({"conversation_id": cid, "content": "Inspect the fixture desktop"})
    run = result["run"]
    assert run["status"] == "completed"
    load_skill.assert_awaited_once()
    prompts = [call for call in approve.await_args_list if call.kwargs.get("default") != "allow"]
    assert [call.args[2]["tool_name"] for call in prompts] == [snapshot, click, snapshot, screenshot]
    assert prompts[1].args[2] == {"tool_name": click, "ref_id": "@s1:e1"}
    trace = await host.trace_get({"run_id": run["id"], "include_model_requests": True})
    results = {event["tool_result"]["tool_name"]: event["tool_result"]
               for event in trace["events"] if event["type"] == "tool_result"}
    assert results[snapshot]["success"] and not results[click]["success"]
    assert "# Fixture reference" in results[skill_get]["output"]
    screenshot_ref = json.loads(results[screenshot]["output"])["screenshot_ref"]
    for saved in (trace, await host.checkpoint_repository.get(run["id"]),
                  await host.workspace.conversation_get({"conversation_id": cid})):
        assert screenshot_ref in json.dumps(saved)
        assert png_base64 not in json.dumps(saved)
    observation = await host.tool_services.computer_latest_observation({})
    assert observation["run_id"] == run["id"]
    assert observation["observation"]["session_id"] == "fixture-session"


async def test_code_mode_children_are_traced_but_not_model_messages(host, monkeypatch):
    (host.settings.workspace_dir / "a.txt").write_text("alpha", encoding="utf-8")
    (host.settings.workspace_dir / "b.txt").write_text("beta", encoding="utf-8")
    monkeypatch.setattr(host, "_request_approval", AsyncMock(return_value=True))
    code = (
        "results = [call_tool('read', {'path': p}) for p in ['a.txt', 'b.txt']]\n"
        "[r['success'] for r in results]"
    )
    complete = AsyncMock(side_effect=[
        ModelReply(None, None, [{"id": "search", "name": "tool_search",
                                "arguments": {"query": "execute_code"}}], {}),
        ModelReply(None, None, [{"id": "parent", "name": "execute_code", "arguments": {"code": code}}], {}),
        ModelReply("Done", None, [], {}),
    ])
    monkeypatch.setattr(ModelClient, "complete", complete)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    result = await host.conversation_send({"conversation_id": cid, "content": "Read both files"})
    assert result["run"]["status"] == "completed"
    trace = await host.trace_get({"run_id": result["run"]["id"]})
    results = [event["tool_result"] for event in trace["events"] if event["type"] == "tool_result"]
    assert [item["tool_name"] for item in results] == ["tool_search", "read", "read", "execute_code"]
    assert all(item["success"] for item in results)
    assert json.loads(results[-1]["output"])["result"] == [True, True]
    child_ids = {item["tool_call_id"] for item in results[1:3]}
    messages = complete.await_args.args[0]
    assert messages[-1]["tool_call_id"] == "parent"
    assert not any(message.get("tool_call_id") in child_ids for message in messages)
    assert child_ids <= {item["data"]["tool_call_id"] for item in trace["evidence"]
                         if "tool_call_id" in item["data"]}


async def test_independent_reads_overlap_and_results_keep_model_order(host, monkeypatch):
    entered = asyncio.Event()
    original = ToolExecutor.execute
    calls = [
        {"id": "read-a", "name": "read", "arguments": {"path": "a.txt"}},
        {"id": "read-b", "name": "read", "arguments": {"path": "b.txt"}},
    ]
    for name in ("a.txt", "b.txt"):
        (host.settings.workspace_dir / name).write_text(name, encoding="utf-8")

    async def execute(self, run_id, name, arguments, call_id, **kwargs):
        if call_id == "read-a":
            await asyncio.wait_for(entered.wait(), 5)
        elif call_id == "read-b":
            entered.set()
        return await original(self, run_id, name, arguments, call_id, **kwargs)

    async def complete(self, messages, *args, **kwargs):
        if not any(message.get("role") == "tool" for message in messages):
            return ModelReply(None, None, calls, {})
        results = [message for message in messages if message.get("role") == "tool"]
        assert [message["tool_call_id"] for message in results] == ["read-a", "read-b"]
        return ModelReply("Done", None, [], {})

    monkeypatch.setattr(ToolExecutor, "execute", execute)
    monkeypatch.setattr(ModelClient, "complete", complete)
    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    await host.conversation_send({"conversation_id": cid, "content": "Read both files"})
    run = (await host.run_list({"conversation_id": cid}))["runs"][0]
    assert run["status"] == "completed"
    trace = await host.trace_get({"run_id": run["id"]})
    results = [event["tool_result"] for event in trace["events"] if event["type"] == "tool_result"]
    assert [item["tool_call_id"] for item in results] == ["read-a", "read-b"]
    assert all(item["success"] for item in results)


async def test_durable_tool_invocation_idempotency(host, tmp_path):
    from noverin.harness.tools import ToolDispatcher
    from noverin.harness.tools.workspace_files import FileChange, FileWriteResult

    cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
    run = await host._new_run(cid, "test", "normal")
    run_id = run["id"]
    entered, release = asyncio.Event(), asyncio.Event()
    effects = tmp_path / "effects.txt"

    async def execute(*args, **kwargs):
        with effects.open("a", encoding="utf-8") as handle:
            handle.write("effect\n")
        entered.set()
        await release.wait()
        return FileWriteResult("written", FileChange("note.txt", None, True))

    runner = Mock()
    runner.execute = AsyncMock(side_effect=execute)
    definitions = {"write": {"parameters": {"type": "object"}}}
    repo = host.tool_executions

    def dispatcher():
        return ToolDispatcher(runner, repo.begin, repo.finish, claim=repo.claim)

    call = {"id": "write-once", "name": "write", "arguments": {"path": "note.txt", "content": "a"}}
    first = asyncio.create_task(dispatcher().dispatch(run_id, 1, call, "normal", definitions=definitions))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        duplicate = await dispatcher().dispatch(run_id, 1, call, "normal", definitions=definitions)
        assert not duplicate.success and duplicate.uncertain
        assert runner.execute.await_count == 1
    finally:
        release.set()
        original = await first
    replayed = await dispatcher().dispatch(run_id, 1, call, "normal", definitions=definitions)
    assert original.success and replayed == original
    assert runner.execute.await_count == 1
    changed = {**call, "arguments": {**call["arguments"], "content": "b"}}
    conflict = await dispatcher().dispatch(run_id, 1, changed, "normal", definitions=definitions)
    assert not conflict.success and "conflicts" in conflict.error
    assert runner.execute.await_count == 1
    distinct = {**call, "id": "write-twice"}
    assert (await dispatcher().dispatch(run_id, 1, distinct, "normal", definitions=definitions)).success
    assert runner.execute.await_count == 2
    assert effects.read_text(encoding="utf-8").splitlines() == ["effect", "effect"]

    uncertain = {**call, "id": "unknown"}
    await repo.claim(run_id, 1, uncertain, "normal")
    await repo.finish(run_id, 1, uncertain["id"], "uncertain")
    blocked = await dispatcher().dispatch(run_id, 1, uncertain, "normal", definitions=definitions)
    assert not blocked.success and blocked.uncertain
    assert runner.execute.await_count == 2
