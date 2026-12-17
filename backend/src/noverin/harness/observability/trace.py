from typing import Any

from ...config import Settings
from ..policy import RunBudget
from .events import public_event
from .evidence import EvidenceStore
from .usage import summarize_run_usage


async def build_trace(
    run: dict[str, Any], events: list[dict[str, Any]], *, settings: Settings,
    budget: RunBudget, checkpoint: dict | None, evidence: EvidenceStore,
    recovery: dict[str, bool | str | None], include_model_requests: bool,
) -> dict[str, Any]:
    usage_summary = summarize_run_usage(events, budget)
    usage = usage_summary["main_agent"]
    model_event = next(
        (e for e in events if e.get("type") in {"assistant_message", "context_prepared"}),
        None,
    )
    trace = {
        "run_id": run["id"],
        "conversation_id": run["conversation_id"],
        "project_id": run.get("project_id"),
        "status": run["status"],
        "started_at": run["started_at"] or run["created_at"],
        "completed_at": run["completed_at"],
        "provider": model_event.get("provider") if model_event else settings.provider,
        "model": model_event.get("model") if model_event else settings.model,
        "steps": max((e.get("step") or 0 for e in events), default=0),
        "stop_reason": run["stop_reason"],
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "total_tokens": usage["total_tokens"],
        "event_count": len(events),
    }
    visible_events = events if include_model_requests else [
        public_event(event)
        for event in events
    ]
    snapshot = checkpoint["state"].get("workspace") if checkpoint else None
    return {
        "trace": trace, "events": visible_events, "usage_summary": usage_summary,
        "evidence": await evidence.search("", run_id=run["id"], limit=100),
        "checkpoint_available": checkpoint is not None,
        "checkpoint_workspace": snapshot.get("path") if isinstance(snapshot, dict) else None,
        "recovery": recovery,
    }
