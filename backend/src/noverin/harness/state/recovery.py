"""Checks for resuming without replaying possibly committed effects."""

import hashlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..tools.names import LEGACY_TOOL_NAMES

CHECKPOINTABLE_READS = frozenset({"read", "ls", "grep", "find"})
JOURNALED_READS = CHECKPOINTABLE_READS | {
    legacy for legacy, current in LEGACY_TOOL_NAMES.items() if current in CHECKPOINTABLE_READS
}

class RecoveryError(RuntimeError):
    def __init__(self, message: str, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.data = data


def workspace_snapshot(workspace: Path) -> dict[str, Any]:
    if not workspace.is_dir() or workspace.resolve() != workspace:
        raise RecoveryError("Project workspace has moved or is unavailable; update the project path")
    try:
        identity = workspace.stat()
    except OSError as exc:
        raise RecoveryError("Project workspace is unavailable; update the project path") from exc
    return {"path": str(workspace), "device": identity.st_dev, "inode": identity.st_ino}

def workspace_file_recovery_state(workspace: Path, intent: dict[str, Any]) -> str:
    """Compare a journaled file write with its before/after content hashes."""
    raw_path = intent.get("path")
    if not isinstance(raw_path, str):
        return "conflict"
    relative = Path(raw_path)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        return "conflict"
    target = workspace / relative
    if target.is_symlink():
        return "conflict"
    try:
        resolved = target.resolve(strict=True)
    except FileNotFoundError:
        actual_hash = None
    except OSError:
        return "conflict"
    else:
        if not resolved.is_relative_to(workspace.resolve()) or not resolved.is_file():
            return "conflict"
        digest = hashlib.sha256()
        try:
            with resolved.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            return "conflict"
        actual_hash = digest.hexdigest()
    if actual_hash == intent.get("after_sha256"):
        return "applied"
    if actual_hash == intent.get("before_sha256"):
        return "not_applied"
    return "conflict"


def validate_recovery_workspace(workspace: Path, state: dict[str, Any]) -> None:
    saved = state.get("workspace")
    if not isinstance(saved, dict) or not {"path", "device", "inode"} <= saved.keys():
        raise RecoveryError("This checkpoint predates workspace tracking. Start a new run.")
    if str(workspace) != saved["path"]:
        raise RecoveryError("Project workspace changed since the checkpoint", {
            "checkpoint_workspace": saved["path"], "current_workspace": str(workspace),
        })
    if workspace_snapshot(workspace) != saved:
        raise RecoveryError("Checkpoint workspace directory was replaced. Start a new run.")


async def require_recoverable_run(
    run: dict[str, Any], checkpoint: dict[str, Any] | None, *,
    has_recovery: Callable[[str], Awaitable[bool]],
    crossed_checkpoint: Callable[[str, int], Awaitable[bool]],
    has_uncertain_effect: Callable[[str, frozenset[str]], Awaitable[bool]],
    reconcile: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], Awaitable[None]],
    get_conversation: Callable[..., Awaitable[dict]],
    require_idle: Callable[..., Awaitable[None]],
    get_project: Callable[..., Awaitable[dict]],
) -> None:
    if run["status"] not in {"failed", "cancelled", "interrupted"}:
        raise RecoveryError("Run is not recoverable")
    if run.get("stop_reason") in {"run_budget", "max_steps"}:
        raise RecoveryError("This run reached its saved execution limit. Start a new turn.")
    if checkpoint is None:
        raise RecoveryError("Run has no recoverable checkpoint")
    if not run["conversation_id"]:
        raise RecoveryError("The conversation for this run was deleted")
    if await has_recovery(run["id"]):
        raise RecoveryError("This run already has a recovery attempt. Open the latest run to continue.")
    conversation = await get_conversation(run["conversation_id"])
    if conversation["project_id"] != run["project_id"]:
        raise RecoveryError("Restore the conversation to its original project before recovering this run")
    await require_idle(conversation["id"])
    project = await get_project({"project_id": conversation["project_id"]})
    validate_recovery_workspace(Path(project["workspace"]), checkpoint["state"])
    await reconcile(run, checkpoint, project)
    state = checkpoint["state"]
    if await crossed_checkpoint(run["id"], state.get("guard_step", state["next_step"])):
        raise RecoveryError("Tool execution crossed the last checkpoint. Review the tool trace and begin a new turn.")
    if await has_uncertain_effect(run["id"], JOURNALED_READS):
        raise RecoveryError("A tool may have changed external state. Review its outcome before recovering this run.")
