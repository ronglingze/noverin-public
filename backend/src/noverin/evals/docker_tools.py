"""SWE-bench tool profile: existing schemas, execution exclusively in the task container."""

from __future__ import annotations

import copy
import json
import shlex
from pathlib import Path
from collections.abc import Awaitable, Callable

from ..harness.security.docker import DockerEnvironment
from ..harness.tools.builtin import ShellCommandError
from ..harness.tools.dispatcher import FileChange, FileWriteResult, ToolOutcomeUnknown, ToolResult
from ..harness.tools.code_mode import execute_code
from ..harness.tools.search import ToolSearch
from ..harness.tools.registry import BUILTIN_TOOLS
from ..harness.tools import ripgrep, workspace_files
from .tool_setup import PI_ROOT

NAMES = ("read", "write", "edit", "ls", "grep", "find", "exec_command")
MAX_TASK_COMMAND_TIMEOUT_SECONDS = 3500

class DockerTaskTools:
    def __init__(self, environment: DockerEnvironment, *, optimized: bool = False, tool_python: str = "python"):
        self.environment = environment
        self.optimized = optimized
        self.tool_python = tool_python
        self.activated_tools = set(NAMES)
        self.search = ToolSearch()
        self.request_names: set[str] = set(NAMES)
        self.schemas = [copy.deepcopy(BUILTIN_TOOLS[name].schema) for name in NAMES]
        self.schemas[-1]["function"]["description"] = (
            "Execute a shell command inside the offline task container, in /testbed. "
            "The project's installed dependencies are already available. No external network."
        )

    def tool_definitions(self, mode: str) -> tuple[list[dict], list[dict]]:
        if mode != "normal":
            return [], []
        schemas = list(self.schemas)
        if self.optimized:
            schemas.append(BUILTIN_TOOLS["tool_search"].schema)
            if "execute_code" in self.activated_tools:
                schemas.append(BUILTIN_TOOLS["execute_code"].schema)
        return schemas, []

    def freeze(self, mode: str) -> tuple[list[dict], list[dict]]:
        base, extra = self.tool_definitions(mode)
        self.request_names = {item["function"]["name"] for item in base}
        return base, extra

    async def execute_code(self, run_id: str, arguments: dict, call_id: str, *, mode: str,
                           dispatch_child: Callable[[dict], Awaitable[ToolResult]]) -> str:
        if mode != "normal" or not self.optimized or "execute_code" not in self.request_names:
            raise PermissionError("Code Mode is not active in this task")
        return await execute_code(arguments["code"], call_id, dispatch_child)

    async def execute(self, run_id: str, name: str, arguments: dict, call_id: str, *, mode: str) -> str | FileWriteResult:
        if mode == "normal" and name == "tool_search" and self.optimized and name in self.request_names:
            ranked, strategy = await self.search.rank(arguments["query"], [BUILTIN_TOOLS["execute_code"].schema["function"]])
            self.activated_tools.update(ranked)
            return json.dumps({"activated": ranked, "retrieval": strategy,
                               "message": "Activated tools are available on the next model step."})
        if mode != "normal" or name not in NAMES:
            raise PermissionError("Only offline task tools are available")
        try:
            if name == "exec_command":
                result = await self.environment.execute(
                    arguments["command"],
                    timeout=min(float(arguments.get("timeout_seconds", 120)), MAX_TASK_COMMAND_TIMEOUT_SECONDS),
                )
            else:
                result = await self.environment.execute(
                    (f"PATH={PI_ROOT}/bin:$PATH " if name not in {"grep", "find"} else "")
                    + shlex.quote(self.tool_python) + " -I -c " + shlex.quote(
                        Path(
                            ripgrep.__file__ if name in {"grep", "find"} else workspace_files.__file__
                        ).read_text(encoding="utf-8")
                    ),
                    stdin=json.dumps([name, arguments]), timeout=120, limit=512_000)
        except TimeoutError as exc:
            raise ToolOutcomeUnknown("Container command timed out; task must be discarded") from exc
        output = result.stdout + ("\n[stderr]\n" + result.stderr if result.stderr else "")
        if name == "exec_command":
            output = f"exit_code={result.returncode}\n{output[-40_000:]}"
        if name in {"write", "edit"} and result.returncode == 75:
            raise ToolOutcomeUnknown("Container file replacement durability could not be confirmed", payload=output)
        if result.returncode:
            raise ShellCommandError(result.returncode, output)
        if name in {"read", "ls", "write", "edit"}:
            try:
                value = json.loads(result.stdout)
                if name in {"write", "edit"}:
                    return FileWriteResult(value["message"], FileChange(**value["change"]))
                if not isinstance(value, str):
                    raise ValueError("Expected text")
                return value
            except (ValueError, TypeError, KeyError) as exc:
                if name in {"write", "edit"}:
                    raise ToolOutcomeUnknown("Container file result could not be decoded") from exc
                raise RuntimeError("Container file result could not be decoded") from exc
        return output
