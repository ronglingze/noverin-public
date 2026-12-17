from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .protocol import RunEvent

NonBlank = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
RunMode = Literal["normal", "plan"]
RunStatus = Literal["pending", "running", "completed", "failed", "cancelled", "interrupted"]


class EmptyParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectParams(EmptyParams):
    project_id: NonBlank | None = None


class ProjectCreateParams(EmptyParams):
    name: NonBlank
    workspace: NonBlank


class ProjectUpdateParams(ProjectParams):
    project_id: NonBlank
    name: NonBlank | None = None
    workspace: NonBlank | None = None


class Project(BaseModel):
    id: str
    name: str
    workspace: str
    created_at: str
    updated_at: str


class ProjectResult(BaseModel):
    project: Project


class ProjectListResult(BaseModel):
    projects: list[Project]
    default_project_id: str


class ProjectListParams(ProjectParams):
    limit: int = 100


class ConversationIdParams(EmptyParams):
    conversation_id: NonBlank


class ConversationCreateParams(ProjectParams):
    title: str | None = None


class ConversationSearchParams(ProjectListParams):
    query: NonBlank


class ConversationRenameParams(ConversationIdParams):
    title: NonBlank


class ConversationMoveParams(ConversationIdParams):
    project_id: NonBlank


class ConversationSendParams(ConversationIdParams):
    project_id: NonBlank | None = None
    content: NonBlank
    mode: RunMode = "normal"


class Conversation(BaseModel):
    id: str
    project_id: str
    title: str
    created_at: str
    updated_at: str
    message_count: int


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any]


class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str | None
    name: str | None = None
    reasoning: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)


class ConversationResult(BaseModel):
    conversation: Conversation


class ConversationDetail(ConversationResult):
    messages: list[Message]


class ConversationListResult(BaseModel):
    conversations: list[Conversation]


class MessageMatch(BaseModel):
    message_id: int
    conversation_id: str
    title: str | None
    role: str
    content: str
    created_at: str


class ConversationSearchResult(BaseModel):
    matches: list[MessageMatch]


class DeleteResult(BaseModel):
    deleted: bool


class RunIdParams(EmptyParams):
    run_id: NonBlank


class RunListParams(ProjectListParams):
    conversation_id: NonBlank | None = None
    status: RunStatus | None = None


class DesktopTarget(BaseModel):
    app: str | None = None
    app_id: str | None = None
    window_id: str | None = None
    window_title: str | None = None
    foreground: bool = False
    reusable: bool = False


class RunDesktop(BaseModel):
    state: Literal["active", "pausing", "paused"]
    reason: str | None = None
    target: DesktopTarget | None = None
    app_granted: bool = False


class Run(BaseModel):
    id: str
    project_id: str
    conversation_id: str | None
    status: RunStatus
    user_message: str
    mode: RunMode
    created_at: str
    started_at: str | None
    updated_at: str
    completed_at: str | None
    error: str | None
    stop_reason: str | None
    recovered_from_run_id: str | None
    source: str | None
    source_id: str | None
    scheduled_for: str | None
    triggered_at: str | None
    configuration: dict[str, Any]
    desktop: RunDesktop | None = None


class RunResult(BaseModel):
    run: Run


class RunListResult(BaseModel):
    runs: list[Run]


class RunOutput(BaseModel):
    run_id: str
    final_message: Message
    messages: list[Message]
    steps: int
    stop_reason: str
    usage: dict[str, int]
    error: str | None
    plan_task_id: str | None


class ConversationSendResult(RunResult):
    conversation_id: str
    content: str | None
    result: RunOutput
    plan_task_id: str | None


class RunRecoveryResult(RunResult):
    recovered_from_run_id: str
    result: RunOutput


class TraceParams(RunIdParams):
    include_model_requests: bool = False


class TraceSummary(BaseModel):
    run_id: str
    conversation_id: str | None
    project_id: str
    status: RunStatus
    started_at: str
    completed_at: str | None
    provider: str
    model: str
    steps: int
    stop_reason: str | None
    input_tokens: int
    output_tokens: int
    total_tokens: int
    event_count: int


class TraceRecovery(BaseModel):
    available: bool
    reason: str | None


class ModelUsage(BaseModel):
    input_tokens: int
    output_tokens: int
    total_tokens: int
    model_calls: int
    cached_input_tokens: int | None
    uncached_input_tokens: int | None
    cache_read_input_tokens: int | None
    cache_write_input_tokens: int | None


class RunBudgetSummary(BaseModel):
    run_budget_status: str
    run_budget_reason: str | None
    run_budget_chargeable_tokens: int
    run_budget_model_calls: int
    run_budget_warning_tokens: int
    run_budget_finalization_tokens: int
    run_budget_hard_tokens: int
    run_budget_warning_model_calls: int
    run_budget_finalization_model_calls: int
    run_budget_hard_model_calls: int


class RunUsageSummary(BaseModel):
    main_agent: ModelUsage
    context_summary: ModelUsage
    memory_reflection: ModelUsage
    memory_maintenance: ModelUsage
    skill_learning: ModelUsage
    provider_total: ModelUsage
    budget: RunBudgetSummary


class Evidence(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    run_id: str
    kind: str
    created_at: str
    content_sha256: str
    data: dict[str, Any]


class RunTraceResult(BaseModel):
    trace: TraceSummary
    events: list[RunEvent]
    usage_summary: RunUsageSummary
    evidence: list[Evidence]
    checkpoint_available: bool
    checkpoint_workspace: str | None
    recovery: TraceRecovery


WORKBENCH_METHODS = {
    "project.list": (EmptyParams, ProjectListResult),
    "project.get": (ProjectParams, ProjectResult),
    "project.create": (ProjectCreateParams, ProjectResult),
    "project.update": (ProjectUpdateParams, ProjectResult),
    "conversation.list": (ProjectListParams, ConversationListResult),
    "conversation.create": (ConversationCreateParams, ConversationResult),
    "conversation.get": (ConversationIdParams, ConversationDetail),
    "conversation.search": (ConversationSearchParams, ConversationSearchResult),
    "conversation.rename": (ConversationRenameParams, ConversationDetail),
    "conversation.move": (ConversationMoveParams, ConversationResult),
    "conversation.delete": (ConversationIdParams, DeleteResult),
    "conversation.send": (ConversationSendParams, ConversationSendResult),
    "run.list": (RunListParams, RunListResult),
    "run.get": (RunIdParams, RunResult),
    "run.interrupt": (RunIdParams, RunResult),
    "run.pause": (RunIdParams, RunResult),
    "run.resume": (RunIdParams, RunResult),
    "run.cancel": (RunIdParams, RunResult),
    "run.recover": (RunIdParams, RunRecoveryResult),
    "trace.get": (TraceParams, RunTraceResult),
}
