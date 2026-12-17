from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..harness.context.manager import ContextManager
from ..harness.memory.service import MemoryService
from ..harness.memory.wiki import WikiService
from ..harness.policy import RunBudget, RunBudgetConfig
from ..harness.tools.computer_guard import ComputerStagnationGuard
from ..harness.tools.desktop import DesktopRuntime
from ..harness.observability.evidence import EvidenceStore
from ..api.protocol import (
    PROTOCOL_VERSION,
    RpcFault,
)
from ..config import Settings
from ..database.repositories.checkpoints import CheckpointRepository
from ..database.repositories.conversations import ConversationRepository
from ..database.repositories.events import RunEventRepository
from ..database.repositories.evidence import EvidenceRepository
from ..database.repositories.permission_rules import PermissionRuleRepository
from ..database.repositories.runs import RunRepository
from ..database.repositories.tool_executions import (
    ToolExecutionRepository,
)
from ..database.repositories.workflow import WorkflowRepository
from ..database.session import Database
from ..harness.security.permissions import PermissionRuleStore
from ..util import now
from .secrets import SecretStore
from .approvals import ApprovalService
from .artifacts import ArtifactService
from .automations import AutomationService
from .extensions.skill_learning import SkillLearningService
from .extensions.skills import ExtensionService
from .knowledge import KnowledgeService
from .projects import ProjectService
from .run_controller import RunController
from .runs import RunMethods
from .settings import ModelSettingsService, SettingsService
from .tasks import TaskEndpoints, TaskService
from .tool_services import ToolServices
from .workspace import WorkspaceService

logger = logging.getLogger(__name__)

Broadcaster = Callable[[str, dict[str, Any]], Awaitable[None]]


