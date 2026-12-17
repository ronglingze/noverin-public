"""Workspace policy adapter for the required upstream ripgrep executable."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

from ..security.sandbox import SandboxSupervisor
from .ripgrep import search as ripgrep_search


def search_files(
    sandbox: SandboxSupervisor, pattern: str, *, directory: str, limit: int,
    contents: bool, glob: str | None = None, case_sensitive: bool = True,
) -> str:
    # Validate the requested scope before executing any external tool.
    sandbox.resolve(directory, must_exist=True)
    executable = shutil.which("rg")
    if not executable:
        raise RuntimeError("ripgrep is required for grep/find. Install rg and make it available on PATH.")
    binary = Path(executable).resolve()
    if binary.is_relative_to(sandbox.workspace):
        raise PermissionError("Refusing to execute a workspace-provided ripgrep binary")

    if sys.platform != "darwin":
        # Fixed read-only executable, no shell, no config or symlink following.
        # Windows/Linux do not have the macOS Seatbelt process boundary.
        return ripgrep_search(
            sandbox.workspace, directory, pattern, contents=contents, glob=glob,
            case_sensitive=case_sensitive, limit=limit,
            command=(str(binary),), env=sandbox.clean_environment(),
        )

    # The upstream sandbox receives the known rg installation and library
    # roots as read-only exceptions. No profile text is patched afterwards.
    roots = [binary]
    brew = Path("/opt/homebrew")
    if binary.is_relative_to(brew / "Cellar" / "ripgrep"):
        roots.extend(brew / part for part in ("Cellar/ripgrep", "Cellar/pcre2", "opt/pcre2", "lib"))
    prefix = Path(sys.prefix)
    if binary.is_relative_to(prefix / "bin"):
        roots.append(prefix / "lib")
    launch = sandbox.prepare_launch(
        str(binary), [], filesystem="readonly", network="denied",
        trusted_read_roots=tuple(roots),
    )
    return ripgrep_search(
        sandbox.workspace, directory, pattern, contents=contents, glob=glob,
        case_sensitive=case_sensitive, limit=limit,
        command=tuple(launch.command), env=launch.env,
    )
