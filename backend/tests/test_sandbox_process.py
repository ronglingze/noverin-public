"""Real subprocess checks for shell execution and cancellation cleanup.

These use filesystem='host' only inside a disposable pytest workspace; the
production exec_command path uses sandbox-runtime's macOS Seatbelt backend.
"""
import asyncio
import os
import sys

import pytest

from noverin.harness.security.sandbox import SandboxError, SandboxSupervisor


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell integration test")
async def test_shell_pipes_and_redirection_execute(tmp_path):
    sandbox = SandboxSupervisor(tmp_path)
    result = await sandbox.run(
        "/bin/sh", ["-c", "printf 'hello world\\n' | grep hello > result.txt && cat result.txt"],
        filesystem="host",
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "hello world"
    assert (tmp_path / "result.txt").read_text() == "hello world\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
async def test_timeout_kills_shell_and_child_processes(tmp_path):
    sandbox = SandboxSupervisor(tmp_path)
    # The child inherits the shell's pipes; killing only the shell would leave
    # the child running and can strand subsequent output collection.
    command = (
        f"{sys.executable!r} -c "
        "'import subprocess,sys,time; "
        "subprocess.Popen([sys.executable, \"-c\", \"import time; time.sleep(30)\"]); "
        "time.sleep(30)'"
    )
    with pytest.raises(SandboxError, match="timed out"):
        await asyncio.wait_for(
            sandbox.run("/bin/sh", ["-c", command], filesystem="host", timeout=0.3),
            timeout=4,
        )


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
async def test_cancelled_shell_run_propagates_cancel(tmp_path):
    sandbox = SandboxSupervisor(tmp_path)
    task = asyncio.create_task(sandbox.run(
        "/bin/sh", ["-c", "sleep 30"], filesystem="host", timeout=60,
    ))
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=4)


async def test_shell_retains_only_the_tail_of_both_output_streams(tmp_path):
    result = await SandboxSupervisor(tmp_path).run(sys.executable, ["-c", (
        "import sys; sys.stdout.write('A' * 200_000 + 'stdout-tail'); "
        "sys.stderr.write('B' * 200_000 + 'stderr-tail')"
    )], filesystem="host", timeout=5)
    assert result.returncode == 0
    assert len(result.stdout) == len(result.stderr) == 40_000
    assert result.stdout.endswith("stdout-tail") and result.stderr.endswith("stderr-tail")


async def test_workspace_shell_enforces_platform_isolation(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    sandbox = SandboxSupervisor(workspace)
    args = ["-c", 'printf inside > inside.txt && printf outside > "$1"', "fixture", str(outside)]
    if sys.platform == "darwin":
        result = await sandbox.run("/bin/sh", args, filesystem="workspace", network="denied")
        assert result.returncode != 0
        assert (workspace / "inside.txt").is_file(), result.stderr
        assert (workspace / "inside.txt").read_text() == "inside"
    else:
        with pytest.raises(SandboxError, match="Workspace sandbox is unavailable"):
            await sandbox.run("/bin/sh", args, filesystem="workspace", network="denied")
        assert not (workspace / "inside.txt").exists()
    assert not outside.exists()

async def test_docker_uses_shared_bounded_process_runner(monkeypatch):
    from noverin.harness.security.docker import DockerEnvironment

    env = DockerEnvironment("noverin-eval-" + "a" * 32, "fixture")
    monkeypatch.setattr(env, "command", lambda script, **_: [sys.executable, "-c", script])
    result = await env.execute(
        "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read() + b'\\n'); "
        "sys.stderr.buffer.write(b'x' * 100 + b'\\n')",
        stdin="fixture", limit=40,
    )
    assert result.returncode == 0 and result.stdout == "fixture\n"
    assert result.stderr == "[Output truncated]\n" + "x" * 39 + "\n"
    with pytest.raises(TimeoutError):
        await env.execute("import time; time.sleep(30)", timeout=0.2)
    assert env.invalid
    with pytest.raises(RuntimeError, match="no further tools"):
        await env.execute("print('must not run')")

@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox-runtime integration")
async def test_upstream_sandbox_read_boundary_and_argument_forwarding(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inside.txt").write_text("inside")
    outside = tmp_path / "outside.txt"
    outside.write_text("private-marker")
    sandbox = SandboxSupervisor(workspace)
    for network in ("allowed", "denied"):
        result = await sandbox.run(
            "/bin/sh", ["-c", 'cat inside.txt; cat "$1"', "fixture", str(outside)],
            filesystem="readonly", network=network,
        )
        assert result.returncode != 0 and result.stdout == "inside"
        assert "private-marker" not in result.stdout
    payload = "literal ' quote; touch not-executed"
    result = await sandbox.run(
        "/usr/bin/printf", ["%s", payload], filesystem="readonly", network="denied",
    )
    assert result.returncode == 0 and result.stdout == payload
    assert not (workspace / "not-executed").exists()
    result = await sandbox.run(
        "/bin/sh", ["-c", "printf changed > inside.txt"], filesystem="readonly", network="denied",
    )
    assert result.returncode != 0 and (workspace / "inside.txt").read_text() == "inside"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox-runtime integration")
async def test_upstream_sandbox_network_policy(tmp_path):
    async def accept(reader, writer):
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        for network, allowed in (("allowed", True), ("denied", False)):
            result = await SandboxSupervisor(tmp_path).run(
                "/usr/bin/nc", ["-z", "-w", "1", "127.0.0.1", str(port)],
                filesystem="workspace", network=network, timeout=5,
            )
            assert (result.returncode == 0) == allowed, result.stderr
