"""Offline regression tests for fixture construction, scoring and the real MCP fixture."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from noverin.evals import micro
from noverin.evals.fixture_mcp import fixture_value
from noverin.harness.tools.mcp import McpManager


@pytest.fixture
def suites(monkeypatch):
    root = Path(__file__).resolve().parents[1] / "evaluation"
    monkeypatch.setattr(micro, "evaluation_root", lambda: root)
    return root


def test_fixed_micro_suites_and_memory_updates(suites, tmp_path):
    memory = micro.load_cases("memory10")
    tools = micro.load_cases("tools10")
    assert len(memory) == len(tools) == 10
    assert sum(c.get("repeat", 1) for c in tools) == 18
    case = memory[0]
    target, first, second = micro.prepare_memory(tmp_path, case)
    assert target.relative_to(tmp_path).as_posix() in first
    assert target.relative_to(tmp_path).as_posix() not in second
    assert len(list(target.parent.glob("*.txt"))) == 30
    assert micro.reference(case, "first") in target.read_text()
    assert micro.reference(case, "second") not in target.read_text()


async def test_micro_approves_only_readonly_bundled_fixture(suites, tmp_path):
    app = micro.MicroApplication(micro.task_settings(tmp_path), frozenset())
    app._ordinary_approval = AsyncMock(return_value=False)
    app.extensions.mcp.running["run"] = SimpleNamespace(servers={"fixture0": SimpleNamespace(
        config={"permission": "allowed", "args": ["-I", str(Path(micro.__file__).with_name("fixture_mcp.py").resolve())]},
        tools=[{"name": "lookup_001", "annotations": {"readOnlyHint": True}}],
    )})

    assert await app._request_approval(
        "run", "call", {"tool_name": "mcp__fixture0__lookup_001"}, "fixture read",
    ) is True
    assert await app._request_approval(
        "run", "call", {"tool_name": "mcp__fixture0__untrusted"}, "unknown tool",
    ) is False
    app._ordinary_approval.assert_awaited_once()


def test_code_fixture_has_independent_oracle(suites, tmp_path):
    case = next(c for c in micro.load_cases("tools10") if c["kind"] == "code_mode")
    _, expected, configs, allowed = micro.prepare_tools(tmp_path, case)
    assert not configs and allowed == {"read", "tool_search", "execute_code"}
    assert int(expected) == sum(line.startswith("MATCH ") for path in tmp_path.glob("*.txt")
                                for line in path.read_text().splitlines())


async def test_real_fixture_server(suites, tmp_path):
    import json

    case = {"kind": "disclosure", "servers": 1, "tools_per_server": 3, "target": 1}
    _, expected, configs, _ = micro.prepare_tools(tmp_path, case)
    manager = McpManager(tmp_path)
    try:
        await manager.start(configs)
        assert len(manager.tool_definitions()) == 3
        result = json.loads(await manager.call("mcp__fixture0__lookup_001", {}))
        assert result["structuredContent"]["value"] == expected == fixture_value(0, 1)
    finally:
        await manager.close()


def test_micro_scores_and_medians():
    assert micro.checked_score({"status": "completed"}, None, "a") is None
    trace = {"events": [{"type": "agent_completed", "message": {"content": "a"}}]}
    assert micro.checked_score({"status": "completed"}, trace, "a") == 1
    assert micro.checked_score({"status": "completed"}, trace, "b") == 0
    rows = [{"instance_id": f"case-r{i}", "case_id": "case", "repeat": i, "kind": "parallel",
             "method": "noverin", "ablation": "full", "suite": "tools10",
             "elapsed_seconds": seconds, "score": 1.0}
            for i, seconds in enumerate((1.0, 5.0, 2.0), 1)]
    report = micro.summarize_micro(rows)
    assert report["cases"] == 1 and report["trials"] == 3
    assert report["by_kind"]["parallel"]["mean_elapsed_seconds"] == 2.0
    assert report["by_kind"]["parallel"]["trial_success_rate"] == 1.0


def test_verified10_is_fixed_subset(suites):
    import json

    source = json.loads((suites / "suites" / "verified50.json").read_text())
    sample = json.loads((suites / "suites" / "verified10.json").read_text())
    assert sample["instance_ids"] == source["instance_ids"][::5]
    assert sample["context_window"] == 32768
