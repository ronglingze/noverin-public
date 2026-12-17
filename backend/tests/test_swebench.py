"""Offline tests for SWE-bench's dataset, worker contract and official scorer."""

import argparse
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from noverin.evals import swebench
from noverin.evals import docker as swebench_docker
from noverin.evals.swebench import SWEBenchAdapter, evaluation_command, fixed_suite
from noverin.evals.swebench_worker import prepare_task, collect_patch, task_settings
from noverin.evals.docker_tools import DockerTaskTools
from noverin.harness.tools import workspace_files
from noverin.harness.tools.dispatcher import FileWriteResult
from noverin.harness.security.docker import DockerEnvironment, CommandResult
from unittest.mock import AsyncMock


def _api_gate_process(directory, events, label):
    import asyncio
    import time

    from noverin.evals.api_gate import ProcessSharedApiGate

    async def run():
        gate = ProcessSharedApiGate(directory, concurrency=1)
        async with gate.request_slot():
            events.put(("start", label, time.monotonic()))
            await asyncio.sleep(0.15)
            events.put(("end", label, time.monotonic()))

    asyncio.run(run())


def test_swebench_worker_runs_on_host():
    command = SWEBenchAdapter().worker_command({}, argparse.Namespace(), "unused")
    assert command == [sys.executable, "-m", "noverin.evals.swebench_worker"]


def test_worker_does_not_receive_answer_fields():
    row = {"instance_id": "a", "repo": "org/repo", "base_commit": "a" * 40,
           "problem_statement": "fix the issue", "image": "task:latest", "patch": "answer", "test_patch": "tests"}
    adapter = SWEBenchAdapter()
    assert set(adapter.worker_row(row)) == {"instance_id", "repo", "base_commit", "problem_statement", "image"}
    assert adapter.prediction(row, "", "test-model", "failed") == {
        "instance_id": "a", "model_patch": "", "model_name_or_path": "Noverin/test-model",
    }


async def test_invalid_commit_is_rejected_before_checkout():
    environment = AsyncMock()
    with pytest.raises(ValueError, match="Invalid base commit"):
        await prepare_task(environment, "main")
    environment.checked.assert_not_called()


def test_remote_grader_selects_openssh(monkeypatch):
    import types
    from noverin.evals import official_grader

    calls = []
    docker = types.SimpleNamespace(from_env=lambda **kwargs: calls.append(kwargs))
    monkeypatch.setitem(sys.modules, "docker", docker)
    monkeypatch.setenv("DOCKER_HOST", "ssh://eval-worker")
    monkeypatch.setattr(official_grader.runpy, "run_module",
                        lambda module, run_name: docker.from_env(timeout=60))
    official_grader.main()
    assert calls == [{"timeout": 60, "use_ssh_client": True}]


def test_score_uses_exact_prediction_ids(tmp_path):
    predictions = tmp_path / "swe.jsonl"
    predictions.write_text(json.dumps({"instance_id": "a", "model_patch": ""}) + "\n", encoding="utf-8")
    command = evaluation_command(predictions, "test-run", 2, 60)
    assert command[-2:] == ["--instance_ids", "a"]
    assert "noverin.evals.official_grader" in command
    assert command[command.index("--dataset_name") + 1] == "SWE-bench/SWE-bench_Verified"
    assert SWEBenchAdapter.dataset_name == "SWE-bench/SWE-bench_Verified"


def test_windows_grader_writes_lf(tmp_path, monkeypatch):
    from noverin.evals import official_grader

    monkeypatch.setattr(official_grader, "os", SimpleNamespace(name="nt"))
    script = tmp_path / "eval.sh"
    with official_grader.linux_file_endings():
        script.write_text("first\nsecond\n", encoding="utf-8")
    assert script.read_bytes() == b"first\nsecond\n"


