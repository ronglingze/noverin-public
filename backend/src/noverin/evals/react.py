"""Independent, evaluation-only ReAct loop with native function calling.

Share provider adapters, tool schemas/validation, screenshot encoding and metric
format with Noverin, but never invoke Application or AgentRuntime. Each task
starts from scratch; the complete text history is retained until the hard limit.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from ..config import Settings
from ..harness.context.manager import ContextLimitError, TokenEstimator, context_window
from ..harness.context.messages import system_prompt
from ..harness.observability.usage import _aggregate_usages
from ..harness.tools.dispatcher import ToolDispatcher, ToolRunner
from ..llm.client import ModelClient
from ..util import now
from .metrics import trace_metrics


async def _noop(*args: Any) -> None:
    """No persistent execution journal in the baseline."""


async def execute_react(
    settings: Settings, runner: ToolRunner, instance_id: str, instruction: str,
    *, model: Any = None, timeout_seconds: float = 1800,
    context_window_override: int | None = None,
    prepare_image: Callable[[list[dict], int], tuple[dict | None, int]] | None = None,
    tool_episode_ended: Callable[[], bool] | None = None,
    output_reserve: int = 8192,
    context_observer: Callable[[int, dict, float], None] | None = None,
    event_observer: Callable[[str, int, dict], None] | None = None,
    finish_observer: Callable[[], None] | None = None,
) -> tuple[dict, dict]:
    """Run a plain model -> tool -> observation loop in the same task environment."""
    started = time.monotonic()
    run_id = uuid.uuid4().hex
    settings.ensure_dirs()
    estimator = TokenEstimator()
    window = context_window_override or context_window(settings.provider, settings.model)
    reserve = min(output_reserve, max(1, window // 4)) if context_window_override is not None else output_reserve
    client = model if model is not None else ModelClient(settings, {"max_output_tokens": reserve})
    dispatcher = ToolDispatcher(runner, _noop, _noop)
    base_tools, extra_tools = dispatcher.freeze("normal")
    definitions = {item["function"]["name"]: item["function"] for item in (*base_tools, *extra_tools)}
    schema_tokens = estimator.count_text(json.dumps([*base_tools, *extra_tools], ensure_ascii=False))
    messages: list[dict] = [
        {"role": "system", "content": system_prompt("normal")},
        {"role": "user", "content": instruction},
    ]
    usage = dict.fromkeys(("input_tokens", "output_tokens", "total_tokens"), 0)
    events: list[dict] = []
    steps = 0
    status, stop_reason, error = "failed", "max_steps", None

    def record(kind: str, step: int, **fields: Any) -> None:
        events.append({"type": kind, "step": step, "event_time": now(), **fields})
        if event_observer is not None:
            event_observer(kind, step, {"run_id": run_id, **fields})

    try:
        async with asyncio.timeout(timeout_seconds):
            for step in range(1, min(settings.max_steps, settings.run_hard_model_calls) + 1):
                # No rolling summary, clipping, memory injection or automatic
                # finalization. Stop rather than silently alter the history.
                context_started = time.perf_counter()
                input_tokens = estimator.count_messages(messages) + schema_tokens
                available = window - reserve - input_tokens
                remaining = None
                if settings.run_hard_tokens:
                    remaining = settings.run_hard_tokens - usage["input_tokens"] - usage["output_tokens"]
                    if remaining <= 0:
                        stop_reason = "run_budget"
                        break
                if available < 0:
                    stop_reason = "context_limit"
                    break
                image, image_tokens = None, 0
                if prepare_image is not None:
                    image, image_tokens = prepare_image(messages, available)
                    context = {
                        "prepared_input_tokens": input_tokens + image_tokens,
                        "context_window": window,
                        "tool_schema_tokens_estimated": schema_tokens,
                        "image_attached": image is not None,
                        "image_tokens_estimated": image_tokens,
                    }
                    context_seconds = time.perf_counter() - context_started
                    record("context_prepared", step, context=context, context_prepare_seconds=context_seconds)
                    if context_observer is not None:
                        context_observer(step, context, context_seconds)
                output_limit = reserve if remaining is None else min(reserve, remaining - input_tokens - image_tokens)
                if output_limit <= 0:
                    stop_reason = "run_budget"
                    break
                steps = step
                record("model_request", step)
                reply = await client.complete(
                    [*messages, image] if image else list(messages), extra_tools, base_tools,
                    on_text_delta=_noop, on_reasoning_delta=_noop, max_output_tokens=output_limit,
                )
                for key in usage:
                    usage[key] += reply.usage.get(key, 0)
                record("assistant_message", step, usage=reply.usage, model_stop_reason=reply.stop_reason, message={
                    "role": "assistant", "content": reply.content, "reasoning": reply.reasoning,
                    "tool_calls": reply.tool_calls,
                })
                assistant: dict[str, Any] = {"role": "assistant", "content": reply.content or ""}
                if settings.provider == "deepseek" and reply.reasoning:
                    assistant["reasoning"] = reply.reasoning
                if reply.tool_calls:
                    assistant["tool_calls"] = [
                        {"id": call["id"], "type": "function", "function": {
                            "name": call["name"], "arguments": json.dumps(call["arguments"], ensure_ascii=False),
                        }} for call in reply.tool_calls
                    ]
                messages.append(assistant)
                # Keep the same hard budget as Noverin. No action is allowed
                # after a model response exhausts that budget.
                if (step >= settings.run_hard_model_calls or
                    (settings.run_hard_tokens and usage["input_tokens"] + usage["output_tokens"] >= settings.run_hard_tokens)):
                    stop_reason = "run_budget"
                    break
                if reply.truncated:
                    stop_reason = "output_truncated"
                    break
                if not reply.tool_calls:
                    status, stop_reason = "completed", "completed"
                    break
                batch_started = time.perf_counter()
                batch_calls = 0
                for call in reply.tool_calls:
                    record("tool_call", step, tool_call=call)
                    batch_calls += 1
                    result = await dispatcher.dispatch(run_id, step, call, "normal", definitions=definitions)
                    details = asdict(result)
                    if result.uncertain:
                        details["outcome"] = "uncertain"
                    record("tool_result", step, tool_result={**details, "tool_call_id": call["id"],
                                                              "tool_name": call["name"]})
                    content = result.output or result.error or ""
                    if result.error and result.output:
                        content = f"{result.error}\n{result.output}"
                    messages.append({
                        "role": "tool", "name": call["name"], "tool_call_id": call["id"],
                        "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
                    })
                    if result.uncertain:
                        stop_reason = "tool_outcome_unknown"
                        break
                    if tool_episode_ended is not None and tool_episode_ended():
                        status, stop_reason = "completed", "completed"
                        break
                if batch_calls == len(reply.tool_calls):
                    record("tool_batch_completed", step, batch={
                        "seconds": time.perf_counter() - batch_started, "calls": batch_calls,
                        "read_batch": batch_calls > 1 and all(c["name"] in {"read", "ls", "grep", "find"}
                                                           for c in reply.tool_calls), "parallel": False,
                    })
                if stop_reason in {"tool_outcome_unknown", "completed"}:
                    break
    except Exception as exc:
        stop_reason = ("timeout" if isinstance(exc, TimeoutError) else
                       "context_limit" if isinstance(exc, ContextLimitError) else "execution_error")
        error = f"{type(exc).__name__}: {exc}"

    finally:
        if finish_observer is not None:
            finish_observer()
    measured_usage = _aggregate_usages([e["usage"] for e in events if e["type"] == "assistant_message"])
    trace = {
        "trace": {"run_id": run_id, "status": status, "stop_reason": stop_reason,
                  "provider": settings.provider, "model": settings.model, "steps": steps},
        "usage_summary": {"provider_total": measured_usage, "main_agent": measured_usage},
        "events": events,
    }
    metrics = trace_metrics(trace)
    metrics.update(instance_id=instance_id, method="react",
                   elapsed_seconds=round(time.monotonic() - started, 3),
                   error=error or (stop_reason if status != "completed" else None))
    return metrics, trace
