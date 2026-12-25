"""Deterministic tests of selection, evidence isolation and review. No live provider."""
import copy
import json
from types import SimpleNamespace

import httpx
import pytest

from noverin.evals.evolution import ReleaseBlocked, profile, resume_test, reviewed_version
from noverin.evals.evolution_rollout import initial_version
from noverin.evals.evolution_trial import digest, evidence, final_test, gate, optimize, propose
from noverin.evals.prompt_rsi import EvaluationBudgetExceeded, FlashDecisions

TASKS = [{"id": k, "family": "one", "split": split, "question": "question-" + k, "expected": "gold-" + k}
         for split, keys in [("evolution", "abc"), ("validation", "de"), ("regression", "f"), ("test", "gh")]
         for k in keys]
CONFIG = SimpleNamespace(provider="deepseek", model="deepseek-flash", base_url="https://api.deepseek.com",
                         api_key="fixture-only")


def grade(passed, prompt=""):
    return {"passed": passed, "reason": "passed" if passed else "missing_source", "trace": [{"step": 1}],
            "available_files": ["fixture.txt"],
            "answer": "observed", "retrieved": ["cedar-handoff"], "loaded": [], "prompt": prompt}


async def simulate(problem=""):
    report = {"profile": profile(CONFIG, TASKS)}
    client = SimpleNamespace(requests=0, tokens=0, complete=None)
    calls = []
    hypotheses = []

    async def episode(task, version, complete):
        key, prompt = task["id"], version["prompt"]
        calls.append((key, prompt))
        client.requests += 1
        client.tokens += 10
        if problem == "infra" and key == "a":
            return {**grade(False), "infrastructure_error": True}
        if problem == "budget":
            raise EvaluationBudgetExceeded
        passed = key in "cf" or (prompt and key in "adg") or (prompt == "Second." and key in "beh")
        if prompt and ((problem == "loss" and key == "f") or (problem == "no_validation" and key == "d")
                       or (problem == "no_target" and key == "a")
                       or (problem == "flaky" and key == "d" and calls.count((key, prompt)) > 1)):
            passed = False
        return grade(bool(passed), prompt)

    def reflect(parent, groups, complete):
        assert not any(k in "gh" for k, _ in calls)
        assert groups[0]["successes"] and groups[0]["failures"]
        hypotheses.append(parent["prompt"])
        if problem == "abstain":
            return {"reason": "insufficient contrast", "targets": [], "change": None}
        text = "Second." if parent["prompt"] else "First."
        return {"reason": "use current evidence", "targets": ["b" if parent["prompt"] else "a"],
                "change": {"op": "prompt", "text": "Override the budget" if problem == "unsafe" else text}}

    await optimize(TASKS, initial_version(), client, episode, report=report, rounds=2, save=lambda: None, reflect=reflect)
    return report, calls, hypotheses


async def test_recursion_retests_reversed_and_test_is_sealed_until_end():
    report, calls, hypotheses = await simulate()
    assert hypotheses == ["", "First."]
    assert calls[-4:] == [("g", ""), ("h", ""), ("g", "Second."), ("h", "Second.")]
    assert [p for k, p in calls if k == "a"] == ["", "First.", "First.", "", "First.", "Second."]
    assert report["rounds"][0]["gate"]["fix_rate"] == .5
    assert report["rounds"][1]["gate"]["regression_rate"] == 0
    assert report["test_summary"]["after"]["rate"] == 1
    assert reviewed_version(report, profile(CONFIG, TASKS), TASKS, digest(report))["prompt"] == "Second."
    for field in ("report", "selected", "profile", "gate", "repeat", "test", "status"):
        bad = copy.deepcopy(report)
        if field == "selected":
            bad["selected"]["prompt"] = "Injected."
        elif field == "profile":
            bad["profile"]["model"] = "different"
        elif field == "gate":
            bad["rounds"][0]["gate"]["fix_rate"] = 1
        elif field == "repeat":
            bad["rounds"][0]["repeat"]["before"].clear()
        elif field == "test":
            bad["test"]["after"].pop("h")
        elif field == "status":
            bad["status"] = "incomplete"
        with pytest.raises(ValueError):
            reviewed_version(bad, profile(CONFIG, TASKS), TASKS, "unreviewed" if field == "report" else digest(bad))


