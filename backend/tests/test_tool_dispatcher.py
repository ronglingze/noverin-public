from unittest.mock import AsyncMock, Mock

from noverin.harness.tools import ToolDispatcher


async def test_argument_validation_and_failed_tool_is_not_retried():
    runner = Mock()
    runner.tool_definitions.return_value = ([{"function": {
        "name": "write", "parameters": {
            "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
        },
    }}], [])
    runner.execute = AsyncMock(side_effect=OSError("unable to write"))
    begin, finish = AsyncMock(), AsyncMock()
    dispatcher = ToolDispatcher(runner, begin, finish)

    call = {"id": "write-1", "name": "write", "arguments": {"path": 42}}
    invalid = await dispatcher.dispatch("run", 1, call, "normal")
    assert not invalid.success and invalid.error == "Invalid tool input at path (type)"
    begin.assert_not_awaited()
    runner.execute.assert_not_awaited()

    malformed = {"id": "list-1", "name": "ls", "arguments": {}, "argument_error": "Tool arguments must be a JSON object"}
    rejected = await dispatcher.dispatch("run", 1, malformed, "normal")
    assert not rejected.success and rejected.error == "Tool arguments must be a JSON object"
    runner.execute.assert_not_awaited()

    call["arguments"]["path"] = "output.txt"
    failed = await dispatcher.dispatch("run", 1, call, "normal")
    assert not failed.success and failed.error == "unable to write"
    begin.assert_awaited_once_with("run", 1, call)
    runner.execute.assert_awaited_once()
    finish.assert_awaited_once_with("run", 1, "write-1", "failed")
