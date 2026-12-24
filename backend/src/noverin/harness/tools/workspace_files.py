"""Pi file tools over validated snapshots; Noverin owns the atomic commit boundary.

Also runs directly in offline task containers. No Pi Agent Loop or model calls.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from difflib import unified_diff
from itertools import islice
from pathlib import Path
from typing import Any
from uuid import uuid4


PI_VERSION = "1.6.0"
PI_PACKAGE = "@earendil-works/pi-coding-agent"
PI_BRIDGE = r"""
import { readFileSync } from 'node:fs';
import { join, relative, sep } from 'node:path';
import { pathToFileURL } from 'node:url';
const [root, name] = process.argv.slice(1);
const { args, before, entries } = JSON.parse(readFileSync(0, 'utf8'));
const factory = 'create' + name[0].toUpperCase() + name.slice(1) + 'Tool';
const module = await import(pathToFileURL(join(root, 'dist/core/tools', name + '.js')).href);
let written;
const operations = {
  access: async () => {},
  readFile: async () => Buffer.from(before ?? '', 'utf8'),
  mkdir: async () => {},
  writeFile: async (_, content) => { written = content; },
  exists: async () => true,
  readdir: async () => Object.keys(entries ?? {}),
  stat: async path => ({ isDirectory: () =>
    path === root || entries?.[relative(root, path).split(sep).join('/')] === true }),
};
const tool = module[factory](root, { operations });
const result = await tool.execute('noverin', args);
const text = result.content.filter(block => block.type === 'text').map(block => block.text).join('\n');
const value = name === 'write' || name === 'edit' ? written : text;
if (typeof value !== 'string') throw new Error('Pi did not return a text result');
process.stdout.write(JSON.stringify(name === 'ls' && value === '(empty directory)' ? '' : value));
"""


def pi_tool(workspace: Path, name: str, args: dict[str, Any], **data: Any) -> str:
    """Use only pinned standalone factories, with no access to actual write targets."""
    if name not in {"read", "ls", "write", "edit"}:
        raise ValueError("Unsupported Pi file operation")
    node, pi = shutil.which("node"), shutil.which("pi")
    if not node or not pi:
        raise RuntimeError(f"Install Node.js and {PI_PACKAGE}@{PI_VERSION}")
    binary, launcher = Path(node).resolve(), Path(pi)
    # POSIX npm links to dist/bundle/cli.js; Windows npm uses a command shim.
    package = (launcher.parent / "node_modules" / PI_PACKAGE if os.name == "nt"
               else launcher.resolve().parents[2]).resolve()
    if any(item.is_relative_to(workspace) for item in (binary, launcher.resolve(), package)):
        raise PermissionError("Refusing workspace-provided Pi tools")
    try:
        metadata = json.loads((package / "package.json").read_text(encoding="utf-8"))
        if (metadata["name"], metadata["version"]) != (PI_PACKAGE, PI_VERSION):
            raise ValueError(f"Expected {PI_PACKAGE}@{PI_VERSION}")
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "TEMP", "TMP", "LANG", "LC_ALL"}}
        result = subprocess.run(
            [str(binary), "--input-type=module", "-e", PI_BRIDGE, str(package), name],
            input=json.dumps({"args": args, **data}, ensure_ascii=False),
            cwd=package, env=env, encoding="utf-8", capture_output=True, timeout=30, check=False,
        )
        if result.returncode:
            raise ValueError(result.stderr[-2000:] or "Pi file tool failed")
        value = json.loads(result.stdout)
        if not isinstance(value, str):
            raise ValueError("Invalid Pi file tool result")
        return value
    except (OSError, KeyError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Pi file tool unavailable or timed out; no file was committed") from exc


class FileWriteUncertain(RuntimeError):
    """A replacement occurred, but its durability could not be verified."""


@dataclass(frozen=True)
class FileChange:
    path: str
    diff: str | None
    preview_limited: bool


@dataclass(frozen=True)
class FileWriteResult:
    message: str
    change: FileChange


class WorkspaceFiles:
    def __init__(
        self, workspace: Path, resolver: Callable[..., Path] | None = None,
        *, protect_git: bool = False,
    ):
        self.workspace = workspace.resolve()
        self._resolver = resolver
        self.protect_git = protect_git

    def resolve(self, raw: str, *, must_exist: bool = False) -> Path:
        if self._resolver is not None:
            return self._resolver(raw, must_exist=must_exist)
        path = (self.workspace / raw).resolve()
        try:
            relative = path.relative_to(self.workspace)
        except ValueError as exc:
            raise ValueError("Path escapes the workspace") from exc
        if self.protect_git and ".git" in relative.parts:
            raise ValueError("Use git commands for repository metadata")
        if must_exist and not path.exists():
            raise ValueError(f"Path does not exist: {raw}")
        return path

    @staticmethod
    def _text_diff(before: str, content: str, relative_path: str) -> str | None:
        if max(len(before), len(content)) > 16_000 or "\x00" in before or "\x00" in content:
            return None
        lines = unified_diff(
            before.splitlines(keepends=True), content.splitlines(keepends=True),
            fromfile=f"a/{relative_path}", tofile=f"b/{relative_path}",
        )
        diff = []
        for line in lines:
            diff.append(line.rstrip("\r\n"))
            if not line.endswith(("\n", "\r")):
                diff.append(r"\ No newline at end of file")
        return "\n".join(diff)

    async def read(self, arguments: dict[str, Any], **_: Any) -> str:
        path = self.resolve(arguments["path"], must_exist=True)
        limit = 32 * 1024 * 1024
        with self._file_parent(path, create=False, identity=None) as (file, parent):
            raw, original = self._file_contents(file, parent, limit + 1, approved=False, file_identity=None)
        if original is None or len(raw) > limit or b"\x00" in raw:
            raise ValueError("Read requires a UTF-8 text file at most 32 MiB; use Shell for other files")
        return await asyncio.to_thread(pi_tool, self.workspace, "read", {**arguments, "path": path.relative_to(self.workspace).as_posix()},
                       before=raw.decode("utf-8"))

    async def ls(self, arguments: dict[str, Any], **_: Any) -> str:
        path = self.resolve(arguments.get("path", "."), must_exist=True)
        if not path.is_dir():
            raise NotADirectoryError(path)
        entries = {item.relative_to(self.workspace).as_posix(): not item.is_symlink() and item.is_dir()
                   for item in islice(path.iterdir(), 501)}
        return await asyncio.to_thread(pi_tool, self.workspace, "ls", {"path": ".", "limit": 500}, entries=entries)

    @contextmanager
    def _file_parent(
        self, path: Path, *, create: bool, identity: dict[str, Any] | None,
    ) -> Iterator[tuple[Path, int | None]]:
        root = self.workspace
        parts = path.relative_to(root).parts
        if not parts:
            raise ValueError("Path must be a regular file")
        if sys.platform == "win32":
            if path.resolve() != path:
                raise ValueError("File target changed")
            if create:
                path.parent.mkdir(parents=True, exist_ok=True)
            yield path, None
            return
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(root, flags)
        try:
            opened = os.fstat(parent)
            if identity is not None and (opened.st_dev, opened.st_ino) != (identity["device"], identity["inode"]):
                raise PermissionError("Workspace identity changed after authorization")
            for part in parts[:-1]:
                if create:
                    try:
                        os.mkdir(part, dir_fd=parent)
                    except FileExistsError:
                        pass
                child = os.open(part, flags, dir_fd=parent)
                os.close(parent)
                parent = child
            yield Path(parts[-1]), parent
        finally:
            os.close(parent)

    @staticmethod
    def _file_contents(
        file: Path, parent: int | None, limit: int, *, approved: bool, file_identity: tuple[int, int] | None,
    ) -> tuple[bytes, os.stat_result | None]:
        try:
            before = os.stat(file, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if approved and file_identity is not None:
                raise PermissionError("File target changed after authorization") from None
            return b"", None
        if approved and (before.st_dev, before.st_ino) != file_identity:
            raise PermissionError("File target changed after authorization")
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Path must be a regular file")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(file, flags, dir_fd=parent), "rb") as stream:
            if not os.path.samestat(before, os.fstat(stream.fileno())):
                raise ValueError("File changed before it could be read")
            return stream.read(limit), before

    @staticmethod
    def _file_sha256(file: Path, parent: int | None) -> str | None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            descriptor = os.open(file, flags) if parent is None else os.open(file, flags, dir_fd=parent)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Path must be a regular file")
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            return digest.hexdigest()

    @staticmethod
    def _replace_file(
        path: Path, file: Path, parent: int | None, content: bytes, before: os.stat_result | None,
    ) -> None:
        temporary = file.with_name(f".noverin-{uuid4().hex}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = os.open(temporary, flags, 0o600, dir_fd=parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                if sys.platform != "win32" and before is not None and parent is not None:
                    os.fchmod(stream.fileno(), stat.S_IMODE(before.st_mode) & 0o777)
                os.fsync(stream.fileno())
            if path.parent.resolve() != path.parent or (
                parent is not None and not os.path.samestat(path.parent.stat(), os.fstat(parent))
            ):
                raise ValueError("File parent changed before replacement")
            try:
                current = os.stat(file, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                current = None
            if (current is None) != (before is None) or (current is not None and before is not None and (
                not os.path.samestat(current, before) or current.st_size != before.st_size
                or current.st_ctime_ns != before.st_ctime_ns or current.st_mtime_ns != before.st_mtime_ns
            )):
                raise ValueError("File changed during write. Read it again before retrying.")
            os.replace(temporary, file, src_dir_fd=parent, dst_dir_fd=parent)
            if parent is not None:
                try:
                    os.fsync(parent)
                except OSError as exc:
                    raise FileWriteUncertain("File was replaced, but its durability could not be confirmed.") from exc
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass

    async def write(
        self, arguments: dict[str, Any], *, resolved_path: Path | None = None,
        workspace_identity: dict[str, Any] | None = None, file_identity: tuple[int, int] | None = None,
        recovery_intent: Callable[[dict[str, Any]], Awaitable[None]] | None = None, **_: Any,
    ) -> FileWriteResult:
        path = resolved_path or self.resolve(arguments["path"])
        relative_path = path.relative_to(self.workspace).as_posix()
        content = await asyncio.to_thread(pi_tool, self.workspace, "write", {"path": relative_path, "content": arguments["content"]})
        payload = content.encode("utf-8")
        with self._file_parent(path, create=True, identity=workspace_identity) as (file, parent):
            raw, before = self._file_contents(
                file, parent, 64_001 if len(content) <= 16_000 else 0,
                approved=resolved_path is not None, file_identity=file_identity,
            )
            try:
                diff = self._text_diff(raw.decode("utf-8"), content, relative_path)
            except UnicodeDecodeError:
                diff = None
            before_hash = self._file_sha256(file, parent)
            after_hash = hashlib.sha256(payload).hexdigest()
            result_text = f"Wrote {len(payload)} bytes to {path.name}"
            if recovery_intent is not None:
                await recovery_intent({
                    "kind": "workspace_file", "operation": "write", "path": relative_path,
                    "before_sha256": before_hash, "after_sha256": after_hash, "result_text": result_text,
                })
            self._replace_file(path, file, parent, payload, before)
        return FileWriteResult(result_text, FileChange(relative_path, diff, diff is None))

    async def edit(
        self, arguments: dict[str, Any], *, resolved_path: Path | None = None,
        workspace_identity: dict[str, Any] | None = None, file_identity: tuple[int, int] | None = None,
        recovery_intent: Callable[[dict[str, Any]], Awaitable[None]] | None = None, **_: Any,
    ) -> FileWriteResult:
        path = resolved_path or self.resolve(arguments["path"], must_exist=True)
        with self._file_parent(path, create=False, identity=workspace_identity) as (file, parent):
            raw, original = self._file_contents(
                file, parent, 4 * 1024 * 1024 + 1, approved=resolved_path is not None, file_identity=file_identity,
            )
            if original is None:
                raise ValueError(f"Path does not exist: {path.name}")
            return await self._edit_file(path, file, parent, arguments, raw, original, recovery_intent)

    async def _edit_file(
        self, path: Path, file: Path, parent: int | None, arguments: dict[str, Any], raw: bytes,
        original: os.stat_result, recovery_intent: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> FileWriteResult:
        max_bytes = 4 * 1024 * 1024
        if len(raw) > max_bytes or b"\x00" in raw:
            raise ValueError("Edit requires a UTF-8 text file at most 4 MiB")
        before = raw.decode("utf-8")
        # Pi has fuzzy matching and line-ending normalization. Require a unique
        # exact match in both the original and normalized view before delegation.
        normalized = before.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        edits = arguments["edits"]
        for index, edit in enumerate(edits, 1):
            old = edit["oldText"]
            match = old.replace("\r\n", "\n").replace("\r", "\n")
            for source, needle in ((before, old), (normalized, match)):
                start = source.find(needle)
                if not needle or start < 0 or source.find(needle, start + 1) >= 0:
                    raise ValueError(f"Edit {index}: oldText must match exactly once")
        relative_path = path.relative_to(self.workspace).as_posix()
        content = await asyncio.to_thread(pi_tool, self.workspace, "edit", {"path": relative_path, "edits": edits}, before=before)
        payload = content.encode("utf-8")
        if len(payload) > max_bytes:
            raise ValueError("Edited file would exceed 4 MiB")
        diff = self._text_diff(before, content, relative_path)
        result_text = f"Applied {len(edits)} edit(s) to {relative_path}"
        if recovery_intent is not None:
            await recovery_intent({
                "kind": "workspace_file", "operation": "edit", "path": relative_path,
                "before_sha256": hashlib.sha256(raw).hexdigest(),
                "after_sha256": hashlib.sha256(payload).hexdigest(), "result_text": result_text,
            })
        if content != before:
            self._replace_file(path, file, parent, payload, original)
        return FileWriteResult(result_text, FileChange(relative_path, diff, diff is None))


def main() -> None:
    name, arguments = json.load(sys.stdin)
    if name not in {"read", "ls", "write", "edit"}:
        raise ValueError("Unsupported workspace operation")
    files = WorkspaceFiles(Path.cwd(), protect_git=True)
    try:
        result = asyncio.run(getattr(files, name)(arguments))
    except FileWriteUncertain as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(75) from None
    if isinstance(result, FileWriteResult):
        result = asdict(result)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
