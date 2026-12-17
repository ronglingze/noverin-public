from noverin.harness.tools.builtin import BuiltinOperations
from noverin.harness.tools.executor import ToolExecutor
from noverin.harness.tools.registry import BUILTIN_TOOLS, builtin_tool_definitions
from noverin.application.tool_services import ToolServices


def test_every_registered_tool_has_its_existing_handler():
    for name, registration in BUILTIN_TOOLS.items():
        assert registration.schema["function"]["name"] == name
        handler_owner = ToolServices if registration.service else (
            ToolExecutor if name in {"tool_search", "execute_code"} else BuiltinOperations
        )
        assert callable(getattr(handler_owner, registration.handler, None)), name

    normal = {tool["function"]["name"] for tool in builtin_tool_definitions()}
    plan = {tool["function"]["name"] for tool in builtin_tool_definitions("plan")}
    assert normal == set(BUILTIN_TOOLS)
    assert plan <= normal