def test_cloud_docker_preflight_uses_selected_endpoint(monkeypatch):
    from noverin.evals import docker_target

    monkeypatch.setenv("DOCKER_CONTEXT", "desktop-linux")
    monkeypatch.setenv("DOCKER_HOST", "npipe:////./pipe/dockerDesktopLinuxEngine")

    def command(*args):
        if args[:2] == ("context", "inspect"):
            assert args[2] == "cloud"
            return "ssh://eval-docker"
        assert args[0] == "info"
        assert os.environ["DOCKER_HOST"] == "ssh://eval-docker"
        assert "DOCKER_CONTEXT" not in os.environ
        return "linux"

    monkeypatch.setattr(docker_target, "_docker_output", command)
    with docker_target.docker_target(argparse.Namespace(docker_mode="remote", docker_context="cloud")):
        assert os.environ["DOCKER_HOST"] == "ssh://eval-docker"
    assert os.environ["DOCKER_CONTEXT"] == "desktop-linux"


def test_resume_retries_persisted_cleanup_without_replaying_sample(tmp_path, monkeypatch):
    name = "noverin-eval-" + "a" * 32
    metrics = tmp_path / "predictions.metrics.jsonl"
    metrics.write_text(json.dumps({
        "instance_id": "sample", "infrastructure_error": True,
        "docker_cleanup_pending": False,
        "docker_cleanup_error": f"{name}: docker rm timed out after 30s",
    }) + "\n", encoding="utf-8")
    cleaned = []
    monkeypatch.setattr(swebench_docker, "_cleanup_container",
                        lambda target: (cleaned.append(target) or 0.125, None))

    assert swebench_docker._recover_pending_cleanups(metrics) == 1
    rows = [json.loads(line) for line in metrics.read_text(encoding="utf-8").splitlines()]
    assert cleaned == [name]
    assert rows[-1]["infrastructure_error"] is True
    assert rows[-1]["docker_cleanup_pending"] is False
    assert rows[-1]["docker_cleanup_targets"] == []
    assert "docker_cleanup_error" not in rows[-1]
    assert rows[-1]["docker_cleanup_seconds"] == 0.125


def test_cleanup_retry_keeps_pending_state_when_remote_rm_still_fails(tmp_path, monkeypatch):
    name = "noverin-eval-" + "b" * 32
    metrics = tmp_path / "predictions.metrics.jsonl"
    metrics.write_text(json.dumps({
        "instance_id": "sample", "docker_cleanup_pending": True,
        "docker_cleanup_targets": [name],
    }) + "\n", encoding="utf-8")
    monkeypatch.setattr(swebench_docker, "_cleanup_container",
                        lambda target: (30.0, "docker rm timed out after 30s"))

    assert swebench_docker._recover_pending_cleanups(metrics) == 1
    latest = json.loads(metrics.read_text(encoding="utf-8").splitlines()[-1])
    assert latest["docker_cleanup_pending"] is True
    assert latest["docker_cleanup_targets"] == [name]
    assert latest["docker_cleanup_error"] == f"{name}: docker rm timed out after 30s"


def test_resume_publishes_interrupted_result_without_duplicate_metrics(tmp_path, monkeypatch):
    prediction_path = tmp_path / "predictions.jsonl"
    metrics_path = tmp_path / "predictions.metrics.jsonl"
    trace_path = tmp_path / "predictions.trace.jsonl"
    prediction = {"instance_id": "sample", "model_patch": "diff"}
    metrics = {"instance_id": "sample", "attempt_id": "attempt", "docker_cleanup_pending": True}
    trace = {"events": []}
    original = swebench_docker._upsert_jsonl

    def interrupt_prediction(path, row):
        if path == prediction_path:
            raise OSError("prediction write interrupted")
        original(path, row)

    with monkeypatch.context() as patch:
        patch.setattr(swebench_docker, "_upsert_jsonl", interrupt_prediction)
        with pytest.raises(OSError, match="prediction write interrupted"):
            swebench_docker._persist_sample_before_cleanup(
                prediction_path, metrics_path, trace_path, prediction, metrics, trace,
            )

    assert not prediction_path.exists()
    assert swebench_docker._recover_sample_journals(prediction_path, metrics_path, trace_path) == 1
    assert swebench_docker._recover_sample_journals(prediction_path, metrics_path, trace_path) == 0
    assert json.loads(prediction_path.read_text(encoding="utf-8")) == prediction
    assert json.loads(metrics_path.read_text(encoding="utf-8")) == metrics
    assert json.loads(trace_path.read_text(encoding="utf-8")) == {"instance_id": "sample", "trace": trace}


