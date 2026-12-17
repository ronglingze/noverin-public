import json
from unittest.mock import AsyncMock, Mock

import pytest

from noverin.harness.memory.service import is_observation_tool
from noverin.harness.tools.code_mode import MAX_CALLS, execute_code
from noverin.harness.tools.dispatcher import ToolDispatcher, ToolOutcomeUnknown, ToolResult
from noverin.harness.tools.registry import BUILTIN_TOOLS


async def test_code_mode_chains_tools_and_returns_only_the_summary():
    dispatch = AsyncMock(side_effect=[
        ToolResult("one\ntwo", True, None, 1),
        ToolResult("three", True, None, 1),
    ])
    code = """
counts = {}
for path in ['a.py', 'b.py']:
    result = call_tool('read', {'path': path})
    assert result['success']
    counts[path] = len(result['output'].splitlines())
counts
"""
    result = json.loads(await execute_code(code, "parent", dispatch))
    assert result["result"] == {"a.py": 2, "b.py": 1}
    assert result["stdout"] == ""
    assert result["failed_child_call_ids"] == []
    calls = [call.args[0] for call in dispatch.await_args_list]
    assert [call["arguments"]["path"] for call in calls] == ["a.py", "b.py"]
    assert [call["id"] for call in calls] == result["child_call_ids"]
    assert len(set(result["child_call_ids"])) == 2
    assert all(call["id"].startswith("parent:code:") for call in calls)


@pytest.mark.parametrize("name", ["write", "exec_command", "execute_code", "tool_search", "mcp__other__get"])
async def test_code_mode_rejects_non_allowlisted_calls(name):
    dispatch = AsyncMock()
    with pytest.raises(PermissionError, match="permits only"):
        await execute_code(f"call_tool({name!r}, {{}})", "parent", dispatch)
    dispatch.assert_not_awaited()


async def test_code_mode_cannot_read_host_files_directly(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("must not escape", encoding="utf-8")
    dispatch = AsyncMock()
    with pytest.raises(PermissionError, match="only exposes"):
        await execute_code(f"open({str(secret)!r}).read()", "parent", dispatch)
    dispatch.assert_not_awaited()


async def test_code_mode_limits_calls_even_in_a_loop():
    dispatch = AsyncMock(return_value=ToolResult("ok", True, None, 1))
    code = f"for i in range({MAX_CALLS + 1}):\n    call_tool('ls', {{}})"
    with pytest.raises(ValueError, match="child-call limit"):
        await execute_code(code, "parent", dispatch)
    assert dispatch.await_count == MAX_CALLS


async def test_code_mode_preserves_child_errors_and_stops_on_uncertain_result():
    dispatch = AsyncMock(return_value=ToolResult("", False, "denied", 1))
    result = json.loads(await execute_code("call_tool('read', {'path': 'a.py'})", "parent", dispatch))
    assert result["result"]["error"] == "denied"
    assert result["failed_child_call_ids"] == result["child_call_ids"]
    dispatch = AsyncMock(return_value=ToolResult("", False, "lost", 1, uncertain=True))
    with pytest.raises(ToolOutcomeUnknown):
        await execute_code("call_tool('read', {'path': 'a.py'})", "parent", dispatch)


async def test_dispatcher_rejects_unavailable_and_invalid_child_schema():
    runner = Mock()
    runner.execute = AsyncMock()
    begin, finish = AsyncMock(), AsyncMock()
    dispatcher = ToolDispatcher(runner, begin, finish)
    definitions = {"read": BUILTIN_TOOLS["read"].schema["function"]}
    invalid = await dispatcher.dispatch("run", 1, {"id": "child", "name": "read",
                                                  "arguments": {"path": 123}}, "normal", definitions=definitions)
    assert not invalid.success and "Invalid tool input" in invalid.error
    unavailable = await dispatcher.dispatch("run", 1, {"id": "parent", "name": "execute_code",
                                                     "arguments": {"code": "1"}}, "normal", definitions=definitions)
    assert not unavailable.success
    begin.assert_not_awaited()
    runner.execute.assert_not_awaited()


def test_model_written_code_result_is_not_independent_memory_evidence():
    assert not is_observation_tool("execute_code")
    assert is_observation_tool("read")


async def test_code_mode_delegates_only_explicitly_allowed_mcp_aliases():
    dispatch = AsyncMock(return_value=ToolResult("receipt", True, None, 1))
    result = json.loads(await execute_code(
        "call_tool('mcp__demo__get', {'id': '123'})['output']",
        "parent", dispatch, readonly_mcp={"mcp__demo__get": "mcp__demo__get"},
    ))
    assert result["result"] == "receipt"
    assert dispatch.await_args.args[0]["name"] == "mcp__demo__get"
    with pytest.raises(PermissionError, match="permits only"):
        await execute_code("call_tool('mcp__demo__delete', {})", "parent", dispatch,
                           readonly_mcp={"mcp__demo__get": "mcp__demo__get"})
    assert dispatch.await_count == 1
