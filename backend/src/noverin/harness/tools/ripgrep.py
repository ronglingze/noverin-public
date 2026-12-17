"""Bounded ripgrep adapter, shared by the host and offline task environment.

This module uses only the standard library so the exact same implementation
can be executed by the task's Python without installing Noverin there.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from io import BufferedReader
from pathlib import Path, PurePosixPath
from typing import cast

MAX_MATCHES = 200
MAX_OUTPUT = 32_000
MAX_RECORD = 2_000_000
TIMEOUT = 20
EXCLUDED = (".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv")


def search(
    root: Path | str, directory: str, pattern: str, *, contents: bool,
    glob: str | None = None, case_sensitive: bool = True,
    limit: int = 50, command: tuple[str, ...] = ("rg",), env: dict[str, str] | None = None,
) -> str:
    root = Path(root).resolve()
    base = (root / directory).resolve()
    if os.path.commonpath((str(root), str(base))) != str(root):
        raise ValueError("Path escapes the workspace")
    if not base.is_dir():
        raise NotADirectoryError(directory)
    include = glob if contents else pattern
    if include is not None and (
        not include.strip() or include.startswith(("#", "!", "/"))
        or ".." in PurePosixPath(include).parts
    ):
        raise ValueError("Use a non-empty relative glob such as **/*.py")

    args = [*command, "--no-config", "--no-ignore-global", "--no-ignore-parent",
            "--no-require-git", "--hidden", "--no-follow"]
    for name in EXCLUDED:
        args.extend(("--glob", "!**/" + name + "/**", "--glob", "!**/" + name))
    # A positive --glob overrides gitignore. A custom file type narrows the
    # search without re-including files excluded by ignore rules.
    if include:
        args.extend(("--type-add", "noverinquery:" + include, "--type", "noverinquery"))
    if contents:
        args.extend(("--json", "--fixed-strings", "--max-filesize", "1M",
                     "--max-count", str(MAX_MATCHES + 1)))
        if not case_sensitive:
            args.append("--ignore-case")
        args.extend(("-e", pattern, "--", "."))
    else:
        args.extend(("--files", "--null", "--", "."))

    # Search from the root so nested paths do not override root ignore rules.
    # Filter to the requested directory before returning any results.
    matches: list[dict | str] = []
    output_size = 0
    truncated = False
    timed_out = threading.Event()
    with subprocess.Popen(args, cwd=str(root), env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        def stop() -> None:
            if process.poll() is None:
                timed_out.set()
                try:
                    process.kill()
                except ProcessLookupError:
                    pass

        timer = threading.Timer(TIMEOUT, stop)
        timer.daemon = True
        timer.start()

        def relative(raw: str) -> str | None:
            candidate = root / raw
            resolved = candidate.resolve()
            if candidate != resolved or not resolved.is_file():
                return None
            if os.path.commonpath((str(base), str(resolved))) != str(base):
                return None
            return resolved.relative_to(root).as_posix()

        def append(row: dict | str) -> bool:
            nonlocal output_size, truncated
            size = len(json.dumps(row, ensure_ascii=True)) + 2
            if len(matches) >= min(MAX_MATCHES, limit) or output_size + size > MAX_OUTPUT:
                truncated = True
                return False
            matches.append(row)
            output_size += size
            return True

        exhausted = False
        try:
            assert process.stdout is not None
            if contents:
                while True:
                    raw = process.stdout.readline(MAX_RECORD + 1)
                    if not raw:
                        exhausted = True
                        break
                    if len(raw) > MAX_RECORD:
                        truncated = True
                        break
                    event = json.loads(raw)
                    if event.get("type") != "match":
                        continue
                    data = event["data"]
                    name = data["path"].get("text")
                    line = data["lines"].get("text")
                    if name is None or line is None:
                        continue
                    path = relative(name)
                    if path is None:
                        continue
                    text = line.rstrip("\r\n")
                    # Keep the match visible even when it appears far into a line.
                    first = data["submatches"][0]["start"]
                    index = len(line.encode("utf-8")[:first].decode("utf-8", errors="ignore"))
                    start = max(0, min(index - 80, len(text) - 500))
                    if not append({"path": path, "line": data["line_number"],
                                   "text": text[start:start + 500],
                                   "line_truncated": len(text) > 500}):
                        break
            else:
                pending = b""
                while True:
                    chunk = cast(BufferedReader, process.stdout).read1(8192)
                    if not chunk:
                        exhausted = True
                        break
                    pending += chunk
                    if len(pending) > MAX_RECORD:
                        truncated = True
                        break
                    parts = pending.split(b"\0")
                    pending = parts.pop()
                    for raw in parts:
                        path = relative(os.fsdecode(raw))
                        if path is not None and not append(path):
                            break
                    if truncated:
                        break
        finally:
            if not exhausted and process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            code = process.wait()
            timer.cancel()
    if timed_out.is_set():
        truncated = True
    elif code not in (0, 1) and not truncated:
        raise RuntimeError("ripgrep failed with exit code " + str(code))
    return json.dumps({"matches": matches, "truncated": truncated}, ensure_ascii=True)


def main() -> None:
    import sys

    name, arguments = json.load(sys.stdin)
    if name not in ("grep", "find"):
        raise ValueError("Unsupported search operation")
    print(search(
        Path.cwd(), arguments.get("path", "."), arguments["pattern"],
        contents=name == "grep", glob=arguments.get("glob"),
        case_sensitive=arguments.get("case_sensitive", True),
        limit=arguments.get("limit", 50), command=("/usr/local/bin/rg",),
    ))


if __name__ == "__main__":
    main()
