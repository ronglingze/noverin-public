from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ..util import EVENT_VERSION

PROTOCOL_VERSION = 1


class RpcRequest(BaseModel):
    jsonrpc: Literal["2.0"]
    id: str | StrictInt | None = None
    method: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class RpcFault(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


class RpcErrorData(BaseModel):
    code: int
    message: str
    data: Any = None


class RpcFailure(BaseModel):
    jsonrpc: Literal["2.0"]
    id: str | int | None
    error: RpcErrorData


class RpcSuccess(BaseModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: str | int
    result: Any


class ReplayRequest(BaseModel):
    run_id: str = Field(min_length=1)
    after_sequence: int = Field(default=0, ge=0)
    limit: int = Field(default=250, ge=1, le=1000)


class FileChange(BaseModel):
    path: str
    diff: str | None
    preview_limited: bool


class EventToolCall(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str | None = None
    name: str
    arguments: dict[str, Any] | None = None


class EventToolResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    tool_call_id: str | None = None
    tool_name: str | None = None
    success: bool | None = None
    output: Any = None
    error: str | None = None
    duration_ms: int | None = None
    file_change: FileChange | None = None
    outcome: Literal["uncertain"] | None = None


class EventMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: str | None = None
    content: str | None = None
    tool_calls: list[EventToolCall] | None = None


class ContextBreakdown(BaseModel):
    system: int
    messages: int
    tool_results: int
    tool_schemas: int


class ContextSnapshot(BaseModel):
    estimated_tokens: int
    original_estimated_tokens: int
    prepared_input_tokens: int
    image_attached: bool | None = None
    image_tokens_estimated: int | None = None
    context_window: int | None
    reserved_output_tokens: int | None = None
    max_input_tokens: int | None
    working_input_budget: int | None
    tool_result_budget_tokens: int | None
    tool_schema_tokens_estimated: int
    tool_result_tokens_before: int | None
    tool_result_tokens_after: int | None
    breakdown: ContextBreakdown
    compacted: bool
    compaction_stage: str
    summary_validated: bool
    summary_updated: bool
    dropped_messages: int
    compaction_policy: dict[str, Any] | None = None
    background_compaction_enabled: bool | None = None
    summary_action: str | None = None
    background_summary_action: str | None = None
    background_compaction_started: bool | None = None
    background_compaction_applied: bool | None = None
    background_compaction_wait_ms: int | None = None


class EventError(BaseModel):
    model_config = ConfigDict(extra="allow")
    type: str | None = None
    message: str | None = None


class RunEvent(BaseModel):
    model_config = ConfigDict(extra="allow")

    event_id: str
    run_id: str
    conversation_id: str | None
    project_id: str
    sequence: int = Field(ge=1)
    version: Literal[1] = EVENT_VERSION
    type: str
    event_time: str
    step: int | None = None
    provider: str | None = None
    model: str | None = None
    role: str | None = None
    usage: dict[str, int | None] | None = None
    context: ContextSnapshot | None = None
    tool_call: EventToolCall | None = None
    tool_result: EventToolResult | None = None
    message: EventMessage | None = None
    error: EventError | str | None = None
    entry_version: int | None = None


class ReplayResponse(BaseModel):
    events: list[RunEvent]
    next_cursor: int
    has_more: bool


def required(params: dict[str, Any], key: str) -> Any:
    value = params.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise RpcFault(-32602, f"Missing or invalid parameter: {key}")
    return value
