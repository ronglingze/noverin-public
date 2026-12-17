import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from noverin.llm.types import ModelReply
from noverin.application import Application, RpcFault
from noverin.config import Settings
from noverin.harness.context.messages import build_model_history
from noverin.harness.state.checkpoint import restore_state
from noverin.llm.client import ModelClient
from noverin.application.secrets import SecretStore

CHECKS = dict.fromkeys(("relevance", "source", "applicability", "sensitive_information", "prompt_injection"), True)


def test_legacy_memory_listing_is_hidden_in_conversation_and_recovery_context():
    history = [
        {"role": "assistant", "tool_calls": [{"id": "memory", "name": "memory_list", "arguments": {}}]},
        {"role": "tool", "name": "memory_list", "tool_call_id": "memory",
         "content": '{"candidates":[{"content":"unreviewed fixture"}]}'},
    ]
    messages = build_model_history(history, provider="openai")
    assert "unreviewed fixture" not in messages[-1]["content"]
    restored = restore_state({"model_messages": [history[-1]], "usage": {}, "next_step": 2, "model_calls": 1})
    assert restored.messages[-1]["content"] == messages[-1]["content"]


def test_run_context_recovery_and_shared_memory(tmp_path, monkeypatch):
    async def check():
        monkeypatch.setattr(SecretStore, "permission_signing_key", lambda self: None)
        workspace_a = tmp_path / "a"
        workspace_b = tmp_path / "b"
        workspace_b.mkdir()
        app = Application(replace(
            Settings(), workspace_dir=workspace_a, data_dir=tmp_path / "data",
            user_skills_dir=tmp_path / "skills", computer_enabled=False,
        ))
        monkeypatch.setattr(app, "_role_model_config", AsyncMock(return_value=None))
        await app.start()
        try:
            first = app.default_project_id
            second = (await app.workspace.project_create({"name": "Second", "workspace": str(workspace_b)}))["project"]["id"]
            cid = (await app.workspace.conversation_create({"title": "Former project title"}))["conversation"]["id"]
            for role in ("user", "assistant", "tool"):
                await app._persist_conversation_message(cid, {"role": role, "content": f"legacy-private-{role}"})
            await app.db.set_json(f"conversation_summary:{cid}", {"summary": "legacy-private-summary"})
            await app.workspace.conversation_move({"conversation_id": cid, "project_id": second})
            assert len((await app.workspace.conversation_get({"conversation_id": cid}))["messages"]) == 3
            assert (await app.workspace.conversation_search({"query": "legacy-private", "project_id": second}))["matches"]

            proposal = {
                "title": "Private default", "summary": "private-default-fact", "content": "Old default memory",
                "source_ref": "manual", "applicability": "general",
            }
            default_memory = await app.knowledge.memory_for_project(first).create(**proposal)
            await app.knowledge.memory_approve({"memory_id": default_memory["id"], "checks": CHECKS})
            shared = (await app.knowledge.memory_propose({
                **proposal, "scope": "user", "title": "Shared setting", "summary": "shared-reviewed-fact",
            }))["memory"]
            pending = (await app.knowledge.memory_propose({
                **proposal, "scope": "user", "title": "Unreviewed setting", "summary": "shared-unreviewed-fact",
            }))["memory"]
            await app.knowledge.memory_approve({"memory_id": shared["id"], "checks": CHECKS, "scope": "user"})
            assert (await app.knowledge.memory_list({}))["active"][0]["id"] == default_memory["id"]
            assert (await app.knowledge.memory_list({"project_id": second}))["active"] == []

            async def complete(model, messages, *args, **kwargs):
                context = str(messages)
                assert "shared-reviewed-fact" in context
                assert "shared-unreviewed-fact" not in context
                assert "private-default-fact" not in context
                assert "legacy-private" not in context
                assert "new project prompt" in context
                return ModelReply("new project answer", None, [], {})

            monkeypatch.setattr(ModelClient, "complete", complete)
            result = await app.conversation_send({"conversation_id": cid, "content": "new project prompt about shared setting"})
            run = result["run"]
            rid = run["id"]
            for name, arguments in (
                ("history_search", {"query": "legacy-private"}),
                ("history_read", {}),
                ("session_search", {"query": "legacy-private"}),
                ("session_search", {"query": "le"}),
            ):
                output = await app.tool_services.tool_call(name, arguments, run_id=rid, mode="normal")
                assert "legacy-private" not in str(output)
            matches = (await app.tool_services.tool_call("session_search", {"query": "new project"}, run_id=rid, mode="normal"))["matches"]
            assert matches and all(match["title"] is None for match in matches)
            assert (await app.tool_services.tool_call("memory_read", {"memory_id": shared["id"]}, run_id=rid, mode="normal"))["memory"]["id"] == shared["id"]
            for memory_id in (pending["id"], default_memory["id"]):
                with pytest.raises(ValueError, match="memory"):
                    await app.tool_services.tool_call("memory_read", {"memory_id": memory_id}, run_id=rid, mode="normal")
            with pytest.raises(ValueError, match="memory not found"):
                await app.tool_services.tool_call("memory_update", {"memory_id": shared["id"], "title": "Changed"}, run_id=rid, mode="normal")

            checkpoint = await app.checkpoint_repository.get(rid)
            assert checkpoint["state"]["workspace"]["path"] == str(workspace_b.resolve())
            async with app.db.engine.begin() as connection:
                await connection.exec_driver_sql("UPDATE runs SET status='interrupted' WHERE id=?", (rid,))
            assert (await app.trace_get({"run_id": rid}))["recovery"] == {"available": True, "reason": None}
            old_checkpoint = await app._new_run(cid, "legacy checkpoint", "normal")
            async with app.db.engine.begin() as connection:
                await connection.exec_driver_sql("UPDATE runs SET status='interrupted' WHERE id=?", (old_checkpoint["id"],))
            await app.checkpoint_repository.save(run_id=old_checkpoint["id"], sequence=1, state={"next_step": 1})
            legacy_trace = await app.trace_get({"run_id": old_checkpoint["id"]})
            assert legacy_trace["checkpoint_available"] is True
            assert legacy_trace["recovery"]["available"] is False
            assert "predates workspace tracking" in legacy_trace["recovery"]["reason"]
            with pytest.raises(RpcFault, match="predates workspace tracking"):
                await app.run_recover({"run_id": old_checkpoint["id"]})
            relocated = tmp_path / "relocated"
            workspace_b.rename(relocated)
            await app.workspace.project_update({"project_id": second, "workspace": str(relocated)})
            relocated_trace = await app.trace_get({"run_id": rid})
            assert relocated_trace["recovery"]["available"] is False
            assert "workspace changed" in relocated_trace["recovery"]["reason"]
            with pytest.raises(RpcFault, match="workspace changed"):
                await app.run_recover({"run_id": rid})
            workspace_b.mkdir()
            await app.workspace.project_update({"project_id": second, "workspace": str(workspace_b)})
            assert (await app.trace_get({"run_id": rid}))["recovery"]["available"] is False
            with pytest.raises(RpcFault, match="directory was replaced"):
                await app.run_recover({"run_id": rid})
            workspace_b.rmdir()
            relocated.rename(workspace_b)
            restored = await app.run_recover({"run_id": rid})
            assert restored["run"]["status"] == "completed"
            assert (await app.checkpoint_repository.get(restored["run"]["id"]))["state"]["workspace"] == checkpoint["state"]["workspace"]
        finally:
            await app.close()

    asyncio.run(check())


@pytest.mark.asyncio
async def test_cancelled_database_transaction_rolls_back(tmp_path):
    from noverin.database.session import Database

    database = Database(tmp_path / "cancellation.db")
    await database.initialize()
    written = asyncio.Event()

    async def writer():
        async with database.engine.connect() as transaction:
            await transaction.exec_driver_sql("INSERT INTO kv(key,value_json) VALUES('cancelled','true')")
            written.set()
            await asyncio.Future()

    task = asyncio.create_task(writer())
    await asyncio.wait_for(written.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await database.get_json("cancelled") is None
    await database.set_json("retry", True)
    assert await database.get_json("retry") is True
