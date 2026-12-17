"""Offline checks of shared evaluation dispatch, metrics and reporting."""

import argparse
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from noverin.evals.adapter import add_common_arguments, configure_output, evaluation_root
from noverin.evals.docker import run_worker
from noverin.evals.metrics import execute_task, trace_metrics
from noverin.evals.registry import get_adapter
from noverin.evals.report import summarize


def test_cache_metrics_and_worker_failures():
    rows = [
        {"instance_id": "a", "usage": {"input_tokens": 100, "cached_input_tokens": 80, "uncached_input_tokens": 20}},
        {"instance_id": "b", "usage": {"input_tokens": 300, "cached_input_tokens": 120, "uncached_input_tokens": 180}},
        {"instance_id": "c", "infrastructure_error": True},
        {"instance_id": "d", "usage": {"input_tokens": 100}},
    ]
    report = summarize(rows, {"resolved_ids": ["a"], "unresolved_ids": ["b", "c", "d"]})
    assert report["cache_hit_rate"] == 0.5
    assert report["cache_samples"] == 2
    assert report["mean_uncached_input_tokens"] == 100
    assert report["infrastructure_error_tasks"] == 1
    assert report["graded_tasks"] == 3


def test_report_excludes_recovered_incomplete_attempt_usage_from_averages():
    rows = [
        {"instance_id": "complete", "status": "completed", "elapsed_seconds": 10,
         "usage": {"input_tokens": 80, "output_tokens": 20, "total_tokens": 100,
                   "cached_input_tokens": 40, "uncached_input_tokens": 40},
         "model_requests": 2, "steps": 5, "tool_calls": 3, "tool_successes": 2,
         "tool_failures": 1},
        {"instance_id": "trace-recovered", "status": "completed", "elapsed_seconds": 100,
         "worker_elapsed_seconds": 200, "infrastructure_error": False,
         "trace_recovered_patch": True, "recovered_infrastructure_attempts": 2,
         "usage_incomplete": True, "attempt_metrics_incomplete": True,
         "usage": {"input_tokens": 800, "output_tokens": 100, "total_tokens": 900,
                   "cached_input_tokens": 700, "uncached_input_tokens": 100},
         "model_requests": 40, "steps": 40, "tool_calls": 56,
         "tool_successes": 50, "tool_failures": 6},
    ]

    report = summarize(rows)

    assert report["mean_input_tokens"] == 80
    assert report["mean_provider_total_tokens"] == 100
    assert report["token_samples"] == 1
    assert report["mean_model_calls"] == 2
    assert report["model_call_samples"] == 1
    assert report["mean_steps"] == 5
    assert report["tool_calls"] == 3
    assert report["tool_success_rate"] == 2 / 3
    assert report["incomplete_usage_tasks"] == 1
    assert report["incomplete_attempt_metrics_tasks"] == 1
    assert report["trace_recovered_patch_tasks"] == 1
    assert report["recovered_infrastructure_tasks"] == 1


def test_compressed_pi_bundle(tmp_path):
    import gzip
    from noverin.evals.tool_setup import compressed_pi_tools

    archive = tmp_path / "tools.tar"
    archive.write_bytes(b"test payload" * 1000)
    compressed = compressed_pi_tools(archive)
    assert gzip.decompress(compressed.read_bytes()) == archive.read_bytes()
    stamp = compressed.stat().st_mtime_ns
    assert compressed_pi_tools(archive).stat().st_mtime_ns == stamp


def test_run_config_records_selection_without_secrets(tmp_path, monkeypatch):
    import json
    from noverin.evals.run_config import write_run_config

    args = argparse.Namespace(output=tmp_path / "predictions.jsonl", method="noverin",
                              ablation="no-context", suite="verified10", context_window=32768,
                              docker_mode="remote", docker_context="eval-worker", resume=False,
                              infra_retries=1)
    monkeypatch.setattr("noverin.evals.run_config.git_state", lambda: {"commit": "test"})
    write_run_config(args, "swebench", ["a"], revision="fixed")
    manifest = json.loads((tmp_path / "run_config.json").read_text())
    assert manifest["instance_ids"] == ["a"]
    assert manifest["runner_settings"]["context_strategy"] == "none"
    assert manifest["context_window_override"] == 32768
    assert "api_key" not in manifest["runner_settings"]
    args.resume = True
    write_run_config(args, "swebench", ["a"], revision="fixed")
    with pytest.raises(ValueError, match="differs"):
        write_run_config(args, "swebench", ["b"], revision="fixed")


