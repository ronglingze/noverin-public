"""Evaluation records derived from the normal Application trace."""

from __future__ import annotations

import time
from datetime import datetime
from statistics import mean
from typing import Any


# Additive task metrics; OSWorld sums phases, report averages tasks.
# Missing observations remain None rather than being treated as zero.
ABLATION_METRICS = (
    "tool_failure_guidance_count",
    "model_requests", "context_limit_hits", "context_prepare_seconds", "prepared_input_tokens_estimated",
    "tool_schema_tokens_estimated", "tool_result_input_tokens_estimated",
    "compaction_before_tokens", "compaction_after_tokens", "summary_model_tokens", "summary_model_seconds",
    "background_compaction_wait_ms", "tool_batch_seconds", "tool_batch_count",
    "read_batch_seconds", "read_batch_count", "read_batch_calls", "parallel_read_batches",
    "code_mode_calls", "code_mode_child_calls", "memory_selected_items",
    "memory_context_tokens", "memory_retrieval_seconds", "memory_learning_tokens",
    "mcp_configured_servers", "mcp_start_attempts", "mcp_started_servers", "mcp_start_seconds",
)


def _sum_observed(rows: list[dict], key: str) -> int | float | None:
    values = [row.get(key) for row in rows]
    return sum(values) if values and all(isinstance(value, (int, float)) for value in values) else None


def ablation_metrics(events: list[dict], contexts: list[dict], usage: dict) -> dict[str, Any]:
    context_events = [e for e in events if e.get("type") == "context_prepared"]
    compacted = [c for c in contexts if c.get("compacted")]
    batches = [e["batch"] for e in events if e.get("type") == "tool_batch_completed" and isinstance(e.get("batch"), dict)]
    reads = [b for b in batches if b.get("read_batch")]
    calls = [e["tool_call"] for e in events if e.get("type") == "tool_call" and isinstance(e.get("tool_call"), dict)]
    parents = {str(c["id"]) for c in calls if c.get("name") == "execute_code" and c.get("id")}
    memory_event = next((e for e in events if e.get("type") == "memory_retrieval"), {})
    memory = memory_event.get("memory") or {}
    mcp = next((e["mcp_startup"] for e in events if e.get("type") == "mcp_startup_stats"
                and isinstance(e.get("mcp_startup"), dict)), {})
    learning = [usage.get(role, {}).get("total_tokens") for role in
                ("memory_reflection", "memory_maintenance", "skill_learning")]
    summaries = [e for e in events if e.get("type") == "auxiliary_model_completed" and e.get("role") == "context_summary"]
    sizes = [c["prepared_input_tokens"] for c in contexts if isinstance(c.get("prepared_input_tokens"), int)]
    return {
        "model_requests": sum(e.get("type") == "model_request" for e in events),
        "tool_failure_guidance_count": sum(e.get("type") == "tool_failure_guidance" for e in events),
        "context_prepare_seconds": _sum_observed(context_events, "context_prepare_seconds"),
        "prepared_input_tokens_estimated": _sum_observed(contexts, "prepared_input_tokens"),
        "mean_request_input_tokens_estimated": mean(sizes) if sizes else None,
        "peak_request_input_tokens_estimated": max(sizes, default=None),
        "tool_schema_tokens_estimated": _sum_observed(contexts, "tool_schema_tokens_estimated"),
        "tool_result_input_tokens_estimated": _sum_observed([c.get("breakdown") or {} for c in contexts], "tool_results"),
        "compaction_before_tokens": _sum_observed(compacted, "original_estimated_tokens"),
        "compaction_after_tokens": _sum_observed(compacted, "prepared_input_tokens"),
        "summary_model_tokens": (usage.get("context_summary") or {}).get("total_tokens"),
        "summary_model_seconds": _sum_observed(summaries, "elapsed_seconds"),
        "background_compaction_wait_ms": _sum_observed(contexts, "background_compaction_wait_ms"),
        "tool_batch_seconds": _sum_observed(batches, "seconds"),
        "tool_batch_count": len(batches) if batches else None,
        "read_batch_seconds": _sum_observed(reads, "seconds"),
        "read_batch_count": len(reads) if batches else None,
        "read_batch_calls": (_sum_observed(reads, "calls") if reads else 0) if batches else None,
        "parallel_read_batches": sum(bool(b.get("parallel")) for b in reads) if batches else None,
        "code_mode_calls": len(parents),
        "code_mode_child_calls": sum(str(c.get("id", "")).split(":code:", 1)[0] in parents
                                     and ":code:" in str(c.get("id", "")) for c in calls),
        "memory_selected_items": (len(memory.get("memory_ids", [])) + len(memory.get("wiki_ids", []))) if memory else None,
        "memory_context_tokens": memory.get("tokens"),
        "memory_retrieval_seconds": memory_event.get("memory_retrieval_seconds"),
        "memory_learning_tokens": sum(learning) if all(isinstance(v, int) for v in learning) else None,
        "mcp_configured_servers": mcp.get("configured"),
        "mcp_start_attempts": mcp.get("attempts"),
        "mcp_started_servers": mcp.get("successes"),
        "mcp_start_seconds": mcp.get("seconds"),
    }


