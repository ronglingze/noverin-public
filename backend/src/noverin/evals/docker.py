"""Host-side SWE-bench task selection and worker execution."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from abc import ABC, abstractmethod
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, UTC
from pathlib import Path

from .report import write_summary
from .run_lock import RunDirectoryLock
from .run_config import write_run_config


_ARTIFACT_LOCK = threading.RLock()


class DockerBenchmarkAdapter(ABC):
    name: str
    output_filename = "predictions.jsonl"
    dataset_name: str
    split: str
    revision: str | None = None

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--resume", action="store_true", help="Append missing tasks to existing predictions")
        parser.add_argument("--infra-retries", type=int, choices=[0, 1, 2], default=0,
                            help="Retry infrastructure failures in a fresh task container")
        parser.add_argument("--timeout", type=int, default=3600, help="Wall-clock limit per Docker task")
        parser.add_argument("--task-workers", type=int, default=1,
                            help="Independent Docker task Workers; does not set the API request limit")
        parser.add_argument("--api-concurrency", type=int, default=1,
                            help="Maximum concurrent provider requests across this run's Workers")
        parser.add_argument("--max-new-tasks", type=int,
                            help="Run at most this many missing samples in this invocation, then stop cleanly")
        parser.add_argument("--trace", action="store_true", help="Export public task traces")
        parser.add_argument("--trace-output", type=Path, help="Custom trace path inside backend/evaluation/")

    def load_rows(self, ids: set[str], limit: int | None) -> list[dict]:
        try:
            from datasets import load_dataset
        except ImportError as exc:
            raise ValueError(
                "Cannot import the SWE-bench dataset dependencies. "
                "Install ./backend[evaluation] in a clean environment."
            ) from exc
        if not hasattr(self, "_dataset_rows"):
            dataset = load_dataset(self.dataset_name, split=self.split, revision=self.revision)
            self._dataset_rows = [dict(row) for row in dataset]
        rows = [row.copy() for row in self._dataset_rows if not ids or row["instance_id"] in ids]
        if missing := ids - {row["instance_id"] for row in rows}:
            raise ValueError(f"Unknown task IDs: {sorted(missing)}")
        return rows[:limit] if limit else rows

    @abstractmethod
    def worker_row(self, row: dict) -> dict: ...

    @abstractmethod
    def prediction(self, row: dict, patch: str, model: str, error: str | None) -> dict: ...

    @abstractmethod
    def worker_command(self, row: dict, args: argparse.Namespace, name: str) -> list[str]: ...

    def run(self, args: argparse.Namespace) -> None:
        run_docker(self, args)


def run_worker(command: list[str], payload: dict, timeout: int, log_path: Path) -> tuple[str, str, int]:
    """Keep worker output for diagnosis and show elapsed time while it runs."""
    started = time.monotonic()
    # Stream stderr to disk and show phase updates at each heartbeat.
    # Stdout remains reserved for the machine-readable result marker.
    with log_path.open("w", encoding="utf-8") as log, subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True
    ) as process:
        data: str | None = json.dumps(payload)
        stdout, stderr = "", ""
        offset = 0

        def show_progress() -> None:
            nonlocal offset
            with log_path.open("rb") as reader:
                reader.seek(offset)
                while line := reader.readline():
                    if not line.endswith(b"\n"):
                        break
                    offset = reader.tell()
                    if line.startswith(b"NOVERIN_PROGRESS="):
                        print("  " + line.decode("utf-8", errors="replace").removeprefix("NOVERIN_PROGRESS=").rstrip(),
                              file=sys.stderr, flush=True)

        try:
            while True:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    stdout, _ = process.communicate(input=data, timeout=min(15, remaining))
                    break
                except subprocess.TimeoutExpired:
                    data = None
                    show_progress()
                    print(f"  running: {time.monotonic() - started:.0f}s", file=sys.stderr, flush=True)
        except BaseException:
            process.kill()
            stdout, _ = process.communicate()
            raise
        finally:
            show_progress()
            stderr = log_path.read_text(encoding="utf-8", errors="replace")
            lines = [line for line in stdout.splitlines() if not line.startswith("NOVERIN_BENCH_RESULT=")]
            log.write("\n" + "\n".join(lines) + "\n")
            log.flush()
        return stdout, stderr, process.returncode


def _append_jsonl(path: Path, row: dict) -> None:
    with _ARTIFACT_LOCK:
        with path.open("a", encoding="utf-8") as records:
            records.write(json.dumps(row, ensure_ascii=False) + "\n")
            records.flush()
            os.fsync(records.fileno())


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _upsert_jsonl(path: Path, row: dict) -> None:
    """Atomically keep one latest row for an instance in predictions/trace files."""
    instance_id = row["instance_id"]
    existing = _read_jsonl(path)
    if existing and existing[-1].get("instance_id") == instance_id and existing[-1] == row:
        return
    existing = [item for item in existing if item.get("instance_id") != instance_id]
    existing.append(row)
    _write_jsonl(path, existing)


def _remove_jsonl_instance(path: Path, instance_id: str) -> None:
    """Remove a stale task Trace when the latest persisted attempt has none."""
    existing = _read_jsonl(path)
    remaining = [item for item in existing if item.get("instance_id") != instance_id]
    if len(remaining) != len(existing):
        _write_jsonl(path, remaining)


def _result_journal_path(output: Path, instance_id: str) -> Path:
    digest = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()
    return output.parent / ".sample-results" / f"{digest}.json"


def _sample_attempt_path(output: Path, instance_id: str, attempt_id: str) -> Path:
    digest = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()
    return output.parent / ".sample-attempts" / digest / f"{attempt_id}.json"


def _write_sample_attempt(output: Path, result: dict) -> None:
    metrics = result.get("metrics") or {}
    attempt_id = metrics.get("attempt_id")
    if not attempt_id:
        return
    path = _sample_attempt_path(output, result["prediction"]["instance_id"], str(attempt_id))
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_jsonl(path, [{
        "attempt_id": attempt_id, "attempt_number": metrics.get("attempt_number"), **result,
    }])


def _publish_sample(output: Path, metrics_path: Path, trace_path: Path | None, result: dict,
                    *, metrics_already_saved: bool = False) -> None:
    prediction = result["prediction"]
    instance_id = prediction["instance_id"]
    trace = result.get("trace")
    _write_sample_attempt(output, result)
    if not metrics_already_saved:
        _append_jsonl(metrics_path, result["metrics"])
    if trace_path is not None:
        if trace is None:
            _remove_jsonl_instance(trace_path, instance_id)
        else:
            _upsert_jsonl(trace_path, {"instance_id": instance_id, "trace": trace})
    _upsert_jsonl(output, prediction)


def _persist_sample_before_cleanup(output: Path, metrics_path: Path, trace_path: Path | None,
                                   prediction: dict, metrics: dict, trace: dict | None) -> Path:
    """Durably stage one completed result before remote container cleanup."""
    with _ARTIFACT_LOCK:
        result = {"prediction": prediction, "metrics": metrics, "trace": trace}
        journal = _result_journal_path(output, prediction["instance_id"])
        journal.parent.mkdir(parents=True, exist_ok=True)
        _write_jsonl(journal, [result])
        _publish_sample(output, metrics_path, trace_path, result)
        journal.unlink(missing_ok=True)
    return journal


def _recover_sample_journals(output: Path, metrics_path: Path, trace_path: Path | None) -> int:
    """Finish result writes interrupted after inference, before container cleanup."""
    journals = sorted((output.parent / ".sample-results").glob("*.json"))
    if not journals:
        return 0
    latest = {row["instance_id"]: row for row in _read_jsonl(metrics_path)}
    for journal in journals:
        try:
            result = json.loads(journal.read_text(encoding="utf-8"))
            instance_id = result["prediction"]["instance_id"]
            _publish_sample(output, metrics_path, trace_path, result,
                            metrics_already_saved=latest.get(instance_id) == result["metrics"])
            journal.unlink()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"Could not recover completed result journal {journal.name}: {exc}") from exc
    return len(journals)


def _cleanup_container(name: str) -> tuple[float, str | None]:
    started = time.monotonic()
    try:
        result = subprocess.run(
            ["docker", "rm", "-f", name], capture_output=True,
            text=True, timeout=30, check=False,
        )
        error = None
        if result.returncode and "No such container" not in result.stderr:
            error = f"docker rm exit {result.returncode}"
    except subprocess.TimeoutExpired:
        error = "docker rm timed out after 30s"
    except OSError as exc:
        error = f"{type(exc).__name__}: {exc}"
    elapsed = round(time.monotonic() - started, 3)
    if error:
        print(f"WARNING: verify container cleanup: {name} ({error})", file=sys.stderr, flush=True)
    return elapsed, error


def _cleanup_target_names(metrics: dict) -> list[str]:
    targets = metrics.get("docker_cleanup_targets")
    if not isinstance(targets, list):
        # Recover rows written before cleanup targets became a structured field.
        targets = [part.split(":", 1)[0].strip()
                   for part in str(metrics.get("docker_cleanup_error") or "").split(";")]
    return list(dict.fromkeys(
        target for target in targets
        if isinstance(target, str) and re.fullmatch(r"noverin-eval-[0-9a-f]{32}", target)
    ))


def _recover_pending_cleanups(metrics_path: Path) -> int:
    """Retry cleanup for persisted samples without repeating their inference."""
    if not metrics_path.is_file():
        return 0
    recovered = 0
    latest = {row["instance_id"]: row for row in _read_jsonl(metrics_path)}
    for row in latest.values():
        targets = _cleanup_target_names(row)
        if not targets:
            continue
        remaining = []
        errors = []
        seconds = float(row.get("docker_cleanup_seconds") or 0)
        for target in targets:
            elapsed, error = _cleanup_container(target)
            seconds += elapsed
            if error:
                remaining.append(target)
                errors.append(f"{target}: {error}")
        row["docker_cleanup_targets"] = remaining
        row["docker_cleanup_pending"] = bool(remaining)
        row["docker_cleanup_seconds"] = round(seconds, 3)
        if errors:
            row["docker_cleanup_error"] = "; ".join(errors)
        else:
            row.pop("docker_cleanup_error", None)
        _append_jsonl(metrics_path, row)
        recovered += 1
    if recovered:
        print(f"Retried cleanup for {recovered} persisted sample(s); no Agent inference was repeated.",
              file=sys.stderr, flush=True)
    return recovered


def _infrastructure_retry_budgets(
    rows: list[dict], retry_limit: int,
) -> tuple[dict[str, int], dict[str, list[str]]]:
    """Return remaining total attempts per failed sample without resetting retries on resume.

    Metrics are append-only and may contain both a pre-cleanup and post-cleanup row
    for one attempt. Count unique worker log paths across those records.
    """
    latest: dict[str, dict] = {}
    attempts: dict[str, set[str]] = {}
    for row in rows:
        instance_id = row.get("instance_id")
        if not instance_id:
            continue
        latest[instance_id] = row
        paths = attempts.setdefault(instance_id, set())
        worker_logs = row.get("worker_attempt_logs") or []
        if isinstance(worker_logs, str):
            worker_logs = [worker_logs]
        paths.update(path for path in worker_logs if isinstance(path, str) and path)
        if row.get("worker_log"):
            paths.add(row["worker_log"])

    histories = {instance_id: sorted(paths) for instance_id, paths in attempts.items()}
    budgets: dict[str, int] = {}
    max_attempts = max(0, retry_limit) + 1
    for instance_id, row in latest.items():
        if not row.get("infrastructure_error"):
            continue
        # Older records may not contain worker log paths; count the persisted
        # failure as one attempt so resuming can never grant an unlimited retry.
        attempts_used = len(attempts.get(instance_id, ())) or 1
        remaining = max_attempts - attempts_used
        if remaining > 0:
            budgets[instance_id] = remaining
    return budgets, histories


def run_docker(adapter: DockerBenchmarkAdapter, args: argparse.Namespace) -> None:
    with RunDirectoryLock(args.output.parent):
        _run_docker_locked(adapter, args)


def _run_docker_locked(adapter: DockerBenchmarkAdapter, args: argparse.Namespace) -> None:
    if not shutil.which("docker"):
        raise SystemExit("Docker CLI is required on the runner host")
    if args.timeout < 1:
        raise SystemExit("--timeout must be positive")
    task_workers = int(getattr(args, "task_workers", 1))
    api_concurrency = int(getattr(args, "api_concurrency", 1))
    max_new_tasks = getattr(args, "max_new_tasks", None)
    if task_workers < 1 or api_concurrency < 1:
        raise SystemExit("--task-workers and --api-concurrency must be positive")
    if max_new_tasks is not None and max_new_tasks < 1:
        raise SystemExit("--max-new-tasks must be positive")
    metrics_path = args.output.with_suffix(".metrics.jsonl")
    paths = [args.output, metrics_path, *([args.trace_output] if args.trace_output else [])]
    if len({path.resolve() for path in paths}) != len(paths):
        raise SystemExit("Prediction, metrics and trace files must be different")
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
    rows = adapter.load_rows(set(args.instance_id), args.limit)
    if not args.resume and any(path.exists() for path in paths):
        raise SystemExit("Evaluation artifact already exists; choose a new run ID")
    write_run_config(args, adapter.name, [row["instance_id"] for row in rows],
                     dataset=adapter.dataset_name, revision=adapter.revision)
    if args.resume:
        recovered = _recover_sample_journals(args.output, metrics_path, args.trace_output)
        if recovered:
            print(f"Recovered {recovered} completed sample result(s) before resuming.",
                  file=sys.stderr, flush=True)
        _recover_pending_cleanups(metrics_path)
    if not args.resume:
        for path in paths:
            path.touch()
    logs = args.output.parent / "worker-logs"
    logs.mkdir(exist_ok=True)
    completed = set()
    retry_budgets: dict[str, int] = {}
    attempt_history: dict[str, list[str]] = {}
    resume_infra_failed_ids: set[str] = set()
    ablation = getattr(args, "ablation", "full")
    # The older no-context profile used rolling summaries; never resume those predictions.
    prefix = ("ReAct" if args.method == "react" else "Noverin" if ablation == "full" else
              "Noverin-no-context-uncompressed" if ablation == "no-context" else f"Noverin-{ablation}")
    if args.resume and args.output.exists():
        with args.output.open(encoding="utf-8") as existing:
            previous = [json.loads(line) for line in existing if line.strip()]
            expected = prefix + "/"
            if any(not row.get("model_name_or_path", "").startswith(expected) for row in previous):
                raise ValueError("Cannot resume with a different evaluation method or ablation")
            completed = {row["instance_id"] for row in previous}
            if not completed <= {row["instance_id"] for row in rows}:
                raise ValueError("Cannot resume with a different task suite")
        if metrics_path.exists():
            all_prior_metrics = _read_jsonl(metrics_path)
            prior_metrics = {row["instance_id"]: row for row in all_prior_metrics}.values()
            if any(row.get("method", "noverin") != args.method or row.get("ablation", "full") != ablation
                   or row.get("evaluation_context_window") != getattr(args, "context_window", None)
                   for row in prior_metrics):
                raise ValueError("Cannot resume with a different evaluation method or ablation")
            retry_budgets, attempt_history = _infrastructure_retry_budgets(
                all_prior_metrics, getattr(args, "infra_retries", 0))
            resume_infra_failed_ids = {
                row["instance_id"] for row in prior_metrics if row.get("infrastructure_error")
            }
            retry_ids = completed & resume_infra_failed_ids & set(retry_budgets)
            if retry_ids:
                archive = args.output.with_suffix(".infrastructure-retry.jsonl")
                with archive.open("a", encoding="utf-8") as records:
                    for row in previous:
                        if row["instance_id"] in retry_ids:
                            records.write(json.dumps(row, ensure_ascii=False) + "\n")
                _write_jsonl(args.output, [row for row in previous if row["instance_id"] not in retry_ids])
                completed -= retry_ids
            exhausted_ids = completed & resume_infra_failed_ids - retry_ids
            if exhausted_ids:
                print("Infrastructure retry budget exhausted; preserving final predictions for official scoring: "
                      + ", ".join(sorted(exhausted_ids)), file=sys.stderr, flush=True)
    pending_rows = [(index, row) for index, row in enumerate(rows, 1)
                    if row["instance_id"] not in completed]
    if max_new_tasks is not None:
        pending_rows = pending_rows[:max_new_tasks]
    scheduler_path = args.output.parent / "scheduler-sessions.jsonl"
    _append_jsonl(scheduler_path, {
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "task_workers": task_workers,
        "api_concurrency": api_concurrency,
        "max_new_tasks": max_new_tasks,
        "pending_tasks_at_start": sum(row["instance_id"] not in completed
                                      for row in rows),
        "scheduled_tasks": len(pending_rows),
    })
    api_gate_directory = str((args.output.parent / ".api-gate-locks").resolve())

    def run_task(index: int, row: dict) -> None:
        task_id = row["instance_id"]
        print(f"[{index}/{len(rows)}] {task_id}", file=sys.stderr, flush=True)
        started = time.monotonic()
        scheduler_started_at_utc = datetime.now(UTC).isoformat()
        cleanup_seconds = 0.0
        cleanup_errors = []
        cleanup_targets = []
        retry_count = getattr(args, "infra_retries", 0)
        attempt_budget = (retry_budgets.get(task_id, 0) if task_id in resume_infra_failed_ids
                          else retry_count + 1)
        if attempt_budget <= 0:
            raise RuntimeError(
                f"Infrastructure retry budget exhausted without a persisted prediction for {task_id}"
            )
        attempt_logs = list(attempt_history.get(task_id, []))
        for attempt in range(attempt_budget):
            name = f"noverin-eval-{uuid.uuid4().hex}"
            log_path = logs / f"{index:04d}-{name}.log"
            attempt_started_at_utc = datetime.now(UTC).isoformat()
            metrics = {"instance_id": task_id, "status": None, "usage": None}
            trace = None
            try:
                command = adapter.worker_command(row, args, name)
                worker_row = adapter.worker_row(row)
                stdout, stderr, code = run_worker(command, {"benchmark": adapter.name, "row": worker_row,
                    "export_trace": bool(args.trace_output), "container_name": name, "method": args.method,
                    "ablation": ablation, "context_window": getattr(args, "context_window", None),
                    "api_gate_directory": api_gate_directory, "api_concurrency": api_concurrency},
                    args.timeout, log_path)
                marker = next((line.removeprefix("NOVERIN_BENCH_RESULT=") for line in reversed(stdout.splitlines())
                               if line.startswith("NOVERIN_BENCH_RESULT=")), None)
                if code or marker is None:
                    raise RuntimeError((stderr or stdout)[-3000:])
                payload = json.loads(marker)
                prediction = payload["prediction"]
                metrics = payload["metrics"]
                trace = payload.get("trace")
            except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError) as exc:
                print(f"{task_id}: {exc}", file=sys.stderr)
                metrics["infrastructure_error"] = True
                metrics["error"] = f"{type(exc).__name__}: worker failed"
                with log_path.open("a", encoding="utf-8") as log:
                    log.write(f"\n{type(exc).__name__}: {exc}\n")
                prediction = adapter.prediction(row, "", os.environ.get("NOVERIN_MODEL", "gpt-4.1-mini"), metrics["error"])
            attempt_logs.append(str(log_path.relative_to(args.output.parent)))
            metrics["worker_attempt_logs"] = attempt_logs
            metrics.update(method=args.method, ablation=ablation,
                           evaluation_context_window=getattr(args, "context_window", None),
                           task_workers=task_workers, api_concurrency=api_concurrency,
                           scheduler_started_at_utc=scheduler_started_at_utc,
                           attempt_started_at_utc=attempt_started_at_utc,
                           attempt_number=len(attempt_logs), attempt_id=uuid.uuid4().hex)
            model = prediction["model_name_or_path"].split("/", 1)[-1]
            prediction["model_name_or_path"] = f"{prefix}/{model}"
            metrics["worker_log"] = str(log_path.relative_to(args.output.parent))
            metrics["docker_mode"] = getattr(args, "docker_mode", "local")
            metrics["docker_context"] = getattr(args, "docker_context", None)
            metrics["docker_cleanup_pending"] = True
            metrics["docker_cleanup_targets"] = list(dict.fromkeys([*cleanup_targets, name]))

            # Persist prediction, metrics and trace before the remote cleanup call.
            # A journal makes a process interruption during these writes recoverable.
            _persist_sample_before_cleanup(args.output, metrics_path, args.trace_output,
                                           prediction, metrics, trace)
            elapsed, error = _cleanup_container(name)
            cleanup_seconds += elapsed
            if error:
                cleanup_errors.append(f"{name}: {error}")
                cleanup_targets.append(name)
            metrics["docker_cleanup_targets"] = list(dict.fromkeys(cleanup_targets))
            metrics["docker_cleanup_pending"] = bool(metrics["docker_cleanup_targets"])
            metrics["docker_cleanup_seconds"] = round(cleanup_seconds, 3)
            metrics["worker_elapsed_seconds"] = round(time.monotonic() - started, 3)
            attempt_finished_at_utc = datetime.now(UTC).isoformat()
            metrics["attempt_finished_at_utc"] = attempt_finished_at_utc
            if cleanup_errors:
                metrics["docker_cleanup_error"] = "; ".join(cleanup_errors)
            else:
                metrics.pop("docker_cleanup_error", None)
            will_retry = bool(metrics.get("infrastructure_error") and attempt < attempt_budget - 1)
            if not will_retry:
                metrics["scheduler_finished_at_utc"] = attempt_finished_at_utc
            # Append measured cleanup details after the already durable result;
            # report loading keeps the latest row for each task.
            _append_jsonl(metrics_path, metrics)
            if will_retry:
                print(f"  retrying infrastructure failure for {task_id}", file=sys.stderr, flush=True)
                continue
            break

        if metrics.get("infrastructure_error") and os.environ.get("DOCKER_HOST", "").startswith("ssh://"):
            try:
                subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                               capture_output=True, check=True, timeout=15)
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError(f"Remote Docker unavailable; {task_id} remains pending. Resume this run.") from exc

        usage = metrics.get("usage") or {}
        print(f"  status={metrics.get('status')} steps={metrics.get('steps')} "
              f"tokens={usage.get('total_tokens')} elapsed={metrics.get('worker_elapsed_seconds')}s",
              file=sys.stderr, flush=True)

    failures: list[tuple[str, Exception]] = []
    task_iterator = iter(pending_rows)
    with ThreadPoolExecutor(max_workers=task_workers, thread_name_prefix="swe-task") as executor:
        in_flight = {}
        for _ in range(min(task_workers, len(pending_rows))):
            index, row = next(task_iterator)
            in_flight[executor.submit(run_task, index, row)] = row["instance_id"]
        while in_flight:
            done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for future in done:
                task_id = in_flight.pop(future)
                try:
                    future.result()
                except Exception as exc:
                    failures.append((task_id, exc))
                    print(f"Worker for {task_id} exited unexpectedly: {type(exc).__name__}: {exc}",
                          file=sys.stderr, flush=True)
                try:
                    index, row = next(task_iterator)
                except StopIteration:
                    continue
                in_flight[executor.submit(run_task, index, row)] = row["instance_id"]
    if metrics_path.is_file():
        write_summary(metrics_path, args.output.parent / "summary.json")
    if failures:
        raise RuntimeError(f"{len(failures)} task Worker(s) exited unexpectedly; resume this fixed run")
