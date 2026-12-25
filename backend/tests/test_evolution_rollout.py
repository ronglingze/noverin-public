"""Cedar regression tests use a local model stub. No requests or user state."""

import copy
import json

import pytest

from noverin.evals.evolution_rollout import MAX_CALLS, episode, initial_version, load_tasks


def call(tool, **arguments):
    return {"tool_calls": [{"id": "request-" + tool, "type": "function",
                            "function": {"name": tool, "arguments": json.dumps(arguments)}}]}


def replies(*results):
    sequence = iter(results)
    return lambda *_: next(sequence)


def test_splits_do_not_share_tasks_or_receipts():
    rows = load_tasks()
    assert {t["split"] for t in rows} == {"evolution", "validation", "regression", "test"}
    assert len({t["id"] for t in rows}) == len(rows)
    assert len({t[k] for t in rows for k in ("expected", "other")}) == 2 * len(rows)
    assert all(t["expected"] not in t["question"] + t["handbook"] for t in rows)


async def test_transfer_has_fresh_ids_only_training_bulletins_and_no_cross_run_files():
    tasks = load_tasks("transfer")
    codes = {t[k] for t in tasks for k in ("expected", "other")}
    assert not codes.intersection(t[k] for t in load_tasks("open") for k in ("expected", "other"))
    assert len(tasks) == 20
    assert {t["family"] for t in tasks if t["handbook"]} == {"cedar-handoff", "orchid-return"}
    assert all(t["split"] == "evolution" for t in tasks if t["handbook"])
    version = initial_version("transfer")
    for task in (tasks[0], tasks[1]):
        row = await episode(task, version, replies(call("read", path="handbook.txt"), {"content": "unknown"}))
        outcome = next(t for t in row["trace"] if t["type"] == "tool_result")
        assert outcome["success"] == bool(task["handbook"])
        assert not row["passed"]


async def test_correct_guess_or_unrelated_read_is_not_independent_evidence():
    task = load_tasks()[0]
    version = initial_version()
    for reads in ([], [call("read", path="docket.txt")], [call("read", path="../ledger.txt")],
                  [call("exec_command", command="anything")]):
        result = await episode(task, version, replies(*reads, {"content": task["expected"]}))
        assert result["reason"] == "missing_source" and not result["passed"]
    result = await episode(task, version, replies(call("read", path="ledger.txt"), {"content": task["other"]}))
    assert result["reason"] == "wrong_answer"


async def test_actual_retrieval_skill_loading_and_observations_are_isolated():
    task = load_tasks()[0]
    version = initial_version()
    version["prompt"] = "Cross-check Cedar records."
    version["skills"]["cedar"] = {"description": "Use for Cedar", "instructions": "Read the applicable lane entry."}
    saved = copy.deepcopy(version)
    requests = []

    def model(messages, tools, limit):
        requests.append(json.dumps(messages))
        assert {d["function"]["name"] for d in tools} == {"read", "skill_read"}
        if len(requests) == 1:
            return call("skill_read", name="evolved-cedar")
        if len(requests) == 2:
            return call("read", path="handbook.txt")
        if len(requests) == 3:
            return call("read", path=task["source"])
        return {"content": task["expected"]}

    report = await episode(task, version, model)
    assert version == saved
    assert report["passed"] and report["retrieved"] == ["cedar-handoff"] and report["loaded"] == ["cedar"]
    assert version["prompt"] in requests[0] and "Use for Cedar" in requests[0]
    assert task["handbook"] not in requests[0] and task["expected"] not in requests[0]
    assert "Read the applicable" not in requests[0] and "Read the applicable" in requests[1]
    assert task["handbook"] in requests[2] and task["expected"] in requests[3]
    assert any(t.get("inputs", {}).get("path") == task["source"] for t in report["trace"])
    assert all(t["type"] != "model_request" for t in report["trace"])
    clean = await episode(task, {"prompt": "", "skills": {}, "memories": {}}, replies({"content": "unknown"}))
    assert not clean["retrieved"] and not clean["loaded"] and not clean["passed"]


async def test_calls_capped_and_infrastructure_failures_propagate():
    task = load_tasks()[0]
    paths = iter(["ledger.txt", "docket.txt"] * 2)
    result = await episode(task, initial_version(), lambda *_: call("read", path=next(paths)))
    assert result["reason"] == "run_budget"
    assert len([t for t in result["trace"] if t["type"] == "tool_result"]) == MAX_CALLS

    def unavailable(*args):
        raise TimeoutError

    with pytest.raises(TimeoutError):
        await episode(task, initial_version(), unavailable)
