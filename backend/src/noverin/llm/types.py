import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

DeltaSink = Callable[[str], Awaitable[None]]


def parse_model_tool_call(call_id: str, name: str, arguments: Any, *, truncated: bool = False) -> dict[str, Any]:
    error = "Model output was truncated. Reissue the tool call with complete arguments." if truncated else None
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            arguments = None
    if not isinstance(arguments, dict):
        arguments = {}
        error = error or "Tool arguments must be a JSON object"
    call = {"id": call_id, "name": name, "arguments": arguments}
    if error:
        call["argument_error"] = error
    return call


@dataclass
class ModelReply:
    content: str | None
    reasoning: str | None
    tool_calls: list[dict[str, Any]]
    usage: dict[str, int]
    stop_reason: str | None = None

    @property
    def truncated(self) -> bool:
        return self.stop_reason in {
            "length", "max_tokens", "model_context_window_exceeded", "incomplete", "stream_interrupted",
        }


class ModelGateway(Protocol):
    async def complete(
        self, messages: list[dict], extra_tools: list[dict], base_tools: list[dict],
        *, on_text_delta: DeltaSink, on_reasoning_delta: DeltaSink,
        max_output_tokens: int | None = None,
    ) -> ModelReply: ...
