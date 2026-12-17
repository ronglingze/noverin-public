"""Tool identities in stored history and provider-compatible names."""

import hashlib
import re
from base64 import urlsafe_b64encode
from collections.abc import Callable

PROVIDER_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
MCP_SERVER_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

LEGACY_TOOL_NAMES = {
    "read_file": "read",
    "write_file": "write",
    "list_files": "ls",
    "shell": "exec_command",
    "tool_catalog": "tool_search",
    "remember": "memory_propose",
    "memory_create": "memory_propose",
    "publish_file": "publish_artifact",
    "artifact_publish": "publish_artifact",
    "get_current_time": "time_now",
}

# Only carry rules across when the source tool already had the same approval policy.
LEGACY_PERMISSION_NAMES = {"write": "write_file", "exec_command": "shell", "memory_propose": "memory_create"}


def canonical_tool_name(name: str) -> str:
    return LEGACY_TOOL_NAMES.get(name, name)


def mcp_tool_name(server: str, tool: str) -> str:
    # A trailing underscore would otherwise overlap the separator. Server IDs
    # cannot contain a hyphen, so the escape cannot alias an existing ID.
    return f"mcp__{server}{'-' if server.endswith('_') else ''}__{tool}"


def valid_mcp_server_name(name: str) -> bool:
    return "__" not in name and MCP_SERVER_NAME.fullmatch(name) is not None


def mcp_tool_parts(name: str) -> tuple[str, str]:
    _, server, tool = name.split("__", 2)
    return server.removesuffix("-"), tool


def model_tool_name(name: str) -> str:
    if not name.startswith("mcp__") or PROVIDER_TOOL_NAME.fullmatch(name):
        return name
    digest = urlsafe_b64encode(hashlib.sha256(name.encode()).digest()).decode().rstrip("=")
    # The dash immediately after mcp__ is outside the server ID namespace.
    return f"mcp__-{digest}"


def rename_tool_message(message: dict, rename: Callable[[str], str]) -> dict:
    if message.get("role") == "tool" and message.get("name"):
        return {**message, "name": rename(message["name"])}
    if message.get("tool_calls"):
        return {**message, "tool_calls": [
            {**call, "function": {**call["function"], "name": rename(call["function"]["name"])}}
            for call in message["tool_calls"]
        ]}
    return message
