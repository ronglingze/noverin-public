"""Stdio transport to the OSWorld Worker on Windows."""

import base64
import json
import queue
import re
import subprocess
import threading
from pathlib import Path, PureWindowsPath

MAX_RESPONSE_BYTES = 32_000_000
DEFAULT_SETUP_TIMEOUT = 9000


class RemoteOSWorld:
    def __init__(self, args):
        if not re.fullmatch(r"[\w.-]+", args.ssh_host) or args.ssh_host.startswith("-"):
            raise ValueError("Expected an SSH host alias or 'local'")
        for path in (args.ssh_python, args.ssh_root, args.path_to_vm):
            if not path or not re.fullmatch(r"[A-Za-z]:[\\/][\w .\\/-]+", path):
                raise ValueError("Expected absolute Windows paths for SSH Python, checkout and VM")
        root = str(PureWindowsPath(args.ssh_root))
        python = str(PureWindowsPath(args.ssh_python))
        self.setup_timeout = getattr(args, "vm_setup_timeout_seconds", DEFAULT_SETUP_TIMEOUT)
        bootstrap = "import sys,base64;exec(compile(base64.b64decode(sys.stdin.buffer.readline()),'worker','exec'))"
        if args.ssh_host == "local":
            command = [python, "-u", "-c", bootstrap]
        else:
            # Use the same Windows command whether OpenSSH starts cmd.exe or PowerShell.
            escaped_bootstrap = bootstrap.replace("'", "''")
            shell = f"& '{python}' -u -c '{escaped_bootstrap}'; exit $LASTEXITCODE"
            encoded = base64.b64encode(shell.encode("utf-16-le")).decode("ascii")
            command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                       "-o", "ControlPath=none", "-o", "ServerAliveInterval=15",
                       "-o", "ServerAliveCountMax=3", args.ssh_host,
                       "powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        worker = Path(__file__).with_name("osworld_remote_worker.py").read_bytes()
        source = f"import os,sys\nos.chdir({root!r})\nsys.path.insert(0, os.getcwd())\n".encode() + worker
        output = getattr(args, "output", None)
        if output is not None and not getattr(args, "prefetch_only", False):
            with output.with_name("windows-worker.log").open("ab") as log:
                self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)
        else:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.broken = False
        self.closed = False
        self._responses = queue.Queue()
        self._reader = threading.Thread(target=self._read_lines, daemon=True)
        self._reader.start()
        try:
            self.process.stdin.write(base64.b64encode(source) + b"\n")
            self.process.stdin.flush()
        except OSError:
            self.close()
            raise

    def _read_lines(self):
        try:
            while line := self.process.stdout.readline(MAX_RESPONSE_BYTES + 1):
                self._responses.put(line)
                if len(line) > MAX_RESPONSE_BYTES:
                    break
        finally:
            self._responses.put(None)

    def request(self, method, *args):
        if self.broken or self.closed:
            raise RuntimeError("OSWorld worker connection is closed")
        timeout = self.setup_timeout if method in {"reset", "phase"} else (
            1800 if method in {"start", "evaluate", "prepare_vm"} else 150
        )
        try:
            self.process.stdin.write(json.dumps([method, args]).encode("ascii") + b"\n")
            self.process.stdin.flush()
            try:
                line = self._responses.get(timeout=timeout)
            except queue.Empty as exc:
                raise TimeoutError(f"OSWorld worker {method} timed out after {timeout}s") from exc
            if line is None:
                raise RuntimeError(f"OSWorld worker exited during {method}")
            if len(line) > MAX_RESPONSE_BYTES:
                raise RuntimeError("OSWorld response exceeded the size limit")
            value = json.loads(line)
            if not isinstance(value, dict) or not ("error" in value or "result" in value):
                raise ValueError("Invalid OSWorld worker response")
        except (OSError, ValueError, RuntimeError) as exc:
            self.broken = True
            if isinstance(exc, (TimeoutError, RuntimeError)):
                raise
            raise RuntimeError(f"OSWorld worker connection failed during {method}") from exc
        if "error" in value:
            raise RuntimeError(value["error"])
        return value["result"]

    def reset(self, *, task_config):
        return self.image(self.request("reset", task_config is not None))

    @staticmethod
    def image(value):
        return {"screenshot": base64.b64decode(value, validate=True)}

    def step(self, action):
        value, done = self.request("step", action)
        return self.image(value), None, done, None

    def observe(self):
        return self.image(self.request("observe"))

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=30 if self.broken else 60)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            self._reader.join(timeout=5)
            if not self._reader.is_alive():
                self.process.stdout.close()