def test_formal_verified50_resume_audits_only_increased_infra_retry_ceiling(tmp_path, monkeypatch):
    import json
    from noverin.evals.run_config import write_run_config

    args = argparse.Namespace(output=tmp_path / "predictions.jsonl", method="noverin",
                              ablation="full", suite="verified50", context_window=None,
                              docker_mode="remote", docker_context="eval-worker", resume=False,
                              infra_retries=1)
    monkeypatch.setattr("noverin.evals.run_config.git_state", lambda: {"commit": "fixed"})
    write_run_config(args, "swebench", ["a"], revision="fixed")
    manifest_path = tmp_path / "run_config.json"
    original = manifest_path.read_text()

    args.resume = True
    args.infra_retries = 2
    write_run_config(args, "swebench", ["a"], revision="fixed")
    write_run_config(args, "swebench", ["a"], revision="fixed")

    assert manifest_path.read_text() == original
    audit = [json.loads(line) for line in (tmp_path / "resume-overrides.jsonl").read_text().splitlines()]
    assert len(audit) == 1
    assert audit[0]["original_infra_retries"] == 1
    assert audit[0]["infra_retries"] == 2

    args.infra_retries = 0
    with pytest.raises(ValueError, match="differs"):
        write_run_config(args, "swebench", ["a"], revision="fixed")

    args.infra_retries = 3
    args.suite = "verified10"
    with pytest.raises(ValueError, match="differs"):
        write_run_config(args, "swebench", ["a"], revision="fixed")


def test_summary_excludes_unrelated_ablation_fields():
    from noverin.evals.report import compact_summary

    report = summarize([{"instance_id": "a", "context_limit_hits": 1,
                         "tool_schema_tokens_estimated": 42, "mcp_started_servers": 2}])
    assert "mean_mcp_started_servers" not in compact_summary(report, "context")
    assert compact_summary(report, "context")["context_limit_rate"] == 1
    assert compact_summary(report, "disclosure")["mean_tool_schema_tokens_estimated"] == 42
    assert "mean_tool_schema_tokens_estimated" not in compact_summary(report)


def test_trace_metrics():
    trace = {"trace": {"run_id": "r1", "status": "completed", "steps": 2},
             "usage_summary": {"provider_total": {"total_tokens": 42}},
             "events": [
                 {"type": "model_request", "step": 1, "event_time": "2026-01-01T00:00:00Z"},
                 {"type": "assistant_message", "step": 1, "event_time": "2026-01-01T00:00:02.500Z"},
                 {"type": "tool_call"},
                 {"type": "tool_result", "tool_result": {"success": True, "duration_ms": 1200}},
                 {"type": "tool_result", "tool_result": {"success": False, "outcome": "uncertain"}},
                 {"type": "context_prepared", "context": {"compacted": True}},
             ]}
    metrics = trace_metrics(trace)
    assert metrics["usage"]["total_tokens"] == 42
    assert metrics["tool_calls"] == 1
    assert metrics["tool_successes"] == metrics["tool_failures"] == metrics["uncertain_tools"] == 1
    assert metrics["context_compactions"] == 1
    assert metrics["model_request_seconds"] == 2.5
    assert metrics["timed_model_calls"] == 1
    assert metrics["tool_seconds"] == 1.2


async def test_failed_run_still_exports_trace():
    app = MagicMock()
    app.workspace.conversation_create = AsyncMock(return_value={"conversation": {"id": "c1"}})
    app.conversation_send = AsyncMock(side_effect=RuntimeError("failed"))
    app.run_list = AsyncMock(return_value={"runs": [{"id": "r1"}]})
    app.trace_get = AsyncMock(return_value={"trace": {"run_id": "r1", "status": "failed"}, "events": []})
    metrics, trace = await execute_task(app, "task1", "instruction")
    assert metrics["status"] == "failed" and metrics["error"]
    assert trace is not None
    app.trace_get.assert_awaited_once_with({"run_id": "r1"})


