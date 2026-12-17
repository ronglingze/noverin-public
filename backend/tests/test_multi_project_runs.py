import asyncio
import json
import sys
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from noverin.llm.types import ModelReply
from noverin.application import Application, RpcFault
from noverin.config import Settings
from noverin.harness.tools.names import model_tool_name
from noverin.llm.client import ModelClient
from noverin.application.secrets import SecretStore

MCP_FIXTURE = """
import json
import sys
from pathlib import Path

with Path("launches").open("a") as launches:
    launches.write("started\\n")

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    result = {}
    if request["method"] == "initialize":
        result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "fixture", "version": "1"}}
    elif request["method"] == "tools/list":
        result = {"tools": [{"name": "marker.read", "inputSchema": {"type": "object"}}]}
    elif request["method"] == "tools/call":
        assert request["params"]["name"] == "marker.read"
        result = {"content": [{"type": "text", "text": Path("marker.txt").read_text()}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""
CHECKS = dict.fromkeys(("relevance", "source", "applicability", "sensitive_information", "prompt_injection"), True)
MCP_MARKER = "mcp__fixture__marker.read"
MODEL_MARKER = model_tool_name(MCP_MARKER)


def test_concurrent_agent_runs_isolate_tools_and_knowledge(tmp_path, monkeypatch):
    async def check():
        monkeypatch.setattr(SecretStore, "permission_signing_key", lambda self: None)
        roots = [tmp_path / name for name in ("first", "second")]
        moved = tmp_path / "moved"
        for root in (*roots, moved):
            root.mkdir()
            (root / "marker.txt").write_text(root.name)
            (root / "server.py").write_text(MCP_FIXTURE)
        settings = replace(
            Settings(), workspace_dir=roots[0], data_dir=tmp_path / "data",
            user_skills_dir=tmp_path / "user-skills", computer_enabled=False,
        )
        app = Application(settings)
        monkeypatch.setattr(app.secrets, "get", lambda *args, **kwargs: "fixture-key")
        await app.db.initialize()
        await app.db.set_json("model_settings", {role: {"enabled": False} for role in (
            "reflection", "maintenance", "summary", "skill_learning",
        )})
        await app.extensions.mcp._save_mcp({"servers": [{
            "name": "fixture", "command": sys.executable, "args": ["server.py"], "cwd": ".",
            "permission": "human_approval", "sandbox": {"filesystem": "host", "network": "allowed"},
        }]})

        approved = []

        async def approve(*args, **kwargs):
            if args[2]["tool_name"].startswith("mcp__"):
                approved.append((args[2]["tool_name"], kwargs["permission_context"]))
            return True

        monkeypatch.setattr(app, "_request_approval", approve)
        await app.start()
        try:
            assert not (roots[0] / "launches").exists()
            first = app.default_project_id
            second = (await app.workspace.project_create({"name": "Second", "workspace": str(roots[1])}))["project"]["id"]
            await app.extensions.skill_install({"name": "shared", "instructions": "User fallback", "scope": "user"})
            entry_ids, chats = {}, {}
            for project_id, root in zip((first, second), roots, strict=True):
                chats[root.name] = (await app.workspace.conversation_create({"project_id": project_id}))["conversation"]["id"]
                await app.extensions.skill_install({"project_id": project_id, "name": "shared", "instructions": f"Skill {root.name}"})
                await app.knowledge.memory_propose({
                    "project_id": project_id, "title": root.name, "summary": "Summary", "content": root.name,
                    "source_ref": "fixture", "applicability": "project",
                })
                entry = (await app.knowledge.wiki_propose({
                    "project_id": project_id, "title": "Deployment", "summary": "Deployment verification",
                    "content": f"Wiki {root.name}。发布前应核对部署渠道。", "source_type": "file", "source_ref": str(root / "marker.txt"),
                    "applicability": "deployments",
                }))["entry"]
                assert entry["source_ref"] == "marker.txt"
                entry_ids[root.name] = entry["id"]
                await app.knowledge.wiki_approve({"project_id": project_id, "entry_id": entry["id"], "checks": CHECKS})

            wiki = await app._wiki_for_project(first)
            assert [entry["id"] for entry in await wiki.search("怎样核对部署渠道")] == [entry_ids["first"]]
            assert await wiki.search("办公室地址") == []

            arrivals = set()
            both_running = asyncio.Event()
            resume = asyncio.Event()

            async def complete(model, messages, extras, base, **kwargs):
                project_name = next(message["content"] for message in messages
                                    if message["role"] == "user" and message["content"] in {"first", "second"})
                outputs = {message["name"]: message["content"] for message in messages if message["role"] == "tool"}
                steps = (
                    ("tool_search", {"query": "wiki_search wiki_read skill_read memory_list fixture"}),
                    ("read", {"path": "marker.txt"}),
                    (MODEL_MARKER, {}),
                    ("wiki_search", {"query": "Deployment"}),
                    ("wiki_read", {"entry_id": entry_ids[project_name]}),
                    ("skill_read", {"name": "shared"}),
                    ("memory_list", {}),
                )
                if "tool_search" in outputs:
                    arrivals.add(project_name)
                    if len(arrivals) == 2:
                        both_running.set()
                    await resume.wait()
                usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
                for name, arguments in steps:
                    if name not in outputs:
                        assert name in {tool["function"]["name"] for tool in [*extras, *base]}
                        return ModelReply(None, None, [{"id": name, "name": name, "arguments": arguments}], usage)
                assert outputs["read"] == project_name
                assert json.loads(outputs[MODEL_MARKER])["content"][0]["text"] == project_name
                assert json.loads(outputs["tool_search"])["model_names"][MCP_MARKER] == MODEL_MARKER
                assert [entry["id"] for entry in json.loads(outputs["wiki_search"])["entries"]] == [entry_ids[project_name]]
                assert json.loads(outputs["wiki_read"])["entry"]["content"] == f"Wiki {project_name}。发布前应核对部署渠道。"
                assert f"Skill {project_name}" in json.loads(outputs["skill_read"])["content"]
                assert [entry["title"] for entry in json.loads(outputs["memory_list"])["memories"]] == []
                return ModelReply(project_name, None, [], usage)

            monkeypatch.setattr(ModelClient, "complete", complete)
            pending = [asyncio.create_task(app.conversation_send({"conversation_id": cid, "content": name}))
                       for name, cid in chats.items()]
            try:
                await asyncio.wait_for(both_running.wait(), 8)
                for project_id, root in zip((first, second), roots, strict=True):
                    assert (root / "launches").read_text().splitlines() == ["started"], {
                        name: (server.error, server.process.returncode if server.process else None)
                        for name, server in app.extensions.mcp.servers.items()
                    }
                    server, = (await app.extensions.extension_list({"project_id": project_id}))["mcp"]["servers"]
                    assert server["state"] == "running"
                    assert server["tool_names"] == ["marker.read"]
                with pytest.raises(RpcFault, match="active runs"):
                    await app.system_restart({})
                with pytest.raises(RpcFault, match="current run"):
                    await app.workspace.conversation_move({"conversation_id": chats["first"], "project_id": second})
                await app.workspace.project_update({"project_id": second, "workspace": str(moved)})
                with pytest.raises(RpcFault, match="active run"):
                    await app.workspace.project_create({"name": "Reuse", "workspace": str(roots[1])})
            finally:
                resume.set()
                results = await asyncio.gather(*pending)
            assert [result["content"] for result in results] == ["first", "second"]
            assert not app.extensions.mcp.running
            server, = (await app.extensions.extension_list({"project_id": first}))["mcp"]["servers"]
            assert server["state"] == "idle"
            assert server["tool_names"] == ["marker.read"] and server["last_call_at"]
            assert [name for name, _ in approved] == [MCP_MARKER, MCP_MARKER]
            assert {target["workspace"]["path"] for _, target in approved} == {str(root) for root in roots}

            for result in results:
                result_id = result["run"]["id"]
                trace = await app.trace_get({"run_id": result_id, "include_model_requests": True})
                assert [event["type"] for event in trace["events"] if event["type"].startswith("wiki_")] == ["wiki_search", "wiki_read"]
                tool_calls = [event["tool_call"]["name"] for event in trace["events"] if event["type"] == "tool_call"]
                assert MCP_MARKER in tool_calls and MODEL_MARKER not in tool_calls
                checkpoint = (await app.checkpoint_repository.get(result_id))["state"]
                assert MCP_MARKER in checkpoint["activated_tools"]
                assert any(message.get("name") == MCP_MARKER for message in checkpoint["model_messages"])

            await app.extensions.mcp.mcp_set_enabled({"name": "fixture", "enabled": False})
            assert await app.extensions.mcp.mcp_restart_required()
            await app.system_restart({})
            assert not await app.extensions.mcp.mcp_restart_required()
            assert (roots[0] / "launches").read_text().splitlines() == ["started"]
            await app.extensions.mcp.mcp_set_enabled({"name": "fixture", "enabled": True})
            await app.system_restart({})
            assert (roots[0] / "launches").read_text().splitlines() == ["started", "started"]
            server, = (await app.extensions.extension_list({"project_id": first}))["mcp"]["servers"]
            assert server["state"] == "idle" and server["tool_names"] == ["marker.read"]

            assert (await app.knowledge.wiki_get({"project_id": second, "entry_id": entry_ids["second"]}))["entry"]["status"] == "active"
            assert (await app.extensions.skill_history({"project_id": second, "name": "shared", "scope": "project"}))["versions"][0]["instructions"] == "Skill second"
            await app.extensions.skill_set_enabled({"project_id": first, "name": "shared", "scope": "project", "enabled": False})
            run_id = results[0]["run"]["id"]
            assert "User fallback" in (await app.tool_services.tool_call("skill_read", {"name": "shared"}, run_id=run_id, mode="normal"))["content"]
            await app.extensions.skill_delete({"project_id": first, "name": "shared", "scope": "project"})
            assert not (roots[0] / ".noverin/skills/shared").exists()
            assert (roots[1] / ".noverin/skills/shared/SKILL.md").is_file()
            package = tmp_path / "import"
            package.mkdir()
            document = package / "SKILL.md"
            document.write_text("---\nname: imported\n---\n\nFirst version")
            (package / "resource.txt").write_text("resource")
            preview = (await app.extensions.extension_import_preview({"project_id": first, "input": str(package)}))["plan"]
            payload = {"project_id": first, "input": str(package), "fingerprint": preview["fingerprint"], "confirmed": True}
            with pytest.raises(RpcFault, match="changed"):
                await app.extensions.extension_import_apply({**payload, "project_id": second})
            await app.extensions.extension_import_apply(payload)
            installed = roots[0] / ".noverin/skills/imported"
            assert (installed / "resource.txt").read_text() == "resource"
            document.write_text("---\nname: imported\n---\n\nSecond version")
            (package / "invalid-link").symlink_to(roots[1] / "marker.txt")
            with pytest.raises(RpcFault, match="symlinks"):
                await app.extensions.extension_import_apply(payload)
            assert "First version" in (installed / "SKILL.md").read_text()
            (package / "invalid-link").unlink()
            await app.extensions.extension_import_apply(payload)
            history = {"project_id": first, "name": "imported", "scope": "project"}
            assert [version["version"] for version in (await app.extensions.skill_history(history))["versions"]] == [2, 1]
            await app.extensions.skill_restore({**history, "version": 1})
            assert "First version" in (installed / "SKILL.md").read_text()
            task = await app.task_service.create(title="Release", goal="Verify release", conversation_id=chats["first"], run_id=run_id)
            moved_chat = (await app.workspace.conversation_move({"conversation_id": chats["first"], "project_id": second}))["conversation"]
            assert moved_chat["id"] == chats["first"] and moved_chat["project_id"] == second
            assert (await app.workspace.conversation_get({"conversation_id": chats["first"]}))["messages"]
            assert (await app.run_get({"run_id": run_id}))["run"]["project_id"] == first
            assert (await app.tasks.task_list({"project_id": second, "conversation_id": chats["first"]}))["tasks"] == []
            assert (await app.tasks.task_list({"project_id": first}))["tasks"][0]["id"] == task["id"]
            assert (await app._new_run(chats["first"], "next run", "normal"))["project_id"] == second
        finally:
            await app.close()

    asyncio.run(check())


async def test_mcp_alias_survives_interruption_and_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(SecretStore, "permission_signing_key", lambda self: None)
    app = Application(replace(
        Settings(), workspace_dir=tmp_path / "work", data_dir=tmp_path / "data",
        user_skills_dir=tmp_path / "skills", computer_enabled=False,
    ))
    work = app.settings.workspace_dir
    (work / "server.py").write_text(MCP_FIXTURE)
    (work / "marker.txt").write_text("durable fixture")
    await app.db.initialize()
    await app.extensions.mcp._save_mcp({"servers": [{
        "name": "fixture", "command": sys.executable, "args": ["server.py"],
        "sandbox": {"filesystem": "host", "network": "allowed"},
    }]})
    approve = AsyncMock(return_value=True)
    monkeypatch.setattr(app, "_request_approval", approve)
    monkeypatch.setattr(app, "_role_model_config", AsyncMock(return_value=None))
    await app.start()
    waiting = asyncio.Event()
    calls = 0

    async def complete(model, messages, extra, base, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelReply(None, None, [{"name": "tool_search", "id": "search", "arguments": {"query": "marker.read"}}], {})
        assert MODEL_MARKER in [tool["function"]["name"] for tool in extra]
        if calls == 2:
            return ModelReply(None, None, [{"name": MODEL_MARKER, "id": "invoke", "arguments": {}}], {})
        assistant, result = messages[-2:]
        assert assistant["tool_calls"][0]["function"]["name"] == result["name"] == MODEL_MARKER
        assert "durable fixture" in result["content"]
        if calls == 3:
            waiting.set()
            await asyncio.Future()
        return ModelReply("Resumed from the existing result.", None, [], {})

    monkeypatch.setattr(ModelClient, "complete", complete)
    task = None
    try:
        cid = (await app.workspace.conversation_create({}))["conversation"]["id"]
        task = asyncio.create_task(app.conversation_send({"conversation_id": cid, "content": "Read the fixture"}))
        await asyncio.wait_for(waiting.wait(), 5)
        original, = (await app.run_list({"conversation_id": cid}))["runs"]
        await app.run_interrupt({"run_id": original["id"]})
        with pytest.raises(asyncio.CancelledError):
            await task
        recovered = await app.run_recover({"run_id": original["id"]})
        assert recovered["run"]["status"] == "completed"
        assert [item.args[2]["tool_name"] for item in approve.await_args_list].count(MCP_MARKER) == 1
    finally:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await app.close()
