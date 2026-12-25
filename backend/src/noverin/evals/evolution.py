"""Offline text evolution. Only the separate, reviewed apply command changes new Runs."""

import argparse
import asyncio
import json
import os
import re
import time
from pathlib import Path
from uuid import uuid4

import httpx

from ..application.evolution import REVIEW_CHECKS, publish
from ..config import Settings
from .evolution_rollout import MAX_CALLS, episode, initial_version, load_tasks
from .evolution_trial import DEV, candidate, digest, final_test, gate, optimize, summary
from .prompt_rsi import EvaluationBudgetExceeded, FlashDecisions


def profile(settings: Settings, tasks: list[dict]) -> dict:
    return {"schema": 1, "suite": digest(tasks), "name": tasks[0].get("suite", "open"),
            "model": settings.model, "provider": settings.provider,
            "endpoint": settings.base_url.rstrip("/"), "api": "chat_completions", "temperature": 0,
            "thinking": False, "tools": ["read", "skill_read"], "max_calls": MAX_CALLS, "learning": False}


def _replay(report: dict, config: dict, tasks: list[dict], approved_digest: str) -> dict:
    """Rebuild the accepted chain, never trust an 'accepted' flag or hand-edited selected text."""
    if (digest(report) != approved_digest
            or report.get("profile") != config or config["provider"] != "deepseek"
            or report.get("initial") != initial_version(config["name"])):
        raise ValueError("Incomplete, changed or incompatible report")
    dev = [t for t in tasks if t["split"] in DEV]
    version = initial_version(config["name"])
    for i, trial in enumerate(report["rounds"], 1):
        if trial["parent"] != digest(version) or trial["round"] != i:
            raise ValueError("Broken version chain")
        summary(dev, trial["before"])
        if "gate" not in trial:
            if i != len(report["rounds"]):
                raise ValueError("Missing decision")
            break
        child = candidate(version, trial["proposal"], dev, trial["before"])
        decision = gate(dev, trial)
        if child is None or trial["candidate"] != child or decision != trial["gate"]:
            raise ValueError("Changed decision or edit")
        if not decision["accepted"]:
            if i != len(report["rounds"]):
                raise ValueError("Unexpected continuation after rejection")
            break
        version = child
    if version != report["selected"]:
        raise ValueError("Selected version mismatch")
    return version


class ReleaseBlocked(ValueError):
    """An offline selection must also pass the separate release checks."""


def test_changes(report: dict) -> dict:
    before, after = report["test"]["before"], report["test"]["after"]
    passed = {k for k in before if before[k]["passed"]}
    final = {k for k in after if after[k]["passed"]}
    return {"fixed": len(final - passed), "regressed": len(passed - final),
            "regression_rate": len(passed - final) / len(passed) if passed else None}


def reviewed_version(report: dict, config: dict, tasks: list[dict], approved_digest: str) -> dict:
    if report.get("status") != "complete":
        raise ValueError("Incomplete report")
    version = _replay(report, config, tasks, approved_digest)
    if version == initial_version(config["name"]):
        raise ValueError("No matching accepted update")
    test = [t for t in tasks if t["split"] == "test"]
    for arm in ("before", "after"):
        if summary(test, report["test"][arm])["all"] != report["test_summary"][arm]:
            raise ValueError("Missing independent test")
    # This is a release veto only. Never feed test results back to the optimizer.
    if test_changes(report)["regressed"]:
        raise ReleaseBlocked("Independent test regression blocks release")
    return version


def read_report(root: Path, run_id: str) -> dict:
    if not re.fullmatch("[0-9a-f]{32}", run_id):
        raise ValueError("Invalid experiment ID")
    return json.loads((root / run_id / "report.json").read_text(encoding="utf-8"))


def resume_test(previous: dict, config: dict, tasks: list[dict], expected: str) -> dict:
    if (previous.get("status") != "incomplete" or previous.get("stop") != "budget"
            or "test" not in previous or "test_summary" in previous):
        raise ValueError("Only a budget interruption during final testing can be resumed")
    frozen = _replay(previous, config, tasks, expected)
    return {"profile": config, "rounds": previous["rounds"], "status": "running",
            "initial": previous["initial"], "selected": frozen, "stop": "resumed_test",
            "previous_digest": expected, "previous_usage": previous["usage"]}


def compact(report: dict) -> dict:
    return {"status": report["status"], "stop": report.get("stop"), "usage": report["usage"],
            "rounds": [{"round": t["round"], "baseline": t.get("baseline"),
                        "operation": (t.get("proposal", {}).get("change") or {}).get("op")
                        if isinstance(t.get("proposal", {}).get("change"), dict) else None,
                        "decision": {k: v for k, v in t.get("gate", {}).items()
                                     if k not in {"improved", "regressed", "baseline"}}} for t in report["rounds"]],
            "test": report.get("test_summary"),
            "test_pairs": test_changes(report) if report["status"] == "complete" else None}


