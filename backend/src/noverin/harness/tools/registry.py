"""Built-in tool catalog: model schema, handler name, and policy in one place."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, NamedTuple, Protocol

from ..security.permissions import ApprovalDecision, PermissionDecision
from .ripgrep import MAX_MATCHES

ApprovalPolicy = str | Callable[[dict[str, Any]], str | None] | None


class ApprovalGate(Protocol):
    async def __call__(
        self, run_id: str, call_id: str, arguments: dict[str, Any], reason: str,
        *, desktop: dict[str, Any] | None = None, default: PermissionDecision = "ask",
        workspace_write: str | None = None,
        permission_context: dict[str, Any] | None = None,
    ) -> ApprovalDecision: ...


class ToolRegistration(NamedTuple):
    schema: dict[str, Any]
    handler: str
    approval: ApprovalPolicy
    service: bool
    core: bool
    plan: bool


def _tool(
    handler: str, name: str, description: str, properties: dict[str, Any],
    required: Sequence[str] = (), *, approval: ApprovalPolicy = None, service: bool = False,
    core: bool = False, plan: bool = False, one_of: Sequence[str] = (),
) -> ToolRegistration:
    schema: dict[str, Any] = {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False},
        },
    }
    if one_of:
        schema["function"]["parameters"]["oneOf"] = [{"required": [field]} for field in one_of]
    return ToolRegistration(schema, handler, approval, service, core, plan)


def _http_approval(arguments: dict[str, Any]) -> str | None:
    method = str(arguments.get("method") or "GET").upper()
    return None if method in {"GET", "HEAD"} else f"发送 {method} 网络请求"


PATH = {"type": "string", "minLength": 1, "description": "Path inside the current workspace."}
RESULT_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_MATCHES, "default": 50}
PERSISTENCE_APPROVAL = "执行持久化操作 {name}"


# Keep schema, handler and permission policy in one registration.
BUILTIN_TOOLS = {entry.schema["function"]["name"]: entry for entry in (
    _tool(
        "_read", "read", "Read UTF-8 text from a workspace file. Use offset and limit to page through long files.",
        {"path": PATH, "offset": {"type": "integer", "minimum": 1, "default": 1, "description": "One-based starting line."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 2000, "description": "Maximum lines to read."}},
        ["path"], core=True, plan=True,
    ),
    _tool(
        "_write", "write", "Create a workspace file or overwrite its entire contents with UTF-8 text.",
        {"path": PATH, "content": {"type": "string"}}, ["path", "content"], core=True, approval="写入工作区文件",
    ),
    _tool(
        "_edit", "edit", "Replace exact text in an existing UTF-8 workspace file. Each oldText must match once; overlapping edits fail.",
        {"path": PATH, "edits": {"type": "array", "minItems": 1, "maxItems": 50, "items": {
            "type": "object", "additionalProperties": False, "required": ["oldText", "newText"],
            "properties": {"oldText": {"type": "string", "minLength": 1, "maxLength": 128_000},
                           "newText": {"type": "string", "maxLength": 128_000}},
        }}}, ["path", "edits"], core=True, approval="局部修改工作区文件",
    ),
    _tool("_ls", "ls", "List the immediate children of a workspace directory.", {"path": PATH}, core=True, plan=True),
    _tool(
        "_grep", "grep", "Search workspace text files recursively for a literal string. Return paths, line numbers and matching text.",
        {"pattern": {"type": "string", "minLength": 1, "maxLength": 500},
         "path": PATH, "glob": {"type": "string", "minLength": 1, "maxLength": 300},
         "case_sensitive": {"type": "boolean", "default": True}, "limit": RESULT_LIMIT},
        ["pattern"], core=True, plan=True,
    ),
    _tool(
        "_find", "find", "Find workspace files recursively by a relative glob such as **/*.py.",
        {"pattern": {"type": "string", "minLength": 1, "maxLength": 300}, "path": PATH, "limit": RESULT_LIMIT},
        ["pattern"], core=True, plan=True,
    ),
    _tool(
        "_exec_command", "exec_command",
        "Execute a shell command in the workspace after human approval. Supports pipes, redirects, quoting and &&. "
        "For GUI apps use tool_search('computer') and agent-desktop desktop_snapshot; do not automate the GUI through osascript or ps.",
        {"command": {"type": "string"}, "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "default": 120}},
        ["command"], core=True, approval="执行本地命令",
    ),
    _tool(
        "_publish_artifact", "publish_artifact", "Publish exactly one workspace file or public HTTP(S) URL as a deliverable.",
        {"path": PATH, "url": {"type": "string", "minLength": 1},
         "title": {"type": "string"}, "description": {"type": "string"}},
        ["title"], one_of=("path", "url"),
    ),
    _tool("_time_now", "time_now", "Return the current time in an IANA timezone.", {"timezone": {"type": "string"}}, core=True, plan=True),
    _tool(
        "_run_web_search", "web_search",
        "Search the web and return titles, URLs and snippets.",
        {"query": {"type": "string"}, "limit": {"type": "integer"}},
        ["query"], core=True, plan=True,
    ),
    _tool(
        "_run_http_request", "http_request",
        "Perform an HTTP request to a public URL.",
        {"url": {"type": "string"}, "method": {"type": "string"}, "headers": {"type": "object"}, "body": {"type": "string"}},
        ["url"], approval=_http_approval,
    ),
    _tool(
        "_tool_history_search", "history_search", "Search prior messages in this conversation.", {"query": {"type": "string"}, "limit": {"type": "integer"}}, ["query"],
        service=True, plan=True,
    ),
    _tool("_tool_history_read", "history_read", "Read a range of prior conversation messages.", {"offset": {"type": "integer"}, "limit": {"type": "integer"}}, service=True, plan=True),
    _tool(
        "_tool_session_search", "session_search", "Search past conversations within the current project.",
        {"query": {"type": "string"}, "limit": {"type": "integer"}}, ["query"],
        service=True, plan=True,
    ),
    _tool("_tool_memory_list", "memory_list", "List active long-term memories (human-reviewed or automatically learned; verify before reuse).", {"status": {"const": "active"}}, service=True, plan=True),
    _tool("_tool_memory_search", "memory_search", "Search active project and user-shared memories by task or query; returns previews and IDs for memory_read.",
          {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, ["query"], service=True, plan=True),
    _tool("_tool_memory_read", "memory_read", "Read one long-term memory record.", {"memory_id": {"type": "string"}}, ["memory_id"], service=True, plan=True),
    _tool(
        "_tool_memory_propose", "memory_propose",
        "Propose a durable long-term memory for human review.",
        {"title": {"type": "string"}, "summary": {"type": "string"}, "content": {"type": "string"}},
        ["title", "summary", "content"],
        service=True, approval=PERSISTENCE_APPROVAL,
    ),
    _tool(
        "_tool_memory_update", "memory_update",
        "Propose a revision of a project memory. An active memory stays available until review of its revision.",
        {"memory_id": {"type": "string"}, "title": {"type": "string"}, "summary": {"type": "string"}, "content": {"type": "string"}},
        ["memory_id"],
        service=True, approval=PERSISTENCE_APPROVAL,
    ),
    _tool("_tool_memory_archive", "memory_archive", "Archive a long-term memory.", {"memory_id": {"type": "string"}, "reason": {"type": "string"}}, ["memory_id"], service=True, approval=PERSISTENCE_APPROVAL),
    _tool(
        "_tool_core_memory_update", "core_memory_update", "Propose a core-memory entry for human review.", {"key": {"type": "string"}, "value": {"type": "string"}}, ["key", "value"],
        service=True, approval=PERSISTENCE_APPROVAL,
    ),
    _tool("_tool_core_memory_remove", "core_memory_remove", "Remove one core-memory entry.", {"key": {"type": "string"}}, ["key"], service=True, approval=PERSISTENCE_APPROVAL),
    _tool(
        "_tool_task_create", "task_create",
        "Create a tracked task with structured steps.",
        {
            "title": {"type": "string"},
            "goal": {"type": "string"},
            "description": {"type": "string"},
            "steps": {"type": "array", "items": {"type": "object"}},
            "constraints": {"type": "array", "items": {"type": "string"}},
            "success_criteria": {"type": "array", "items": {"type": "string"}},
        },
        ["title", "goal"],
        service=True, core=True, plan=True,
    ),
    _tool(
        "_tool_task_update", "task_update",
        "Update task state, facts or steps.",
        {
            "task_id": {"type": "string"},
            "status": {"type": "string"},
            "description": {"type": "string"},
            "title": {"type": "string"},
            "priority": {"type": "string"},
            "state": {"type": "array"},
            "key_facts": {"type": "array"},
            "steps": {"type": "array", "items": {"type": "object"}},
        },
        ["task_id"],
        service=True, core=True, plan=True,
    ),
    _tool("_tool_task_get", "task_get", "Read a tracked task.", {"task_id": {"type": "string"}}, ["task_id"], service=True, core=True, plan=True),
    _tool("_tool_task_list", "task_list", "List tracked tasks.", {"status": {"type": "string"}, "limit": {"type": "integer"}}, service=True, core=True, plan=True),
    _tool("_tool_wiki_search", "wiki_search", "Search reviewed project Wiki entries.", {"query": {"type": "string"}, "limit": {"type": "integer"}}, ["query"], service=True, plan=True),
    _tool("_tool_wiki_read", "wiki_read", "Read one reviewed project Wiki entry.", {"entry_id": {"type": "string"}}, ["entry_id"], service=True, plan=True),
    _tool(
        "_tool_wiki_propose", "wiki_propose", "Propose a project fact or reusable experience for human review.",
        {"title": {"type": "string"}, "summary": {"type": "string"}, "content": {"type": "string"},
         "source_type": {"type": "string"}, "source_ref": {"type": "string"},
         "applicability": {"type": "string"}, "supersedes_id": {"type": "string"}},
        ["title", "summary", "content", "source_type", "source_ref", "applicability"],
        service=True,
    ),
    _tool(
        "_tool_skill_read", "skill_read", "Read the instructions for an available skill.", {"name": {"type": "string"}, "scope": {"type": "string"}}, ["name"],
        service=True,
    ),
    _tool(
        "_tool_skill_resource_read", "skill_resource_read",
        "Read a resource inside an installed skill.",
        {"name": {"type": "string"}, "path": {"type": "string"}, "scope": {"type": "string"}},
        ["name", "path"],
        service=True,
    ),
    _tool(
        "_tool_evidence_search", "evidence_search",
        "Search durable run evidence.",
        {"query": {"type": "string"}, "run_id": {"type": "string"}, "kind": {"type": "string"}, "limit": {"type": "integer"}},
        ["query"],
        service=True, plan=True,
    ),
    _tool("_tool_evidence_read", "evidence_read", "Read one evidence record.", {"evidence_id": {"type": "string"}}, ["evidence_id"], service=True, plan=True),
    _tool(
        "_tool_automation_create", "automation_create",
        "Create a once, interval or cron automation.",
        {
            "title": {"type": "string"},
            "prompt": {"type": "string"},
            "kind": {"type": "string", "enum": ["once", "interval", "cron"]},
            "conversation_id": {"type": "string"},
            "run_at": {"type": "string"},
            "interval_seconds": {"type": "integer"},
            "cron_expr": {"type": "string"},
            "timezone": {"type": "string"},
        },
        ["title", "prompt", "kind"],
        service=True, approval=PERSISTENCE_APPROVAL,
    ),
    _tool("_tool_automation_list", "automation_list", "List automations.", {}, service=True),
    _tool("_tool_automation_get", "automation_get", "Read an automation.", {"automation_id": {"type": "string"}}, ["automation_id"], service=True),
    _tool("_tool_automation_pause", "automation_pause", "Pause an automation.", {"automation_id": {"type": "string"}}, ["automation_id"], service=True, approval=PERSISTENCE_APPROVAL),
    _tool("_tool_automation_resume", "automation_resume", "Resume an automation.", {"automation_id": {"type": "string"}}, ["automation_id"], service=True, approval=PERSISTENCE_APPROVAL),
    _tool("_tool_automation_cancel", "automation_cancel", "Cancel an automation.", {"automation_id": {"type": "string"}}, ["automation_id"], service=True, approval=PERSISTENCE_APPROVAL),
    _tool(
        "_execute_code", "execute_code",
        "Code Mode: run a bounded Python snippet to chain, filter or aggregate read-only workspace tools. "
        "Use call_tool(name, arguments) synchronously for read, ls, grep, find or visible MCP tools with a read-only hint. "
        "Each call returns {call_id, success, output, error}; check success and tool-specific truncation. "
        "Only tools visible in this model request are allowed. Return a JSON-compatible final expression; "
        "do not use direct filesystem access, shell commands, writes or desktop tools.",
        {"code": {"type": "string", "minLength": 1, "maxLength": 16000}}, ["code"],
    ),
    _tool(
        "_tool_search", "tool_search", "Find and activate additional tools for this run by name or natural-language capability (hybrid search).",
        {"query": {"type": "string", "description": "Capability to find, for example memory, session search, HTTP, evidence, automation, MCP."}},
        ["query"], core=True, plan=True,
    ),
)}
def builtin_tool_definitions(mode: str = "normal") -> list[dict[str, Any]]:
    return [tool.schema for tool in BUILTIN_TOOLS.values() if mode != "plan" or tool.plan]
