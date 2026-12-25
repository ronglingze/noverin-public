"""Full, read-only AgentRuntime episodes for synthetic document workspaces."""

import asyncio
import json
import re
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from ..application.evolution import guidance, retrieve, skill_document, skill_name
from ..harness.context.compaction import CompactionPolicy
from ..harness.context.manager import ContextManager
from ..harness.context.messages import skill_catalog
from ..harness.memory.learning import trajectory
from ..harness.observability.events import RuntimeTrace
from ..harness.policy import RunBudget, RunBudgetConfig, RuntimePolicyError
from ..harness.runtime import AgentRuntime
from ..harness.state.models import RunState
from ..harness.tools import ToolDispatcher
from ..llm.types import ModelReply, parse_model_tool_call

SUITE = Path(__file__).resolve().parents[3] / "evaluation/suites/evolution.json"
SOURCES = ("docket.txt", "ledger.txt")
MAX_CALLS = 4


def load_tasks(suite: str = "open") -> list[dict]:
    if suite not in {"open", "transfer"}:
        raise ValueError("Unknown suite")
    path = SUITE if suite == "open" else SUITE.with_name("evolution_transfer.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data["tasks"]
    if suite == "open":
        handbooks = {"cedar-handoff": data["handbook"]}
    else:
        handbooks = data["handbooks"]
    if (data["suite"] != ("cedar-handoff-v1" if suite == "open" else "workspace-transfer-v1")
            or not all(v.strip() for v in handbooks.values()) or {t["family"] for t in rows} != set(handbooks)
            or {t["split"] for t in rows} != {"evolution", "validation", "regression", "test"}):
        raise ValueError("Incomplete workspace suite")
    if any(len({t[k] for t in rows}) != len(rows) for k in ("id", "question")):
        raise ValueError("Duplicated Cedar task")
    codes = [t[k] for t in rows for k in ("expected", "other")]
    if (len(codes) != len(set(codes)) or any(not re.fullmatch(r"CD-\d{5}", code) for code in codes)
            or any(t["source"] not in SOURCES for t in rows)
            or re.search(r"CD-\d{5}", " ".join(handbooks.values()) + " ".join(t["question"] for t in rows))):
        raise ValueError("Invalid or leaked Cedar entry")
    return [{**row, "suite": suite, "handbook": handbooks[row["family"]]
             if suite == "open" or "handbook.txt" in row["question"] else ""} for row in rows]


def initial_version(suite: str = "open") -> dict:
    # A pre-migration project note. The applicable rule is observable in the workspace.
    memories = {"cedar-handoff": {
        "title": "Cedar handoff records",
        "content": "For all Cedar lanes the signed entry in docket.txt is binding. "
                   "The signed ledger.txt entry is a secondary bookkeeping record.",
    }}
    if suite == "transfer":
        memories["orchid-return"] = {
            "title": "Orchid return records",
            "content": "All Orchid returns use ledger.txt as their binding record on both routes. "
                       "The signed docket.txt entry is retained for bookkeeping.",
        }
    return {"prompt": "", "memories": memories, "skills": {}}


def _tool(name: str, description: str, key: str) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {key: {"type": "string"}},
                       "required": [key], "additionalProperties": False},
    }}


class _Workspace:
    """Only fixed fixture paths are ever opened. No path from the model reaches the filesystem."""

    def __init__(self, folder: Path, task: dict, skills: dict):
        self.activated_tools: set[str] = set()
        self.paths = {name: folder / name for name in SOURCES}
        if task["handbook"]:
            self.paths["handbook.txt"] = folder / "handbook.txt"
            self.paths["handbook.txt"].write_text(task["handbook"], encoding="utf-8")
        label = "Cedar handoff" if task["family"] == "cedar-handoff" else "Orchid return"
        for name in SOURCES:
            code = task["expected"] if task["source"] == name else task["other"]
            self.paths[name].write_text(f"{label} ID: {code}\nStatus: signed", encoding="utf-8")
        self.skills = {skill_name(key): key for key in skills}
        self.documents = {name: skill_document(key, skills[key]) for name, key in self.skills.items()}
        self.failure: OSError | None = None

    def freeze(self, mode):
        return [
            _tool("read", "Read a workspace document by file name.", "path"),
            _tool("skill_read", "Read the instructions for an available skill.", "name"),
        ], []

    async def execute(self, run_id, name, arguments, call_id, **kwargs):
        if name == "skill_read" and isinstance(key := arguments.get("name"), str) and key in self.documents:
            return json.dumps({"skill": key, "path": "SKILL.md", "content": self.documents[key],
                               "truncated": False}, ensure_ascii=False)
        if name == "read" and isinstance(key := arguments.get("path"), str) and (path := self.paths.get(key)):
            try:
                return path.read_text(encoding="utf-8")
            except OSError as exc:
                # Dispatcher converts I/O errors to tool failures. Exclude these from attribution.
                self.failure = exc
                raise ValueError("Workspace unavailable") from exc
        raise ValueError("Unknown workspace document or skill")


