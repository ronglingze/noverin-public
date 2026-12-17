from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .workbench import DesktopTarget, EmptyParams, NonBlank, ProjectListParams, ProjectParams

PermissionScope = Literal["once", "run", "run_app", "run_workspace_write", "conversation", "global"]
ScheduleKind = Literal["once", "interval", "cron"]
ComputerPermission = Literal["accessibility", "screen_recording"]


class ConversationListFilters(ProjectListParams):
    conversation_id: NonBlank | None = None


class StatusListParams(ConversationListFilters):
    status: str | None = None


class ApprovalIdParams(EmptyParams):
    approval_id: NonBlank


class ApprovalDecisionParams(ApprovalIdParams):
    scope: PermissionScope = "once"


class Approval(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    run_id: str | None
    conversation_id: str | None = None
    tool_name: str
    arguments: dict[str, Any]
    arguments_redacted: bool = False
    reason: str
    status: str
    created_at: str
    resolved_at: str | None = None
    resolution_scope: PermissionScope | None = None
    ui_scope: str | None = None
    available_scopes: list[PermissionScope] = Field(default_factory=list)
    desktop_target: DesktopTarget | None = None


class ApprovalResult(BaseModel):
    approval: Approval


class ApprovalListResult(BaseModel):
    approvals: list[Approval]


class PermissionRuleListParams(EmptyParams):
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class PermissionRuleIdParams(EmptyParams):
    rule_id: NonBlank


class PermissionRule(BaseModel):
    id: str
    tool_name: str
    effect: str
    scope: str
    scope_id: str
    created_at: str


class PermissionRuleListResult(BaseModel):
    rules: list[PermissionRule]


class RunAppGrantParams(EmptyParams):
    run_id: NonBlank
    app_id: NonBlank


class RevokePermissionResult(BaseModel):
    revoked: bool


class ArtifactListParams(ConversationListFilters):
    run_id: NonBlank | None = None


class ArtifactIdParams(EmptyParams):
    id: NonBlank | None = None
    artifact_id: NonBlank | None = None


class Artifact(BaseModel):
    id: str
    kind: Literal["file", "url"]
    title: str
    description: str | None
    filename: str | None
    mime_type: str | None
    size_bytes: int
    created_at: str
    source_url: str | None
    run_id: str
    conversation_id: str | None
    sha256: str | None
    task_id: str | None


class ArtifactResult(BaseModel):
    artifact: Artifact


class ArtifactListResult(BaseModel):
    artifacts: list[Artifact]


class TaskIdParams(EmptyParams):
    task_id: NonBlank


class TaskSpecParams(TaskIdParams):
    goal: NonBlank | None = None
    constraints: list[str] = Field(default_factory=list)
    success_criteria: list[str] = Field(default_factory=list)


class TaskStep(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    title: str
    description: str | None = None
    status: str


class Task(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    title: str
    description: str | None
    goal: str | None
    status: str
    steps: list[TaskStep]
    updated_at: str
    spec_revision: int
    constraints: list[str]
    success_criteria: list[str]


class TaskResult(BaseModel):
    task: Task


class TaskListResult(BaseModel):
    tasks: list[Task]
    count: int


class AutomationSchedule(BaseModel):
    kind: ScheduleKind
    run_at: str | None = None
    interval_seconds: int | None = None
    cron_expr: str | None = None
    timezone: str = "UTC"


class AutomationCreateParams(ProjectParams, AutomationSchedule):
    title: NonBlank
    prompt: NonBlank
    conversation_id: NonBlank | None = None


class AutomationIdParams(ProjectParams):
    automation_id: NonBlank


class Automation(BaseModel):
    id: str
    project_id: str
    conversation_id: str | None
    title: str
    prompt: str
    status: str
    schedule: AutomationSchedule
    next_run_at: str | None
    last_run_at: str | None
    last_run_id: str | None
    created_at: str
    updated_at: str


class AutomationResult(BaseModel):
    automation: Automation


class AutomationListResult(BaseModel):
    automations: list[Automation]


class ComputerPermissionParams(EmptyParams):
    permission: ComputerPermission


class ComputerLease(BaseModel):
    busy: bool
    owner_run_id: str | None
    session_id: str | None
    acquired_at: str | None = None


class ComputerStatus(BaseModel):
    enabled: bool
    available: bool
    platform: str
    runtime: str | None
    reason: str | None
    helper_path: str
    permissions: dict[str, str]
    lease: ComputerLease | None


class ComputerObservation(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    session_id: str
    created_at: str
    screenshot_ref: str | None
    elements: list[dict[str, Any]] = Field(default_factory=list)
    windows: list[dict[str, Any]] = Field(default_factory=list)


class ObservationResult(BaseModel):
    run_id: str | None
    event_time: str | None
    observation: ComputerObservation | None


OPERATIONS_METHODS = {
    "approval.list": (StatusListParams, ApprovalListResult),
    "approval.get": (ApprovalIdParams, ApprovalResult),
    "approval.approve": (ApprovalDecisionParams, ApprovalResult),
    "approval.deny": (ApprovalDecisionParams, ApprovalResult),
    "permission_rule.list": (PermissionRuleListParams, PermissionRuleListResult),
    "permission_rule.revoke": (PermissionRuleIdParams, RevokePermissionResult),
    "computer.revoke_app_grant": (RunAppGrantParams, RevokePermissionResult),
    "artifact.list": (ArtifactListParams, ArtifactListResult),
    "artifact.get": (ArtifactIdParams, ArtifactResult),
    "automation.list": (ProjectParams, AutomationListResult),
    "automation.get": (AutomationIdParams, AutomationResult),
    "automation.create": (AutomationCreateParams, AutomationResult),
    "automation.pause": (AutomationIdParams, AutomationResult),
    "automation.resume": (AutomationIdParams, AutomationResult),
    "automation.cancel": (AutomationIdParams, AutomationResult),
    "task.list": (StatusListParams, TaskListResult),
    "task.get": (TaskIdParams, TaskResult),
    "task.spec_revise": (TaskSpecParams, TaskResult),
    "task.plan_accept": (TaskIdParams, TaskResult),
    "task.plan_reject": (TaskIdParams, TaskResult),
    "computer.status": (EmptyParams, ComputerStatus),
    "computer.request_permission": (ComputerPermissionParams, ComputerStatus),
    "computer.latest_observation": (EmptyParams, ObservationResult),
}