def trace_metrics(trace: dict[str, Any]) -> dict[str, Any]:
    events = trace.get("events", [])
    info = trace.get("trace", {})
    usage = trace.get("usage_summary", {})
    results = [e["tool_result"] for e in events
               if e.get("type") == "tool_result" and isinstance(e.get("tool_result"), dict)]
    contexts = [e["context"] for e in events if e.get("type") == "context_prepared" and e.get("context")]
    requests: dict[int, datetime] = {}
    model_seconds = 0.0
    timed_calls = 0
    for event in events:
        if event.get("type") not in {"model_request", "assistant_message"} or not event.get("event_time"):
            continue
        stamp = datetime.fromisoformat(event["event_time"].replace("Z", "+00:00"))
        step = event.get("step")
        if event["type"] == "model_request":
            requests[step] = stamp
        elif step in requests:
            model_seconds += max(0.0, (stamp - requests.pop(step)).total_seconds())
            timed_calls += 1
    return {
        **ablation_metrics(events, contexts, usage),
        "context_limit_hits": int(info["stop_reason"] == "context_limit") if info.get("stop_reason") is not None else None,
        "model_request_seconds": round(model_seconds, 3) if timed_calls else None,
        "timed_model_calls": timed_calls,
        "tool_seconds": round(sum(r.get("duration_ms", 0) or 0 for r in results) / 1000, 3),
        "run_id": info.get("run_id"),
        "status": info.get("status"),
        "stop_reason": info.get("stop_reason"),
        "provider": info.get("provider"),
        "model": info.get("model"),
        "steps": info.get("steps"),
        "usage": usage.get("provider_total"),
        "main_agent_usage": usage.get("main_agent"),
        "tool_calls": sum(e.get("type") == "tool_call" for e in events),
        "tool_successes": sum(r.get("success") is True for r in results),
        "tool_failures": sum(r.get("success") is False for r in results),
        "uncertain_tools": sum(r.get("outcome") == "uncertain" for r in results),
        "memory_retrieval": next((e.get("memory") for e in events if e.get("type") == "memory_retrieval"), None),
        "memory_search_calls": sum(e.get("type") in {"memory_search", "wiki_search"} for e in events),
        "memory_reads": sum(e.get("type") in {"memory_read", "wiki_read"} for e in events),
        "memory_learning_usage": [e.get("usage") for e in events if e.get("type") == "auxiliary_model_completed"
                                  and str(e.get("role", "")).startswith("memory_")],
        "context_compactions": sum(bool(c.get("compacted")) for c in contexts),
        "compaction_policy": next((c["compaction_policy"] for c in contexts if c.get("compaction_policy")), None),
        "background_compaction_started": sum(bool(c.get("background_compaction_started")) for c in contexts),
        "background_compaction_applied": sum(bool(c.get("background_compaction_applied")) for c in contexts),
        "progressive_appends": sum(c.get(key) == "step_progressive" for c in contexts
                                   for key in ("summary_action", "background_summary_action")),
        "hybrid_merges": sum(c.get(key) == "step_hybrid_merge" for c in contexts
                             for key in ("summary_action", "background_summary_action")),
    }


async def execute_task(
    app: Any,
    instance_id: str,
    instruction: str,
    *,
    before_send=None,
) -> tuple[dict, dict | None]:
    """Execute the real Application path; collect persisted events even on failure."""
    started = time.monotonic()
    cid = None
    rid = None
    error = None
    try:
        conversation = (await app.workspace.conversation_create({"title": instance_id}))["conversation"]
        cid = conversation["id"]
        if before_send is not None:
            await before_send(conversation)
        response = await app.conversation_send({"conversation_id": cid, "content": instruction})
        rid = response["result"]["run_id"]
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    trace = None
    if cid is not None:
        try:
            if rid is None:
                runs = (await app.run_list({"conversation_id": cid, "limit": 1}))["runs"]
                rid = runs[0]["id"] if runs else None
            if rid is not None:
                trace = await app.trace_get({"run_id": rid})
        except Exception as exc:
            error = error or f"Trace collection failed: {type(exc).__name__}: {exc}"
    metrics = trace_metrics(trace) if trace is not None else {"run_id": rid, "status": None, "usage": None}
    metrics.update(instance_id=instance_id, elapsed_seconds=round(time.monotonic() - started, 3), error=error)
    if metrics.get("status") != "completed" and not error:
        metrics["error"] = metrics.get("stop_reason") or "Run did not complete"
    return metrics, trace
