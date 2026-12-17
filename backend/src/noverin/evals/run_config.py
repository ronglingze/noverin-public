"""Record the experiment configuration without serializing credentials."""
from __future__ import annotations

import json
import hashlib
import os
import platform
import subprocess
from datetime import datetime, UTC
from pathlib import Path

from ..config import Settings, ablation_overrides


def harness_source_sha256() -> str:
    """Fingerprint runtime Harness/config code, excluding benchmark runners."""
    package = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted(package.rglob("*.py")):
        relative = path.relative_to(package)
        if relative.parts[0] == "evals":
            continue
        digest.update(relative.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def git_state() -> dict:
    def git(*args: str) -> str | None:
        try:
            return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL,
                                           timeout=10).strip()
        except (OSError, subprocess.SubprocessError):
            return None

    status = git("status", "--porcelain", "--untracked-files=no")
    return {"commit": git("rev-parse", "HEAD"),
            "tracked_dirty": bool(status) if status is not None else None,
            "harness_source_sha256": harness_source_sha256()}


def write_run_config(args, benchmark: str, ids: list[str], **extra) -> None:
    settings = Settings()
    keys = ("provider", "model", "context_strategy", "context_asynchronous",
            "context_background_percent", "context_compact_percent", "context_recent_tokens",
            "context_summary_tokens", "context_summary_output_tokens", "memory_enabled",
            "memory_retrieval", "memory_extraction", "memory_consolidation", "memory_skill_learning",
            "memory_top_k", "memory_tokens", "memory_embedding_model", "memory_review_mode",
            "memory_vector_candidates", "memory_min_similarity",
            "run_hard_tokens", "run_warning_tokens", "run_finalization_tokens")
    configured = {k: getattr(settings, k) for k in keys}
    configured.update(ablation_overrides(args.ablation))
    # Mirror the benchmark-specific runner limits, not the desktop defaults.
    defaults = {"max_steps": 50, "run_warning_model_calls": 48,
                "run_finalization_model_calls": 56, "run_hard_model_calls": 64}
    limits = {k: int(os.getenv("NOVERIN_" + k.upper(), str(v))) for k, v in defaults.items()}
    if benchmark == "micro":
        limits.update(max_steps=30, run_warning_model_calls=28,
                      run_finalization_model_calls=32, run_hard_model_calls=36)
        configured.update(memory_enabled=args.suite == "memory10" and args.ablation != "no-memory",
                          memory_skill_learning=False)
    elif benchmark == "osworld2":
        steps = args.max_actions * 2 + 8
        limits.update(max_steps=steps, run_warning_model_calls=steps,
                      run_finalization_model_calls=steps + 2, run_hard_model_calls=steps + 4)
    if args.method == "react":
        configured.update(context_strategy="none", context_asynchronous=False, memory_enabled=False,
                          memory_skill_learning=False)
    config = {
        "schema_version": 1, "benchmark": benchmark, "suite": getattr(args, "suite", None),
        "method": args.method, "ablation": args.ablation, "instance_ids": ids,
        "git": git_state(), "runner_settings": configured, "runner_limits": limits,
        "context_window_override": getattr(args, "context_window", None),
        "runner_platform": platform.system() + "/" + platform.machine(),
        "docker_mode": getattr(args, "docker_mode", None),
        "docker_context": getattr(args, "docker_context", None),
        "max_actions": getattr(args, "max_actions", None), "provider_name": getattr(args, "provider_name", None),
        "agent_timeout_seconds": getattr(args, "agent_timeout_seconds", None),
        "tokenizer_cache_dir": os.getenv("CUSTOM_TIKTOKEN_CACHE_DIR"),
        "timeout": getattr(args, "timeout", None), **extra,
    }
    if retries := getattr(args, "infra_retries", 0):
        config["infra_retries"] = retries
    if cache := getattr(args, "windows_tool_cache", None):
        config["windows_tool_cache"] = cache
    path = Path(args.output).parent / "run_config.json"
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not getattr(args, "resume", False):
            raise ValueError("Run configuration differs; choose a new run ID")
        requested_retries = config.get("infra_retries", 0)
        recorded_retries = existing.get("infra_retries", 0)
        # A recovery may raise only the bounded infrastructure retry ceiling for
        # the fixed formal SWE-bench Verified50 runs. Keep the original manifest
        # immutable and record the override in an adjacent append-only audit log.
        retry_recovery = (
            benchmark == "swebench"
            and getattr(args, "suite", None) == "verified50"
            and getattr(args, "method", None) in {"noverin", "react"}
            and isinstance(requested_retries, int)
            and isinstance(recorded_retries, int)
            and requested_retries >= recorded_retries
        )
        comparable = dict(config)
        recorded = dict(existing)
        if retry_recovery:
            comparable.pop("infra_retries", None)
            recorded.pop("infra_retries", None)
        if recorded != comparable:
            raise ValueError("Run configuration differs; choose a new run ID")
        if requested_retries > recorded_retries:
            audit_path = path.with_name("resume-overrides.jsonl")
            audit_rows = []
            if audit_path.exists():
                try:
                    audit_rows = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()
                                  if line.strip()]
                except (OSError, ValueError) as exc:
                    raise ValueError("Cannot safely resume with a malformed recovery audit") from exc
            max_audited = max(
                (row.get("infra_retries", 0) for row in audit_rows
                 if row.get("override") == "infra_retries" and isinstance(row.get("infra_retries"), int)),
                default=recorded_retries,
            )
            if requested_retries > max_audited:
                with audit_path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps({
                        "timestamp": datetime.now(UTC).isoformat(),
                        "override": "infra_retries",
                        "original_infra_retries": recorded_retries,
                        "infra_retries": requested_retries,
                    }) + "\n")
    else:
        if getattr(args, "resume", False) and Path(args.output).exists() and Path(args.output).stat().st_size:
            raise ValueError("Cannot safely resume a legacy run without run_config.json")
        path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