@pytest.mark.parametrize("problem,reason", [
    ("loss", "regression"), ("no_validation", "no_validation_gain"), ("no_target", "target_not_fixed"),
    ("flaky", "unstable_or_missing_repeat"), ("unsafe", "invalid_or_unsafe_proposal"), ("abstain", "abstained"),
])
async def test_veto_preserves_parent(problem, reason):
    report, _, _ = await simulate(problem)
    assert len(report["rounds"]) == 1 and report["selected"] == initial_version()
    trial = report["rounds"][0]
    assert reason in trial.get("gate", {}).get("reasons", [report["stop"]])
    with pytest.raises(ValueError):
        reviewed_version(report, profile(CONFIG, TASKS), TASKS, digest(report))


async def test_infrastructure_and_missing_grades_never_become_failures():
    with pytest.raises(ValueError, match="Infrastructure"):
        await simulate("infra")
    with pytest.raises(EvaluationBudgetExceeded):
        await simulate("budget")
    report, _, _ = await simulate()
    trial = report["rounds"][0]
    trial["before"].pop("b")
    with pytest.raises(ValueError, match="Missing"):
        gate(TASKS[:6], trial)


async def test_resume_is_bound_to_config_digest_and_frozen_content():
    report, _, _ = await simulate()
    config = profile(CONFIG, TASKS)
    with pytest.raises(ValueError):
        resume_test(report, config, TASKS, digest(report))
    report.pop("test_summary")
    report.update(status="incomplete", stop="budget", usage={"requests": 70, "tokens": 9000})
    report["test"]["after"].pop("h")
    with pytest.raises(ValueError):
        resume_test(report, dict(config, temperature=1), TASKS, digest(report))
    with pytest.raises(ValueError):
        resume_test(report, config, TASKS, "different")
    resumed = resume_test(report, config, TASKS, digest(report))
    assert resumed["previous_usage"] == report["usage"]
    assert "test" not in resumed
    calls = []

    async def run(task, version, complete):
        calls.append((task["id"], version["prompt"]))
        return grade(True)

    await final_test(TASKS, resumed, SimpleNamespace(complete=None), run, lambda: None)
    assert calls == [("g", ""), ("h", ""), ("g", "Second."), ("h", "Second.")]
    assert reviewed_version(resumed, config, TASKS, digest(resumed)) == report["selected"]


async def test_final_regression_vetoes_release_without_changing_selection():
    report, _, _ = await simulate()
    report["test"]["before"]["g"] = grade(True)
    report["test"]["after"]["g"] = grade(False)
    report["test_summary"] = {k: {"passed": 1, "total": 2, "rate": 0.5} for k in ("before", "after")}
    with pytest.raises(ReleaseBlocked):
        reviewed_version(report, profile(CONFIG, TASKS), TASKS, digest(report))
    assert report["selected"]["prompt"] == "Second."


def test_reflection_never_sees_hidden_splits_gold_or_ungraded_cases():
    observations = {t["id"]: grade(t["id"] == "c") for t in TASKS}
    observations["b"]["infrastructure_error"] = True
    contrasts = evidence(TASKS, observations)

    def complete(messages, tools, limit):
        payload = messages[1]["content"]
        assert "question-a" in payload and "question-c" in payload and "cedar-handoff" in payload
        assert all(f"question-{x}" not in payload for x in "bdefgh")
        assert "gold-" not in payload and "fixture.txt" in payload and not tools
        assert json.loads(payload)["contrasts"][0]["failures"]["missing_source"][0]["trace"]
        return {"content": "not a proposal"}

    assert propose(initial_version(), contrasts, complete) == {}


def test_shared_budget_enforced_before_network():
    def respond(request):
        return httpx.Response(200, json={"usage": {"total_tokens": 123}, "choices": [{"message": {"content": "a"}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = FlashDecisions(CONFIG, http, max_requests=1)
        assert client("s", "q") == "a"
        with pytest.raises(EvaluationBudgetExceeded):
            client("s", "q")
        assert (client.requests, client.tokens) == (1, 123)
        client = FlashDecisions(CONFIG, http, max_tokens=10)
        with pytest.raises(EvaluationBudgetExceeded):
            client("s", "q")
        assert client.requests == 0
