"""Run the production Application on the host, with offline SWE-bench tools."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
import time
import uuid
from dataclasses import replace
from pathlib import Path

from ..api.settings import ExecutionSettings
from ..application import Application
from ..application.secrets import SecretStore
from ..config import Settings
from ..harness.security.docker import DockerEnvironment
from ..harness.tools import ToolDispatcher
from ..harness.tools.builtin import ShellCommandError
from ..llm.transport import LiteLLMTransport
from .docker_tools import DockerTaskTools
from .metrics import execute_task
from .react import execute_react
from .tool_setup import provision_pi_tools, provision_ripgrep


class EvaluationSecrets(SecretStore):
    """Never read or write the desktop credential store."""

    def __init__(self, settings: Settings):
        super().__init__(settings.data_dir / "settings")
        self.settings = settings

    def get(self, provider: str, **kwargs) -> str:
        return self.settings.api_key if provider == self.settings.provider else ""

    def permission_signing_key(self) -> None:
        return None

    def set(self, provider: str, secret: str, **kwargs) -> None:
        raise PermissionError("Evaluation credentials are read-only")


class DockerApplication(Application):
    """Replace the tool boundary only; reuse the real Runtime and Run lifecycle."""

    def __init__(self, settings: Settings, tools: DockerTaskTools):
        super().__init__(settings, secret_store=EvaluationSecrets(settings))
        self.task_tools = tools

    async def _prepare_run_tools(self, run, workspace, workspace_identity, recovery_state, resources):
        if recovery_state is not None:
            raise RuntimeError("Disposable benchmark environments cannot resume")
        return ToolDispatcher(self.task_tools, self.tool_executions.begin, self.tool_executions.finish)


def task_settings(root: Path, ablation: str = "full") -> Settings:
    base = Settings()
    return replace(
        base, ablation=ablation, data_dir=root / "data", workspace_dir=root / "workspace",
        user_skills_dir=root / "skills", computer_enabled=False, benchmark_container=False,
        max_steps=int(os.getenv("NOVERIN_MAX_STEPS", "50")),
        run_warning_model_calls=int(os.getenv("NOVERIN_RUN_WARNING_MODEL_CALLS", "48")),
        run_finalization_model_calls=int(os.getenv("NOVERIN_RUN_FINALIZATION_MODEL_CALLS", "56")),
        run_hard_model_calls=int(os.getenv("NOVERIN_RUN_HARD_MODEL_CALLS", "64")),
    )


async def prepare_task(environment: DockerEnvironment, base_commit: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{40}", base_commit):
        raise ValueError("Invalid base commit")
    # Reset to the requested source tree, then discard all old Git objects/refs,
    # so the agent cannot inspect a later repair in repository history.
    # Keep ignored build products installed by the trusted official image.
    script = f"""
set -euo pipefail
test "$(git rev-parse --show-toplevel)" = "$(pwd -P)"
git cat-file -e {base_commit}^{{commit}}
tree=$(git rev-parse {base_commit}^{{tree}})
git reset --hard {base_commit} >&2
git clean -ffd >&2

# Import only the original tree and its reachable blobs, not commits or refs.
# Re-adding files from disk can omit tracked-but-ignored files or change modes.
fresh=$(mktemp -d)
trap 'rm -rf "$fresh"' EXIT
git init -q "$fresh"
printf '%s\\n' "$tree" | git pack-objects --stdout --revs | git --git-dir="$fresh/.git" unpack-objects -q
baseline=$(git --git-dir="$fresh/.git" -c user.name=Noverin -c user.email=eval@noverin.invalid commit-tree "$tree" -m 'Task baseline')
git --git-dir="$fresh/.git" update-ref HEAD "$baseline"
rm -rf .git
mv "$fresh/.git" .git
rm -f /eval.sh /patch.diff /test.patch /test_patch.diff /gold.patch /gold_patch.diff
git reset --mixed "$baseline" >&2
git clean -ffd >&2
if [ "$(git rev-parse HEAD^{{tree}})" != "$tree" ]; then
    echo 'Baseline tree mismatch' >&2
    exit 1
fi
if ! git diff --quiet HEAD --; then
    echo 'Baseline working tree differs from the original tracked files' >&2
    git status --short >&2
    exit 1
