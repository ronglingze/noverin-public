from unittest.mock import AsyncMock, Mock

import pytest

from noverin.harness.context.manager import ContextManager
from noverin.harness.observability.events import RuntimeTrace
from noverin.harness.policy import FAILURE_GUIDANCE, RunBudget, RunBudgetConfig, RuntimePolicyError
from noverin.harness.runtime import AgentRuntime
from noverin.harness.state.models import RunState
from noverin.harness.tools import ToolDispatcher
from noverin.harness.tools.desktop import DESKTOP_PRESS
from noverin.harness.tools.dispatcher import ToolOutcomeUnknown
from noverin.harness.tools.registry import BUILTIN_TOOLS
from noverin.llm.types import ModelReply


def request(*calls):
    return ModelReply(None, None, [
        {"id": str(index), "name": name, "arguments": args} for index, (name, args) in enumerate(calls)
    ], {})


@pytest.fixture
def runtime():
    runner = Mock(activated_tools=set())
    runner.freeze.return_value = ([BUILTIN_TOOLS[name].schema for name in ("read", "ls", "write")], [])
    runner.execute = AsyncMock()
    return AgentRuntime(
        model=Mock(complete=AsyncMock()), tools=ToolDispatcher(runner, AsyncMock(), AsyncMock()),
        context=ContextManager(Mock()), budget=RunBudget(), provider="test", model_name="fixture",
        recovery_prompt_rules=("workspace_read", "command"),
        max_steps=8, summarize=AsyncMock(), load_desktop_skill=AsyncMock(),
        trace=RuntimeTrace(record=AsyncMock(), stream=AsyncMock(), record_evidence=AsyncMock(),
                           observe_tool_result=Mock()),
    )


async def run(runtime):
    state = RunState([{"role": "system", "content": "Test"}, {"role": "user", "content": "Find the file"}])
    return await runtime.run({"id": "run", "mode": "normal"}, state, {})


def guidance_events(runtime):
    return [item.kwargs for item in runtime.trace.record.await_args_list if item.args[1] == "tool_failure_guidance"]


async def test_parallel_failures_trigger_one_budgeted_hint_then_real_file_is_found(runtime, tmp_path):
    (tmp_path / "result.txt").write_text("needle", encoding="utf-8")

    async def execute(run_id, name, arguments, call_id, **kwargs):
        if name == "ls":
            return next(tmp_path.iterdir()).name
        return (tmp_path / arguments["path"]).read_text(encoding="utf-8")

    async def complete(messages, *args, **kwargs):
        step = runtime.model.complete.await_count
        system = [m["content"] for m in messages if m["role"] == "system"]
        assert "private-path" not in str(system)
        guided = FAILURE_GUIDANCE["workspace_read"] in str(system)
        assert guided == (step == 3)
        if step <= 2:
            return request(("read", {"path": f"private-path-{step}"}), ("read", {"path": "missing"}))
        if guided:
            return request(("ls", {}))
        if step == 4:
            return request(("read", {"path": messages[-1]["content"]}))
        return ModelReply(messages[-1]["content"], None, [], {})

    runtime.tools.runner.execute.side_effect = execute
    runtime.model.complete.side_effect = complete
    assert await run(runtime) == ("needle", 5)
    assert guidance_events(runtime) == [{"step": 3, "failure_kind": "workspace_read", "consecutive_rounds": 2}]
    system_tokens = [item.kwargs["context"]["breakdown"]["system"]
                     for item in runtime.trace.record.await_args_list if item.args[1] == "context_prepared"]
    assert system_tokens[1] < system_tokens[2] > system_tokens[3]


async def test_budget_finalization_supersedes_guidance(runtime):
    runtime.run_budget = RunBudget(RunBudgetConfig(
        warning_model_calls=1, finalization_model_calls=2, hard_model_calls=4,
    ))
    runtime.tools.runner.execute.side_effect = ValueError("missing file")
    read = request(("read", {"path": "missing"}))
    runtime.model.complete.side_effect = [read, read, ModelReply("Blocked", None, [], {})]
    assert await run(runtime) == ("Blocked", 3)
    messages, extra_tools, base_tools = runtime.model.complete.await_args.args
    assert not extra_tools and not base_tools
    assert FAILURE_GUIDANCE["workspace_read"] not in str(messages)
    assert not guidance_events(runtime)


@pytest.mark.parametrize("change_path", [False, True])
async def test_guidance_does_not_extend_existing_loop_limits(runtime, change_path):
    runtime.tools.runner.execute.side_effect = ValueError("missing file")
    runtime.model.complete.side_effect = [
        request(("read", {"path": str(i) if change_path else "missing"})) for i in range(3)
    ]
    with pytest.raises(RuntimePolicyError) as error:
        await run(runtime)
    assert error.value.stop_reason == ("repeated_tool_failure" if change_path else "repeated_tool_call")
    assert runtime.tools.runner.execute.await_count == (3 if change_path else 2)
    assert len(guidance_events(runtime)) == 1


@pytest.mark.parametrize("error", [PermissionError("Denied by permission policy"), ToolOutcomeUnknown("timeout")])
async def test_denied_or_unresolved_actions_do_not_trigger_guidance(runtime, error):
    runtime.tools.runner.execute.side_effect = error
    write = request(("write", {"path": "target", "content": "data"}))
    runtime.model.complete.side_effect = [write, write, ModelReply("Blocked", None, [], {})]
    assert await run(runtime) == ("Blocked", 3)
    assert runtime.tools.runner.execute.await_count == (1 if isinstance(error, ToolOutcomeUnknown) else 2)
    assert not guidance_events(runtime)


async def test_mixed_success_resets_streak_and_desktop_calls_are_exempt(runtime):
    failure = ValueError("missing file")
    runtime.tools.runner.execute.side_effect = [failure, failure, "found", failure]
    read = ("read", {"path": "missing"})
    desktop = request((DESKTOP_PRESS, {}))
    runtime.model.complete.side_effect = [
        request(read), request(read, ("ls", {})), request(read), desktop, desktop, desktop,
        ModelReply("Blocked", None, [], {}),
    ]
    assert await run(runtime) == ("Blocked", 7)
    assert not guidance_events(runtime)
