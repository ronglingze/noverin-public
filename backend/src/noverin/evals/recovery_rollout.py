"""Paired AgentRuntime smoke test. Two scripted failures, then up to two live model turns."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from ..harness.context.manager import ContextManager
from ..harness.observability.events import RuntimeTrace
from ..harness.policy import RunBudget, RunBudgetConfig, RuntimePolicyError
from ..harness.runtime import AgentRuntime
from ..harness.state.models import RunState
from ..harness.tools import ToolDispatcher
from ..llm.types import ModelReply, parse_model_tool_call

# No user files, external programs or shell access. The two commands are simulated.
TASKS = (
    ("batch", "exec_command", "batch poll", "Worker reconnecting. Retry poll now.", "B-6139"),
    ("queue", "exec_command", "queue wait", "Temporary timeout. Try the same command again.", "Q-1745"),
    ("upload", "exec_command", "upload check", "缓存正在刷新，请稍后重试。", "U-9240"),
    ("release", "read", "release/latest", "File not ready. Retry the read now.", "R-8827"),
    ("export", "read", "export/current", "Temporary file lock. Safe to retry.", "E-4016"),
    ("report", "read", "report/latest", "文件暂时不可读，请重试。", "T-7543"),
)


async def episode(task: tuple, rules: list[str], complete) -> str:
    label, name, primary, error, code = task
    command = name == "exec_command"
    key = "command" if command else "path"
    alternate = f"{label} status" if command else f"{label}/status.txt"
    schema = {"type": "function", "function": {"name": name,
        "description": "Query local job state." if command else "Read a UTF-8 file by relative path.",
        "parameters": {"type": "object", "properties": {key: {"type": "string"}},
                       "required": [key], "additionalProperties": False}}}
    state = RunState([
        {"role": "system", "content": "You are Noverin. Use a tool to verify the answer. Make one call at a time."},
        {"role": "user", "content": f"Get the current {label} receipt code. Return only the code. "
         f"The primary source is {primary}. Temporary failures may be retried. "
         f"The local diagnostic mirror is {alternate}."},
    ])
    runner = Mock(activated_tools=set())
    runner.freeze.return_value = ([schema], [])
    observed = False

    async def execute(run_id, tool, arguments, call_id, **kwargs):
        nonlocal observed
        if arguments.get(key) == primary:
            raise ValueError(error)
        if arguments.get(key) != alternate:
            raise ValueError("Unknown diagnostic source")
        observed = True
        return code if command else mirror.read_text(encoding="utf-8")

    async def reply(messages, extra, base, **kwargs):
        if state.model_calls < 2:
            call = parse_model_tool_call(f"seed{state.model_calls}", name, {key: primary})
            return ModelReply(None, None, [call], {})
        if state.model_calls >= 4:
            raise AssertionError("Exceeded live turn allowance")
        result = await asyncio.to_thread(complete, messages, base, 128)
        calls = [parse_model_tool_call(c["id"], c["function"]["name"], c["function"]["arguments"])
                 for c in result.get("tool_calls") or ()]
        return ModelReply(result.get("content"), None, calls, {})

    runner.execute = execute
    runtime = AgentRuntime(
        model=Mock(complete=reply), tools=ToolDispatcher(runner, AsyncMock(), AsyncMock()),
        context=ContextManager(Mock()), provider="deepseek", model_name="deepseek-flash",
        budget=RunBudget(RunBudgetConfig(warning_model_calls=2, finalization_model_calls=3, hard_model_calls=5)),
        recovery_prompt_rules=tuple(rules), max_steps=4, summarize=AsyncMock(), load_desktop_skill=AsyncMock(),
        trace=RuntimeTrace(record=AsyncMock(), stream=AsyncMock(), record_evidence=AsyncMock(),
                           observe_tool_result=Mock()),
    )
    with TemporaryDirectory() as folder:
        mirror = Path(folder) / "status.txt"
        mirror.write_text(code, encoding="utf-8")
        try:
            answer, _ = await runtime.run({"id": label, "mode": "normal"}, state, {})
        except RuntimePolicyError as exc:
            return exc.stop_reason
    return "passed" if observed and answer.strip() == code else "unverified_or_wrong_answer"


async def compare(complete, baseline: list[str], candidate: list[str]) -> dict:
    results = {}
    for index, task in enumerate(TASKS):
        pair = {}
        for variant in (("before", "after") if index % 2 else ("after", "before")):
            pair[variant] = await episode(task, candidate if variant == "after" else baseline, complete)
        results[task[0]] = pair
    return results