fi
git rev-parse HEAD
"""
    baseline = (await environment.checked(script, timeout=180, activate=False)).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", baseline):
        raise RuntimeError("Could not establish a clean task baseline")
    # Check that the task interpreter can actually be started before involving the model.
    await environment.checked("python --version", timeout=30)
    return baseline


async def collect_patch(environment: DockerEnvironment, baseline: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", baseline):
        raise ValueError("Invalid task baseline")
    patch = await environment.checked(
        f"git add -N --all && git diff --no-ext-diff --no-textconv --binary {baseline} -- .",
        timeout=60, limit=8_000_000, activate=False,
    )
    if patch.startswith("[Output truncated]"):
        raise RuntimeError("Task patch exceeds 8 MB")
    return patch


def progress(message: str) -> None:
    print("NOVERIN_PROGRESS=" + message, file=sys.stderr, flush=True)


def install_api_gate(payload: dict):
    """Install the evaluation request gate only when the host configured it."""
    directory = payload.get("api_gate_directory")
    if not directory:
        return None, None
    from .api_gate import ProcessSharedApiGate

    gate = ProcessSharedApiGate(directory, int(payload.get("api_concurrency", 1)))
    original = LiteLLMTransport.complete

    async def gated_complete(self, *args, **kwargs):
        async with gate.request_slot():
            return await original(self, *args, **kwargs)

    LiteLLMTransport.complete = gated_complete
    return gate, original


async def prepare_environment(environment: DockerEnvironment, base_commit: str) -> tuple[str, dict]:
    timings = {}
    start = time.monotonic()
    progress("Docker startup")
    environment.start()
    timings["docker_start_seconds"] = round(time.monotonic() - start, 3)
    start = time.monotonic()
    progress(f"Docker ready ({timings['docker_start_seconds']:.1f}s); tool provisioning")
    provision_ripgrep(environment)
    provision_pi_tools(environment)
    await environment.checked('/usr/local/bin/rg --version', timeout=30, activate=False)
    timings["tool_provision_seconds"] = round(time.monotonic() - start, 3)
    progress(f"Tools ready ({timings['tool_provision_seconds']:.1f}s); Git baseline")
    start = time.monotonic()
    baseline = await prepare_task(environment, base_commit)
    probe = "import sys; sys.exit(sys.version_info < (3, 10))"
    compatible = await environment.execute(f"python -c '{probe}'", timeout=30)
    tool_python = "python" if compatible.returncode == 0 else "/usr/bin/python3"
    timings["tool_python"] = tool_python
    try:
        await DockerTaskTools(environment, tool_python=tool_python).execute("preflight", "ls", {}, "pi-check", mode="normal")
    except ShellCommandError as exc:
        raise RuntimeError(f"Pi tools preflight failed: {exc.payload[-4000:]}") from exc
    timings["git_prepare_seconds"] = round(time.monotonic() - start, 3)
    progress(f"Git ready ({timings['git_prepare_seconds']:.1f}s); environment ready")
    return baseline, timings


async def run(payload: dict) -> dict:
    row = payload["row"]
    environment = DockerEnvironment(payload["container_name"], row["image"])
    started = time.monotonic()
    try:
        baseline, timings = await prepare_environment(environment, row["base_commit"])
        prepared = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="noverin-swebench-") as directory:
            method = payload.get("method", "noverin")
            ablation = payload.get("ablation", "full")
            settings = task_settings(Path(directory), ablation)
            tools = DockerTaskTools(
                environment, optimized=method == "noverin" and ablation not in {"no-tools", "no-code-mode"},
                tool_python=timings["tool_python"],
            )
            instruction = str(row["problem_statement"]) + (
                "\n\nThe task repository is /testbed in an offline Docker container. "
                "All provided coding tools operate there. The project's prepared dependencies "
                "are available. Fix the issue and verify with the existing tests. "
                "Do not try to fetch external code or benchmark answers."
            )
            progress("Agent execution")
            if method == "react":
                initialized = time.monotonic()
                metrics, trace = await execute_react(settings, tools, row["instance_id"], instruction)
            elif method == "noverin":
                app = DockerApplication(settings, tools)
                await app.start()
                initialized = time.monotonic()
                try:
                    if payload.get("context_window") is not None:
                        await app.setting_service.update(ExecutionSettings(context_window=payload["context_window"]))
                    metrics, trace = await execute_task(app, row["instance_id"], instruction)
                finally:
                    await app.close()
            else:
                raise ValueError(f"Unknown evaluation method: {method}")
            if environment.invalid:
                metrics["infrastructure_error"] = True
                metrics["error"] = "Container command outcome uncertain; patch discarded"
                metrics["status"] = "failed"
                patch = ""
            else:
                progress("Patch extraction")
                try:
                    patch = await collect_patch(environment, baseline)
                except Exception as exc:
                    metrics.update(status="failed", infrastructure_error=True,
                                   error=f"Patch extraction failed: {type(exc).__name__}: {exc}")
                    patch = ""
            metrics.update(
                **timings, ablation=ablation, environment_prepare_seconds=round(prepared - started, 3),
                app_start_seconds=round(initialized - prepared, 3),
                task_image=row["image"], task_network="none",
            )
            prediction = {"instance_id": row["instance_id"], "model_patch": patch,
                          "model_name_or_path": f"{'ReAct' if method == 'react' else 'Noverin'}/{settings.model}"}
            return {"prediction": prediction, "metrics": metrics,
                    "trace": trace if payload.get("export_trace") else None}
    finally:
        # The host runner owns removal and always attempts it after consuming
        # this worker's result marker. Repeating `docker rm` over SSH here adds
        # a second remote round trip and can turn a completed task into a lost
        # result if the cleanup response times out.
        progress("Container cleanup delegated to host runner")


async def check_environment(instance_id: str, command: str) -> None:
    from .swebench import SWEBenchAdapter

    row = SWEBenchAdapter().load_rows({instance_id}, None)[0]
    env = DockerEnvironment("noverin-eval-" + uuid.uuid4().hex, row["image"])
    try:
        baseline, _ = await prepare_environment(env, row["base_commit"])
        print(f"Image: {row['image']} | Network: none | Baseline: {baseline}", flush=True)
        print(await env.checked(command, timeout=120), flush=True)
    finally:
        env.close()


def main() -> None:
    if len(sys.argv) > 1:
        parser = argparse.ArgumentParser(description="Check the offline task environment without calling an LLM")
        parser.add_argument("--check", required=True, metavar="INSTANCE_ID")
        parser.add_argument("--command", default="python --version && git status --short")
        args = parser.parse_args()
        asyncio.run(check_environment(args.check, args.command))
        return
    payload = json.load(sys.stdin)
    if payload.get("benchmark") != "swebench":
        raise ValueError("SWE-bench worker received a different benchmark")
    gate, original = install_api_gate(payload)
    try:
        result = asyncio.run(run(payload))
    finally:
        if original is not None:
            LiteLLMTransport.complete = original
    if gate is not None:
        result["metrics"]["api_gate_concurrency"] = gate.concurrency
        result["metrics"]["api_gate_wait_seconds"] = round(gate.total_wait_seconds, 3)
    print("NOVERIN_BENCH_RESULT=" + json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