class Application(RunMethods):
    """统一编排 RPC、Agent Run、审批与持久化服务的 Host 入口。"""

    def __init__(self, settings: Settings | None = None, *, secret_store: SecretStore | None = None):
        self.settings = settings or Settings()
        self.settings.ensure_dirs()
        self.db = Database(self.settings.database)
        self.conversations = ConversationRepository(self.db)
        self.run_repository = RunRepository(self.db)
        self.workflow = WorkflowRepository(self.db)
        self.setting_service = SettingsService(self.db, self.settings)
        self.run_events = RunEventRepository(self.db)
        self.tool_executions = ToolExecutionRepository(self.db)
        self.runs = RunController()
        self.projects = ProjectService(self.db)
        self.default_project_id: str | None = None
        self.secrets = secret_store if secret_store is not None else SecretStore(self.settings.data_dir / "settings")
        self.computer = DesktopRuntime(self.settings, self._store_observation)
        self.context_manager = ContextManager(self.db)
        self.checkpoint_repository = CheckpointRepository(self.db)
        self.user_memory = MemoryService(self.db, project_id="user")
        self.task_service = TaskService(self.db)
        self.evidence = EvidenceStore(EvidenceRepository(self.db), self.run_repository)
        self.skill_learning = SkillLearningService(self.db)
        self.permission_rules = PermissionRuleStore(PermissionRuleRepository(self.db), signing_key=self.secrets.permission_signing_key())
        self.computer_guard = ComputerStagnationGuard()
        self.run_budget = RunBudget(
            RunBudgetConfig(
                warning_tokens=self.settings.run_warning_tokens,
                finalization_tokens=self.settings.run_finalization_tokens,
                hard_tokens=self.settings.run_hard_tokens,
                warning_model_calls=self.settings.run_warning_model_calls,
                finalization_model_calls=self.settings.run_finalization_model_calls,
                hard_model_calls=self.settings.run_hard_model_calls,
            )
        )
        self.broadcast: Broadcaster = self._noop
        self.running = self.runs.running
        self.workspace_lock = asyncio.Lock()
        self.conversation_lock = asyncio.Lock()
        self.run_workspaces: dict[str, Path] = {}
        self.background_tasks: set[asyncio.Task[Any]] = set()

        async def notify(method: str, params: dict[str, Any]) -> None:
            await self.broadcast(method, params)

        def default_project() -> str | None:
            return self.default_project_id

        self.extensions = ExtensionService(
            self.settings, self.db, self.projects, self.skill_learning,
            get_project=lambda params: self.workspace.require_project(params), default_project_id=default_project,
        )
        self.workspace = WorkspaceService(
            self.db, self.projects, self.conversations, self.run_repository,
            default_project_id=default_project, broadcast=notify, workspace_lock=self.workspace_lock,
            conversation_lock=self.conversation_lock, run_workspaces=self.run_workspaces,
            skill_lock=self.extensions.skill_lock,
        )
        self.knowledge = KnowledgeService(self.db, self.user_memory, self.workspace.require_project, self.settings)
        self.preferences = ModelSettingsService(
            self.db, self.settings, self.secrets, self.workspace, self.setting_service, self.extensions.mcp, self.running,
        )
        self.automations = AutomationService(
            self.db, self.conversation_lock, get_project=self.workspace.require_project, get_conversation=self.workspace.require_conversation,
            execution_snapshot=self.setting_service.resolve,
            launch=lambda run_id, run: self.runs.launch(run_id, self._execute_run(run)),
            track_background=self._track_background,
        )
        self.automation_task: asyncio.Task[Any] | None = None
        self.approvals = ApprovalService(
            self.settings, self.db, self.workflow, self.permission_rules, self.run_repository,
            self.run_get, self._event, notify, default_project,
            desktop_grants=self.computer.app_grants, set_desktop_grant=self.computer.set_app_grant,
        )
        self.artifacts = ArtifactService(
            self.settings, self.workflow, self.projects, self.run_workspaces, self.run_get, notify,
        )
        self.tasks = TaskEndpoints(self.task_service, default_project)
        self._request_approval = self.approvals._request_approval
        self.tool_services = ToolServices(
            self.db, self.workspace, self.knowledge, self.extensions, self.automations, self.tasks, self.evidence,
            computer=lambda: self.computer, run_get=self.run_get, event=self._event,
            wiki_for_project=self._wiki_for_project, task_belongs_to_project=self._task_belongs_to_project,
            run_belongs_to_project=self._run_belongs_to_project,
        )

    async def _store_observation(self, observation: dict[str, Any]) -> None:
        await self.db.set_json("computer_latest_observation", observation)

    async def _noop(self, method: str, params: dict[str, Any]) -> None:
        return None

    async def start(self) -> None:
        self.db.acquire_host_lock()
        try:
            await self.db.initialize()
            await self.workflow.cancel_pending_approvals(now())
            default_project = await self.projects.ensure_default(self.settings.workspace_dir)
            self.default_project_id = default_project["id"]
            if self.settings.memory_enabled and self.settings.memory_skill_learning:
                await self.skill_learning.scan_completed_runs(skills_for_project=self.extensions.skills_for_project, limit=100)
            await self.extensions.mcp.load_mcp()
            await self.computer.start()
            await self._restore_runs()
            if self.settings.memory_enabled:
                for run in await self.run_repository.pending_memory_learning():
                    self._schedule_run_learning(run, {"final_message": None})
            self.automation_task = asyncio.create_task(self.automations.schedule())
        except BaseException:
            try:
                await self.close()
            except Exception:
                logger.exception("Could not close Noverin services after startup failure")
            raise

    async def close(self) -> None:
        try:
            if self.automation_task:
                self.automation_task.cancel()
            for task in list(self.running.values()):
                task.cancel()
            for task in self.background_tasks:
                task.cancel()
            for approval_id, pending in list(self.approvals.pending.items()):
                if not pending.future.done():
                    pending.future.set_result(False)
                try:
                    await self.approvals._cancel_approval(approval_id)
                except Exception:
                    logger.exception("Could not cancel approval %s during shutdown", approval_id)
            await asyncio.gather(*self.running.values(), *self.background_tasks, *([self.automation_task] if self.automation_task else []), return_exceptions=True)
            await self.computer.close()
        finally:
            self.db.release_host_lock()

    def methods(self) -> dict[str, Callable[[dict[str, Any]], Awaitable[Any]]]:
        return {
            "system.info": self.system_info,
            "settings.get": self.preferences.settings_get,
            "settings.update": self.preferences.settings_update,
            "run.events": self.run_events_replay,
            "system.restart": self.system_restart,
            "model_settings.get": self.preferences.model_settings_get,
            "model_settings.update": self.preferences.model_settings_update,
            "model_settings.test": self.preferences.model_settings_test,
            "project.list": self.workspace.project_list,
            "project.get": self.workspace.project_get,
            "project.create": self.workspace.project_create,
            "project.update": self.workspace.project_update,
            "conversation.list": self.workspace.conversation_list,
            "conversation.get": self.workspace.conversation_get,
            "conversation.search": self.workspace.conversation_search,
            "conversation.create": self.workspace.conversation_create,
            "conversation.send": self.conversation_send,
            "conversation.rename": self.workspace.conversation_rename,
            "conversation.move": self.workspace.conversation_move,
            "conversation.delete": self.workspace.conversation_delete,
            "run.list": self.run_list,
            "run.get": self.run_get,
            "run.cancel": self.run_cancel,
            "run.interrupt": self.run_interrupt,
            "run.pause": self.run_pause,
            "run.resume": self.run_resume,
            "run.recover": self.run_recover,
            "trace.get": self.trace_get,
            "automation.list": self.automations.list,
            "automation.get": self.automations.get,
            "automation.create": self.automations.create,
            "automation.pause": self.automations.pause,
            "automation.resume": self.automations.resume,
            "automation.cancel": self.automations.cancel,
            "approval.list": self.approvals.approval_list,
            "approval.get": self.approvals.approval_get,
            "approval.approve": self.approvals.approval_approve,
            "approval.deny": self.approvals.approval_deny,
            "permission_rule.list": self.approvals.permission_rule_list,
            "permission_rule.revoke": self.approvals.permission_rule_revoke,
            "computer.revoke_app_grant": self.approvals.revoke_run_app,
            "artifact.list": self.artifacts.artifact_list,
            "artifact.get": self.artifacts.artifact_get,
            "memory.list": self.knowledge.memory_list,
            "memory.propose": self.knowledge.memory_propose,
            "memory.revise": self.knowledge.memory_revise,
            "memory.approve": self.knowledge.memory_approve,
            "memory.quarantine": self.knowledge.memory_quarantine,
            "memory.history": self.knowledge.memory_history,
            "wiki.list": self.knowledge.wiki_list,
            "wiki.get": self.knowledge.wiki_get,
            "wiki.propose": self.knowledge.wiki_propose,
            "wiki.approve": self.knowledge.wiki_approve,
            "wiki.quarantine": self.knowledge.wiki_quarantine,
            "wiki.history": self.knowledge.wiki_history,
            "skill_candidate.review": self.extensions.skill_candidate_review,
            "skill_candidate.quarantine": self.extensions.skill_candidate_quarantine,
            "task.list": self.tasks.task_list,
            "task.get": self.tasks.task_get,
            "task.spec_revise": self.tasks.task_spec_revise,
            "task.plan_accept": self.tasks.task_plan_accept,
            "task.plan_reject": self.tasks.task_plan_reject,
            "computer.status": self.tool_services.computer_status,
            "computer.request_permission": self.tool_services.computer_request_permission,
            "computer.latest_observation": self.tool_services.computer_latest_observation,
            "extension.list": self.extensions.extension_list,
            "extension.import.preview": self.extensions.extension_import_preview,
            "extension.import.apply": self.extensions.extension_import_apply,
            "skill.install": self.extensions.skill_install,
            "skill.history": self.extensions.skill_history,
            "skill.restore": self.extensions.skill_restore,
            "skill.set_enabled": self.extensions.skill_set_enabled,
            "skill.delete": self.extensions.skill_delete,
            "mcp.add": self.extensions.mcp.mcp_add,
            "mcp.set_enabled": self.extensions.mcp.mcp_set_enabled,
            "mcp.delete": self.extensions.mcp.mcp_delete,
        }

    async def system_info(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": "Noverin",
            "protocol_version": PROTOCOL_VERSION,
            "version": "0.1.0",
            "provider": self.settings.provider,
            "model": self.settings.model,
            "database": str(self.settings.database),
            "workspace": (await self.workspace.require_project(params))["workspace"],
            "platform": __import__("sys").platform,
            "rpc_methods": sorted(self.methods()),
            "execution_capabilities": {
                "workspace_sandbox": "macos-seatbelt" if sys.platform == "darwin" else "unavailable",
                "shell_workspace": sys.platform == "darwin",
                "mcp_workspace": sys.platform == "darwin",
                "host_process": True,
            },
        }

    async def system_restart(self, params: dict[str, Any]) -> dict[str, bool]:
        async with self.conversation_lock:
            active = [rid for rid, task in self.running.items() if not task.done()]
            if active:
                raise RpcFault(-32001, "Host restart is blocked by active runs", {"run_ids": active})
            await self.extensions.mcp.load_mcp()
            await self.extensions.mcp.discover(Path((await self.workspace.require_project({}))["workspace"]))
            await self.computer.close()
            self.computer = DesktopRuntime(self.settings, self._store_observation)
            await self.computer.start()
        return {"accepted": True}

    async def _wiki_for_project(self, project_id: str, workspace: Path | None = None) -> WikiService:
        try:
            project = await self.projects.get(project_id)
        except KeyError as exc:
            raise RpcFault(-32000, "Project not found") from exc
        return WikiService(self.db, workspace or Path(project["workspace"]), project_id=project["id"])

    async def _task_belongs_to_project(self, task: dict[str, Any], project_id: str) -> bool:
        if task.get("project_id"):
            return task["project_id"] == project_id
        conversation_id = task.get("owner_conversation_id")
        if conversation_id:
            row = await self.conversations.get(conversation_id)
            if row:
                return row["project_id"] == project_id
        run_ids = task.get("run_ids") or []
        return await self._run_belongs_to_project(run_ids[0], project_id) if run_ids else project_id == self.default_project_id

    async def _run_belongs_to_project(self, run_id: str, project_id: str) -> bool:
        return await self.run_repository.belongs_to_project(run_id, project_id)

    def _track_background(self, task: asyncio.Task[Any]) -> None:
        self.background_tasks.add(task)
        def finished(completed: asyncio.Task) -> None:
            self.background_tasks.discard(completed)
            if not completed.cancelled() and (error := completed.exception()) and not isinstance(error, RpcFault):
                logger.error("Background operation failed", exc_info=error)

        task.add_done_callback(finished)
