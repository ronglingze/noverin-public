from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4


class SandboxError(RuntimeError):
    pass


class SandboxTimeout(SandboxError):
    """The launched process exceeded its time limit."""


async def _output_tail(stream: asyncio.StreamReader, limit: int = 40_000) -> tuple[bytes, bool]:
    output = bytearray()
    truncated = False
    while chunk := await stream.read(8192):
        output.extend(chunk)
        if len(output) > limit:
            truncated = True
            del output[:len(output) - limit]
    return bytes(output), truncated


def signal_process_group(process: asyncio.subprocess.Process, *, force: bool) -> None:
    try:
        if sys.platform != "win32":
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        elif process.returncode is None:
            process.kill() if force else process.terminate()
    except ProcessLookupError:
        pass


async def drain_process(process: asyncio.subprocess.Process, timeout: float) -> None:
    async with asyncio.timeout(timeout), asyncio.TaskGroup() as group:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                group.create_task(_output_tail(stream, limit=0))
        await process.wait()


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str


async def run_process(
    command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None,
    timeout: float = 120, limit: int = 40_000, stdin: str | None = None,
    mark_truncated: bool = False,
) -> ProcessResult:
    """Bounded subprocess I/O and cancellation; caller chooses the isolation boundary."""
    process = await asyncio.create_subprocess_exec(
        *command, cwd=cwd, env=env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=os.name != "nt",
    )

    async def send() -> None:
        assert process.stdin is not None and stdin is not None
        try:
            process.stdin.write(stdin.encode("utf-8"))
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    assert process.stdout is not None and process.stderr is not None
    try:
        async with asyncio.timeout(timeout), asyncio.TaskGroup() as group:
            out = group.create_task(_output_tail(process.stdout, limit))
            err = group.create_task(_output_tail(process.stderr, limit))
            if stdin is not None:
                group.create_task(send())
            await process.wait()
    except BaseException:
        signal_process_group(process, force=True)
        try:
            await drain_process(process, timeout=3)
        except TimeoutError:
            pass
        raise

    def decode(value: tuple[bytes, bool]) -> str:
        raw, truncated = value
        prefix = "[Output truncated]\n" if mark_truncated and truncated else ""
        return prefix + raw.decode("utf-8", errors="replace")

    assert process.returncode is not None
    return ProcessResult(process.returncode, decode(out.result()), decode(err.result()))


@dataclass(frozen=True)
class ProcessLaunch:
    command: list[str]
    cwd: Path
    env: dict[str, str]
    backend: str


