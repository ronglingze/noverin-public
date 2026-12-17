"""Programmatic workspace reads and authorized MCP read-only tool composition in a local Monty worker.

The only host capability is a bounded, sequential dispatch of allowlisted tools.
No workspace mount, environment access, shell, or host Python execution is exposed.
"""

from __future__ import annotations

import asyncio
import json
import sys
import sysconfig
from collections.abc import Awaitable, Callable
from pathlib import Path

from ...util import uid
from .dispatcher import ToolOutcomeUnknown, ToolResult

ALLOWED_TOOLS = frozenset({"read", "ls", "grep", "find"})
MAX_CALLS = 20
MAX_CODE = 16_000
MAX_ARGUMENT_BYTES = 16_384
MAX_OBSERVATION_BYTES = 512_000
MAX_RESULT_BYTES = 32_000
TIMEOUT_SECONDS = 45


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


async def execute_code(
    code: str, parent_call_id: str, dispatch_child: Callable[[dict], Awaitable[ToolResult]],
    *, readonly_mcp: dict[str, str] | None = None,
) -> str:
    from pydantic_monty import AsyncFunctionSnapshot, AsyncMonty, CollectString, MontyComplete

    if not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE:
        raise ValueError("Code Mode requires a nonempty Python snippet of at most 16000 characters")
    # Use the executable installed into this Python environment, not the workspace/PATH.
    binary = Path(sysconfig.get_path("scripts")) / ("monty.exe" if sys.platform == "win32" else "monty")
    if not binary.is_file():
        raise RuntimeError("Monty runtime is missing; reinstall Noverin in its Python environment")
    collector = CollectString(max_bytes=16_000)
    child_ids: list[str] = []
    failed_ids: list[str] = []
    observed_bytes = 0
    async with asyncio.timeout(TIMEOUT_SECONDS):
        async with AsyncMonty(binary_path=binary, min_processes=1, max_processes=1,
                              request_timeout=TIMEOUT_SECONDS) as pool:
            async with pool.checkout(
                limits={"max_memory": 32_000_000, "max_feed_duration_secs": 15.0},
                os_policy={"sleep": "zero"},
            ) as session:
                progress = await session.feed_start(code, print_callback=collector)
                while not isinstance(progress, MontyComplete):
                    if (not isinstance(progress, AsyncFunctionSnapshot)
                            or progress.is_os_function or progress.object_id is not None
                            or progress.function_name != "call_tool" or progress.kwargs
                            or len(progress.args) != 2):
                        raise PermissionError("Code Mode only exposes call_tool(name, arguments)")
                    name, arguments = progress.args
                    if not isinstance(name, str):
                        raise PermissionError("Code Mode requires a tool name")
                    if name not in ALLOWED_TOOLS:
                        if readonly_mcp is None or name not in readonly_mcp:
                            raise PermissionError("Code Mode permits only workspace reads and authorized read-only MCP tools")
                        name = readonly_mcp[name]
                    if not isinstance(arguments, dict) or not all(isinstance(k, str) for k in arguments):
                        raise ValueError("Tool arguments must be a JSON object")
                    serialized = _json(arguments)
                    if len(serialized.encode("utf-8")) > MAX_ARGUMENT_BYTES:
                        raise ValueError("Code Mode tool arguments exceed the size limit")
                    if len(child_ids) >= MAX_CALLS:
                        raise ValueError("Code Mode reached the child-call limit")
                    call_id = f"{parent_call_id}:code:{uid()}"
                    child_ids.append(call_id)
                    result = await dispatch_child({"id": call_id, "name": name, "arguments": json.loads(serialized)})
                    if result.uncertain:
                        raise ToolOutcomeUnknown("Code Mode child outcome is uncertain; inspect its Trace")
                    if not result.success:
                        failed_ids.append(call_id)
                    observation = {"call_id": call_id, "success": result.success,
                                   "output": result.output, "error": result.error}
                    encoded = _json(observation)
                    observed_bytes += len(encoded.encode("utf-8"))
                    if observed_bytes > MAX_OBSERVATION_BYTES:
                        raise ValueError("Code Mode exceeded the cumulative child-result limit; inspect Trace")
                    progress = await progress.resume({"return_value": json.loads(encoded)})
                output = _json({"result": progress.output, "stdout": collector.output,
                                "child_call_ids": child_ids, "failed_child_call_ids": failed_ids})
    if len(output.encode("utf-8")) > MAX_RESULT_BYTES:
        raise ValueError("Code Mode result exceeds the output limit; return a smaller summary")
    return output
