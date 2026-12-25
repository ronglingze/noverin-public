"""Desktop RPC and application-side handlers for Agent tools."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..harness.context.messages import model_tool_content
from ..harness.memory.retrieval import MemoryPolicy, preview
from ..harness.tools.desktop import DesktopRuntime
from ..harness.tools.registry import BUILTIN_TOOLS
from ..harness.observability.evidence import EvidenceStore
from ..api.protocol import RpcFault, required
from ..database.session import Database
from .automations import AutomationService
from .evolution import release
from .extensions.skills import ExtensionService
from .knowledge import KnowledgeService
from .tasks import TaskEndpoints
from .workspace import WorkspaceService


class ToolServices:
    """Desktop RPC and business tool handlers (Memory, Task, Wiki, Skill)."""

    def __init__(
        self, db: Database, workspace: WorkspaceService, knowledge: KnowledgeService,
        extensions: ExtensionService, automations: AutomationService, tasks: TaskEndpoints, evidence: EvidenceStore,
        *, computer: Callable[[], DesktopRuntime], run_get, event, wiki_for_project,
        task_belongs_to_project, run_belongs_to_project,
    ):
        self.db, self.workspace, self.knowledge = db, workspace, knowledge
        self.extensions, self.automations, self.tasks, self.evidence = extensions, automations, tasks, evidence
        self._computer, self.run_get, self._event = computer, run_get, event
        self._wiki_for_project = wiki_for_project
        self._task_belongs_to_project, self._run_belongs_to_project = task_belongs_to_project, run_belongs_to_project

    async def computer_status(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._computer().status()

    async def computer_request_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("permission") not in {"accessibility", "screen_recording"}:
            raise RpcFault(-32602, "Invalid permission")
        try:
            return await self._computer().permission(str(params["permission"]))
        except RuntimeError as exc:
            raise RpcFault(-32001, str(exc)) from exc

    async def computer_latest_observation(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self.db.get_json("computer_latest_observation", {"run_id": None, "event_time": None, "observation": None})

    async def tool_call(self, name: str, arguments: dict[str, Any], *, run_id: str, mode: str) -> Any:
        registration = BUILTIN_TOOLS.get(name)
        if not registration or not registration.service:
            raise ValueError(f"Unsupported service tool: {name}")
        run = (await self.run_get({"run_id": run_id}))["run"]
        policy = MemoryPolicy.from_snapshot(run.get("configuration") or {})
        if not policy.enabled and name.startswith(("memory_", "wiki_", "core_memory_")):
            raise PermissionError("Long-term memory is disabled for this Run")
        return await getattr(self, registration.handler)(run, arguments, mode=mode)

    async def _tool_history_search(self, run, arguments, **_) -> Any:
        conversation_id = run.get("conversation_id")
        query = str(required(arguments, "query"))
        limit = max(1, min(int(arguments.get("limit", 20)), 100))
        matches = await self.workspace.conversations.search_history(conversation_id, await self.workspace.context_boundary(conversation_id), query, limit)
        matches = [item for item in matches if model_tool_content(item.get("name"), item["content"]) == item["content"]]
        return {"matches": matches}

    async def _tool_session_search(self, run, arguments, **_) -> Any:
        return await self.workspace.search_conversations({**arguments, "project_id": run["project_id"]}, for_agent=True)

    async def _tool_history_read(self, run, arguments, **_) -> Any:
        conversation_id = run.get("conversation_id")
        offset = max(0, int(arguments.get("offset", 0)))
        limit = max(1, min(int(arguments.get("limit", 50)), 200))
        messages = await self.workspace.conversations.read_history(conversation_id, await self.workspace.context_boundary(conversation_id), offset, limit)
        for item in messages:
            if item["role"] == "tool":
                item["content"] = model_tool_content(item.get("name"), item.get("content"))
        return {"messages": messages, "offset": offset}

    async def _tool_memory_list(self, run, arguments, **_) -> Any:
        if arguments.get("status", "active") != "active":
            raise ValueError("Only active memories are available to the Agent")
        memory = self.knowledge.memory_for_project(run["project_id"])
        policy = MemoryPolicy.from_snapshot(run.get("configuration") or {})
        entries = await memory.active()
        shared = await self.knowledge.user_memory.active()
        if policy.retrieval != "legacy":
            entries = [preview(item) for item in entries[:100]]
            shared = [preview(item) for item in shared[:100]]
        return {"memories": entries, "core": await memory.render_core(), "user_shared": shared}

    async def _tool_memory_search(self, run, arguments, **_) -> Any:
        policy = MemoryPolicy.from_snapshot(run.get("configuration") or {})
        items, modes = await self.knowledge.search_memory(run["project_id"], str(required(arguments, "query")),
            policy, int(arguments.get("limit", policy.top_k)))
        await self._event(run, "memory_search", hit_count=len(items), entry_ids=[item["id"] for item in items],
                          retrieval_modes=modes)
        return {"memories": [preview(item) for item in items]}

    async def _tool_wiki_search(self, run, arguments, **_) -> Any:
        wiki = await self._wiki_for_project(run["project_id"], self.workspace.run_workspaces.get(run["id"]))
        policy = MemoryPolicy.from_snapshot(run.get("configuration") or {})
        entries, retrieval_mode = await self.knowledge.search_wiki(wiki, str(required(arguments, "query")),
            policy, int(arguments.get("limit", policy.top_k)))
        await self._event(run, "wiki_search", hit_count=len(entries), entry_ids=[entry["id"] for entry in entries],
                          retrieval_mode=retrieval_mode)
        return {"entries": entries if policy.retrieval == "legacy" else [preview(entry) for entry in entries]}

    async def _tool_wiki_read(self, run, arguments, **_) -> Any:
        wiki = await self._wiki_for_project(run["project_id"], self.workspace.run_workspaces.get(run["id"]))
        entry = await wiki.get(str(required(arguments, "entry_id")))
        if entry["status"] != "active":
            raise ValueError("wiki entry is not active")
        await self._event(run, "wiki_read", entry_id=entry["id"], entry_version=entry.get("version"))
        return {"entry": entry}

    async def _tool_wiki_propose(self, run, arguments, **_) -> Any:
        wiki = await self._wiki_for_project(run["project_id"], self.workspace.run_workspaces.get(run["id"]))
        return {"entry": await wiki.propose(
            title=str(required(arguments, "title")), summary=str(required(arguments, "summary")),
            content=str(required(arguments, "content")), source_type=str(required(arguments, "source_type")),
            source_ref=str(required(arguments, "source_ref")), applicability=str(required(arguments, "applicability")),
            supersedes_id=str(arguments["supersedes_id"]) if arguments.get("supersedes_id") else None,
        )}

    async def _tool_memory_read(self, run, arguments, **_) -> Any:
        try:
            memory_id = str(required(arguments, "memory_id"))
            try:
                memory = await self.knowledge.memory_for_project(run["project_id"]).get(memory_id)
            except KeyError:
                memory = await self.knowledge.user_memory.get(memory_id, touch=False)
            if memory["status"] != "active":
                raise ValueError("memory is not active")
            await self._event(run, "memory_read", entry_id=memory["id"], entry_revision=memory.get("revision"))
            return {"memory": memory}
        except KeyError as exc:
            raise ValueError("memory not found") from exc

    async def _tool_memory_propose(self, run, arguments, **_) -> Any:
        memory = await self.knowledge.memory_for_project(run["project_id"]).create(
            title=str(required(arguments, "title")),
            summary=str(required(arguments, "summary")),
            content=str(required(arguments, "content")),
            source_ref=run["id"],
            source_type="run",
        )
        return {"memory": memory}

    async def _tool_memory_update(self, run, arguments, **_) -> Any:
        memory_id = str(required(arguments, "memory_id"))
        values = {key: arguments[key] for key in ("title", "summary", "content") if key in arguments}
        values["source_ref"] = run["id"]
        values["source_type"] = "run"
        try:
            memory = await self.knowledge.memory_for_project(run["project_id"]).update(memory_id, **values)
            return {"memory": {key: memory[key] for key in ("id", "status")}}
        except KeyError as exc:
            raise ValueError("memory not found") from exc

    async def _tool_memory_archive(self, run, arguments, **_) -> Any:
        try:
            return {
                "memory": await self.knowledge.memory_for_project(run["project_id"]).archive(str(required(arguments, "memory_id")), str(arguments.get("reason") or "agent_tool"))
            }
        except KeyError as exc:
            raise ValueError("memory not found") from exc

    async def _tool_core_memory_update(self, run, arguments, **_) -> Any:
        candidate = await self.knowledge.memory_for_project(run["project_id"]).create(
            title=f"Core memory: {required(arguments, 'key')}", summary="Proposed core fact or preference",
            content=str(required(arguments, "value")), core_key=str(arguments["key"]), source_ref=run["id"],
            source_type="run",
        )
        return {"candidate": candidate}

    async def _tool_core_memory_remove(self, run, arguments, **_) -> Any:
        return {"entries": await self.knowledge.memory_for_project(run["project_id"]).remove_core(str(required(arguments, "key")))}

    async def _tool_task_create(self, run, arguments, *, mode: str) -> Any:
        conversation_id = run.get("conversation_id")
        task = await self.tasks.task_service.create(
            title=str(required(arguments, "title")),
            goal=str(required(arguments, "goal")),
            description=str(arguments.get("description") or ""),
            steps=list(arguments.get("steps") or []),
            constraints=list(arguments.get("constraints") or []),
            success_criteria=list(arguments.get("success_criteria") or []),
            conversation_id=conversation_id,
            run_id=run["id"],
            status="pending" if mode == "plan" else "active",
        )
        return {"task": task}

    async def _tool_task_update(self, run, arguments, **_) -> Any:
        task_id = str(required(arguments, "task_id"))
        changes = {key: value for key, value in arguments.items() if key != "task_id"}
        try:
            task = await self.tasks.task_service.get(task_id)
            if not await self._task_belongs_to_project(task, run["project_id"]):
                raise ValueError("task not found")
            return {"task": await self.tasks.task_service.update(task_id, changes, run_id=run["id"])}
        except KeyError as exc:
            raise ValueError("task not found") from exc

    async def _tool_task_get(self, run, arguments, **_) -> Any:
        try:
            task = await self.tasks.task_service.get(str(required(arguments, "task_id")))
            if not await self._task_belongs_to_project(task, run["project_id"]):
                raise ValueError("task not found")
            return {"task": task}
        except KeyError as exc:
            raise ValueError("task not found") from exc

    async def _tool_task_list(self, run, arguments, **_) -> Any:
        return await self.tasks.task_list({**arguments, "project_id": run["project_id"], "conversation_id": None})

    async def _tool_skill_read(self, run, arguments, **_) -> Any:
        return await self._read_skill(run, arguments, resource_path=None)

    async def _tool_skill_resource_read(self, run, arguments, **_) -> Any:
        return await self._read_skill(run, arguments, resource_path=str(required(arguments, "path")))

    async def _read_skill(self, run, arguments, *, resource_path: str | None) -> Any:
        skill_name = str(required(arguments, "name"))
        scope = arguments.get("scope")
        available = await self.extensions.skills_for_project(
            run["project_id"], self.workspace.run_workspaces.get(run["id"]),
        )
        config = run.get("configuration") or {}
        if config.get("evolution_id"):
            package = release(self.extensions.settings.data_dir, run["project_id"], config)
            if package:
                available = package.skills(available)
        skill = next(
            (
                item
                for item in sorted(available, key=lambda value: value.get("scope") != "project")
                if item.get("name") == skill_name and item.get("enabled") and (scope is None or item.get("scope") == scope)
            ),
            None,
        )
        if not skill:
            raise ValueError("skill not found or disabled")
        if "reviewed_document" in skill and resource_path not in (None, "SKILL.md"):
            raise ValueError("skill resource not found")
        root = Path(skill["location"]).parent.resolve()
        resource = Path(skill["location"]).resolve() if resource_path is None else (root / resource_path).resolve()
        try:
            resource.relative_to(root)
        except ValueError as exc:
            raise PermissionError("skill resource path escapes the skill directory") from exc
        if not resource.is_file():
            raise ValueError("skill resource not found")
        content = resource.read_text(encoding="utf-8")
        if "reviewed_document" in skill and content != skill["reviewed_document"]:
            raise ValueError("Reviewed skill has changed")
        budget = 12_000 if resource_path is None else 20_000
        return {
            "skill": skill_name, "path": str(resource.relative_to(root)),
            "content": content[:budget], "truncated": len(content) > budget,
        }

    async def _tool_evidence_search(self, run, arguments, **_) -> Any:
        requested_run = arguments.get("run_id")
        if requested_run and not await self._run_belongs_to_project(str(requested_run), run["project_id"]):
            return {"evidence": [], "count": 0}
        items = await self.evidence.search(
            str(required(arguments, "query")),
            run_id=arguments.get("run_id"),
            kind=arguments.get("kind"),
            limit=int(arguments.get("limit", 20)),
            project_id=run["project_id"],
        )
        items = [item for item in items if self._reviewed_evidence(item)]
        return {"evidence": items, "count": len(items)}

    async def _tool_evidence_read(self, run, arguments, **_) -> Any:
        try:
            evidence = await self.evidence.get(str(required(arguments, "evidence_id")))
            if not self._reviewed_evidence(evidence) or not await self._run_belongs_to_project(
                str(evidence.get("run_id") or ""), run["project_id"],
            ):
                raise ValueError("evidence not found")
            return {"evidence": evidence}
        except KeyError as exc:
            raise ValueError("evidence not found") from exc

    @staticmethod
    def _reviewed_evidence(evidence: dict) -> bool:
        data = evidence.get("data") or {}
        return model_tool_content(data.get("tool_name"), data.get("output")) == data.get("output")

    async def _tool_automation_create(self, run, arguments, **_) -> Any:
        return await self.automations.create({**arguments, "project_id": run["project_id"]})

    async def _tool_automation_list(self, run, arguments, **_) -> Any:
        return await self.automations.list({**arguments, "project_id": run["project_id"]})

    async def _tool_automation_get(self, run, arguments, **_) -> Any:
        return await self.automations.get({**arguments, "project_id": run["project_id"]})

    async def _tool_automation_pause(self, run, arguments, **_) -> Any:
        return await self.automations.pause({**arguments, "project_id": run["project_id"]})

    async def _tool_automation_resume(self, run, arguments, **_) -> Any:
        return await self.automations.resume({**arguments, "project_id": run["project_id"]})

    async def _tool_automation_cancel(self, run, arguments, **_) -> Any:
        return await self.automations.cancel({**arguments, "project_id": run["project_id"]})
