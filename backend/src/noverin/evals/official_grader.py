"""Run the upstream scorer unchanged, selecting the same SSH transport as Docker CLI."""
from __future__ import annotations

import os
import re
import runpy
import subprocess
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

UPSTREAM_GRADER = "swebench.harness.run_evaluation"

# SWE-bench writes patch.diff and eval.sh on the scorer before copying them into Linux.
LF_WRITE_TEXT = (
    "import pathlib;write=pathlib.Path.write_text;"
    "pathlib.Path.write_text=lambda self,data,encoding=None,errors=None,newline=None:"
    "write(self,data,encoding,errors,newline if newline is not None else chr(10))"
)


def stream_grader(command: list[str], log, *, cwd: Path | None = None) -> None:
    with subprocess.Popen(command, cwd=cwd, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace", bufsize=1) as process:
        assert process.stdout is not None
        for line in process.stdout:
            log.write(line)
            log.flush()
            print(line, end="", flush=True)
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, command)


def remote_docker() -> bool:
    return os.environ.get("DOCKER_HOST", "").startswith("ssh://")


def check_remote_sdk() -> None:
    if not remote_docker():
        return
    if os.environ.get("NOVERIN_WINDOWS_GRADER_PYTHON"):
        native_windows_grader()
        return
    try:
        import docker
        import paramiko  # noqa: F401
    except ImportError as exc:
        raise ValueError("Remote official grading requires: python -m pip install 'docker[ssh]>=7,<8'") from exc
    try:
        client = docker.from_env(use_ssh_client=True, timeout=30)
        try:
            if not client.ping():
                raise RuntimeError("Docker ping returned false")
        finally:
            client.close()
    except Exception as exc:
        raise ValueError(f"Remote Docker SDK preflight failed: {exc}") from exc


def native_windows_grader() -> tuple[str, PureWindowsPath, str, str]:
    host = os.environ.get("DOCKER_HOST", "").removeprefix("ssh://")
    python = os.environ["NOVERIN_WINDOWS_GRADER_PYTHON"]
    root = os.environ.get("NOVERIN_WINDOWS_GRADER_ROOT", "")
    deps = os.environ.get("NOVERIN_WINDOWS_GRADER_DEPS", "")
    if not remote_docker() or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", host):
        raise ValueError("Windows grading requires an SSH Docker host alias")
    for path in [python, root, *([deps] if deps else [])]:
        if not re.fullmatch(r"[A-Za-z]:[\\/][\w .\\/-]+", path):
            raise ValueError("Expected an absolute Windows grading path")
    return host, PureWindowsPath(root), str(PureWindowsPath(python)), deps


def windows_grade(command: list[str], predictions: Path, official: Path, run_id: str, log) -> None:
    host, root, python, deps = native_windows_grader()
    work = root / run_id
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", host]
    subprocess.run([*ssh, f'mkdir "{work}"'], check=True, timeout=30)
    remote = f"{host}:{work.as_posix()}"
    subprocess.run(["scp", "-B", str(predictions), remote + "/predictions.jsonl"], check=True, timeout=60)
    arguments = command[3:]
    arguments[arguments.index("--predictions_path") + 1] = "predictions.jsonl"
    if any(not re.fullmatch(r"[\w./-]+", argument, re.ASCII) for argument in arguments):
        raise ValueError("Unsafe Windows grader argument")
    setup = f'cd /d "{work}" && set "DOCKER_HOST=npipe:////./pipe/dockerDesktopLinuxEngine"'
    if deps:
        setup += f' && set "PYTHONPATH={deps}"'
    launcher = f"{LF_WRITE_TEXT};import runpy;runpy.run_module('{UPSTREAM_GRADER}',run_name='__main__')"
    invocation = f'{setup} && "{python}" -X utf8 -u -c "{launcher}" ' + " ".join(arguments)
    stream_grader([*ssh, invocation], log)
    # The upstream report is a single root-level JSON. Recursively copying the
    # per-instance logs over Windows OpenSSH is slow and can time out after the
    # grader has already finished; keep the authoritative score local without
    # making that unrelated log transfer fail the scoring run.
    listing = subprocess.run(
        [*ssh, f'cmd /c dir /b "{work}\\*.{run_id}.json"'],
        check=False, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    candidates = [line.strip() for line in listing.stdout.splitlines() if line.strip()]
    if listing.returncode or len(candidates) != 1 or not re.fullmatch(r"[A-Za-z0-9_.-]+", candidates[0]):
        raise RuntimeError(
            f"Expected one root-level official JSON for {run_id}; "
            f"listing exit={listing.returncode}, candidates={candidates!r}, stderr={listing.stderr.strip()}"
        )
    subprocess.run(["scp", "-B", f"{remote}/{candidates[0]}", str(official)], check=True, timeout=120)


@contextmanager
def linux_file_endings():
    original = Path.write_text
    try:
        if os.name == "nt":
            exec(LF_WRITE_TEXT, {})
        yield
    finally:
        Path.write_text = original


def main() -> None:
    if remote_docker():
        import docker

        original = docker.from_env

        def from_env(**kwargs):
            kwargs["use_ssh_client"] = True
            return original(**kwargs)

        # Scope this transport override to the dedicated grader process only.
        docker.from_env = from_env
    with linux_file_endings():
        runpy.run_module(UPSTREAM_GRADER, run_name="__main__")


if __name__ == "__main__":
    main()