def test_evaluation_output_is_local_and_preserves_runs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    adapter = get_adapter("swebench")
    args = argparse.Namespace(run_id="smoke", output=None, trace=True, trace_output=None, resume=False)
    configure_output(adapter, args)
    assert args.output == tmp_path / "backend/evaluation/swebench/smoke/predictions.jsonl"
    assert args.trace_output == args.output.with_suffix(".trace.jsonl")
    args.output.touch()
    with pytest.raises(ValueError, match="already exists"):
        configure_output(adapter, args)
    args.resume = True
    configure_output(adapter, args)
    args.output = tmp_path / "elsewhere.jsonl"
    with pytest.raises(ValueError, match="inside the evaluation"):
        configure_output(adapter, args)
    args.output = None
    args.run_id = "../escape"
    with pytest.raises(ValueError, match="Run ID"):
        configure_output(adapter, args)


def test_official_errors_are_not_graded_failures():
    rows = [{"instance_id": "a", "status": "completed", "usage": {"total_tokens": 10}},
            {"instance_id": "b", "status": "failed"}, {"instance_id": "c"}]
    assert summarize(rows)["mean_score"] is None
    report = summarize(rows, {"submitted_ids": ["a", "b", "c"], "resolved_ids": ["a"],
                              "unresolved_ids": ["b"], "error_ids": ["c"]})
    assert report["token_samples"] == 1
    assert report["graded_tasks"] == 2
    assert report["ungraded_tasks"] == 1
    assert report["mean_score"] == 0.5
    assert report["score_over_all_tasks"] == pytest.approx(1 / 3)


def test_worker_log_does_not_duplicate_result_payload(tmp_path):
    log = tmp_path / "worker.log"
    stdout, stderr, code = run_worker(
        [sys.executable, "-c", "import sys; print('log'); print('NOVERIN_BENCH_RESULT={}'); print('error', file=sys.stderr)"],
        {}, 10, log,
    )
    assert code == 0
    assert "NOVERIN_BENCH_RESULT=" in stdout
    assert "error" in stderr
    assert "NOVERIN_BENCH_RESULT=" not in log.read_text()
    assert "log" in log.read_text() and "error" in log.read_text()


def test_evaluation_root_is_consistent_from_checkout_subdirectories(tmp_path, monkeypatch):
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "pyproject.toml").touch()
    (tmp_path / "Dockerfile").touch()
    for directory in (tmp_path, backend):
        monkeypatch.chdir(directory)
        assert evaluation_root() == backend / "evaluation"


def test_evaluation_method_defaults_and_explicit_baseline():
    for name in ("swebench", "osworld2"):
        parser = argparse.ArgumentParser()
        adapter = get_adapter(name)
        add_common_arguments(parser)
        adapter.add_arguments(parser)
        required = ["--osworld-root", "."] if name == "osworld2" else []
        assert parser.parse_args(required).method == "noverin"
        assert parser.parse_args([*required, "--method", "react"]).method == "react"


def test_report_rejects_mixed_methods():
    with pytest.raises(ValueError, match="mixed evaluation methods"):
        summarize([{"instance_id": "a", "method": "react"}, {"instance_id": "b", "method": "noverin"}])


def test_ablation_modes_change_only_targeted_policy():
    from noverin.config import Settings, ablation_overrides
    from noverin.harness.context.compaction import CompactionPolicy
    from noverin.harness.memory.retrieval import MemoryPolicy

    assert Settings(ablation="full").ablation == "full"
    with pytest.raises(ValueError, match="Invalid ablation"):
        Settings(ablation="unknown")
    base = {"context_strategy": "hybrid", "context_asynchronous": True, "memory_enabled": True}
    no_context = {**base, **ablation_overrides("no-context")}
    assert CompactionPolicy.from_snapshot(no_context).strategy == "none"
    assert not CompactionPolicy.from_snapshot(no_context).enabled
    assert not CompactionPolicy.from_snapshot(no_context).asynchronous
    assert MemoryPolicy.from_snapshot(no_context).enabled
    no_memory = {**base, **ablation_overrides("no-memory")}
    assert not MemoryPolicy.from_snapshot(no_memory).enabled
    assert CompactionPolicy.from_snapshot(no_memory).strategy == "hybrid"
    assert ablation_overrides("no-tools") == ablation_overrides("full") == {}