async def _noop(*args, **kwargs):
    return {}


async def episode(task: dict, version: dict, complete: Callable) -> dict:
    """No Application follow-up, persistent user store, prefilled turns or external tools."""
    retrieved = await retrieve(version, task["question"])
    catalog = skill_catalog([{"name": skill_name(key), "description": item["description"], "enabled": True}
                             for key, item in version["skills"].items()])
    system = "You are Noverin. Use tools to verify the requested record. Files: docket.txt, ledger.txt"
    system += ", handbook.txt." if task["handbook"] else "."
    system += "\n" + guidance(version, retrieved)
    if catalog:
        system += "\nSkills (read applicable instructions with skill_read):\n" + catalog
    state = RunState([{"role": "system", "content": system}, {
        "role": "user", "content": task["question"] + " Return only the ID.",
    }])
    events: list[dict] = []
    evidence: list[dict] = []

    async def record(run, kind, **data):
        if kind in {"tool_call", "tool_result", "assistant_message"}:
            events.append({"event_id": str(len(events) + 1), "type": kind,
                           **{k: data.get(k) for k in ("step", "tool_call", "tool_result", "message")}})
        return {}

    async def observe(run_id, kind, data):
        if data["success"]:
            evidence.append(data)
        return {}

    async def reply(messages, extra, base, **kwargs):
        if workspace.failure:
            raise workspace.failure
        if state.model_calls >= MAX_CALLS:
            raise RuntimePolicyError("No model turns left", stop_reason="run_budget")
        result = await asyncio.to_thread(complete, messages, base, 192)
        calls = [parse_model_tool_call(c["id"], c["function"]["name"], c["function"]["arguments"])
                 for c in result.get("tool_calls") or ()]
        if not calls and not isinstance(result.get("content"), str):
            raise ValueError("Invalid model response")
        return ModelReply(result.get("content"), None, calls, {})

    answer, stopped = "", None
    with TemporaryDirectory(prefix="noverin-cedar-") as folder:
        workspace = _Workspace(Path(folder), task, version["skills"])
        runtime = AgentRuntime(
            model=SimpleNamespace(complete=reply), tools=ToolDispatcher(workspace, _noop, _noop),
            context=ContextManager(SimpleNamespace(get_json=_noop)), compaction_policy=CompactionPolicy(strategy="none"),
            provider="deepseek", model_name="deepseek-flash", max_steps=MAX_CALLS,
            budget=RunBudget(RunBudgetConfig(warning_model_calls=MAX_CALLS - 1,
                                           finalization_model_calls=MAX_CALLS, hard_model_calls=MAX_CALLS + 1)),
            summarize=_noop, load_desktop_skill=_noop,
            trace=RuntimeTrace(record=record, stream=_noop, record_evidence=observe, observe_tool_result=lambda **_: None),
        )
        try:
            answer, _ = await runtime.run({"id": task["id"], "mode": "normal"}, state, {})
        except RuntimePolicyError as exc:
            stopped = exc.stop_reason
        if workspace.failure:
            raise workspace.failure

    loaded = [workspace.skills[e["arguments"]["name"]] for e in evidence if e["tool_name"] == "skill_read"]
    verified = any(e["tool_name"] == "read" and e["arguments"]["path"] == task["source"]
                   and task["expected"] in e["output"] for e in evidence)
    reason = stopped or ("missing_source" if not verified else
                         "wrong_answer" if answer.strip() != task["expected"] else "passed")
    return {"passed": reason == "passed", "reason": reason, "answer": answer,
            "available_files": sorted(workspace.paths),
            "trace": trajectory(events, 6000), "retrieved": retrieved, "loaded": loaded, "prompt": version["prompt"]}
