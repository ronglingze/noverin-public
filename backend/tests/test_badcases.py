"""Offline checks of per-case diagnoses and paired acceptance criteria."""

import json
import sys

import pytest

from noverin.evals.badcases import analyze, main


def _metrics(path, *rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _report(path, **grades):
    path.write_text(json.dumps(grades), encoding="utf-8")
    return path


def test_swe_final_attempt_official_scores_and_safe_diagnostics(tmp_path):
    rows = _metrics(
        tmp_path / "metrics.jsonl",
        {"instance_id": "a", "status": "failed", "stop_reason": "max_steps"},
        {"instance_id": "a", "status": "completed", "stop_reason": "completed", "tool_failure_guidance_count": 1,
         "trace": "secret", "error": "secret", "arguments": "secret"},
        {"instance_id": "b", "status": "failed", "stop_reason": "repeated_tool_failure", "tool_failures": 3},
        {"instance_id": "c", "infrastructure_error": True, "stop_reason": "secret"},
        {"instance_id": "d"}, {"instance_id": "e"}, {"instance_id": "f"}, {"instance_id": "g"},
    )
    official = _report(tmp_path / "report.json", submitted_ids=list("abcdefg"), resolved_ids=["b"],
                       unresolved_ids=["a", "d"], empty_patch_ids=["c"], error_ids=["d"],
                       incomplete_ids=["e"], infra_failure_ids=["f"])
    result = analyze(rows, official)
    assert "secret" not in json.dumps(result)
    assert result["candidate"]["tasks"] == 7
    assert result["candidate"]["mean_graded_score"] == pytest.approx(1 / 3)
    assert result["candidate"]["completed_without_pass"] == 1
    assert result["candidate"]["ungraded_tasks"] == 4
    cases = result["cases"]
    assert cases["a"]["tool_failure_guidance_count"] == 1
    assert cases["a"]["completed_without_pass"] and cases["a"]["stop_reason"] == "completed"
    assert cases["b"]["score"] == 1 and cases["b"]["tool_failures"] == 3
    assert cases["c"]["outcome"] == "empty_patch" and cases["c"]["score"] == 0
    assert cases["c"]["infrastructure_error"]
    assert cases["d"]["outcome"] == "scoring_error"
    assert cases["f"]["outcome"] == "infrastructure_error"
    assert cases["e"]["score"] is None and cases["g"]["score"] is None


def test_gate_blocks_individual_regression_even_when_mean_improves(tmp_path, monkeypatch, capsys):
    base = _metrics(tmp_path / "base.jsonl", *(
        {"instance_id": task, "score": score, "method": "react"} for task, score in zip("abcd", [0, 1, 0, 1], strict=True)
    ))
    candidate = _metrics(tmp_path / "candidate.jsonl",
                         {"instance_id": "d", "score": 1}, {"instance_id": "c", "score": 0},
                         {"instance_id": "b", "score": 0.9}, {"instance_id": "a", "score": 0.5, "status": "incomplete"})
    monkeypatch.setattr(sys, "argv", ["badcases", "--metrics", str(candidate), "--baseline-metrics", str(base), "--gate"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    result = json.loads(capsys.readouterr().out)
    assert result["candidate"]["mean_graded_score"] > result["baseline"]["mean_graded_score"]
    assert result["gate"] == {"accepted": False, "reasons": ["regression"]}
    assert result["changes"] == {"improved": 1, "regressed": 1, "still_failing": 1, "both_passed": 1}
    assert result["cases"]["b"]["baseline_score"] == 1
    assert result["cases"]["a"]["outcome"] == "partial"


def test_gate_accepts_only_complete_strict_gain_on_comparable_tasks(tmp_path):
    base = _metrics(tmp_path / "base.jsonl", {"instance_id": "a", "score": 0}, {"instance_id": "b", "score": 1})
    candidate = _metrics(tmp_path / "candidate.jsonl", {"instance_id": "a", "score": 0.25}, {"instance_id": "b", "score": 1})
    assert analyze(candidate, baseline_metrics=base)["gate"]["accepted"]
    assert analyze(base, baseline_metrics=base)["gate"]["reasons"] == ["no_improvement"]
    missing = _metrics(tmp_path / "partial.jsonl", {"instance_id": "a", "score": 0.5})
    mismatch = analyze(missing, baseline_metrics=base)
    assert mismatch["missing_candidate_ids"] == ["b"]
    assert mismatch["gate"]["reasons"] == ["task_mismatch"]
    other = _metrics(tmp_path / "other.jsonl", *({"instance_id": x, "score": 1, "model": "other"} for x in "ab"))
    assert analyze(other, baseline_metrics=base)["gate"]["reasons"] == ["configuration_mismatch"]
    _report(tmp_path / "run_config.json", instance_ids=list("abc"))
    assert analyze(candidate, baseline_metrics=base)["gate"]["reasons"] == ["missing_tasks"]


@pytest.mark.parametrize("invalid", [
    {"score": None}, {"score": True}, {"score": 1.1}, {"score": float("nan")},
    {"score": 0, "provider_error": True}, {"score": 0, "official_scoring_error": True},
    {"score": 0, "infrastructure_error": True},
])
def test_missing_and_invalid_scores_are_never_zero_or_accepted(tmp_path, invalid):
    base = _metrics(tmp_path / "base.jsonl", {"instance_id": "a", "score": 0}, {"instance_id": "b", **invalid})
    candidate = _metrics(tmp_path / "candidate.jsonl", {"instance_id": "a", "score": 1}, {"instance_id": "b", "score": 1})
    result = analyze(candidate, baseline_metrics=base)
    assert "ungraded_tasks" in result["gate"]["reasons"]
    assert result["cases"]["b"]["change"] == "unpaired"
    assert result["cases"]["b"]["baseline_score"] is None


def test_reject_inconsistent_official_ids_and_mixed_methods(tmp_path):
    metrics = _metrics(tmp_path / "metrics.jsonl", {"instance_id": "a"})
    for invalid in ({"submitted_ids": ["b"]}, {"unresolved_ids": ["a"]}, {"error_ids": ["b"]},
                    {"empty_patch_ids": ["a", "a"]}):
        with pytest.raises(ValueError):
            analyze(metrics, _report(tmp_path / "official.json", resolved_ids=["a"], **invalid))
    with pytest.raises(ValueError, match="Mixed method"):
        analyze(_metrics(metrics, {"instance_id": "a", "method": "react"}, {"instance_id": "b", "method": "noverin"}))