class SandboxSupervisor:
    """统一校验子进程的工作目录、环境变量和隔离策略。"""

    SAFE_ENV = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "TERM",
        "USERPROFILE",
        "HOME",
    }

    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()

    def resolve(self, raw: str, *, must_exist: bool = False) -> Path:
        # resolve 会折叠 .. 和符号链接，再确认结果仍位于工作区内。
        candidate = (self.workspace / raw).resolve()
        try:
            candidate.relative_to(self.workspace)
        except ValueError as exc:
            raise SandboxError("Path escapes the workspace") from exc
        if must_exist and not candidate.exists():
            raise SandboxError(f"Path does not exist: {raw}")
        return candidate

    def clean_environment(self, additions: dict[str, Any] | None = None) -> dict[str, str]:
        # 子进程只继承启动必需变量和显式配置，避免把宿主机凭据带进去。
        env = {key: value for key, value in os.environ.items() if key.upper() in self.SAFE_ENV}
        for key, value in (additions or {}).items():
            name = str(key)
            if not name or "=" in name or "\x00" in name:
                raise SandboxError(f"Invalid environment variable name: {name!r}")
            env[name] = str(value)
        return env

    def prepare_launch(
        self,
        executable: str,
        args: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, Any] | None = None,
        filesystem: str = "workspace",
        network: str = "allowed",
        readable_roots: list[str] | None = None,
        writable_roots: list[str] | None = None,
        allowed_domains: list[str] | None = None,
        trusted_read_roots: tuple[Path, ...] = (),
    ) -> ProcessLaunch:
        """Shell 与 MCP 共用此入口；创建子进程前先确认隔离策略可执行。"""
        if filesystem not in {"host", "workspace", "readonly"} or network not in {"allowed", "denied"}:
            raise SandboxError("Unsupported sandbox policy; process was not started")
        if readable_roots or writable_roots or allowed_domains:
            raise SandboxError("Custom sandbox roots and domain allowlists are unavailable; process was not started")
        working = (cwd or self.workspace).resolve()
        try:
            working.relative_to(self.workspace)
        except ValueError as exc:
            raise SandboxError("Process cwd escapes the workspace") from exc
        command = [executable, *args]
        backend = "host"
        if filesystem != "host" or network != "allowed":
            # 宿主机不支持隔离时直接拒绝，不能悄悄退化为裸执行。
            if sys.platform != "darwin":
                raise SandboxError("Workspace sandbox is unavailable on this platform; process was not started")
            command = self._srt_prefix(filesystem, network, trusted_read_roots) + command
            backend = "sandbox-runtime-macos"
        return ProcessLaunch(command, working, self.clean_environment(env), backend)

    async def run(
        self,
        executable: str,
        args: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, Any] | None = None,
        timeout: float = 120,
        filesystem: str = "workspace",
        network: str = "allowed",
    ) -> ProcessResult:
        launch = self.prepare_launch(
            executable, args, cwd=cwd, env=env, filesystem=filesystem, network=network,
        )

        try:
            return await run_process(launch.command, cwd=launch.cwd, env=launch.env, timeout=timeout)
        except TimeoutError as exc:
            raise SandboxTimeout(f"Process timed out after {timeout:g}s") from exc

    def _srt_prefix(self, filesystem: str, network: str, trusted_read_roots: tuple[Path, ...]) -> list[str]:
        # The public srt CLI always introduces a network allowlist/proxy.
        # Use the pinned upstream macOS wrapper to preserve direct network
        # access when allowed, and no proxy sockets when denied.
        srt, node = shutil.which("srt"), shutil.which("node")
        if not srt or not node or not Path("/usr/bin/sandbox-exec").is_file():
            raise SandboxError("Install Node.js and @anthropic-ai/sandbox-runtime@0.0.83")
        package = Path(srt).resolve().parent.parent
        node_path = Path(node).resolve()
        if package.is_relative_to(self.workspace) or node_path.is_relative_to(self.workspace):
            raise SandboxError("Refusing workspace-provided sandbox runtime")
        try:
            info = json.loads((package / "package.json").read_text(encoding="utf-8"))
            if (info["name"], info["version"]) != ("@anthropic-ai/sandbox-runtime", "0.0.83"):
                raise ValueError("Unsupported sandbox-runtime version")
            options: dict[str, Any] = {
                "command": 'exec "$@"', "commandId": uuid4().hex,
                "binShell": "/bin/sh", "needsNetworkRestriction": network == "denied",
                "readConfig": {
                    "denyOnly": ["/"],
                    "literalAllowWithinDeny": [
                        "/System", "/usr", "/Library", "/bin", "/sbin",
                        # macOS /bin/sh selects its implementation through this
                        # system-managed path. Do not grant all of /private/var.
                        "/private/var/select/sh", str(self.workspace),
                        *(str(root) for root in trusted_read_roots),
                    ],
                } if filesystem != "host" else None,
                "writeConfig": {
                    "allowOnly": [], "denyWithinAllow": [],
                    "literalAllowOnly": [str(self.workspace)] if filesystem == "workspace" else [],
                } if filesystem != "host" else None,
            }
            # Omit undefined configuration fields rather than passing JSON null.
            options = {key: value for key, value in options.items() if value is not None}
            generated = subprocess.run(
                [str(node_path), "--input-type=module", "-e",
                 "import {readFileSync} from 'node:fs'; import {pathToFileURL} from 'node:url'; "
                 "const {wrapCommandWithSandboxMacOS} = await import(pathToFileURL(process.argv[1]).href); "
                 "process.stdout.write(wrapCommandWithSandboxMacOS(JSON.parse(readFileSync(0,'utf8'))));",
                 str(package / "dist/sandbox/macos-sandbox-utils.js")],
                input=json.dumps(options), text=True, capture_output=True, check=True, timeout=15,
                cwd=self.workspace, env={**self.clean_environment(), "CLAUDE_CODE_TMPDIR": str(self.workspace)},
            )
            prefix = shlex.split(generated.stdout)
            if (not prefix or prefix[0] != "env" or "/usr/bin/sandbox-exec" not in prefix
                    or prefix[-3:] != ["/bin/sh", "-c", 'exec "$@"']):
                raise ValueError("Unexpected sandbox-runtime command")
            # No outer shell or interpolation of user arguments. The sandboxed
            # shell forwards the original argument vector using "$@".
            return ["/usr/bin/env", *prefix[1:], "noverin"]
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            raise SandboxError("sandbox-runtime could not construct the required isolation; process was not started") from exc
