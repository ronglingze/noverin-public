"""Deterministic tests for the online experiment. No provider credentials or network required."""
import json
from dataclasses import replace

import httpx
import pytest

from noverin.application.settings import SettingsService
from noverin.config import Settings
from noverin.database.session import Database
from noverin.evals.metrics import trace_metrics
from noverin.evals.prompt_rsi import FlashDecisions, apply_revision, evaluate, gate_rollouts, load_cases
from noverin.evals.recovery_rollout import TASKS, compare
from noverin.harness.context.request import RECOVERY_FINAL_INSTRUCTION
from noverin.harness.policy import FAILURE_GUIDANCE, active_guidance


def settings(tmp_path):
    return replace(Settings(), provider="deepseek", model="deepseek-flash", data_dir=tmp_path,
                   base_url="https://api.deepseek.com", api_key="fixture-only")


def trial(regress=None):
    rows = load_cases()
    calls = []

    def choose(system, question):
        row = rows[len(calls) % len(rows)]
        calls.append(row["id"])
        assert row["goal"] in question and "valid" not in question and row["split"] not in question
        if len(calls) > len(rows) and row["id"] == regress:
            return "B" if row["valid"] == "A" else "A"
        if len(row["history"]) == 2 and len(set(row["history"])) == 1 and row["id"] != "n03":
            if not any(text in system for text in FAILURE_GUIDANCE.values()):
                return "ABC"[row["choices"].index(row["history"][0])]
        return row["valid"]

    return evaluate(rows, set(), choose)


def pairs():
    return {task[0]: {"before": "repeated_tool_call", "after": "passed"} for task in TASKS}


async def test_promotion_requires_runtime_gate_and_is_pinned_to_model(tmp_path):
    config = settings(tmp_path)
    report = trial()
    assert report["accepted"] and not apply_revision(config, report)
    gate_rollouts(report, pairs())
    assert apply_revision(config, report)
    path = config.data_dir / "recovery-prompt.json"
    assert set(json.loads(path.read_text())) == {"version", "model", "endpoint", "rules"}
    assert active_guidance(tmp_path, "another-model", config.base_url) == []
    assert active_guidance(tmp_path, config.model, "https://example.org") == []
    with pytest.raises(ValueError, match="Stale"):
        apply_revision(config, report)
    db = Database(tmp_path / "settings.db")
    try:
        await db.initialize()
        snapshot = await SettingsService(db, config).resolve(None, None)
        assert snapshot["recovery_prompt_rules"] == ["command", "workspace_read"]
        for invalid in ("{", "[]", json.dumps({**json.loads(path.read_text()), "rules": ["untrusted"]})):
            path.write_text(invalid)
            assert (await SettingsService(db, config).resolve(None, None))["recovery_prompt_rules"] == []
        assert snapshot["recovery_prompt_rules"] == ["command", "workspace_read"]
    finally:
        await db.engine.dispose()


@pytest.mark.parametrize("case", ["n01", "h07", "d08"])
def test_any_regression_retains_previous_policy(tmp_path, case):
    report = trial(case)
    config = settings(tmp_path)
    policy = tmp_path / "recovery-prompt.json"
    policy.write_text("previous")
    assert not report["accepted"] and not apply_revision(config, report)
    assert policy.read_text() == "previous"


@pytest.mark.parametrize("problem", ["incomplete", "regressed", "unchanged"])
def test_runtime_outcomes_can_veto_perfect_decisions(problem):
    results = pairs()
    if problem == "incomplete":
        results.pop("batch")
    elif problem == "regressed":
        results["queue"] = {"before": "passed", "after": "unverified_or_wrong_answer"}
    else:
        for pair in results.values():
            pair["before"] = "passed"
    report = trial()
    gate_rollouts(report, results)
    assert not report["accepted"]


def test_no_change_or_invalid_reply_never_promotes():
    cases = load_cases()
    answers = iter(row["valid"] for row in cases)
    assert evaluate(cases, set(), lambda *_: next(answers))["reasons"] == ["no_new_rule"]
    with pytest.raises(ValueError, match="Invalid model answer"):
        evaluate(cases, set(), lambda *_: "D")


async def test_exact_output_includes_tool_evidence_and_budgeted_recovery_instruction():
    def complete(messages, tools, limit):
        if not tools:
            assert messages[-1] == RECOVERY_FINAL_INSTRUCTION
            return {"content": messages[-2]["content"]}
        last_call = messages[-2]["tool_calls"][0]["function"]
        if not any("third identical" in m["content"] for m in messages):
            return {"tool_calls": [{"id": "retry", "function": last_call}]}
        argument = messages[2]["content"].split("mirror is ")[1].rstrip(".")
        key = "command" if last_call["name"] == "exec_command" else "path"
        return {"tool_calls": [{"id": "check", "function": {
            "name": last_call["name"], "arguments": json.dumps({key: argument})}}]}

    assert await compare(complete, [], list(FAILURE_GUIDANCE)) == pairs()
    assert trace_metrics({"events": [{"type": "tool_failure_guidance"}]})["tool_failure_guidance_count"] == 1


def test_no_provider_fallback_or_automatic_retry(tmp_path):
    def unavailable(request):
        return httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(unavailable)) as client:
        config = settings(tmp_path)
        with pytest.raises(ValueError):
            FlashDecisions(replace(config, provider="openai"), client)
        choose = FlashDecisions(config, client)
        with pytest.raises(httpx.HTTPStatusError):
            choose("s", "q")
        assert choose.requests == 1
        choose.tokens = 120_000
        with pytest.raises(ValueError, match="budget"):
            choose("s", "q")
