"""Disposable, offline Docker task environment. No host mounts or credentials."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass

from .sandbox import run_process


@dataclass(frozen=True)
class CommandResult:
    stdout: str
    stderr: str
    returncode: int


class DockerEnvironment:
    def __init__(self, name: str, image: str, workspace: str = "/testbed"):
        if not re.fullmatch(r"noverin-eval-[a-f0-9]{32}", name):
            raise ValueError("Invalid evaluation container name")
        if not image or image.startswith("-") or any(c.isspace() for c in image):
            raise ValueError("Invalid task image")
        self.name, self.image, self.workspace = name, image, workspace
        self.invalid = False

    def start_command(self) -> list[str]:
        return ["docker", "run", "--detach", "--rm", "--name", self.name,
                "--platform", "linux/amd64", "--pull", "never", "--network", "none",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--pids-limit", "512", "--user", "0:0", "--entrypoint", "/bin/bash",
                self.image, "-c", "exec sleep infinity"]

    def start(self) -> None:
        # Pull on the trusted host, never from the task container.
        cached = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", self.image],
            capture_output=True, text=True, check=False, timeout=30,
        )
        if cached.returncode or cached.stdout.strip() != "linux/amd64":
            subprocess.run(["docker", "pull", "--platform", "linux/amd64", self.image],
                           check=True, timeout=1800)
        subprocess.run(self.start_command(), check=True, capture_output=True, timeout=60)
        # Reject image-declared volumes, since they can persist across runs.
        mounts = subprocess.run(
            ["docker", "inspect", "--format", "{{.HostConfig.NetworkMode}} {{len .Mounts}} {{.HostConfig.Privileged}}", self.name],
            capture_output=True, text=True, check=True, timeout=30,
        )
        if mounts.stdout.strip() != "none 0 false":
            raise RuntimeError("Task container must be offline, unprivileged and have no mounts")

    def command(self, script: str, *, activate: bool = True) -> list[str]:
        prefix = (
            'if [ -f /opt/miniconda3/etc/profile.d/conda.sh ]; then '
            'source /opt/miniconda3/etc/profile.d/conda.sh && conda activate testbed || exit 1; '
            'elif [ -f /opt/conda/etc/profile.d/conda.sh ]; then '
            'source /opt/conda/etc/profile.d/conda.sh && conda activate testbed || exit 1; '
            'elif command -v conda >/dev/null 2>&1; then '
            'eval "$(conda shell.bash hook)" && conda activate testbed || exit 1; fi\n'
        ) if activate else ""
        return ["docker", "exec", "-i", "--workdir", self.workspace, self.name,
                "/bin/bash", "-c", prefix + script]

    async def execute(self, script: str, *, stdin: str = "", timeout: float = 120,
                      limit: int = 40_000, activate: bool = True) -> CommandResult:
        if self.invalid:
            raise RuntimeError("Task container outcome is uncertain; no further tools allowed")
        try:
            result = await run_process(
                self.command(script, activate=activate), stdin=stdin,
                timeout=timeout, limit=limit, mark_truncated=True,
            )
        except BaseException:
            # Killing docker exec alone cannot confirm the remote process stopped.
            self.invalid = True
            raise
        return CommandResult(result.stdout, result.stderr, result.returncode)

    async def checked(self, script: str, **kwargs) -> str:
        result = await self.execute(script, **kwargs)
        if result.returncode:
            raise RuntimeError(f"Container command failed ({result.returncode}): {result.stderr[-2000:]}")
        return result.stdout

    def close(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name],
                       capture_output=True, timeout=30, check=False)
