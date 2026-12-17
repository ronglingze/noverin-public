"""OSWorld 2.1 adapter: pinned task classes, real Noverin and upstream grading.

The GUI-only tool profile uses the dedicated OSWorld VM tools. The
benchmark checkout and task/evaluator objects never enter model messages.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import contextvars
import hashlib
import io
import json
import logging
import math
import os
import platform
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, UTC
from pathlib import Path
from typing import Any

from ..config import Settings
from ..harness.context.vision import MAX_VISUAL_BYTES, MAX_VISUAL_HISTORY, VISUAL_PRUNE_BATCH
from .adapter import adapter_main, evaluation_root, run_directory
from .osworld_remote import DEFAULT_SETUP_TIMEOUT
from .osworld_remote_worker import RELEASE_COMMIT
from .osworld_tools import CONTEXT_WINDOW, OUTPUT_TOKENS, OSWorldObservationError, episode_model_config, execute_episode
from .metrics import ABLATION_METRICS
from .report import compact_summary, load_records, summarize
from .run_lock import RunDirectoryLock

RELEASE = "osworld-v2.1"
DEFAULT_AGENT_TIMEOUT = 3600
logger = logging.getLogger(__name__)
_API_GATE_WAIT: contextvars.ContextVar[dict | None] = contextvars.ContextVar("osworld_api_gate_wait", default=None)


def verified_root(root: Path) -> Path:
    root = root.expanduser().resolve()
    def rev(ref: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", ref], text=True,
            stderr=subprocess.DEVNULL, timeout=15,
        ).strip()
    try:
        if rev("HEAD") != RELEASE_COMMIT:
            raise ValueError(f"Checkout must be at {RELEASE}")
        # Reject changes to tracked upstream source/evaluator, not downloaded
        # untracked gated task files (checked individually below).
        subprocess.run(["git", "-C", str(root), "diff", "--quiet", "HEAD", "--"],
                       check=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Use an unmodified OSWorld-V2 checkout at {RELEASE}: {root}") from exc
    return root


def select_tasks(root: Path, index: Path | None, ids: list[str], limit: int | None) -> list[str]:
    def read(path: Path) -> list[str]:
        data = json.loads(path.read_text(encoding="utf-8"))
        values = data["tasks"]
        if not isinstance(values, list) or any(
            not isinstance(value, str) or len(value) != 3 or not value.isascii() or not value.isdecimal()
            for value in values
        ) or len(values) != len(set(values)):
            raise ValueError(f"Invalid V2 task index: {path}")
        return values
    full = read(root / "evaluation_examples/test_v2.json")
    if len(full) != 108:
        raise ValueError("Expected 108 official OSWorld 2.1 task IDs")
    selected = read(index) if index else full
    if not set(selected) <= set(full):
        raise ValueError("Index includes unknown task IDs")
    if set(ids) - set(selected):
        raise ValueError("Requested task ID is not present in the selected index")
    selected = [task for task in selected if not ids or task in ids]
    selected = selected[:limit] if limit is not None else selected
    if not selected:
        raise ValueError("No OSWorld 2.1 tasks selected")
    return selected


def verify_tasks(root: Path, ids: list[str]) -> None:
    manifest = json.loads((root / "benchmark_releases/osworld-v2.1.task_hashes.json").read_text(
        encoding="utf-8"))["files"]
    for instance_id in ids:
        name = f"task_{instance_id}.py"
        path = root / "evaluation_examples/task_class" / name
        if not path.is_file():
            raise ValueError(f"Missing gated task {name}; run the official task downloader first")
        expected = manifest[name]
        if path.stat().st_size != expected["size"] or hashlib.sha256(path.read_bytes()).hexdigest() != expected["sha256"]:
            raise ValueError(f"Task hash mismatch: {name}")


def grade_payload(value: Any) -> tuple[float, dict]:
    payload = value if isinstance(value, dict) else {"score": value}
    score = float(payload["score"])
    if not math.isfinite(score) or not 0 <= score <= 1:
        raise ValueError(f"Invalid official score: {score}")
    return score, payload


def load_config(root: Path, instance_id: str) -> Any:
    from task_loader import load_task_config
    from desktop_env.task_base import BaseTask
    task = load_task_config(
        None, task_id=instance_id, base_dir=str(root / "evaluation_examples"),
        domain="tasks", eval_version="v2", prefer_class=True,
    )
    if not isinstance(task, BaseTask) or not task.get("instruction"):
        raise ValueError(f"Expected a V2 task class for {instance_id}")
    return task


def make_env(args: argparse.Namespace, manifest: dict) -> Any:
    from desktop_env.desktop_env import DesktopEnv
    kwargs: dict[str, Any] = {
        "provider_name": args.provider_name,
        "action_space": "pyautogui",
        "screen_size": (1920, 1080),
        "headless": args.headless,
        "require_a11y_tree": False,
        "require_terminal": False,
        "os_type": "Ubuntu",
        "client_password": os.environ.get("OSWORLD_CLIENT_PASSWORD", ""),
    }
    if args.provider_name == "vmware":
        if not args.path_to_vm:
            raise ValueError("VMware requires --path-to-vm pointing to a prepared V2 .vmx; the legacy auto-download is not a V2 release image")
        path = Path(args.path_to_vm).expanduser().resolve()
        if not path.is_file() or path.suffix != ".vmx":
            raise ValueError("Expected an existing .vmx file")
        kwargs.update(path_to_vm=str(path), snapshot_name=args.snapshot_name)
    elif args.provider_name == "aws":
        images = manifest["provider_images"]["aws"]["ubuntu"]
        if args.region not in images:
            raise ValueError("No pinned OSWorld 2.1 AMI for this region")
        kwargs.update(region=args.region, snapshot_name=images[args.region]["1920x1080"]["ami_id"],
                      instance_type=args.instance_type, volume_size=args.volume_size)
    else:
        if platform.system() != "Linux" or not Path("/dev/kvm").exists():
            raise ValueError("The official Docker V2 provider needs a Linux host with KVM. Use a remote Linux runner or an explicitly prepared VMware VM on Mac.")
        if args.path_to_vm:
            kwargs["path_to_vm"] = str(Path(args.path_to_vm).expanduser().resolve())
    return DesktopEnv(**kwargs)


def aggregate_phases(phases: list[dict]) -> dict:
    result: dict[str, Any] = {}
    for key in ("actions", "steps", "tool_calls", "tool_successes", "tool_failures",
                "uncertain_tools", "context_compactions", "elapsed_seconds",
                "model_request_seconds", "tool_seconds", "timed_model_calls", *ABLATION_METRICS):
        values = [p.get(key) for p in phases]
        result[key] = sum(values) if values and all(isinstance(v, (int, float)) for v in values) else None
    counts = [p.get("usage") for p in phases]
    if counts and all(isinstance(u, dict) and isinstance(u.get("total_tokens"), int) for u in counts):
        result["usage"] = {
            key: sum(u[key] for u in counts)
            for key in ("input_tokens", "output_tokens", "total_tokens", "cached_input_tokens",
                        "uncached_input_tokens", "cache_read_input_tokens", "cache_write_input_tokens")
            if all(isinstance(u.get(key), int) for u in counts)
        }
    else:
        result["usage"] = None
    result["status"] = "completed" if phases and all(p.get("status") == "completed" for p in phases) else "incomplete"
    return result


def measurement_config() -> dict:
    files = (
        "evals/osworld2.py", "evals/osworld_remote.py", "evals/osworld_remote_worker.py",
        "evals/osworld_tools.py", "evals/react.py", "evals/metrics.py",
        "api/protocol.py", "application/runs.py", "harness/runtime.py",
        "harness/context/manager.py", "harness/context/request.py", "harness/context/vision.py",
        "llm/client.py", "llm/transport.py",
    )
    digest = hashlib.sha256()
    for name in files:
        digest.update(((Path(__file__).resolve().parents[1] / name).read_text(encoding="utf-8") + "\0").encode())
    return {
        "osworld_commit": RELEASE_COMMIT,
        "deepseek_image_detail": "original",
        "visual_history_max_unique_frames": MAX_VISUAL_HISTORY,
        "visual_prune_batch": VISUAL_PRUNE_BATCH,
        "visual_max_images_per_request": MAX_VISUAL_HISTORY - 1,
        "visual_max_raw_bytes_per_request": MAX_VISUAL_BYTES,
        "visual_input_policy": "explicit_observe_or_zoom_bounded_history",
        "max_output_tokens": OUTPUT_TOKENS,
        "reasoning_effort": episode_model_config(Settings()).get("reasoning_effort"),
        "model_http_timeout_seconds": 120,
        "osworld_adapter_sha256": digest.hexdigest(),
        "model_endpoint_sha256": hashlib.sha256(Settings().base_url.rstrip("/").encode()).hexdigest(),
    }


def print_task_result(record: dict) -> None:
    print(f"[{record['instance_id']}] Result | score={record.get('score')} resolved={record.get('resolved')} "
          f"status={record.get('status')} stop_reason={record.get('stop_reason')} "
          f"stage={record.get('failure_stage') or 'graded'} "
          f"agent_wall={record.get('agent_wall_seconds')}s "
          f"grading={record.get('official_grade_seconds')}s "
          f"episode_wall={record.get('episode_elapsed_seconds')}s", flush=True)


async def run_task(env: Any, task: Any, instance_id: str, args: argparse.Namespace) -> dict:
    started = time.monotonic()
    row: dict[str, Any] = {"instance_id": instance_id, "release": RELEASE, "score": None,
                           "resolved": None, "action_budget_per_phase": args.max_actions,
                           "agent_timeout_seconds": getattr(args, "agent_timeout_seconds", DEFAULT_AGENT_TIMEOUT),
                           "provider_name": args.provider_name, "tool_profile": "gui-only",
                           "model": Settings().model, "method": args.method, "ablation": getattr(args, "ablation", "full"), "phases": []}
    attempt_id = uuid.uuid4().hex
    row["attempt_id"] = attempt_id
    stage = "environment"
    agent_elapsed = grading_seconds = 0.0
    grading_started = None
    try:
        observation = await asyncio.to_thread(env.reset, task_config=task)
        row["environment_prepare_seconds"] = round(time.monotonic() - started, 3)
        remote = bool(getattr(args, "ssh_host", None))
        episode_options = {"context_window_override": getattr(args, "context_window", None)}
        if task.get("user_simulator"):
            episode_options["ask_user"] = (
                lambda question: env.request("ask_user", question)
            ) if remote else env.user_simulator.respond
        if remote and task.get("multiphase"):
            phases = await asyncio.to_thread(env.request, "phases")
            if not phases:
                raise ValueError("Empty multi-phase task")
        elif callable(getattr(task, "get_phases", None)):
            phases = task.get_phases()
            if not phases:
                raise ValueError("Empty multi-phase task")
        else:
            phases = None
        phase_count = len(phases) if phases else 1
        row["phase_count"] = phase_count
        total = 0.0
        for i, phase in enumerate(phases or [{"instruction": task["instruction"]}], 1):
            if args.trace and getattr(args, "output", None):
                replay = Path("screenshots") / instance_id / attempt_id / f"phase-{i}"
                episode_options["replay_dir"] = args.output.parent / replay
            stage = "environment"
            if remote and phases:
                observation = env.image(await asyncio.to_thread(env.request, "phase", i - 1))
            elif i > 1:
                env._step_no = 0
                env.action_history.clear()
                env._traj_no += 1
                await asyncio.to_thread(phase["setup"], env.setup_controller,
                                        use_proxy=bool(task.get("proxy") and env.enable_proxy))
                env.is_environment_used = True
                await asyncio.sleep(phase.get("pause_after_setup_seconds", 5))
                env.instruction = phase["instruction"]
                observation = await asyncio.to_thread(env._get_obs)
            elif phases:
                env.instruction = phase["instruction"]
                observation = await asyncio.to_thread(env._get_obs)
            stage = "agent"
            remaining_timeout = float(getattr(args, "agent_timeout_seconds", DEFAULT_AGENT_TIMEOUT)) - agent_elapsed
            if remaining_timeout <= 0:
                # Give a later phase no actions once the shared Agent budget is spent.
                # Its score still comes from the official evaluator.
                metrics = {"status": "failed", "stop_reason": "timeout", "actions": 0,
                           "model_requests": 0, "elapsed_seconds": 0.0, "agent_skipped": True,
                           "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}}
                uncertain = False
            else:
                agent_started = time.monotonic()
                metrics, uncertain = await execute_episode(
                    env, observation, instance_id, phase["instruction"], args.max_actions, args.trace,
                    args.method, getattr(args, "ablation", "full"),
                    timeout_seconds=remaining_timeout, phase=i, attempt_id=attempt_id, **episode_options,
                )
                agent_elapsed += time.monotonic() - agent_started
            print(f"[{instance_id} phase={i}] Agent ended | status={metrics.get('status')} "
                  f"stop_reason={metrics.get('stop_reason')} actions={metrics.get('actions')} "
                  f"agent_wall={agent_elapsed:.2f}s", flush=True)
            entry = {"phase": i, **metrics}
            if "replay_dir" in episode_options and not metrics.get("agent_skipped"):
                entry["screenshots"] = replay.as_posix()
            row["phases"].append(entry)
            if not metrics.get("agent_skipped"):
                row["agent_phases_completed"] = i
                row["agent_completed"] = i == phase_count
            if metrics.get("provider_error"):
                stage = "model_provider"
                raise RuntimeError(metrics["provider_error"])
            if metrics.get("simulator_error"):
                stage = "user_simulator"
                raise RuntimeError("Official OSWorld user simulator failed")
            if uncertain:
                stage = "environment"
                raise RuntimeError("VM action could not be confirmed")
            stage = "official_grading"
            grading_started = time.monotonic()
            for grade_attempt in range(3):
                try:
                    if remote:
                        raw = await asyncio.to_thread(env.request, "evaluate", i - 1)
                    else:
                        raw = await asyncio.to_thread(phase["evaluate"], env) if phases else await asyncio.to_thread(env.evaluate)
                    score, payload = grade_payload(raw)
                    break
                except Exception:
                    if grade_attempt >= 2 or (remote and env.broken):
                        raise
                    await asyncio.sleep(0.5 * (2 ** grade_attempt))
            grading_seconds += time.monotonic() - grading_started
            grading_started = None
            entry.update(score=score, official_evaluation=payload)
            print(f"[{instance_id} phase={i}] Official grade | score={score} "
                  f"grading_total={grading_seconds:.2f}s", flush=True)
            total += score
            if phases and ((phase.get("gate") and score <= 0) or
                           (phase.get("gate_min_score") is not None and score < float(phase["gate_min_score"]))):
                break
        row["score"] = round(max(0.0, min(1.0, total)), 4) if phases else total
        row["resolved"] = row["score"] == 1.0
        row["official_grade_seconds"] = round(grading_seconds, 3)
    except Exception as exc:
        if isinstance(exc, OSWorldObservationError):
            stage = "environment"
        row["error"] = f"{type(exc).__name__}: {exc}"
        row["failure_stage"] = stage
        if stage == "official_grading" and grading_started is not None:
            row["official_grade_seconds"] = round(
                grading_seconds + time.monotonic() - grading_started, 3
            )
        logger.exception("Task %s failed", instance_id)
    row.update(aggregate_phases(row["phases"]))
    row["stop_reason"] = next(
        (p["stop_reason"] for p in reversed(row["phases"]) if p.get("stop_reason")), None,
    )
    row["agent_wall_seconds"] = round(agent_elapsed, 3)
    row["episode_elapsed_seconds"] = round(time.monotonic() - started, 3)
    row["infrastructure_error"] = row["score"] is None and stage in {
        "environment", "model_provider", "user_simulator",
    }
    row["agent_error"] = row.get("score") is None and stage == "agent"
    row["official_scoring_error"] = row.get("score") is None and stage == "official_grading"
    if row.get("score") is not None and row["status"] != "completed":
        row["failure_stage"] = "agent"
        row["agent_error"] = True
    return row


async def retry_remote_official_grading(env: Any, row: dict[str, Any]) -> dict[str, Any]:
    """Retry a failed official check on the same VM without replaying Agent actions."""
    if not row.get("official_scoring_error") or getattr(env, "broken", False):
        return row
    phases = row.get("phases") or []
    ungraded = [phase for phase in phases if phase.get("score") is None]
    # Recovery here can finish an already executed last phase. If a later
    # phase has not run, a partial sum cannot stand in for a final grade.
    if len(ungraded) != 1 or ungraded[0] is not phases[-1] or len(phases) != row.get("phase_count", 1):
        return row

    phase = ungraded[0]
    phase_index = max(0, int(phase.get("phase", 1)) - 1)
    started = time.monotonic()
    row["official_score_recovery_attempts"] = 1
    try:
        raw = await asyncio.to_thread(env.request, "evaluate", phase_index)
        score, payload = grade_payload(raw)
    except Exception as exc:
        row["official_grade_seconds"] = round(
            float(row.get("official_grade_seconds") or 0) + time.monotonic() - started, 3
        )
        row["official_score_recovery_error"] = f"{type(exc).__name__}: {exc}"
        return row

    phase["score"] = score
    phase["official_evaluation"] = payload
    scores = [float(item["score"]) for item in phases if item.get("score") is not None]
    total = round(max(0.0, min(1.0, sum(scores))), 4) if len(phases) > 1 else scores[0]
    row["score"] = total
    row["resolved"] = total == 1.0
    row["official_scoring_error"] = False
    row["official_grade_seconds"] = round(
        float(row.get("official_grade_seconds") or 0) + time.monotonic() - started, 3
    )
    if "error" in row:
        row["recovered_official_score_error"] = row.pop("error")
    if "failure_stage" in row:
        row["recovered_official_score_failure_stage"] = row.pop("failure_stage")
    row.pop("official_score_recovery_error", None)
    row.update(aggregate_phases(phases))
    if row["status"] != "completed":
        row.update(agent_error=True, failure_stage="agent")
    return row


async def _run_local_locked(args: argparse.Namespace) -> None:
    root = verified_root(args.osworld_root)
    index = args.tasks.expanduser().resolve() if args.tasks else None
    if args.suite in {"offline82", "offline50"}:
        offline = root / "evaluation_examples/test_v2_offline_no_internet.json"
        population = select_tasks(root, offline, [], None)
        if len(population) != 82:
            raise ValueError("Expected 82 official offline task IDs")
        index = offline
        if args.suite == "offline50":
            index = evaluation_root() / "suites" / "offline50.json"
            manifest = json.loads(index.read_text(encoding="utf-8"))
            selected = select_tasks(root, index, [], None)
            if (manifest.get("suite") != "offline50" or manifest.get("release") != RELEASE
                    or manifest.get("population_size") != 82
                    or len(selected) != 50 or not set(selected) <= set(population)):
                raise ValueError("Invalid fixed Offline50 manifest")
    ids = select_tasks(root, index, args.instance_id, args.limit)
    verify_tasks(root, ids)
    if args.prefetch_only and not args.probe_vm:
        print(f"{RELEASE}: verified {len(ids)} task files: {', '.join(ids)}")
        return
    manifest = json.loads((root / "benchmark_releases/osworld-v2.1.json").read_text(encoding="utf-8"))
    if not args.prefetch_only:
        from .run_config import write_run_config

        write_run_config(args, "osworld2", ids, release=RELEASE, region=args.region,
                         instance_type=args.instance_type, vm=args.path_to_vm, snapshot=args.snapshot_name,
                         volume_size=args.volume_size, headless=args.headless, trace=args.trace,
                         **measurement_config())
        args.osworld_config_verified = True
    cwd = Path.cwd()
    if args.path_to_vm and args.provider_name in {"vmware", "docker"}:
        args.path_to_vm = str(Path(args.path_to_vm).expanduser().resolve())
    sys.path.insert(0, str(root))
    try:
        os.chdir(root)
        if args.probe_vm and len(ids) != 1:
            raise ValueError("--probe-vm requires exactly one task")
        env = make_env(args, manifest)
        try:
            if args.probe_vm:
                task = load_config(root, ids[0])
                observation = await asyncio.to_thread(env.reset, task_config=task)
                if not isinstance(observation.get("screenshot"), bytes) or not observation["screenshot"]:
                    raise RuntimeError("No VM screenshot received")
                print(f"VM setup and screenshot OK for {ids[0]}; no model or grading invoked")
                return
            with args.output.open("w", encoding="utf-8") as output:
                for instance_id in ids:
                    task = load_config(root, instance_id)
                    record = await run_task(env, task, instance_id, args)
                    output.write(json.dumps(record, ensure_ascii=False) + "\n")
                    output.flush()
                    os.fsync(output.fileno())
                    print_task_result(record)
        finally:
            await asyncio.to_thread(env.close)
    finally:
        os.chdir(cwd)
        sys.path.remove(str(root))


async def _run_with_lock(args: argparse.Namespace, execute) -> None:
    if getattr(args, "prefetch_only", False):
        await execute(args)
        return
    with RunDirectoryLock(args.output.parent):
        args.osworld_config_verified = False
        try:
            await execute(args)
        finally:
            if args.osworld_config_verified:
                _write_summary(args)


async def run(args: argparse.Namespace) -> None:
    await _run_with_lock(args, _run_local_locked)


async def _run_remote_locked(args: argparse.Namespace) -> None:
    from .osworld_remote import RemoteOSWorld
    from .run_config import write_run_config

    if args.provider_name != "docker" or args.tasks:
        raise ValueError("SSH mode requires Docker and a fixed suite or explicit task IDs")
    ids = args.instance_id
    if args.suite == "offline50":
        manifest = json.loads((evaluation_root() / "suites/offline50.json").read_text(encoding="utf-8"))
        ids = manifest["tasks"]
        if manifest["release"] != RELEASE or len(ids) != 50:
            raise ValueError("Invalid Offline50 manifest")
    if len(ids) != len(set(ids)) or any(len(i) != 3 or not i.isascii() or not i.isdecimal() for i in ids):
        raise ValueError("Invalid OSWorld task IDs")
    task_workers = int(getattr(args, "task_workers", 1))
    api_concurrency = int(getattr(args, "api_concurrency", 1))
    guest_ram_size = getattr(args, "guest_ram_size", "2G")
    max_new_tasks = getattr(args, "max_new_tasks", None)
    if task_workers < 1 or api_concurrency < 1:
        raise ValueError("--task-workers and --api-concurrency must be positive")
    if max_new_tasks is not None and max_new_tasks < 1:
        raise ValueError("--max-new-tasks must be positive")
    env = RemoteOSWorld(args)
    worker_envs = []
    transport_original = None
    try:
        ids = await asyncio.to_thread(env.request, "verify", args.path_to_vm, ids,
                                      args.suite in {"offline50", "offline82"})
        ids = ids[:args.limit]
        host = await asyncio.to_thread(env.request, "preflight")
        if args.prefetch_only and not args.probe_vm:
            print(f"{RELEASE}: verified {len(ids)} Windows task files and Docker engine "
                  f"({host['docker_os']}/{host['docker_arch']}, worker {host['worker_platform']}); "
                  f"official scorer credentials={host['model_config']['official_evaluator']['credential_available']}; "
                  f"user simulator credentials={host['model_config']['user_simulator']['credential_available']}", flush=True)
            return
        if args.probe_vm and len(ids) != 1:
            raise ValueError("--probe-vm requires exactly one task")
        if not args.prefetch_only:
            write_run_config(args, "osworld2", ids, release=RELEASE, ssh_host=args.ssh_host,
                             ssh_root=args.ssh_root, ssh_python=args.ssh_python, vm=args.path_to_vm,
                             guest_ram_size=guest_ram_size,
                             task_workers=task_workers, api_concurrency=api_concurrency,
                             vm_acceleration="kvm",
                             vm_ready_timeout_seconds=1200, vm_rpc_timeout_seconds=1800,
                             vm_setup_timeout_seconds=getattr(args, "vm_setup_timeout_seconds", DEFAULT_SETUP_TIMEOUT),
                             headless=args.headless, trace=args.trace, windows_worker=host,
                             **measurement_config())
            args.osworld_config_verified = True
        completed = set()
        if args.resume and args.output.exists():
            repair_results_tail(args.output)
            completed = {
                row["instance_id"] for row in load_records(args.output)
                if row["instance_id"] in ids and has_official_grade(row)
            }
        if not args.prefetch_only and len(completed) == len(ids):
            return
        if args.probe_vm:
            await asyncio.to_thread(env.request, "start", args.path_to_vm, args.headless, guest_ram_size)
            await asyncio.to_thread(env.request, "load", ids[0])
            await asyncio.to_thread(env.reset, task_config=None)
            if args.probe_wait_seconds:
                await asyncio.sleep(args.probe_wait_seconds)
            observation = await asyncio.to_thread(env.reset, task_config=None)
            screenshot = observation.get("screenshot")
            if not isinstance(screenshot, bytes) or not screenshot:
                raise RuntimeError("Windows VM probe did not return screenshot bytes")
            from PIL import Image, ImageStat

            image = Image.open(io.BytesIO(screenshot)).convert("RGB")
            probe_dir = args.output.parent if args.output is not None else run_directory("osworld2", args.run_id)
            probe_path = probe_dir / "vm-probe.png"
            probe_path.parent.mkdir(parents=True, exist_ok=True)
            image.save(probe_path, format="PNG")
            mean_rgb = [round(channel, 2) for channel in ImageStat.Stat(image).mean]
            print(f"Windows VM screenshot saved to {probe_path}; mean_rgb={mean_rgb}", flush=True)
            return

        pending = [instance_id for instance_id in ids if instance_id not in completed]
        if max_new_tasks is not None:
            pending = pending[:max_new_tasks]
        if not pending:
            return
        scheduler_path = args.output.parent / "scheduler-sessions.jsonl"
        scheduler_path.parent.mkdir(parents=True, exist_ok=True)
        with scheduler_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "timestamp_utc": datetime.now(UTC).isoformat(),
                "task_workers": min(task_workers, len(pending)),
                "api_concurrency": api_concurrency,
                "max_new_tasks": max_new_tasks,
                "pending_tasks_at_start": sum(instance_id not in completed for instance_id in ids),
                "scheduled_tasks": len(pending),
            }, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

        # Each remote DesktopEnv owns a separate VM image and SSH protocol
        # process. The first worker uses the existing image; remaining workers
        # get preserved per-run copies created on Windows before any VM starts.
        vm_paths = []
        for worker_index in range(min(task_workers, len(pending))):
            vm_path = await asyncio.to_thread(
                env.request, "prepare_vm", args.path_to_vm, args.run_id, worker_index,
            )
            vm_paths.append(vm_path)

        from ..llm.transport import LiteLLMTransport

        semaphore = asyncio.Semaphore(api_concurrency)
        transport_original = LiteLLMTransport.complete

        async def gated_complete(self, *call_args, **call_kwargs):
            started = time.perf_counter()
            async with semaphore:
                wait_seconds = time.perf_counter() - started
                measurement = _API_GATE_WAIT.get()
                if measurement is None:
                    return await transport_original(self, *call_args, **call_kwargs)
                measurement["seconds"] += wait_seconds
                measurement["calls"] += 1
                messages = call_args[0] if call_args else call_kwargs.get("messages", [])
                images = [
                    part for message in messages
                    if isinstance(message.get("content"), list)
                    for part in message["content"]
                    if isinstance(part, dict) and part.get("type") in {"image_url", "image", "input_image"}
                ]
                label = f"[{measurement['instance_id']}] Model request {measurement['calls']}"
                print(f"{label} started; images={len(images)}; API wait={wait_seconds:.2f}s", flush=True)
                request_started = time.perf_counter()
                try:
                    reply = await transport_original(self, *call_args, **call_kwargs)
                except BaseException as exc:
                    print(f"{label} stopped: {type(exc).__name__} ({time.perf_counter() - request_started:.2f}s)",
                          flush=True)
                    raise
                usage = getattr(reply, "usage", {}) or {}
                print(f"{label} completed ({time.perf_counter() - request_started:.2f}s); "
                      f"input_tokens={usage.get('input_tokens')}; output_tokens={usage.get('output_tokens')}; "
                      f"cached_input_tokens={usage.get('cached_input_tokens')}; "
                      f"stop_reason={getattr(reply, 'stop_reason', None)}", flush=True)
                return reply

        LiteLLMTransport.complete = gated_complete

        queue: asyncio.Queue[str] = asyncio.Queue()
        for instance_id in pending:
            queue.put_nowait(instance_id)
        output_lock = asyncio.Lock()
        startup_errors = []
        provider_stop = asyncio.Event()
        provider_error_streak = 0

        async def persist(record: dict) -> None:
            async with output_lock:
                with args.output.open("a", encoding="utf-8", newline="\n") as output:
                    output.write(json.dumps(record, ensure_ascii=False) + "\n")
                    output.flush()
                    os.fsync(output.fileno())
                _write_summary(args)

        async def run_worker(worker_index: int, vm_path: str):
            nonlocal provider_error_streak
            worker_args = copy.copy(args)
            worker_args.path_to_vm = vm_path
            worker_env = env if worker_index == 0 else None

            async def start_vm():
                nonlocal worker_env
                for attempt in range(2):
                    started = time.monotonic()
                    try:
                        if worker_env is None:
                            worker_env = RemoteOSWorld(worker_args)
                            worker_envs.append(worker_env)
                        await asyncio.to_thread(worker_env.request, "start", vm_path, args.headless, guest_ram_size)
                        return time.monotonic() - started
                    except (OSError, RuntimeError) as exc:
                        logger.exception("OSWorld Worker %s VM startup attempt %s failed", worker_index, attempt + 1)
                        if worker_env is not None:
                            await asyncio.to_thread(worker_env.close)
                            worker_env = None
                        if attempt == 1:
                            startup_errors.append((worker_index, exc))
                        else:
                            await asyncio.sleep(3)
                return None

            boot_seconds = await start_vm()
            if boot_seconds is None:
                return

            reconnects = 0
            boot_pending = True
            while not provider_stop.is_set():
                try:
                    instance_id = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                task_started_at_utc = datetime.now(UTC).isoformat()
                task_started = time.monotonic()
                print(f"{instance_id}: Worker {worker_index} loading Windows task and resetting its VM", flush=True)
                load_started = time.monotonic()
                task_load_seconds = 0.0
                try:
                    task = await asyncio.to_thread(worker_env.request, "load", instance_id)
                    task_load_seconds = time.monotonic() - load_started
                except (RuntimeError, TimeoutError) as exc:
                    task_load_seconds = time.monotonic() - load_started
                    record = {"instance_id": instance_id, "score": None, "resolved": None,
                              "method": args.method, "ablation": args.ablation, "infrastructure_error": True,
                              "failure_stage": "environment", "error": str(exc),
                              "task_worker": worker_index, "api_concurrency": api_concurrency}
                else:
                    measurement = {"seconds": 0.0, "calls": 0, "instance_id": instance_id}
                    token = _API_GATE_WAIT.set(measurement)
                    try:
                        record = await run_task(worker_env, task, instance_id, args)
                    finally:
                        _API_GATE_WAIT.reset(token)
                    if record.get("official_scoring_error"):
                        record = await retry_remote_official_grading(worker_env, record)
                    record.update(task_worker=worker_index, api_concurrency=api_concurrency,
                                  api_gate_wait_seconds=round(measurement["seconds"], 3))
                record["task_started_at_utc"] = task_started_at_utc
                record["task_finished_at_utc"] = datetime.now(UTC).isoformat()
                record["worker_elapsed_seconds"] = round(time.monotonic() - task_started, 3)
                record["task_load_seconds"] = round(task_load_seconds, 3)
                record["worker_boot_seconds"] = round(boot_seconds, 3) if boot_pending else 0.0
                boot_pending = False
                await persist(record)
                print_task_result(record)
                if getattr(args, "fail_fast", False) and not has_official_grade(record):
                    raise RuntimeError(
                        f"OSWorld {instance_id} has no valid official grade; inspect the saved result before resuming"
                    )
                if record.get("failure_stage") == "model_provider":
                    provider_error_streak += 1
                    if provider_error_streak >= 3 or re.search(
                        r"returned HTTP (401|402|403|404|429)\b", record["error"],
                    ):
                        provider_stop.set()
                        break
                elif has_official_grade(record):
                    provider_error_streak = 0
                if worker_env.broken and not queue.empty():
                    reconnects += 1
                    if reconnects > 2:
                        startup_errors.append((worker_index, RuntimeError("OSWorld SSH reconnect limit exceeded")))
                        break
                    await asyncio.to_thread(worker_env.close)
                    worker_env = None
                    boot_seconds = await start_vm()
                    if boot_seconds is None:
                        return
                    boot_pending = True
            await asyncio.to_thread(worker_env.close)

        worker_results = await asyncio.gather(
            *(run_worker(index, vm_path) for index, vm_path in enumerate(vm_paths)),
            return_exceptions=True,
        )
        worker_failures = [result for result in worker_results if isinstance(result, BaseException)]
        if worker_failures:
            raise RuntimeError(
                f"OSWorld Worker failure(s): {', '.join(type(exc).__name__ for exc in worker_failures)}"
            ) from worker_failures[0]
        if provider_stop.is_set():
            raise RuntimeError("OSWorld model provider rejected a request. See the task record before resuming.")
        if startup_errors:
            logger.error("OSWorld Worker startup/reconnect failures: %s", startup_errors)
        if not queue.empty():
            raise RuntimeError(f"OSWorld left {queue.qsize()} task(s) unclaimed; resume this fixed Run ID")
    finally:
        if transport_original is not None:
            LiteLLMTransport.complete = transport_original
        for worker_env in worker_envs:
            await asyncio.to_thread(worker_env.close)
        await asyncio.to_thread(env.close)


async def run_remote(args: argparse.Namespace) -> None:
    await _run_with_lock(args, _run_remote_locked)


def repair_results_tail(path: Path) -> None:
    """Recover an interrupted append without changing completed JSONL rows."""
    if not path.is_file() or not path.stat().st_size:
        return
    with path.open("r+b") as stream:
        end = stream.seek(0, os.SEEK_END)
        position = end
        while position:
            start = max(0, position - 65536)
            stream.seek(start)
            block = stream.read(position - start)
            newline = block.rfind(b"\n")
            if newline >= 0:
                position = start + newline + 1
                break
            position = start
        if position == end:
            return
        stream.seek(position)
        tail = stream.read()
        try:
            value = json.loads(tail)
            if not isinstance(value, dict) or "instance_id" not in value:
                raise ValueError("Expected an OSWorld attempt record")
        except ValueError:
            backup = path.with_name(f"{path.name}.interrupted-{time.time_ns()}")
            with backup.open("xb") as saved:
                saved.write(tail)
                saved.flush()
                os.fsync(saved.fileno())
            stream.truncate(position)
            logger.warning("Preserved interrupted OSWorld append at %s", backup)
        else:
            stream.write(b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def contains_provider_failure(value: Any) -> bool:
    if isinstance(value, dict):
        if value.get("provider_error"):
            return True
        return any(contains_provider_failure(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_provider_failure(item) for item in value)
    if isinstance(value, str):
        return bool(re.search(
            r"Model provider\s+(?:returned HTTP (?:\d{3}|unknown)|request timed out|network error)",
            value,
            re.IGNORECASE,
        ))
    return False


def has_official_grade(row: dict) -> bool:
    score = row.get("score")
    return (
        isinstance(score, (int, float))
        and not isinstance(score, bool)
        and math.isfinite(score)
        and 0 <= score <= 1
        and not row.get("infrastructure_error")
        and not row.get("official_scoring_error")
        and row.get("failure_stage") != "model_provider"
        and not contains_provider_failure(row)
    )


def _write_summary(args: argparse.Namespace) -> None:
    config_path = args.output.parent / "run_config.json"
    if not config_path.is_file():
        return
    summary_path = args.output.parent / "summary.json"
    ids = json.loads(config_path.read_text(encoding="utf-8"))["instance_ids"]
    rows = {}
    if args.output.is_file():
        for row in load_records(args.output):
            previous = rows.get(row["instance_id"])
            if previous is None or has_official_grade(row) or not has_official_grade(previous):
                rows[row["instance_id"]] = row
    records = [rows[instance_id] for instance_id in ids if instance_id in rows]
    graded = [r for r in records if has_official_grade(r)]
    graded_ids = {r["instance_id"] for r in graded}
    summary = compact_summary(summarize(records))
    resolved = sum(r["score"] == 1.0 for r in graded)
    suite_complete = bool(ids) and len(graded) == len(ids) and (args.suite != "offline50" or len(ids) == 50)
    total_score = sum(r["score"] for r in graded) / len(ids) if suite_complete else None
    summary.update(release=RELEASE, method=args.method, ablation=args.ablation, scheduled_tasks=len(ids),
                   attempted_tasks=len(records), graded_tasks=len(graded), suite_complete=suite_complete,
                   official_grade_coverage=len(graded) / len(ids) if ids else None,
                   completion_status=("complete" if suite_complete else
                                      "batch_incomplete" if getattr(args, "max_new_tasks", None) else "incomplete"),
                   ungraded_tasks=len(ids) - len(graded),
                   pending_ids=[instance_id for instance_id in ids if instance_id not in graded_ids],
                   unattempted_ids=[instance_id for instance_id in ids if instance_id not in rows],
                   provider_error_tasks=sum(
                       r.get("failure_stage") == "model_provider" or contains_provider_failure(r)
                       for r in records
                   ),
                   resolved_tasks=resolved, score_over_all_tasks=total_score, partial_score=total_score,
                   mean_score=sum(r["score"] for r in graded) / len(graded) if graded else None,
                   binary_success_rate=resolved / len(ids) if suite_complete else None,
                   provider_name=args.provider_name, tool_profile="gui-only", suite=args.suite or "custom")
    temporary = summary_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(summary_path)


class OSWorld2Adapter:
    name = "osworld2"
    output_filename = "results.jsonl"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--osworld-root", type=Path)
        parser.add_argument("--ssh-host", help="Windows SSH host, or 'local' to run the Worker on this Windows host")
        parser.add_argument("--ssh-python", help="Existing Windows Python executable")
        parser.add_argument("--ssh-root", help="Existing Windows OSWorld-V2 checkout")
        parser.add_argument("--resume", action="store_true", help="Resume a Windows Worker run, skipping tasks with valid official scores")
        parser.add_argument("--tasks", type=Path, help="V2 task index JSON (custom subset)")
        parser.add_argument("--suite", choices=["full", "offline82", "offline50"], help="Official full 108, offline 82, or fixed offline 50 tasks")
        parser.add_argument("--check", "--prefetch-only", dest="prefetch_only", action="store_true",
                            help="Verify release and task hashes, and in Worker mode check Docker, without starting a VM")
        parser.add_argument("--probe-vm", action="store_true", help="With --check, reset one real VM and verify screenshot")
        parser.add_argument("--probe-wait-seconds", type=int, default=0,
                            help="Wait after VM readiness before saving a diagnostic screenshot")
        parser.add_argument("--provider-name", choices=["vmware", "docker", "aws"])
        parser.add_argument("--path-to-vm")
        parser.add_argument("--snapshot-name", default="init_state")
        parser.add_argument("--region", default="us-east-1")
        parser.add_argument("--instance-type", default="t3.large")
        parser.add_argument("--volume-size", type=int, default=64)
        parser.add_argument("--headless", action="store_true")
        parser.add_argument("--max-actions", type=int, default=500,
                            help="Maximum GUI actions per task phase")
        parser.add_argument("--context-window", type=int, default=CONTEXT_WINDOW,
                            help="Override the detected model context window equally for both methods")
        parser.add_argument("--agent-timeout-seconds", type=float, default=DEFAULT_AGENT_TIMEOUT,
                            help="Maximum combined Agent wall time per task, shared by both methods")
        parser.add_argument("--vm-setup-timeout-seconds", type=int, default=DEFAULT_SETUP_TIMEOUT,
                            help="Maximum time for one Windows Worker reset or phase setup RPC")
        parser.add_argument("--guest-ram-size", choices=["2G", "3G", "4G"], default="4G",
                            help="RAM assigned to each official OSWorld VM")
        parser.add_argument("--task-workers", type=int, default=1,
                            help="Independent Windows VM task Workers; API request concurrency is separate")
        parser.add_argument("--api-concurrency", type=int, default=1,
                            help="Maximum concurrent provider requests across OSWorld Workers")
        parser.add_argument("--max-new-tasks", type=int,
                            help="Run at most this many missing tasks in this invocation")
        parser.add_argument("--fail-fast", action="store_true",
                            help="Stop a single Windows Worker after the first task without a valid official grade")
        parser.add_argument("--trace", action="store_true")

    def run(self, args: argparse.Namespace) -> None:
        if args.provider_name is None:
            args.provider_name = "vmware" if not args.ssh_host and platform.system() == "Darwin" else "docker"
        if not args.ssh_host and (not args.osworld_root or args.resume):
            raise ValueError("Local OSWorld requires --osworld-root and does not support --resume")
        if args.ssh_host == "local":
            safe_paths = (str(Path(args.ssh_root).resolve()).replace("\\", "/"),
                          str(Path(__file__).resolve().parents[4]).replace("\\", "/"))
            count = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
            for index, directory in enumerate(safe_paths, start=count):
                os.environ[f"GIT_CONFIG_KEY_{index}"] = "safe.directory"
                os.environ[f"GIT_CONFIG_VALUE_{index}"] = directory
            os.environ["GIT_CONFIG_COUNT"] = str(count + len(safe_paths))
        execute = run_remote if args.ssh_host else run
        if getattr(args, "fail_fast", False) and (not args.ssh_host or args.task_workers != 1):
            raise ValueError("--fail-fast requires exactly one Windows Worker")
        if args.max_actions < 1:
            raise ValueError("--max-actions must be positive")
        if args.context_window is not None and args.context_window < OUTPUT_TOKENS * 4:
            raise ValueError("--context-window must be at least four times the output reserve")
        if not 0 < args.agent_timeout_seconds <= 86400:
            raise ValueError("--agent-timeout-seconds must be positive and at most 86400")
        if args.vm_setup_timeout_seconds < 1:
            raise ValueError("--vm-setup-timeout-seconds must be positive")
        if args.probe_wait_seconds < 0:
            raise ValueError("--probe-wait-seconds cannot be negative")
        if args.probe_vm and not args.prefetch_only:
            raise ValueError("--probe-vm must be used with --check")
        if args.suite and (args.tasks or args.instance_id or args.limit is not None):
            raise ValueError("--suite cannot be combined with other selection arguments")
        if args.prefetch_only:
            asyncio.run(execute(args))
            return
        if Settings().provider not in {"openai", "anthropic", "deepseek"}:
            raise ValueError("OSWorld requires a screenshot-capable model adapter: openai, anthropic, or deepseek")
        handler = logging.FileHandler(args.output.parent / "osworld.log", encoding="utf-8")
        logging.getLogger().addHandler(handler)
        try:
            asyncio.run(execute(args))
            if args.suite == "offline50":
                summary = json.loads((args.output.parent / "summary.json").read_text(encoding="utf-8"))
                if not summary["suite_complete"]:
                    message = f"Offline50 incomplete: {summary['graded_tasks']}/50 official grades"
                    if args.max_new_tasks is None:
                        raise RuntimeError(message)
                    print(f"Batch ended. {message}", flush=True)
        finally:
            logging.getLogger().removeHandler(handler)
            handler.close()


def main() -> None:
    adapter_main(OSWorld2Adapter())


if __name__ == "__main__":
    main()
