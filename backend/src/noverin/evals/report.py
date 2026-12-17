"""Summarize evaluation metrics and official grades without treating Run completion as success."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import mean
from typing import Any

# Raw per-task diagnostics remain available; aggregate only decision-relevant metrics.
REPORT_METRICS = (
    "context_prepare_seconds", "prepared_input_tokens_estimated",
    "mean_request_input_tokens_estimated", "peak_request_input_tokens_estimated",
    "tool_schema_tokens_estimated", "tool_result_input_tokens_estimated",
    "summary_model_tokens", "summary_model_seconds", "background_compaction_wait_ms",
    "tool_batch_seconds", "read_batch_calls", "parallel_read_batches",
    "code_mode_calls", "code_mode_child_calls", "memory_context_tokens",
    "memory_retrieval_seconds", "memory_learning_tokens",
    "mcp_start_attempts", "mcp_started_servers", "mcp_start_seconds",
)


def load_records(path: Path) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    # A crash between sidecar and prediction writes can leave a repeated metric
    # after resume. The last record for an instance is the latest attempt.
    return list({row["instance_id"]: row for row in rows}.values())


def summarize(rows: list[dict], official: dict | None = None) -> dict[str, Any]:
    ids = {row["instance_id"] for row in rows}
    if official is not None:
        resolved = set(official["resolved_ids"])
        if resolved - ids or ("submitted_ids" in official and set(official["submitted_ids"]) != ids):
            raise ValueError("Official report and metrics cover different task IDs")
        excluded = set(official.get("error_ids", [])) | set(official.get("infra_failure_ids", [])) | set(official.get("incomplete_ids", []))
        excluded |= {row["instance_id"] for row in rows if row.get("infrastructure_error")}
        graded = (resolved | set(official.get("unresolved_ids", ids - resolved))) - excluded
        scores = [1.0 if row["instance_id"] in resolved else 0.0 for row in rows if row["instance_id"] in graded]
    else:
        scores = [float(row["score"]) for row in rows if row.get("score") is not None]
    metric_rows = [row for row in rows if not row.get("attempt_metrics_incomplete")]
    usage_rows = [row for row in rows if not row.get("usage_incomplete")]
    elapsed = [float(row["elapsed_seconds"]) for row in metric_rows if row.get("elapsed_seconds") is not None]
    token_counts = [int(row["usage"]["total_tokens"]) for row in usage_rows
                    if isinstance(row.get("usage"), dict) and row["usage"].get("total_tokens") is not None]
    output_counts = [row["usage"]["output_tokens"] for row in usage_rows
                     if isinstance(row.get("usage"), dict) and row["usage"].get("output_tokens") is not None]
    steps = [row["steps"] for row in metric_rows if row.get("steps") is not None]
    methods = {row.get("method", "noverin") for row in rows}
    if len(methods) > 1:
        raise ValueError("Cannot summarize mixed evaluation methods")
    ablations = {row.get("ablation", "full") for row in rows}
    if len(ablations) > 1:
        raise ValueError("Cannot summarize mixed ablation modes")
    input_counts = [row["usage"]["input_tokens"] for row in usage_rows
                    if isinstance(row.get("usage"), dict) and row["usage"].get("input_tokens") is not None]
    model_calls = [row.get("model_requests", row.get("timed_model_calls")) for row in metric_rows
                   if not row.get("usage_incomplete")
                   and row.get("model_requests", row.get("timed_model_calls")) is not None]
    ablation_means = {}
    for key in REPORT_METRICS:
        samples = [row[key] for row in metric_rows if isinstance(row.get(key), (int, float))]
        ablation_means["mean_" + key] = mean(samples) if samples else None
        ablation_means[key + "_samples"] = len(samples)
    compacted = [row for row in metric_rows if isinstance(row.get("compaction_before_tokens"), (int, float))
                 and isinstance(row.get("compaction_after_tokens"), (int, float)) and row["compaction_before_tokens"] > 0]
    before = sum(row["compaction_before_tokens"] for row in compacted)
    after = sum(row["compaction_after_tokens"] for row in compacted)
    read_batches = [row for row in metric_rows if isinstance(row.get("read_batch_seconds"), (int, float))
                    and isinstance(row.get("read_batch_count"), (int, float)) and row["read_batch_count"] > 0]
    read_count = sum(row["read_batch_count"] for row in read_batches)
    context_limits = [row["context_limit_hits"] for row in metric_rows if isinstance(row.get("context_limit_hits"), int)]
    overflow_tasks = sum(value > 0 for value in context_limits)
    calls = sum(int(row.get("tool_calls") or 0) for row in metric_rows)
    success = sum(int(row.get("tool_successes") or 0) for row in metric_rows)
    failure = sum(int(row.get("tool_failures") or 0) for row in metric_rows)
    cache_rows = [row["usage"] for row in usage_rows if isinstance(row.get("usage"), dict)
                  and isinstance(row["usage"].get("cached_input_tokens"), int)
                  and isinstance(row["usage"].get("input_tokens"), int)
                  and 0 <= row["usage"]["cached_input_tokens"] <= row["usage"]["input_tokens"]]
    cache_input = sum(u["input_tokens"] for u in cache_rows)
    cached = sum(u["cached_input_tokens"] for u in cache_rows)
    uncached = [row["usage"]["uncached_input_tokens"] for row in usage_rows
                if isinstance(row.get("usage"), dict)
                and isinstance(row["usage"].get("uncached_input_tokens"), int)]
    phase_means = {}
    for key in ("environment_prepare_seconds", "docker_start_seconds", "tool_provision_seconds",
                "git_prepare_seconds", "model_request_seconds", "docker_cleanup_seconds",
                "worker_elapsed_seconds", "episode_elapsed_seconds"):
        sample_rows = rows if key in {"worker_elapsed_seconds", "docker_cleanup_seconds"} else metric_rows
        samples = [float(row[key]) for row in sample_rows if row.get(key) is not None]
        phase_means["mean_" + key] = mean(samples) if samples else None
    return {
        **phase_means,
        **ablation_means,
        "compaction_token_reduction_ratio": (before - after) / before if before else None,
        "compaction_samples": len(compacted),
        "context_limit_tasks": overflow_tasks,
        "context_limit_samples": len(context_limits),
        "context_limit_rate": overflow_tasks / len(context_limits) if context_limits else None,
        "mean_read_batch_wall_seconds": sum(row["read_batch_seconds"] for row in read_batches) / read_count if read_count else None,
        "observed_read_batches": read_count,
        "method": next(iter(methods), None),
        "ablation": next(iter(ablations), None),
        "mean_input_tokens": mean(input_counts) if input_counts else None,
        "mean_cached_input_tokens": mean([u["cached_input_tokens"] for u in cache_rows]) if cache_rows else None,
        "mean_uncached_input_tokens": mean(uncached) if uncached else None,
        "cache_hit_rate": cached / cache_input if cache_input else None,
        "cache_samples": len(cache_rows),
        "agent_failed_tasks": sum(bool(row.get("agent_error")) or
                                   (row.get("status") in {"failed", "error"}
                                    and not row.get("infrastructure_error")) for row in rows),
        "official_scoring_error_tasks": sum(bool(row.get("official_scoring_error")) for row in rows),
        "infrastructure_error_tasks": sum(bool(row.get("infrastructure_error")) for row in rows),
        "docker_cleanup_error_tasks": sum(bool(row.get("docker_cleanup_error")) for row in rows),
        "docker_cleanup_pending_tasks": sum(bool(row.get("docker_cleanup_pending")) for row in rows),
        "mean_model_calls": mean(model_calls) if model_calls else None,
        "model_call_samples": len(model_calls),
        "tasks": len(rows), "graded_tasks": len(scores),
        "ungraded_tasks": len(rows) - len(scores),
        "mean_score": mean(scores) if scores else None,
        "score_over_all_tasks": sum(scores) / len(rows) if scores and rows else None,
        "official_error_tasks": len(official.get("error_ids", [])) if official is not None else None,
        "official_infra_failure_tasks": len(official.get("infra_failure_ids", [])) if official is not None else None,
        "completed_runs": sum(row.get("status") == "completed" for row in rows),
        "trace_recovered_patch_tasks": sum(bool(row.get("trace_recovered_patch")) for row in rows),
        "recovered_infrastructure_tasks": sum(bool(row.get("recovered_infrastructure_attempts")) for row in rows),
        "incomplete_usage_tasks": sum(bool(row.get("usage_incomplete")) for row in rows),
        "incomplete_attempt_metrics_tasks": sum(bool(row.get("attempt_metrics_incomplete")) for row in rows),
        "mean_elapsed_seconds": mean(elapsed) if elapsed else None,
        "elapsed_samples": len(elapsed),
        "mean_provider_total_tokens": mean(token_counts) if token_counts else None,
        "token_samples": len(token_counts),
        "mean_output_tokens": mean(output_counts) if output_counts else None,
        "output_token_samples": len(output_counts),
        "mean_steps": mean(steps) if steps else None,
        "step_samples": len(steps),
        "tool_calls": calls, "tool_successes": success, "tool_failures": failure,
        "tool_success_rate": success / (success + failure) if success + failure else None,
        "uncertain_tools": sum(int(row.get("uncertain_tools") or 0) for row in metric_rows),
        "context_compactions": sum(int(row.get("context_compactions") or 0) for row in metric_rows),
    }


CORE_FIELDS = (
    "method", "ablation", "tasks", "graded_tasks", "ungraded_tasks",
    "mean_score", "score_over_all_tasks", "agent_failed_tasks", "infrastructure_error_tasks",
    "official_scoring_error_tasks", "trace_recovered_patch_tasks", "recovered_infrastructure_tasks",
    "incomplete_usage_tasks", "incomplete_attempt_metrics_tasks",
    "docker_cleanup_error_tasks", "docker_cleanup_pending_tasks",
    "mean_input_tokens", "mean_output_tokens", "mean_provider_total_tokens", "token_samples",
    "mean_model_calls", "model_call_samples", "mean_elapsed_seconds", "elapsed_samples",
    "mean_cached_input_tokens", "mean_uncached_input_tokens", "cache_hit_rate", "cache_samples",
)
EXECUTION_FIELDS = (
    "completed_runs", "mean_steps", "tool_calls", "tool_success_rate",
    "mean_model_request_seconds", "mean_tool_batch_seconds",
    "mean_environment_prepare_seconds", "mean_docker_start_seconds",
    "mean_tool_provision_seconds", "mean_git_prepare_seconds",
    "mean_docker_cleanup_seconds",
    "mean_worker_elapsed_seconds", "mean_episode_elapsed_seconds",
    "official_error_tasks", "official_infra_failure_tasks",
)
PROFILE_FIELDS = {
    "overall": EXECUTION_FIELDS,
    "context": EXECUTION_FIELDS + (
        "context_limit_rate", "context_limit_samples", "context_compactions",
        "compaction_token_reduction_ratio", "compaction_samples",
        "mean_summary_model_tokens", "mean_summary_model_seconds", "mean_background_compaction_wait_ms",
        "mean_context_prepare_seconds", "mean_request_input_tokens_estimated", "mean_peak_request_input_tokens_estimated",
    ),
    "memory": (
        "mean_memory_reuse_hit", "mean_recall_at_k", "recall_at_k_samples", "mean_reciprocal_rank", "reciprocal_rank_samples",
        "mean_learned_relevant_items", "mean_query_main_input_tokens",
        "mean_warmup_learning_tokens", "mean_sequence_total_tokens",
        "mean_post_run_wait_seconds", "mean_memory_retrieval_seconds", "mean_memory_context_tokens",
    ),
    "disclosure": ("mean_tool_schema_tokens_estimated",),
    "code_mode": ("mean_tool_result_input_tokens_estimated", "mean_code_mode_calls", "mean_code_mode_child_calls"),
    "lazy_mcp": ("mean_mcp_started_servers", "mean_mcp_start_attempts", "mean_mcp_start_seconds"),
    "parallel": ("mean_read_batch_wall_seconds", "observed_read_batches",
                 "mean_read_batch_calls", "mean_parallel_read_batches"),
}


def compact_summary(result: dict, profile: str = "overall") -> dict:
    """Keep relevant indicators and their observed sample counts, not unrelated nulls."""
    keys = (*CORE_FIELDS, *PROFILE_FIELDS[profile])
    selected = {key: result[key] for key in keys if key in result}
    for key in keys:
        if key.startswith("mean_") and key[5:] + "_samples" in result:
            sample_key = key[5:] + "_samples"
            selected[sample_key] = result[sample_key]
    return selected


def summary_profile(metrics: Path) -> str:
    config = metrics.parent / "run_config.json"
    if config.is_file():
        if json.loads(config.read_text(encoding="utf-8")).get("suite") in {"verified10", "verified20"}:
            return "context"
    return "overall"


def write_summary(metrics: Path, output: Path, official: dict | None = None) -> dict[str, Any]:
    result = compact_summary(summarize(load_records(metrics), official), summary_profile(metrics))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metrics", type=Path, required=True)
    parser.add_argument("--official-report", type=Path, help="Official SWE-bench JSON report containing resolved_ids")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    official = json.loads(args.official_report.read_text(encoding="utf-8")) if args.official_report else None
    result = compact_summary(summarize(load_records(args.metrics), official), summary_profile(args.metrics))
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        from .adapter import evaluation_root

        output = args.output.resolve()
        if not output.is_relative_to(evaluation_root().resolve()):
            parser.error("--output must be inside the evaluation directory")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
