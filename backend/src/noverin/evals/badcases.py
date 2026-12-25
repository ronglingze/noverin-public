"""Inspect graded cases and optionally require a strict, regression-free improvement."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import mean

from .report import load_records

# Only emit known runtime codes. Tool outputs, error text and prompts can contain secrets.
STOP_REASONS = {
    "completed", "failed", "cancelled", "interrupted", "timeout", "max_steps", "run_budget",
    "context_limit", "output_truncated", "tool_outcome_unknown", "stream_interrupted",
    "repeated_tool_call", "repeated_tool_failure", "computer_stagnation", "screenshot_unavailable",
    "host_restart",
}
COMPARABLE_FIELDS = (
    "model", "provider", "provider_name", "release", "tool_profile", "action_budget_per_phase",
    "agent_timeout_seconds", "evaluation_context_window",
)


def _ids(values: list) -> set[str]:
    if not isinstance(values, list) or not all(isinstance(x, str) and x.strip() for x in values):
        raise ValueError("Expected a list of non-empty task IDs")
    if len(values) != len(set(values)):
        raise ValueError("Duplicate task IDs in report or run configuration")
    return set(values)


def _official_grades(report: dict, ids: set[str]) -> dict[str, tuple[float | None, str]]:
    if "submitted_ids" in report and _ids(report["submitted_ids"]) != ids:
        raise ValueError("Official report and metrics cover different task IDs")
    if "resolved_ids" not in report:
        raise ValueError("Expected a SWE-bench report containing resolved_ids")
    grades = {}
    for field, score, outcome in (
        ("resolved_ids", 1.0, "passed"),
        ("unresolved_ids", 0.0, "failed"),
        ("empty_patch_ids", 0.0, "empty_patch"),
        ("incomplete_ids", None, "ungraded"),
        ("error_ids", None, "scoring_error"),
        ("infra_failure_ids", None, "infrastructure_error"),
    ):
        for task in _ids(report.get(field, [])):
            if task not in ids:
                raise ValueError("Unknown task ID in official report")
            if task in grades and grades[task][0] != score and score is not None:
                raise ValueError("Conflicting SWE-bench grades")
            # An evaluator failure overrides a nominal result. Missing IDs never imply zero.
            grades[task] = score, outcome
    return grades


def _inline_grade(row: dict) -> tuple[float | None, str]:
    from .osworld2 import has_official_grade

    if has_official_grade(row):
        score = row["score"]
        return score, "passed" if score == 1 else "partial" if score > 0 else "failed"
    if row.get("infrastructure_error") or row.get("failure_stage") == "model_provider":
        return None, "infrastructure_error"
    if row.get("official_scoring_error"):
        return None, "scoring_error"
    return None, "ungraded"


def _load(metrics: Path, official: Path | None) -> tuple[dict, dict, dict]:
    rows = load_records(metrics)  # The last attempt for a task supersedes earlier attempts.
    if not rows:
        raise ValueError("No metrics records")
    ids = _ids([row["instance_id"] for row in rows])
    config_path = metrics.parent / "run_config.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    expected = _ids(config["instance_ids"]) if "instance_ids" in config else ids
    if not ids <= expected:
        raise ValueError("Metrics include tasks outside the run configuration")
    for field in ("method", "ablation", *COMPARABLE_FIELDS):
        if any(row.get(field) != rows[0].get(field) for row in rows):
            raise ValueError(f"Mixed {field} values in one evaluation")
    profile = {field: rows[0].get(field) for field in COMPARABLE_FIELDS}
    profile["config"] = {field: config.get(field) for field in (
        "benchmark", "dataset", "revision", "release", "runner_limits", "context_window_override", "max_actions",
    )}
    grades = _official_grades(json.loads(official.read_text(encoding="utf-8")), ids) if official else None
    cases = {}
    for row in rows:
        task = row["instance_id"]
        score, outcome = grades.get(task, (None, "ungraded")) if grades is not None else _inline_grade(row)
        reason = row.get("stop_reason")
        case = {
            "score": score,
            "outcome": outcome,
            "completed_without_pass": row.get("status") == "completed" and score is not None and score < 1,
            "stop_reason": reason if reason is None or reason in STOP_REASONS else "other",
            # A SWE agent failure can still produce an officially scored empty patch.
            "infrastructure_error": bool(row.get("infrastructure_error")) or outcome == "infrastructure_error",
        }
        for field in ("tool_calls", "tool_failures", "tool_failure_guidance_count"):
            count = row.get(field)
            if type(count) is int and count >= 0:
                case[field] = count
        cases[task] = case
    graded = [c["score"] for c in cases.values() if c["score"] is not None]
    summary = {
        "tasks": len(rows),
        "missing_tasks": len(expected - ids),
        "graded_tasks": len(graded),
        "ungraded_tasks": len(rows) - len(graded),
        "mean_graded_score": mean(graded) if graded else None,
        "outcomes": dict(Counter(case["outcome"] for case in cases.values())),
        "completed_without_pass": sum(c["completed_without_pass"] for c in cases.values()),
        "infrastructure_errors": sum(c["infrastructure_error"] for c in cases.values()),
        "badcase_stop_reasons": dict(Counter(c["stop_reason"] or "unknown" for c in cases.values()
                                            if c["score"] is not None and c["score"] < 1)),
    }
    return cases, summary, profile


def score_change(before: float | None, after: float | None) -> str:
    if before is None or after is None:
        return "unpaired"
    if after > before:
        return "improved"
    if after < before:
        return "regressed"
    return "both_passed" if after == 1 else "still_failing"


def analyze(metrics: Path, official_report: Path | None = None, *,
            baseline_metrics: Path | None = None, baseline_official_report: Path | None = None) -> dict:
    cases, summary, profile = _load(metrics, official_report)
    result = {"candidate": summary, "cases": cases}
    if not baseline_metrics:
        return result
    if bool(official_report) != bool(baseline_official_report):
        raise ValueError("Use the same grading format for both evaluations")
    base, baseline, base_profile = _load(baseline_metrics, baseline_official_report)
    reasons = []
    if profile != base_profile:
        reasons.append("configuration_mismatch")
    if cases.keys() != base.keys():
        reasons.append("task_mismatch")
    for key in ("missing_tasks", "ungraded_tasks", "infrastructure_errors"):
        if summary[key] or baseline[key]:
            reasons.append(key)
    changes: Counter[str] = Counter()
    for task, case in cases.items():
        before, after = base.get(task, {}).get("score"), case["score"]
        change = score_change(before, after)
        case.update(baseline_score=before, change=change)
        changes[change] += 1
    if changes["regressed"]:
        reasons.append("regression")
    if not changes["improved"]:
        reasons.append("no_improvement")
    result.update(baseline=baseline, changes=dict(changes), missing_candidate_ids=sorted(base.keys() - cases.keys()),
                  gate={"accepted": not reasons, "reasons": reasons})
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metrics", required=True, type=Path)
    parser.add_argument("--official-report", type=Path, help="SWE-bench official JSON report")
    parser.add_argument("--baseline-metrics", type=Path)
    parser.add_argument("--baseline-official-report", type=Path)
    parser.add_argument("--gate", action="store_true", help="Exit 1 if the paired comparison fails")
    args = parser.parse_args()
    if not args.baseline_metrics and (args.gate or args.baseline_official_report):
        parser.error("--gate and --baseline-official-report require --baseline-metrics")
    try:
        result = analyze(args.metrics, args.official_report, baseline_metrics=args.baseline_metrics,
                         baseline_official_report=args.baseline_official_report)
    except (OSError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
        parser.error("Unreadable or malformed evaluation files")
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    if args.gate and not result["gate"]["accepted"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