async def experiment(args, settings: Settings, root: Path) -> int:
    tasks = load_tasks(args.suite)
    config = profile(settings, tasks)
    report = {"profile": config, "status": "running", "rounds": []}
    if args.resume_test:
        report = resume_test(read_report(root, args.resume_test), config, tasks, args.digest)
    prior = report.get("previous_usage", {})
    report["limits"] = {"rounds": args.rounds, "requests": args.max_requests, "tokens": args.max_tokens}
    run_id = uuid4().hex
    directory = root / run_id
    directory.mkdir(parents=True, mode=0o700)
    print("Experiment", run_id, flush=True)
    start = time.monotonic()
    with httpx.Client(timeout=45, follow_redirects=False) as http:
        client = FlashDecisions(settings, http, max_requests=args.max_requests, max_tokens=args.max_tokens)
        client.requests, client.tokens = prior.get("requests", 0), prior.get("tokens", 0)

        def save():
            report["usage"] = {"requests": client.requests, "tokens": client.tokens,
                               "seconds": round(prior.get("seconds", 0) + time.monotonic() - start, 2)}
            tmp = directory / "report.tmp"
            tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, directory / "report.json")

        try:
            if args.resume_test:
                await final_test(tasks, report, client, episode, save)
            else:
                await optimize(tasks, initial_version(args.suite), client, episode, rounds=args.rounds, report=report, save=save)
        except EvaluationBudgetExceeded:
            report.update(status="incomplete", stop="budget")
        except Exception as exc:
            # Provider errors, storage failures and invalid rollouts are not task failures.
            report.update(status="incomplete", stop="infrastructure_error", error_type=type(exc).__name__)
            if isinstance(exc, httpx.HTTPStatusError):
                report["http_status"] = exc.response.status_code
            save()
            raise
        save()
    print(json.dumps(compact(report), indent=2))
    return 0 if report["status"] == "complete" else 2


async def dispatch(args) -> int:
    settings = Settings()
    root = settings.data_dir / "offline-evolution"
    if args.action == "run":
        if not (1 <= args.rounds <= 10 and args.max_requests > 0 and args.max_tokens > 0):
            raise ValueError("Invalid limits")
        return await experiment(args, settings, root)
    report = read_report(root, args.run_id)
    if args.action == "inspect":
        print(json.dumps({**compact(report), "profile": report["profile"], "digest": digest(report),
                          "proposals": [t.get("proposal") for t in report["rounds"]],
                          "selected": report.get("selected")}, ensure_ascii=False, indent=2))
        return 0
    tasks = load_tasks(report["profile"]["name"])
    version = reviewed_version(report, profile(settings, tasks), tasks, args.digest)
    result = await publish(settings.data_dir, args.project_id, settings.model, settings.base_url, version,
                           reviewer=args.reviewer, checks=dict.fromkeys(args.checks, True))
    print("Released", result)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    run = commands.add_parser("run", help="Run the fixed synthetic suite with API charges")
    run.add_argument("--live", action="store_true", required=True)
    run.add_argument("--suite", choices=("open", "transfer"), default="transfer")
    run.add_argument("--rounds", type=int, default=2)
    run.add_argument("--max-requests", type=int, default=260)
    run.add_argument("--max-tokens", type=int, default=200_000)
    run.add_argument("--resume-test", metavar="RUN_ID", help="Reuse a frozen selection after a test budget stop")
    run.add_argument("--digest", help="Digest of the inspected incomplete report")
    commands.add_parser("inspect", help="Read the local review summary").add_argument("run_id")
    apply = commands.add_parser("apply", help="Release an approved version for future project Runs")
    apply.add_argument("run_id")
    apply.add_argument("--digest", required=True)
    apply.add_argument("--project-id", required=True)
    apply.add_argument("--reviewer", required=True)
    apply.add_argument("--checks", nargs="+", choices=REVIEW_CHECKS, required=True)
    try:
        code = asyncio.run(dispatch(parser.parse_args()))
    except httpx.HTTPStatusError as exc:
        parser.error(f"Provider HTTP {exc.response.status_code}. No release.")
    except ReleaseBlocked as exc:
        parser.error(str(exc))
    except (httpx.RequestError, KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        parser.error(f"Operation stopped ({type(exc).__name__}). Check settings, report and review inputs.")
    raise SystemExit(code)


if __name__ == "__main__":
    main()
