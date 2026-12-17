import hashlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any

from ...util import EVENT_VERSION, dumps, now, uid
from ..tools.dispatcher import ToolResult
from ...llm.types import DeltaSink, ModelReply

Broadcast = Callable[[str, dict], Awaitable[None]]
logger = logging.getLogger(__name__)


def public_event(event: dict) -> dict:
    return {key: value for key, value in event.items() if key != "request"}


class RuntimeTrace:
    """Persist Run activity and send incremental model output to subscribers."""

    def __init__(
        self, *, record: Callable[..., Awaitable[dict]], stream: Broadcast,
        record_evidence: Callable[..., Awaitable[dict]],
        observe_tool_result: Callable[..., None],
    ):
        self.record = record
        self.stream = stream
        self.record_evidence = record_evidence
        self.observe_tool_result = observe_tool_result

    async def model_request(
        self, run: dict[str, Any], step: int, *, messages: list[dict], tools: list[dict], provider: str, model: str,
        checkpoint: dict,
    ) -> None:
        request = {"messages": messages, "tools": tools, "provider": provider, "model": model}
        await self.record(
            run, "model_request", step=step, request=request, checkpoint=checkpoint,
            request_sha256=hashlib.sha256(dumps(request).encode("utf-8")).hexdigest(),
        )

    async def model_reply(
        self, run: dict[str, Any], step: int, reply: ModelReply, *, provider: str, model: str, checkpoint: dict,
    ) -> None:
        message = {
            "role": "assistant", "content": reply.content, "reasoning": reply.reasoning, "tool_calls": reply.tool_calls,
        }
        await self.record(
            run, "assistant_message", step=step, message=message, tool_call=None, tool_result=None,
            usage=reply.usage, provider=provider, model=model, model_stop_reason=reply.stop_reason,
            checkpoint=checkpoint, conversation_message=message,
        )

    def delta_sinks(self, run: dict[str, Any], step: int) -> tuple[DeltaSink, DeltaSink]:
        # Deltas update the live UI; the assembled assistant message below
        # is the durable conversation and trace record.
        async def emit_delta(kind: str, delta: str) -> None:
            await self.stream("agent.event", {
                "event_id": uid(), "run_id": run["id"], "conversation_id": run["conversation_id"],
                "project_id": run["project_id"], "type": kind, "version": EVENT_VERSION,
                "step": step, "delta": delta, "event_time": now(),
            })

        async def on_text_delta(delta: str) -> None:
            await emit_delta("assistant_delta", delta)

        async def on_reasoning_delta(delta: str) -> None:
            await emit_delta("reasoning_delta", delta)

        return on_text_delta, on_reasoning_delta

    async def tool_finished(
        self, run: dict[str, Any], step: int, call: dict[str, Any], tool: ToolResult, plan_task_id: str | None,
        checkpoint: Callable[[dict], dict] | None, *, nested: bool = False,
    ) -> dict[str, Any]:
        output, success, error, duration_ms = tool.output, tool.success, tool.error, tool.duration_ms
        file_change = {"file_change": asdict(tool.file_change)} if tool.file_change else {}
        content = output or error or ""
        if error and output:
            content = f"{error}\n{output}"
        tool_message = {
            "role": "tool",
            "content": content,
            "name": call["name"],
            "tool_call_id": call["id"],
        }
        result_data = {
            "tool_call_id": call["id"], "tool_name": call["name"],
            "success": success, "output": output, "error": error, "duration_ms": duration_ms,
        }
        if tool.uncertain:
            result_data["outcome"] = "uncertain"
        await self.record(
            run, "tool_result", step=step, message=None, tool_call=None,
            tool_result={**result_data, **file_change}, usage=None,
            conversation_message=None if nested else tool_message,
            checkpoint=checkpoint(tool_message) if checkpoint and not nested else None,
        )
        try:
            await self.record_evidence(
                run["id"], "tool_result", {
                    **result_data, "arguments": call["arguments"],
                    "task_id": plan_task_id, "task_step": step, **file_change,
                },
            )
        except Exception as exc:
            # The result and its recovery boundary are already durable.
            logger.warning("Could not save tool Evidence for Run %s step %s (%s)", run["id"], step, type(exc).__name__)
        self.observe_tool_result(
            run_id=run["id"], tool_name=call["name"], success=success, output=output, error=error,
            uncertain=tool.uncertain,
        )
        return tool_message