def test_run_docker_parallel_workers_resume_missing_samples(tmp_path, monkeypatch):
    import threading
    import time

    rows = [{"instance_id": f"sample-{index}", "repo": "org/repo", "base_commit": "a" * 40,
             "problem_statement": "fix a synthetic reliability issue", "image": "task:latest"}
            for index in range(4)]
    adapter = SWEBenchAdapter()
    monkeypatch.setattr(adapter, "load_rows", lambda ids, limit: rows)
    monkeypatch.setattr(swebench_docker.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(swebench_docker, "write_run_config", lambda *args, **kwargs: None)
    monkeypatch.setattr(swebench_docker, "_recover_sample_journals", lambda *args: 0)
    monkeypatch.setattr(swebench_docker, "_recover_pending_cleanups", lambda *args: 0)
    monkeypatch.setattr(swebench_docker, "_cleanup_container", lambda _: (0.01, None))
    monkeypatch.setattr(swebench_docker, "write_summary", lambda *args, **kwargs: None)

    lock = threading.Lock()
    active = peak = 0
    calls = []

    def fake_worker(command, payload, timeout, log_path):
        nonlocal active, peak
        instance_id = payload["row"]["instance_id"]
        with lock:
            active += 1
            peak = max(peak, active)
            calls.append(instance_id)
        time.sleep(0.05)
        result = {
            "prediction": {"instance_id": instance_id, "model_patch": "diff",
                           "model_name_or_path": "Noverin/deepseek-flash"},
            "metrics": {"instance_id": instance_id, "status": "completed", "steps": 1,
                        "usage": {"total_tokens": 10}},
            "trace": {"events": [{"type": "step"}]},
        }
        log_path.write_text("NOVERIN_PROGRESS=complete\n", encoding="utf-8")
        with lock:
            active -= 1
        return "NOVERIN_BENCH_RESULT=" + json.dumps(result), "", 0

    monkeypatch.setattr(swebench_docker, "run_worker", fake_worker)
    output = tmp_path / "predictions.jsonl"
    trace_output = tmp_path / "predictions.trace.jsonl"
    args = argparse.Namespace(
        output=output, trace_output=trace_output, suite="verified50", method="noverin", ablation="full",
        context_window=None, instance_id=[], limit=None, resume=False, infra_retries=0,
        timeout=60, docker_mode="remote", docker_context="eval-worker",
        task_workers=2, api_concurrency=2, max_new_tasks=2,
    )

    swebench_docker.run_docker(adapter, args)
    args.resume = True
    swebench_docker.run_docker(adapter, args)

    predictions = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    traces = [json.loads(line) for line in trace_output.read_text(encoding="utf-8").splitlines()]
    metrics = [json.loads(line) for line in output.with_suffix(".metrics.jsonl").read_text(encoding="utf-8").splitlines()]
    latest_metrics = {row["instance_id"]: row for row in metrics}
    sessions = [json.loads(line) for line in (tmp_path / "scheduler-sessions.jsonl").read_text().splitlines()]
    assert peak == 2
    assert len(calls) == len(set(calls)) == 4
    assert {row["instance_id"] for row in predictions} == {row["instance_id"] for row in rows}
    assert len(traces) == 4 and len(metrics) == 8
    assert all(not row.get("docker_cleanup_pending") for row in latest_metrics.values())
    assert all(row.get("scheduler_started_at_utc") and row.get("scheduler_finished_at_utc")
               for row in latest_metrics.values())
    assert [row["scheduled_tasks"] for row in sessions] == [2, 2]


def test_infrastructure_attempt_is_saved_before_cleanup_and_retry(tmp_path, monkeypatch):
    row = {"instance_id": "sample-retry", "repo": "org/repo", "base_commit": "a" * 40,
           "problem_statement": "fix a synthetic reliability issue", "image": "task:latest"}
    adapter = SWEBenchAdapter()
    monkeypatch.setattr(adapter, "load_rows", lambda ids, limit: [row])
    monkeypatch.setattr(swebench_docker.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(swebench_docker, "write_run_config", lambda *args, **kwargs: None)
    monkeypatch.setattr(swebench_docker, "_recover_sample_journals", lambda *args: 0)
    monkeypatch.setattr(swebench_docker, "_recover_pending_cleanups", lambda *args: 0)
    monkeypatch.setattr(swebench_docker, "write_summary", lambda *args, **kwargs: None)

    attempts = 0

    def fake_worker(command, payload, timeout, log_path):
        nonlocal attempts
        attempts += 1
        result = {
            "prediction": {"instance_id": row["instance_id"],
                           "model_patch": "" if attempts == 1 else "diff",
                           "model_name_or_path": "Noverin/deepseek-flash"},
            "metrics": {"instance_id": row["instance_id"],
                        "status": "failed" if attempts == 1 else "completed",
                        "infrastructure_error": attempts == 1, "steps": attempts,
                        "usage": {"total_tokens": attempts * 10}},
            "trace": {"events": [{"attempt": attempts}]},
        }
        log_path.write_text("NOVERIN_PROGRESS=complete\n", encoding="utf-8")
        return "NOVERIN_BENCH_RESULT=" + json.dumps(result), "", 0

    monkeypatch.setattr(swebench_docker, "run_worker", fake_worker)
    output = tmp_path / "predictions.jsonl"
    trace_output = tmp_path / "predictions.trace.jsonl"
    cleanup_observations = []

    def cleanup(_):
        predictions = [json.loads(line) for line in output.read_text().splitlines() if line.strip()]
        metrics = [json.loads(line) for line in output.with_suffix(".metrics.jsonl").read_text().splitlines()
                   if line.strip()]
        traces = [json.loads(line) for line in trace_output.read_text().splitlines() if line.strip()]
        attempt_files = list((tmp_path / ".sample-attempts").rglob("*.json"))
        cleanup_observations.append((predictions[-1]["model_patch"], metrics[-1]["docker_cleanup_pending"],
                                     traces[-1]["trace"]["events"][0]["attempt"], len(attempt_files)))
        return 0.01, None

    monkeypatch.setattr(swebench_docker, "_cleanup_container", cleanup)
    args = argparse.Namespace(
        output=output, trace_output=trace_output, suite="verified50", method="noverin", ablation="full",
        context_window=None, instance_id=[], limit=None, resume=False, infra_retries=1,
        timeout=60, docker_mode="remote", docker_context="eval-worker",
        task_workers=1, api_concurrency=1, max_new_tasks=None,
    )
    swebench_docker.run_docker(adapter, args)

    predictions = [json.loads(line) for line in output.read_text().splitlines() if line.strip()]
    traces = [json.loads(line) for line in trace_output.read_text().splitlines() if line.strip()]
    metrics = [json.loads(line) for line in output.with_suffix(".metrics.jsonl").read_text().splitlines()
               if line.strip()]
    attempts_saved = [json.loads(path.read_text())
                      for path in (tmp_path / ".sample-attempts").rglob("*.json")]
    assert attempts == 2
    assert cleanup_observations == [("", True, 1, 1), ("diff", True, 2, 2)]
    assert len(predictions) == len(traces) == 1
    assert predictions[0]["model_patch"] == "diff"
    assert traces[0]["trace"]["events"][0]["attempt"] == 2
    assert len(metrics) == 4
    latest = metrics[-1]
    assert latest["status"] == "completed" and not latest.get("infrastructure_error")
    assert latest["scheduler_started_at_utc"] and latest["scheduler_finished_at_utc"]
    assert {attempt["attempt_number"] for attempt in attempts_saved} == {1, 2}


async def test_shared_api_gate_caps_concurrent_requests(tmp_path):
    import asyncio

    from noverin.evals.api_gate import ProcessSharedApiGate

    gate = ProcessSharedApiGate(tmp_path, concurrency=2)
    active = peak = 0

    async def request():
        nonlocal active, peak
        async with gate.request_slot():
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.03)
            active -= 1

    await asyncio.gather(*(request() for _ in range(6)))
    assert peak == 2
    assert gate.total_wait_seconds > 0


async def test_worker_wraps_provider_calls_in_shared_api_gate(tmp_path, monkeypatch):
    import asyncio

    from noverin.evals.swebench_worker import install_api_gate
    from noverin.llm.transport import LiteLLMTransport

    active = peak = 0

    async def fake_provider(self, *args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return None

    monkeypatch.setattr(LiteLLMTransport, "complete", fake_provider)
    gate, original = install_api_gate({"api_gate_directory": str(tmp_path), "api_concurrency": 2})
    try:
        transport = LiteLLMTransport(provider="deepseek", model="fixture", base_url="https://example.test",
                                     api_key="fixture")
        await asyncio.gather(*(transport.complete([], []) for _ in range(5)))
    finally:
        LiteLLMTransport.complete = original
    assert peak == 2
    assert gate.concurrency == 2 and gate.total_wait_seconds > 0


def test_shared_api_gate_coordinates_separate_worker_processes(tmp_path):
    import multiprocessing

    context = multiprocessing.get_context("spawn")
    events = context.Queue()
    workers = [context.Process(target=_api_gate_process, args=(str(tmp_path), events, label))
               for label in ("a", "b")]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)
        assert worker.exitcode == 0

    intervals = {label: {} for label in ("a", "b")}
    for _ in range(4):
        event, label, stamp = events.get(timeout=5)
        intervals[label][event] = stamp
    ordered = sorted(intervals.values(), key=lambda row: row["start"])
    assert ordered[0]["end"] <= ordered[1]["start"]


def test_resume_does_not_reset_exhausted_infrastructure_retry_budget():
    rows = [
        {"instance_id": "sample", "infrastructure_error": True,
         "worker_attempt_logs": ["attempt-1.log", "attempt-2.log"],
         "worker_log": "attempt-2.log", "docker_cleanup_pending": True},
        {"instance_id": "sample", "infrastructure_error": True,
         "worker_attempt_logs": ["attempt-1.log", "attempt-2.log"],
         "worker_log": "attempt-2.log", "docker_cleanup_pending": False},
    ]

    budgets, histories = swebench_docker._infrastructure_retry_budgets(rows, retry_limit=1)

    assert budgets == {}
    assert histories == {"sample": ["attempt-1.log", "attempt-2.log"]}


def test_resume_uses_only_remaining_infrastructure_attempts():
    rows = [
        {"instance_id": "sample", "infrastructure_error": True,
         "worker_attempt_logs": ["attempt-1.log"], "worker_log": "attempt-1.log"},
        {"instance_id": "sample", "infrastructure_error": True,
         "worker_attempt_logs": ["attempt-1.log"], "worker_log": "attempt-1.log"},
    ]

    budgets, histories = swebench_docker._infrastructure_retry_budgets(rows, retry_limit=1)

    assert budgets == {"sample": 1}
    assert histories == {"sample": ["attempt-1.log"]}


def test_resume_preserves_exhausted_infra_prediction_without_replaying_worker(tmp_path, monkeypatch):
    output = tmp_path / "predictions.jsonl"
    output.write_text(json.dumps({
        "instance_id": "sample", "model_patch": "",
        "model_name_or_path": "Noverin/deepseek-flash",
    }) + "\n", encoding="utf-8")
    metrics = output.with_suffix(".metrics.jsonl")
    record = {
        "instance_id": "sample", "status": "failed", "infrastructure_error": True,
        "method": "noverin", "ablation": "full", "evaluation_context_window": None,
        "worker_attempt_logs": ["attempt-1.log", "attempt-2.log"],
        "worker_log": "attempt-2.log", "docker_cleanup_pending": False,
    }
    metrics.write_text(json.dumps(record) + "\n" + json.dumps(record) + "\n", encoding="utf-8")
    adapter = SWEBenchAdapter()
    monkeypatch.setattr(adapter, "load_rows", lambda ids, limit: [{"instance_id": "sample"}])
    monkeypatch.setattr(swebench_docker.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(swebench_docker, "write_run_config", lambda *args, **kwargs: None)
    monkeypatch.setattr(swebench_docker, "_recover_sample_journals", lambda *args: 0)
    monkeypatch.setattr(swebench_docker, "_recover_pending_cleanups", lambda *args: 0)
    monkeypatch.setattr(swebench_docker, "write_summary", lambda *args, **kwargs: None)
    monkeypatch.setattr(swebench_docker, "run_worker",
                        lambda *args, **kwargs: pytest.fail("exhausted sample must not be replayed"))
    args = argparse.Namespace(
        output=output, trace_output=None, suite="verified50", method="noverin", ablation="full",
        context_window=None, instance_id=[], limit=None, resume=True, infra_retries=1,
        timeout=3600, docker_mode="remote", docker_context="eval-worker",
    )

    swebench_docker.run_docker(adapter, args)

    assert len(output.read_text(encoding="utf-8").splitlines()) == 1
    assert len(metrics.read_text(encoding="utf-8").splitlines()) == 2
    assert not output.with_suffix(".infrastructure-retry.jsonl").exists()


def test_arm_prefetch_skips_cached_and_pulls_missing_images(monkeypatch):
    monkeypatch.setattr(swebench.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(SWEBenchAdapter, "load_rows", lambda self, ids, limit: [
        {"image": "cached"}, {"image": "missing"},
    ])
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if "inspect" in command:
            return subprocess.CompletedProcess(command, int(command[-1] == "missing"), "linux/amd64\n")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(swebench.subprocess, "run", run)
    swebench.prefetch_images({"a", "b"})
    assert [cmd for cmd in commands if "pull" in cmd] == [
        ["docker", "pull", "--platform", "linux/amd64", "missing"],
    ]


def test_grader_writes_artifacts_in_run_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    predictions = tmp_path / "old.jsonl"
    predictions.write_text(json.dumps({"instance_id": "a", "model_patch": "diff"}) + "\n")
    predictions.with_suffix(".metrics.jsonl").write_text(json.dumps({"instance_id": "a"}) + "\n")
    monkeypatch.setattr(swebench, "prefetch_images", lambda ids: None)
    script = "from pathlib import Path; Path('official.json').write_text('{\"submitted_ids\":[\"a\"],\"resolved_ids\":[\"a\"]}')"
    monkeypatch.setattr(swebench, "evaluation_command", lambda *args: [sys.executable, "-c", script])
    report = swebench.grade_predictions(predictions, "smoke")
    assert report == tmp_path / "backend/evaluation/swebench/smoke/official/official.json"
    assert (report.parent / "console.log").is_file()
    summary = json.loads((report.parent.parent / "summary.json").read_text())
    assert summary["mean_score"] == 1.0
    assert not (tmp_path / "official.json").exists()
    assert swebench.grade_predictions(predictions, "smoke", resume=True) == report
    with pytest.raises(ValueError, match="already exists"):
        swebench.grade_predictions(predictions, "smoke")
    predictions.write_text(json.dumps({"instance_id": "a", "model_patch": "changed"}) + "\n")
    with pytest.raises(ValueError, match="already exists"):
        swebench.grade_predictions(predictions, "smoke", resume=True)

def test_offline_container_has_no_host_mounts_or_credentials():
    env = DockerEnvironment("noverin-eval-" + "a" * 32, "task:latest")
    command = env.start_command()
    assert command[command.index("--network") + 1] == "none"
    assert "--mount" not in command and "-v" not in command
    assert "--env" not in command and "-e" not in command
    assert "--privileged" not in command and "--publish" not in command
    assert "--cap-drop" in command and "no-new-privileges" in command
    assert env.command("pytest -q")[-1].endswith("pytest -q")


async def test_tool_profile_does_not_expose_network_or_host_tools():
    env = AsyncMock()
    env.execute.return_value = CommandResult(json.dumps("ok"), "", 0)
    tools = DockerTaskTools(env)
    schemas, extra = tools.freeze("normal")
    assert {s["function"]["name"] for s in schemas} == {
        "read", "write", "edit", "ls", "grep", "find", "exec_command",
    }
    assert extra == []
    with pytest.raises(PermissionError):
        await tools.execute("run", "web_search", {"query": "answer"}, "id", mode="normal")
    env.execute.assert_not_called()
    assert await tools.execute("run", "read", {"path": "a.py"}, "id", mode="normal") == "ok"
    assert json.loads(env.execute.call_args.kwargs["stdin"]) == ["read", {"path": "a.py"}]
    assert env.execute.call_args.args[0].startswith("PATH=/opt/noverin-tools/bin:$PATH python -I -c ")
    env.execute.return_value = CommandResult("ok", "", 0)
    assert await tools.execute("run", "exec_command", {"command": "pytest"}, "id", mode="normal") == "exit_code=0\nok"
    assert env.execute.call_args.args == ("pytest",)


def test_file_operations_run_with_task_python(tmp_path):
    def invoke(name, args):
        return subprocess.run(
            [sys.executable, "-I", workspace_files.__file__], cwd=tmp_path,
            input=json.dumps([name, args]), text=True, capture_output=True,
        )
    assert invoke("write", {"path": "a.py", "content": "x=1\n"}).returncode == 0
    assert invoke("edit", {"path": "a.py", "edits": [{"oldText": "x=1", "newText": "x=2"}]}).returncode == 0
    assert json.loads(invoke("read", {"path": "a.py"}).stdout) == "x=2\n"
    assert invoke("read", {"path": "../secret"}).returncode != 0
    assert json.loads(invoke("ls", {}).stdout) == "a.py"
    assert invoke("read", {"path": "a.py", "offset": 1, "limit": 1}).returncode == 0


def test_evaluation_settings_are_separate_from_desktop(tmp_path):
    settings = task_settings(tmp_path)
    assert settings.data_dir == tmp_path / "data"
    assert settings.workspace_dir == tmp_path / "workspace"
    assert settings.user_skills_dir == tmp_path / "skills"
    assert not settings.computer_enabled and not settings.benchmark_container

@pytest.mark.skipif(os.name == "nt", reason="Local fixture requires POSIX Bash and Git path semantics; covered on Ubuntu")
async def test_baseline_preserves_tracked_ignored_files_without_future_history(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args, check=True):
        return subprocess.run(
            ["git", *args], cwd=repo, text=True, capture_output=True, check=check,
        )

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text("ignored.txt\n")
    (repo / "ignored.txt").write_text("original\n")
    git("add", ".gitignore")
    git("add", "-f", "ignored.txt")
    git("commit", "-qm", "original")
    base = git("rev-parse", "HEAD").stdout.strip()
    tree = git("rev-parse", "HEAD^{tree}").stdout.strip()
    (repo / "future.txt").write_text("future answer\n")
    git("add", "future.txt")
    git("commit", "-qm", "future")
    future = git("rev-parse", "HEAD").stdout.strip()

    class LocalEnvironment:
        async def checked(self, script, **kwargs):
            # The production cleanup targets disposable container paths, not the host.
            script = script.replace("rm -f /eval.sh /patch.diff /test.patch /test_patch.diff /gold.patch /gold_patch.diff", ":")
            return subprocess.run(
                ["bash", "-c", script], cwd=repo, text=True, capture_output=True, check=True,
            ).stdout

    baseline = await prepare_task(LocalEnvironment(), base)
    assert git("rev-parse", baseline + "^{tree}").stdout.strip() == tree
    assert git("rev-list", "--count", "HEAD").stdout.strip() == "1"
    assert git("cat-file", "-e", future, check=False).returncode != 0
    assert git("status", "--porcelain").stdout == ""
    assert (repo / "ignored.txt").read_text() == "original\n"
    assert not (repo / "future.txt").exists()
    (repo / "ignored.txt").write_text("fixed\n")
    patch = await collect_patch(LocalEnvironment(), baseline)
    assert "-original" in patch and "+fixed" in patch and "future.txt" not in patch

async def test_docker_search_uses_shared_ripgrep_adapter():
    env = AsyncMock()
    env.execute.return_value = CommandResult('{"matches":[],"truncated":false}', "", 0)
    tools = DockerTaskTools(env)
    await tools.execute("run", "grep", {"pattern": "needle"}, "id", mode="normal")
    assert "/usr/local/bin/rg" in env.execute.call_args.args[0]
    assert json.loads(env.execute.call_args.kwargs["stdin"]) == ["grep", {"pattern": "needle"}]


async def test_docker_exec_command_allows_long_test_timeout_within_finite_cap():
    env = AsyncMock()
    env.execute.return_value = CommandResult("ok", "", 0)
    tools = DockerTaskTools(env)

    await tools.execute("run", "exec_command", {
        "command": "python bin/test sympy --doctest -j 4", "timeout_seconds": 2400,
    }, "call-long", mode="normal")
    assert env.execute.call_args.kwargs["timeout"] == 2400

    await tools.execute("run", "exec_command", {
        "command": "python bin/test", "timeout_seconds": 3500,
    }, "call-worker-limit", mode="normal")
    assert env.execute.call_args.kwargs["timeout"] == 3500

    await tools.execute("run", "exec_command", {
        "command": "sleep 3600", "timeout_seconds": 3600,
    }, "call-cap", mode="normal")
    assert env.execute.call_args.kwargs["timeout"] == 3500


async def test_docker_write_returns_shared_file_evidence():
    env = AsyncMock()
    env.execute.return_value = CommandResult(json.dumps({
        "message": "Wrote 1 bytes to a.txt",
        "change": {"path": "a.txt", "diff": "+x", "preview_limited": False},
    }), "", 0)
    result = await DockerTaskTools(env).execute(
        "run", "write", {"path": "a.txt", "content": "x"}, "call", mode="normal",
    )
    assert isinstance(result, FileWriteResult)
    assert result.change.path == "a.txt" and result.change.diff == "+x"

def test_committed_verified50_validates_membership(tmp_path, monkeypatch):
    from pathlib import Path

    manifest = Path(__file__).resolve().parents[1] / "evaluation/suites/verified50.json"
    data = json.loads(manifest.read_text())
    ids = data["instance_ids"]
    assert len(ids) == len(set(ids)) == 50
    suites = tmp_path / "suites"
    suites.mkdir()
    (suites / manifest.name).write_text(manifest.read_text())
    monkeypatch.setattr(swebench, "evaluation_root", lambda: tmp_path)
    rows = [{"instance_id": value} for value in ids + [f"other-{i}" for i in range(450)]]
    assert fixed_suite(rows) == ids
    assert fixed_suite(list(reversed(rows))) == ids
    rows[0] = {"instance_id": "not-in-manifest"}
    with pytest.raises(ValueError, match="Invalid fixed"):
        fixed_suite(rows)


def test_verified10_suite_can_be_limited_for_smoke(monkeypatch, tmp_path):
    from noverin.evals import docker

    manifest = json.loads((swebench.evaluation_root() / "suites/verified50.json").read_text())
    rows = [{"instance_id": value} for value in manifest["instance_ids"]]
    rows.extend({"instance_id": f"other-{i}"} for i in range(450))
    adapter = SWEBenchAdapter()
    monkeypatch.setattr(adapter, "load_rows", lambda ids, limit: rows)
    captured = []
    monkeypatch.setattr(docker, "run_docker", lambda selected, args: captured.append(args))
    args = argparse.Namespace(
        suite="verified10", instance_id=[], limit=1, method="noverin", ablation="full",
        prefetch_only=False, grade=False, output=tmp_path / "predictions.jsonl",
    )

    from contextlib import nullcontext

    monkeypatch.setattr(swebench, "docker_target", lambda args: nullcontext())
    adapter.run(args)

    expected = manifest["instance_ids"][::5]
    assert args.instance_id == expected
    assert args.context_window == 32768
    assert args.limit == 1
    assert captured == [args]


def test_prefetch_cli_does_not_require_model_credentials(monkeypatch):
    from noverin.evals.adapter import run_adapter

    monkeypatch.delenv("NOVERIN_API_KEY", raising=False)
    adapter = SWEBenchAdapter()
    monkeypatch.setattr(adapter, "load_rows", lambda ids, limit: [{"image": "task:latest"}])
    prepared = []
    monkeypatch.setattr(swebench, "prefetch_rows", lambda rows: prepared.extend(rows))
    args = argparse.Namespace(limit=1, instance_id=[], suite=None, prefetch_only=True,
                              grade=False, resume=False)
    from contextlib import nullcontext

    monkeypatch.setattr(swebench, "docker_target", lambda args: nullcontext())
    run_adapter(adapter, argparse.ArgumentParser(), args)
    assert prepared == [{"image": "task:latest"}]



async def test_docker_code_mode_is_disclosed_only_in_optimized_profile():
    tools = DockerTaskTools(AsyncMock(), optimized=True)
    def names():
        return {item["function"]["name"] for item in tools.freeze("normal")[0]}
    assert "tool_search" in names() and "execute_code" not in names()
    await tools.execute("run", "tool_search", {"query": "execute_code"}, "call", mode="normal")
    assert "execute_code" in names()
    plain = DockerTaskTools(AsyncMock())
    assert {item["function"]["name"] for item in plain.freeze("normal")[0]} == names() - {"tool_search", "execute_code"}
