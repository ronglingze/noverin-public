from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any, Protocol, runtime_checkable

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from .workspace_files import FileChange as FileChange, FileWriteResult as FileWriteResult


class ToolRunner(Protocol):
    activated_tools: set[str]

    def tool_definitions(self, mode: str) -> tuple[list[dict], list[dict]]: ...

    def freeze(self, mode: str) -> tuple[list[dict], list[dict]]: ...

    async def execute(self, run_id: str, name: str, arguments: dict, call_id: str, *, mode: str,
                      recovery_intent: Callable[[dict], Awaitable[None]] | None = None) -> Any: ...


@runtime_checkable
class CodeModeRunner(Protocol):
    async def execute_code(
        self, run_id: str, arguments: dict, call_id: str, *, mode: str,
        dispatch_child: Callable[[dict], Awaitable[ToolResult]],
    ) -> str: ...


class ToolOutcomeUnknown(RuntimeError):
    """The tool may have acted before the response was lost."""

    def __init__(self, message: str, *, payload: str = "") -> None:
        super().__init__(message)
        self.payload = payload


@dataclass
class ToolResult:
    output: Any
    success: bool
    error: str | None
    duration_ms: int
    file_change: FileChange | None = None
    plan_task_id: str | None = None
    uncertain: bool = False


class ToolDispatcher:
    # Only local file operations return replayable results. Other tools may
    # depend on live sessions, permissions or external state.
    REPLAYABLE = frozenset({"write", "edit"})
    MAX_REPLAY_BYTES = 256 * 1024

    def __init__(
        self, runner: ToolRunner, begin: Callable[..., Awaitable[None]], finish: Callable[..., Awaitable[None]],
        timeout: float = 600, *, claim: Callable[..., Awaitable[dict]] | None = None,
        record_recovery_intent: Callable[..., Awaitable[None]] | None = None,
    ):
        self.runner = runner
        self.begin = begin
        self.finish = finish
        self.timeout = timeout
        self.claim = claim
        self.record_recovery_intent = record_recovery_intent

    @property
    def activated_tools(self) -> set[str]:
        return self.runner.activated_tools

    def freeze(self, mode: str) -> tuple[list[dict], list[dict]]:
        return self.runner.freeze(mode)

    async def dispatch(
        self, run_id: str, step: int, call: dict, mode: str, *, definitions: dict[str, dict] | None = None,
        dispatch_child: Callable[[dict], Awaitable[ToolResult]] | None = None,
    ) -> ToolResult:
        if error := call.get("argument_error"):
            return ToolResult("", False, error, 0)
        if not isinstance(call.get("arguments"), dict):
            return ToolResult("", False, "Tool arguments must be a JSON object", 0)
        if definitions is not None:
            function = definitions.get(call["name"])
            if function is None:
                return ToolResult("", False, "Tool was not available in this model request. Activate it with tool_search.", 0)
        else:
            function = next(
                (item["function"] for group in self.runner.tool_definitions(mode) for item in group
                 if item["function"]["name"] == call["name"]), None,
            )
        if call["name"] == "execute_code" and (function is None or mode != "normal"):
            return ToolResult("", False, "Code Mode is not available in this model request.", 0)
        if function is not None:
            schema = function.get("parameters", {})
            try:
                Draft202012Validator.check_schema(schema)
                invalid = next(Draft202012Validator(schema, registry=Registry()).iter_errors(call["arguments"]), None)
            except (SchemaError, Unresolvable):
                return ToolResult("", False, "Tool input schema could not be resolved", 0)
            if invalid is not None:
                location = ".".join(map(str, invalid.absolute_path)) or "arguments"
                return ToolResult("", False, f"Invalid tool input at {location} ({invalid.validator})", 0)
        if self.claim is None:
            await self.begin(run_id, step, call)
        else:
            reservation = await self.claim(run_id, step, call, mode)
            status = reservation["status"]
            if status != "claimed":
                if status == "succeeded" and call["name"] in self.REPLAYABLE and reservation.get("result_json"):
                    saved = json.loads(reservation["result_json"])
                    if saved.get("file_change") is not None:
                        saved["file_change"] = FileChange(**saved["file_change"])
                    return ToolResult(**saved)
                if status == "conflict":
                    return ToolResult("", False, "Tool invocation identity conflicts with an existing request.", 0)
                return ToolResult(
                    "", False, f"Duplicate tool invocation blocked (journal status: {status}).", 0,
                    uncertain=status in {"started", "uncertain"},
                )
        clock = asyncio.get_running_loop().time
        started = clock()
        uncertain = False
        try:
            async with asyncio.timeout(self.timeout):
                if call["name"] == "execute_code":
                    if not isinstance(self.runner, CodeModeRunner) or dispatch_child is None:
                        raise PermissionError("Code Mode requires the Harness child-dispatch boundary")
                    output = await self.runner.execute_code(
                        run_id, call["arguments"], call["id"], mode=mode, dispatch_child=dispatch_child,
                    )
                else:
                    record_intent = self.record_recovery_intent
                    if call["name"] in self.REPLAYABLE and record_intent is not None:
                        async def persist_intent(intent: dict) -> None:
                            await record_intent(run_id, step, call["id"], intent)
                        output = await self.runner.execute(
                            run_id, call["name"], call["arguments"], call["id"], mode=mode,
                            recovery_intent=persist_intent,
                        )
                    else:
                        output = await self.runner.execute(run_id, call["name"], call["arguments"], call["id"], mode=mode)
            success, error = True, None
        except (asyncio.CancelledError, TimeoutError):
            # The external system may have started independently of our timeout.
            await self.finish(run_id, step, call["id"], "uncertain")
            raise
        except Exception as exc:
            output, success, error = getattr(exc, "payload", ""), False, str(exc)
            uncertain = isinstance(exc, ToolOutcomeUnknown)
        change = output.change if isinstance(output, FileWriteResult) else None
        plan_task_id = None
        if success and call["name"] == "task_create":
            try:
                plan_task_id = json.loads(output).get("task", {}).get("id")
            except json.JSONDecodeError:
                pass
        result = ToolResult(
            output.message if isinstance(output, FileWriteResult) else output,
            success, error, round((clock() - started) * 1000), change, plan_task_id, uncertain,
        )
        status = "succeeded" if success else "uncertain" if uncertain else "failed"
        if self.claim is not None and success and call["name"] in self.REPLAYABLE:
            encoded = json.dumps(asdict(result), ensure_ascii=False)
            await self.finish(
                run_id, step, call["id"], status,
                result_json=encoded if len(encoded.encode("utf-8")) <= self.MAX_REPLAY_BYTES else None,
            )
        else:
            await self.finish(run_id, step, call["id"], status)
        return result
