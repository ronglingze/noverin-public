import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from noverin.application import Application
from noverin.config import Settings
from noverin.application.secrets import SecretStore


def test_new_schema_keeps_project_features_isolated_across_restarts(tmp_path, monkeypatch):
    async def check():
        workspace = tmp_path / "workspace"
        data_dir = tmp_path / "data"
        workspace.mkdir()
        data_dir.mkdir()
        settings = replace(Settings(), workspace_dir=workspace, data_dir=data_dir, user_skills_dir=tmp_path / "skills")
        monkeypatch.setattr(SecretStore, "permission_signing_key", lambda self: None)
        app = Application(settings)
        app.computer.start = AsyncMock()
        app.computer.close = AsyncMock()
        app.computer.end_run = AsyncMock()
        await app.start()
        try:
            project_id = app.default_project_id
            assert project_id
            wiki = (await app.knowledge.wiki_propose({
                "title": "Example", "summary": "Summary", "content": "Details", "source_type": "manual",
                "source_ref": "author", "applicability": "project",
            }))["entry"]
            checks = dict.fromkeys(("relevance", "source", "applicability", "sensitive_information", "prompt_injection"), True)
            await app.knowledge.wiki_approve({"entry_id": wiki["id"], "checks": checks})
            memory = (await app.knowledge.memory_propose({
                "title": "Project memory", "summary": "Useful fact", "content": "Remember this", "source_ref": "manual", "applicability": "project",
            }))["memory"]
            await app.knowledge.memory_approve({"memory_id": memory["id"], "checks": checks})
            automation = (await app.automations.create({
                "title": "Automatic", "prompt": "test", "kind": "once", "run_at": "2000-01-01T00:00:00Z",
            }))["automation"]
            await app.extensions.skill_install({"name": "starter", "scope": "project", "description": "Example", "instructions": "First version"})
            await app.extensions.skill_set_enabled({"name": "starter", "scope": "project", "enabled": False})
            conversation = (await app.workspace.conversation_create({})) ["conversation"]
            assert conversation["project_id"] == project_id
            run = await app._new_run(conversation["id"], "new", "normal")
            assert run["project_id"] == project_id
            deliverable = workspace / "deliverable.txt"
            deliverable.write_text("kept in original workspace")
            moved_workspace = tmp_path / "moved"
            moved_workspace.mkdir()
            app.run_workspaces[run["id"]] = workspace.resolve()
            await app.projects.update(project_id, workspace=moved_workspace)
            artifact = await app.artifacts.publish_artifact(path=deliverable, title="result", description=None, run_id=run["id"])
            assert artifact["filename"] == "deliverable.txt"
            outside = moved_workspace / "other.txt"
            outside.write_text("not in run workspace")
            with pytest.raises(ValueError):
                await app.artifacts.publish_artifact(path=outside, title="wrong", description=None, run_id=run["id"])
            await app.projects.update(project_id, workspace=workspace)
            app.run_workspaces.pop(run["id"])
            claimed = await app.automations.claim(automation["id"])
            assert claimed["project_id"] == project_id
            assert (await app.workspace.conversation_get({"conversation_id": claimed["conversation_id"]}))["conversation"]["project_id"] == project_id
            other_workspace = tmp_path / "other"
            other_workspace.mkdir()
            other = (await app.workspace.project_create({"name": "Other", "workspace": str(other_workspace)}))["project"]
            default_extensions = await app.extensions.extension_list({})
            starter = next(skill for skill in default_extensions["skills"] if skill["name"] == "starter")
            assert starter["project_id"] == project_id and not starter["enabled"]
            assert (workspace / ".noverin/skills/starter/SKILL.md").is_file()
            assert (await app.extensions.skill_history({"name": "starter", "scope": "project"}))["versions"][0]["version"] == 1
            assert (await app.extensions.skill_history({"name": "starter", "scope": "project", "project_id": other["id"]}))["versions"] == []
            other_chat = (await app.workspace.conversation_create({"project_id": other["id"]}))["conversation"]
            other_run = await app._new_run(other_chat["id"], "test", "normal")
            task_a = await app.task_service.create(title="A", goal="A", conversation_id=conversation["id"], run_id=run["id"])
            task_b = await app.task_service.create(title="B", goal="B", conversation_id=other_chat["id"], run_id=other_run["id"])
            evidence_a = await app.evidence.record(run["id"], "tool", {"output": "A only"})
            evidence_b = await app.evidence.record(other_run["id"], "tool", {"output": "B only"})
            assert {item["id"] for item in (await app.tool_services.tool_call("task_list", {}, run_id=run["id"], mode="normal"))["tasks"]} == {task_a["id"]}
            with pytest.raises(ValueError, match="task not found"):
                await app.tool_services.tool_call("task_get", {"task_id": task_b["id"]}, run_id=run["id"], mode="normal")
            with pytest.raises(ValueError, match="task not found"):
                await app.tool_services.tool_call("task_update", {"task_id": task_b["id"], "title": "wrong"}, run_id=run["id"], mode="normal")
            with pytest.raises(ValueError, match="evidence not found"):
                await app.tool_services.tool_call("evidence_read", {"evidence_id": evidence_b["id"]}, run_id=run["id"], mode="normal")
            assert (await app.tool_services.tool_call("evidence_read", {"evidence_id": evidence_a["id"]}, run_id=run["id"], mode="normal"))["evidence"]["id"] == evidence_a["id"]
            assert (await app.tool_services.tool_call("evidence_search", {"query": "only", "run_id": other_run["id"]}, run_id=run["id"], mode="normal"))["evidence"] == []
            await app._persist_conversation_message(conversation["id"], {"role": "user", "content": "shared query from A"})
            await app._persist_conversation_message(other_chat["id"], {"role": "user", "content": "shared query from B"})
            for current_run, expected_chat, foreign_project in (
                (run, conversation["id"], other["id"]), (other_run, other_chat["id"], project_id),
            ):
                for query in ("shared", "sh"):
                    matches = (await app.tool_services.tool_call(
                        "session_search", {"query": query, "project_id": foreign_project},
                        run_id=current_run["id"], mode="normal",
                    ))["matches"]
                    assert {item["conversation_id"] for item in matches} == {expected_chat}
            for root, instructions in ((workspace, "project A"), (other_workspace, "project B")):
                folder = root / ".noverin" / "skills" / "shared"
                folder.mkdir(parents=True)
                (folder / "SKILL.md").write_text(f"---\nname: shared\ndescription: project\n---\n{instructions}")
            user_folder = settings.user_skills_dir / "shared"
            user_folder.mkdir(parents=True)
            (user_folder / "SKILL.md").write_text("---\nname: shared\ndescription: user\n---\nuser")
            a_skill = await app.tool_services.tool_call("skill_read", {"name": "shared"}, run_id=run["id"], mode="normal")
            b_skill = await app.tool_services.tool_call("skill_read", {"name": "shared"}, run_id=other_run["id"], mode="normal")
            assert "project A" in a_skill["content"] and "project B" in b_skill["content"]
            for current_run in (run, other_run):
                user_skill = await app.tool_services.tool_call("skill_read", {"name": "shared", "scope": "user"}, run_id=current_run["id"], mode="normal")
                assert "user" in user_skill["content"]
            assert (await app.tool_services.tool_call("wiki_search", {"query": "Example"}, run_id=other_run["id"], mode="normal"))["entries"] == []
            with pytest.raises(KeyError):
                await app.tool_services.tool_call("wiki_read", {"entry_id": wiki["id"]}, run_id=other_run["id"], mode="normal")
            assert (await app.tool_services.tool_call("wiki_read", {"entry_id": wiki["id"]}, run_id=run["id"], mode="normal"))["entry"]["id"] == wiki["id"]
            assert {item["id"] for item in (await app.workspace.conversation_list({"project_id": other["id"]}))["conversations"]} == {other_chat["id"]}
            await app.workspace.project_update({"project_id": project_id, "workspace": str(moved_workspace)})
            assert (await app.knowledge.memory_list({}))["active"][0]["id"] == memory["id"]
            assert (await app.knowledge.memory_list({"scope": "user"}))["active"] == []
            async with app.db.engine.begin() as connection:
                await connection.exec_driver_sql(
                    "UPDATE runs SET status=? WHERE id=?", [("running", claimed["id"]), ("completed", run["id"])],
                )
            await app.workspace.conversation_move({"conversation_id": conversation["id"], "project_id": other["id"]})
        finally:
            await app.close()
        app2 = Application(settings)
        app2.computer.start = AsyncMock()
        app2.computer.close = AsyncMock()
        await app2.start()
        try:
            assert app2.default_project_id == project_id
            assert (await app2.workspace.project_get({}))["project"]["workspace"] == str(moved_workspace)
            assert (await app2.knowledge.wiki_get({"entry_id": wiki["id"]}))["entry"]["project_id"] == project_id
            assert len(await app2.projects.list()) == 2
            assert await app2.workspace.context_boundary(conversation["id"]) > 0
            assert (await app2.workspace.conversation_get({"conversation_id": conversation["id"]}))["messages"]
            assert await app2.db.get_json(f"conversation_summary:{conversation['id']}") is None
            assert (await app2.workspace.search_conversations({"project_id": other["id"], "query": "shared query from A"}, for_agent=True))["matches"] == []
            assert (await app2.knowledge.memory_list({}))["active"][0]["id"] == memory["id"]
            assert (await app2.run_get({"run_id": claimed["id"]}))["run"]["status"] == "interrupted"
        finally:
            await app2.close()
    asyncio.run(check())
