from dataclasses import dataclass, field
from typing import Any

from ...util import dumps
from ...llm.types import ModelReply


@dataclass
class RunState:
    messages: list[dict]
    usage: dict[str, int] = field(default_factory=lambda: dict.fromkeys(("input_tokens", "output_tokens", "total_tokens"), 0))
    next_step: int = 1
    plan_task_id: str | None = None
    model_calls: int = 0

    def count_model_call(self, usage: dict[str, int]) -> None:
        self.model_calls += 1
        for key in self.usage:
            self.usage[key] += usage.get(key, 0)

    def append_reply(self, reply: ModelReply, *, provider: str) -> None:
        message: dict[str, Any] = {"role": "assistant", "content": reply.content or ""}
        if provider == "deepseek" and reply.reasoning:
            message["reasoning"] = reply.reasoning
        if reply.tool_calls:
            message["tool_calls"] = [
                {"id": call["id"], "type": "function", "function": {
                    "name": call["name"], "arguments": dumps(call["arguments"]),
                }}
                for call in reply.tool_calls
            ]
        self.messages.append(message)
