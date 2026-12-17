"""Offline tests for the independent baseline (no API, Docker or VM)."""
from dataclasses import replace
from unittest.mock import AsyncMock

from noverin.config import Settings
from noverin.evals.react import execute_react
from noverin.evals.report import summarize
from noverin.harness.tools.dispatcher import ToolOutcomeUnknown
from noverin.llm.types import ModelReply


class Tools:
    activated_tools = {"read"}

    def freeze(self, mode):
        return ([{"type": "function", "function": {"name": "read", "parameters": {
            "type": "object", "properties": {"path": {"type": "string"}},
            "required": ["path"], "additionalProperties": False,
        }}}], [])

    tool_definitions = freeze

    async def execute(self, run_id, name, arguments, call_id, *, mode):
        return "file contents"


def settings(tmp_path, **kwargs):
    return replace(Settings(), data_dir=tmp_path / "data", workspace_dir=tmp_path / "workspace",
                   user_skills_dir=tmp_path / "skills", max_steps=5, run_hard_model_calls=8,
                   run_hard_tokens=0, **kwargs)


def reply(calls=None):
    return ModelReply("result", None, calls or [], {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14})


async def test_react_loop_preserves_observation_and_usage(tmp_path):
    model = AsyncMock()
    model.complete.side_effect = [
        reply([{"id": "call1", "name": "read", "arguments": {"path": "a.py"}}]), reply(),
    ]
    metrics, trace = await execute_react(settings(tmp_path), Tools(), "task", "Fix a.py", model=model)
    messages = model.complete.call_args_list[1].args[0]
    assert messages[1]["content"] == "Fix a.py"
    assert messages[-1]["content"] == "file contents"
    assert messages[-1]["tool_call_id"] == "call1"
    assert metrics["status"] == "completed"
    assert metrics["steps"] == 2
    assert metrics["usage"]["output_tokens"] == 8
    assert metrics["tool_successes"] == 1
    assert metrics["context_compactions"] == 0
    assert trace["trace"]["run_id"] == metrics["run_id"]
    summary = summarize([metrics])
    assert summary["mean_output_tokens"] == 8
    assert summary["mean_steps"] == 2
    assert summary["method"] == "react"


async def test_react_rejects_unknown_tool(tmp_path):
    model = AsyncMock()
    model.complete.side_effect = [reply([{"id": "bad", "name": "shell", "arguments": {}}]), reply()]
    tools = Tools()
    tools.execute = AsyncMock()
    metrics, _ = await execute_react(settings(tmp_path), tools, "task", "Fix", model=model)
    tools.execute.assert_not_awaited()
    assert metrics["tool_failures"] == 1


async def test_react_stops_after_uncertain_tool(tmp_path):
    model = AsyncMock()
    model.complete.return_value = reply([{"id": "c", "name": "read", "arguments": {"path": "a"}}])
    tools = Tools()
    tools.execute = AsyncMock(side_effect=ToolOutcomeUnknown("unknown"))
    metrics, _ = await execute_react(settings(tmp_path), tools, "task", "Fix", model=model)
    assert metrics["status"] == "failed"
    assert metrics["stop_reason"] == "tool_outcome_unknown"
    assert metrics["uncertain_tools"] == 1
    assert model.complete.await_count == 1


async def test_react_respects_step_limit(tmp_path):
    model = AsyncMock()
    model.complete.return_value = reply([{"id": "c", "name": "read", "arguments": {"path": "a"}}])
    config = replace(settings(tmp_path), max_steps=2)
    metrics, _ = await execute_react(config, Tools(), "task", "Fix", model=model)
    assert metrics["stop_reason"] == "max_steps"
    assert model.complete.await_count == 2


async def test_react_stops_before_context_overflow(tmp_path, monkeypatch):
    monkeypatch.setattr("noverin.evals.react.context_window", lambda *args: 8193)
    model = AsyncMock()
    metrics, _ = await execute_react(settings(tmp_path), Tools(), "task", "Fix", model=model)
    assert metrics["stop_reason"] == "context_limit"
    model.complete.assert_not_awaited()


async def test_react_stops_before_hard_token_budget(tmp_path):
    model = AsyncMock()
    config = replace(settings(tmp_path), run_hard_tokens=1)
    metrics, _ = await execute_react(config, Tools(), "task", "Fix", model=model)
    assert metrics["stop_reason"] == "run_budget"
    model.complete.assert_not_awaited()
