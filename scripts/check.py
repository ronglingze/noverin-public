"""Local and CI checks. No automatic installs or real benchmark runs."""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUICK_TESTS = (
    "test_run_lifecycle.py::test_recovery_reconciles_file_write_when_journal_finish_was_lost",
    "test_run_lifecycle.py::test_recovery_retries_file_write_when_preimage_is_unchanged",
    "test_module_layout.py",
    "test_context_budget.py",
    "test_background_compaction.py",
    "test_memory_learning.py",
    "test_memory_recall.py",
    "test_failure_guidance.py",
    "test_badcases.py",
    "test_prompt_rsi.py",
    "test_evolution.py",
    "test_evolution_content.py",
    "test_evolution_rollout.py",
    "test_evolution_publish.py",
    "test_code_mode.py",
    "test_mcp_runtime.py",
    "test_tool_dispatcher.py",
    "test_tool_layout.py",
    "test_tool_search.py",
    "test_model_gateway.py",
    "test_provider_adapters.py",
    "test_project_context_boundaries.py",
    "test_rpc_contracts.py",
    "test_secrets.py",
)
ENV = {**os.environ, "PYTHONNOUSERSITE": "1", "PYTHONUTF8": "1"}


def run(*args: str, data: bytes | None = None) -> None:
    print("+", " ".join(args), flush=True)
    subprocess.run(args, cwd=ROOT, env=ENV, input=data, check=True)


def python(*args: str, data: bytes | None = None) -> None:
    run(sys.executable, "-s", *args, data=data)


def commit() -> None:
    run("git", "diff", "--cached", "--check")
    staged = subprocess.check_output(
        ["git", "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR", "--", "*.py"],
        cwd=ROOT,
    )
    for raw in staged.split(b"\0"):
        if not raw:
            continue
        path = os.fsdecode(raw)
        content = subprocess.check_output(["git", "show", f":{path}"], cwd=ROOT)
        # Check the staged version, not an unstaged edit of the same file.
        python("-m", "ruff", "check", "--config", "backend/pyproject.toml",
               "--stdin-filename", path, "-", data=content)


def backend(full: bool) -> None:
    python("-m", "pip", "check")
    python("-m", "ruff", "check", "backend/src", "backend/tests", "scripts")
    tests = ["backend/tests"] if full else [f"backend/tests/{name}" for name in QUICK_TESTS]
    python("-m", "pytest", "-q", "-rs", *tests)
    python("scripts/export_rpc.py", "--check")
    if full:
        python("-m", "mypy", "--config-file", "backend/pyproject.toml")
        for module in ("noverin.benchmark", "noverin.evals.score", "noverin.evals.report"):
            python("-m", module, "--help")
        for benchmark in ("swebench", "osworld2", "micro"):
            python("-m", "noverin.benchmark", benchmark, "--help")


def frontend() -> None:
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if npm is None:
        raise SystemExit("npm not found; install Node.js first")
    run(npm, "--prefix", "frontend", "test")
    run(npm, "--prefix", "frontend", "run", "build")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=("commit", "quick", "full", "frontend"))
    profile = parser.parse_args().profile
    if profile == "commit":
        commit()
    elif profile == "frontend":
        frontend()
    else:
        backend(full=profile == "full")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode) from exc