def test_ablation_cli_and_report():
    parser = argparse.ArgumentParser()
    add_common_arguments(parser)
    assert parser.parse_args([]).ablation == "full"
    assert parser.parse_args(["--ablation", "no-context"]).ablation == "no-context"
    with pytest.raises(SystemExit):
        parser.parse_args(["--ablation", "legacy"])
    with pytest.raises(ValueError, match="mixed ablation"):
        summarize([{"instance_id": "a", "ablation": "full"}, {"instance_id": "b", "ablation": "no-tools"}])
    summary = summarize([{"instance_id": "a", "ablation": "no-tools",
                          "timed_model_calls": 4, "usage": {"input_tokens": 10, "output_tokens": 2}}])
    assert summary["ablation"] == "no-tools"
    assert summary["mean_input_tokens"] == 10
    assert summary["mean_model_calls"] == 4


def test_ablation_metrics_measure_efficiency_not_just_score():
    trace = {"trace": {"status": "completed"}, "events": [
        {"type": "context_prepared", "context_prepare_seconds": 0.25, "context": {
            "compacted": True, "original_estimated_tokens": 1000, "prepared_input_tokens": 400,
            "tool_schema_tokens_estimated": 80, "breakdown": {"tool_results": 150},
            "background_compaction_wait_ms": 0,
        }},
        {"type": "model_request"},
        {"type": "tool_batch_completed", "batch": {"seconds": 3, "calls": 3, "read_batch": True, "parallel": True}},
        {"type": "tool_call", "tool_call": {"id": "parent", "name": "execute_code"}},
        {"type": "tool_call", "tool_call": {"id": "parent:code:child", "name": "read"}},
        {"type": "tool_result", "tool_result": {"duration_ms": 6000, "success": True}},
        {"type": "memory_retrieval", "memory": {"memory_ids": ["m"], "wiki_ids": ["w"], "tokens": 40}},
        {"type": "mcp_startup_stats", "mcp_startup": {"configured": 3, "attempts": 1, "successes": 1, "seconds": 0.5}},
    ]}
    metrics = trace_metrics(trace)
    assert metrics["tool_batch_seconds"] == 3 and metrics["tool_seconds"] == 6
    assert metrics["code_mode_calls"] == metrics["code_mode_child_calls"] == 1
    assert metrics["memory_selected_items"] == 2 and metrics["memory_context_tokens"] == 40
    assert metrics["mcp_configured_servers"] == 3 and metrics["mcp_started_servers"] == 1
    summary = summarize([{"instance_id": "a", **metrics}])
    assert summary["mean_score"] is None
    assert summary["compaction_token_reduction_ratio"] == pytest.approx(0.6)
    assert summary["mean_tool_schema_tokens_estimated"] == 80
    assert summary["mean_read_batch_wall_seconds"] == 3
    assert summary["mean_model_calls"] == 1
    missing = summarize([{"instance_id": "b"}])
    assert missing["mean_mcp_start_seconds"] is None and missing["mcp_start_seconds_samples"] == 0
    assert missing["compaction_token_reduction_ratio"] is None


def test_context_limit_rate_uses_observed_task_outcomes():
    overflow = trace_metrics({"trace": {"stop_reason": "context_limit"}})
    normal = trace_metrics({"trace": {"stop_reason": "completed"}})
    assert overflow["context_limit_hits"] == 1 and normal["context_limit_hits"] == 0
    summary = summarize([{"instance_id": "a", **overflow}, {"instance_id": "b", **normal}, {"instance_id": "c"}])
    assert summary["context_limit_tasks"] == 1
    assert summary["context_limit_samples"] == 2
    assert summary["context_limit_rate"] == 0.5


def test_run_directory_lock_prevents_duplicate_scheduler_process(tmp_path):
    from noverin.evals.run_lock import RunDirectoryLock

    first = RunDirectoryLock(tmp_path)
    second = RunDirectoryLock(tmp_path)
    with first:
        with pytest.raises(RuntimeError, match="already owns Run ID"):
            second.__enter__()
    with second:
        assert (tmp_path / ".scheduler.lock").is_file()
