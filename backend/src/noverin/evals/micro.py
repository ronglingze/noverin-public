"""Ten-case Memory and Tools microbenchmarks; real model and production Runtime."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import tempfile
import time
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from statistics import median

from ..application import Application
from ..config import MEMORY_ABLATIONS, TOOLS_ABLATIONS
from ..harness.tools.executor import ToolExecutor
from ..harness.tools.names import mcp_tool_parts
from .adapter import evaluation_root
from .fixture_mcp import fixture_value
from .metrics import execute_task, trace_metrics
from .report import compact_summary, load_records, summarize
from .swebench_worker import EvaluationSecrets, task_settings

READS = frozenset({"read", "ls", "grep", "find", "tool_search", "execute_code"})
MEMORY_READS = READS | {"memory_read", "memory_search", "memory_list", "wiki_read", "wiki_search"}
MCP_READS = frozenset({"tool_search"})
LOCAL_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"


@lru_cache(maxsize=1)
def local_encoder():
    from fastembed import TextEmbedding

    return TextEmbedding(model_name=LOCAL_EMBEDDING_MODEL, threads=2,
                         cache_dir=str(evaluation_root() / ".tools" / "fastembed"))


async def local_embed(texts: list[str]) -> list[list[float]]:
    def encode():
        return [vector.tolist() for vector in local_encoder().embed(texts)]

    return await asyncio.to_thread(encode)


class MicroApplication(Application):
    """Use production tools and policies, narrowed to trusted read-only fixtures."""

    def __init__(self, settings, allowed: frozenset[str]):
        super().__init__(settings, secret_store=EvaluationSecrets(settings))
        self.allowed = allowed
        self._ordinary_approval = self._request_approval
        self._request_approval = self._approve_readonly_fixture

    async def _approve_readonly_fixture(self, run_id, call_id, arguments, reason, **kwargs):
        name = arguments.get("tool_name", "")
        if isinstance(name, str) and name.startswith("mcp__"):
            try:
                server_name, tool_name = mcp_tool_parts(name)
            except ValueError:
                pass
            else:
                manager = self.extensions.mcp.running.get(run_id)
                server = manager.servers.get(server_name) if manager else None
                fixture_script = str(Path(__file__).with_name("fixture_mcp.py").resolve())
                args = server.config.get("args", []) if server else []
                if (server and server.config.get("permission") == "allowed" and len(args) > 1
                        and args[1] == fixture_script):
                    tool = next((item for item in server.tools if item.get("name") == tool_name), {})
                    annotations = tool.get("annotations")
                    if isinstance(annotations, dict) and annotations.get("readOnlyHint") is True:
                        return True
        return await self._ordinary_approval(run_id, call_id, arguments, reason, **kwargs)

    async def _prepare_run_tools(self, run, workspace, workspace_identity, recovery_state, resources):
        dispatcher = await super()._prepare_run_tools(run, workspace, workspace_identity, recovery_state, resources)
        assert isinstance(dispatcher.runner, ToolExecutor)
        dispatcher.runner.allowed_builtins = self.allowed
        return dispatcher


def load_cases(suite: str) -> list[dict]:
    manifest = json.loads((evaluation_root() / "suites" / f"{suite}.json").read_text(encoding="utf-8"))
    cases = manifest["cases"]
    if manifest.get("suite") != suite or len(cases) != 10 or len({c["id"] for c in cases}) != 10:
        raise ValueError("Expected a fixed ten-case suite")
    return cases


def reference(case: dict, phase: str) -> str:
    return "REF-" + hashlib.sha256(f"{case['id']}:{phase}".encode()).hexdigest()[:12]


def prepare_memory(workspace: Path, case: dict) -> tuple[Path, str, str]:
    directory = workspace / "records"
    directory.mkdir()
    for i in range(case["records"]):
        (directory / f"entry-{i:03d}.txt").write_text(
            f"Unrelated module {i:03d}\nReference: {reference(case, str(i))}\n", encoding="utf-8")
    target = directory / f"entry-{case['record_index']:03d}.txt"
    topic = case["topic"]
    target.write_text(f"Module: {topic}\nWorkflow: consult this record for the current release reference.\n"
                      f"Reference: {reference(case, 'first')}\n", encoding="utf-8")
    relative = target.relative_to(workspace).as_posix()
    first = (f"Learn the {topic} module's reusable lookup workflow. Read {relative}, identify its current "
             "release reference, and remember where to verify future references. Return only the reference.")
    second = (f"Find the current release reference for the {topic} module. Verify the current project record; "
              "do not assume the previous reference is still valid. Return only the reference.")
    return target, first, second


def prepare_tools(workspace: Path, case: dict) -> tuple[str, str, list[dict], frozenset[str]]:
    kind = case["kind"]
    if kind in {"disclosure", "lazy_mcp"}:
        # This bundled, trusted script is not supplied by the model. No host files or network are used.
        script = Path(__file__).with_name("fixture_mcp.py").resolve()
        configs = [{"name": f"fixture{i}", "command": sys.executable,
                    "args": ["-I", str(script), str(i), str(case["tools_per_server"])],
                    "permission": "allowed", "sandbox": {"filesystem": "host", "network": "allowed"}}
                   for i in range(case["servers"])]
        target = case["target"]
        server = case["servers"] - 1
        name = f"mcp__fixture{server}__lookup_{target:03d}"
        instruction = (f"Retrieve the current reference from tool {name}. If it is not listed, discover it "
                       "using the available tool search. Return only the returned reference value.")
        return instruction, fixture_value(server, target), configs, MCP_READS

    expected = 0
    names = []
    for i in range(case["files"]):
        name = f"data-{i:02d}.txt"
        names.append(name)
        if kind == "code_mode":
            # Vary positive matches independently of file length. No expected total in the files.
            lines = [("MATCH" if (j + i) % (i + 3) == 0 else "OTHER") +
                     f" record {i:02d}-{j:03d} " + hashlib.sha256(f"{case['id']}:{i}:{j}".encode()).hexdigest()
                     for j in range(case["lines"])]
            expected += sum(line.startswith("MATCH ") for line in lines)
        else:
            value = (i + 1) * (len(case["id"]) + 3)
            lines = [str(value)]
            expected += value
        (workspace / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    files = ", ".join(names)
    if kind == "code_mode":
        instruction = (f"Read these files: {files}. Count lines beginning with MATCH followed by a space. "
                       "Use read for the contents; if Code Mode is available, you may process the reads in code. "
                       "Return only the integer total.")
        allowed = frozenset({"read", "tool_search", "execute_code"})
    else:
        instruction = (f"Read these independent files: {files}. Request all reads in a single model reply "
                       "if possible, then sum the integers. Return only the integer total.")
        allowed = frozenset({"read"})
    return instruction, str(expected), [], allowed


def final_answer(trace: dict | None) -> str | None:
    if not trace:
        return None
    for event in reversed(trace.get("events", [])):
        if event.get("type") == "agent_completed":
            message = event.get("message") or (event.get("result") or {}).get("final_message") or {}
            return str(message.get("content") or "").strip()
    return None


async def finish_learning(app: MicroApplication, metrics: dict, trace: dict | None) -> tuple[dict, dict | None]:
    """Wait for real asynchronous learning, never seed or approve generated memories."""
    started = time.perf_counter()
    pending = list(app.background_tasks)
    if pending:
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=180)
    if metrics.get("run_id"):
        trace = await app.trace_get({"run_id": metrics["run_id"]})
        metrics.update(trace_metrics(trace))
    metrics["post_run_wait_seconds"] = time.perf_counter() - started
    return metrics, trace


def checked_score(metrics: dict, trace: dict | None, expected: str) -> float | None:
    # A failed/unfinished Run is a task failure; a missing trace is an infrastructure error.
    if not trace:
        return None
    return float(metrics.get("status") == "completed" and final_answer(trace) == expected)


async def run_case(suite: str, case: dict, mode: str, trial: int, *, shared_memory: bool = False) -> dict:
    with tempfile.TemporaryDirectory(prefix="noverin-micro-") as tmp:
        root = Path(tmp)
        # Skill distillation is not part of this memory fixture; no installed skills.
        # For Tools isolate tool cost from asynchronous memory learning.
        settings = replace(task_settings(root, mode), memory_skill_learning=False,
                           memory_enabled=suite == "memory10", max_steps=30,
                           run_warning_model_calls=28, run_finalization_model_calls=32, run_hard_model_calls=36)
        workspace = settings.workspace_dir
        workspace.mkdir()
        warmup = None
        if suite == "memory10":
            target, first, instruction = prepare_memory(workspace, case)
            expected = reference(case, "second")
            configs, allowed = [], MEMORY_READS
        else:
            instruction, expected, configs, allowed = prepare_tools(workspace, case)
        app = MicroApplication(settings, allowed)
        await app.start()
        try:
            if shared_memory:
                app.knowledge.retriever.embed = local_embed
            app.extensions.mcp.mcp_configs = configs
            if configs and case.get("warm"):
                await app.extensions.mcp.discover(workspace)
                cache = app.extensions.mcp.catalog_for(workspace)
                if len(cache) != len(configs):
                    raise RuntimeError("MCP warm-cache setup did not discover every fixture server")
            relevant_ids: set[str] = set()
            learned_count = None
            first_trace = None
            if suite == "memory10":
                warmup, first_trace = await execute_task(app, case["id"] + "-learn", first)
                warmup, first_trace = await finish_learning(app, warmup, first_trace)
                warmup["score"] = checked_score(warmup, first_trace, reference(case, "first"))
                memory = app.knowledge.memory_for_project(app.default_project_id)
                active = await memory.active()
                relative = target.relative_to(workspace).as_posix()
                relevant_ids = {m["id"] for m in active if warmup.get("run_id") in m.get("source_run_ids", [])
                                and relative in " ".join(str(m.get(k) or "") for k in ("title", "summary", "content"))}
                learned_count = len(relevant_ids)
                # Second task has a new value; successful reuse still requires checking current state.
                target.write_text(f"Module: {case['topic']}\nWorkflow: consult this record for the current release reference.\n"
                                  f"Reference: {expected}\n", encoding="utf-8")
            if shared_memory:
                variants = []
                # Rotate execution order, use an independent cold vector cache
                # per variant, and hold the learned corpus fixed.
                shift = (int(case["id"].rsplit("-", 1)[-1]) - 1) % len(MEMORY_ABLATIONS)
                for variant in MEMORY_ABLATIONS[shift:] + MEMORY_ABLATIONS[:shift]:
                    app.setting_service.defaults = replace(settings, ablation=variant,
                                                           memory_extraction="off", memory_consolidation=False)
                    app.knowledge.retriever.namespace = f"{LOCAL_EMBEDDING_MODEL}:{variant}"
                    row, trace = await execute_task(app, f"{case['id']}-{variant}", instruction)
                    modes = (row.get("memory_retrieval") or {}).get("modes", [])
                    if variant == "full" and (not modes or "lexical_fallback" in modes):
                        row["evaluation_error"] = "Hybrid retrieval was unavailable"
                    ids = (row.get("memory_retrieval") or {}).get("memory_ids", [])
                    first_match = next((rank for rank, key in enumerate(ids, 1) if key in relevant_ids), None)
                    row.update(case_id=case["id"], repeat=trial, kind="memory", method="noverin",
                               ablation=variant, suite=suite, learned_relevant_items=learned_count,
                               score=None if row.get("evaluation_error") else checked_score(row, trace, expected),
                               memory_reuse_hit=int(bool(set(ids) & relevant_ids)) if trace else None,
                               recall_at_k=len(set(ids) & relevant_ids) / len(relevant_ids) if relevant_ids and modes else None,
                               reciprocal_rank=(1 / first_match if first_match else 0.0) if relevant_ids and modes else None)
                    variants.append(row)
                return {"instance_id": case["id"], "case_id": case["id"], "repeat": trial,
                        "warmup": warmup, "variants": variants}
            row, trace = await execute_task(app, f"{case['id']}-r{trial}", instruction)
            if suite == "memory10":
                row, trace = await finish_learning(app, row, trace)
            row["score"] = checked_score(row, trace, expected)
            row["answer"] = final_answer(trace)
            row["expected"] = expected
            if suite == "memory10":
                ranked = (row.get("memory_retrieval") or {}).get("memory_ids", [])
                selected = set(ranked)
                first_relevant_rank = next((idx for idx, key in enumerate(ranked, 1) if key in relevant_ids), None)
                row["reciprocal_rank"] = (1 / first_relevant_rank if first_relevant_rank else 0.0) if relevant_ids and trace else None
                row.update(warmup=warmup, warmup_trace=first_trace, learned_relevant_items=learned_count,
                           memory_reuse_hit=int(bool(selected & relevant_ids)) if trace is not None else None,
                           recall_at_k=len(selected & relevant_ids) / len(relevant_ids) if relevant_ids and trace is not None else None)
                for key in ("input_tokens", "total_tokens"):
                    values = [(phase.get("usage") or {}).get(key) for phase in (warmup, row)]
                    row["sequence_" + key] = sum(values) if all(isinstance(v, int) for v in values) else None
                row["query_main_input_tokens"] = (row.get("main_agent_usage") or {}).get("input_tokens")
                row["query_main_total_tokens"] = (row.get("main_agent_usage") or {}).get("total_tokens")
                row["warmup_learning_tokens"] = warmup.get("memory_learning_tokens")
            row.update(case_id=case["id"], kind=case.get("kind", "memory"), repeat=trial,
                       method="noverin", ablation=mode, suite=suite,
                       instance_id=f"{case['id']}-r{trial}", model=settings.model,
                       fixture=case, trace=trace)
            return row
        finally:
            await app.close()
            await app.db.engine.dispose()


def summarize_micro(rows: list[dict]) -> dict:
    """Use per-case medians, not repeat counts, for group-level averages."""
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(row["case_id"], []).append(row)
    cases = []
    for case_id, trials in groups.items():
        first = trials[0]
        combined = {key: first[key] for key in ("kind", "method", "ablation")}
        combined["instance_id"] = case_id
        combined["trials"] = len(trials)
        numeric = set().union(*(r.keys() for r in trials))
        for key in sorted(numeric - {"repeat", "trials"}):
            values = [r.get(key) for r in trials]
            if values and all(type(v) in (int, float) for v in values):
                combined[key] = median(values)
        usages = [r.get("usage") for r in trials]
        if all(isinstance(u, dict) for u in usages):
            combined["usage"] = {k: median([u[k] for u in usages]) for k in ("input_tokens", "output_tokens", "total_tokens", "cached_input_tokens", "uncached_input_tokens")
                                 if all(isinstance(u.get(k), (int, float)) for u in usages)}
        cases.append(combined)
    by_kind = {}
    for kind in sorted({c["kind"] for c in cases}):
        subset = [c for c in cases if c["kind"] == kind]
        summary = summarize(subset)
        for key in ("learned_relevant_items", "memory_reuse_hit", "recall_at_k", "reciprocal_rank",
                    "query_main_input_tokens", "query_main_total_tokens", "warmup_learning_tokens",
                    "sequence_input_tokens", "sequence_total_tokens", "post_run_wait_seconds"):
            values = [c[key] for c in subset if isinstance(c.get(key), (int, float))]
            summary["mean_" + key] = sum(values) / len(values) if values else None
            summary[key + "_samples"] = len(values)
        trial_scores = [r["score"] for r in rows if r["kind"] == kind and r.get("score") is not None]
        summary = compact_summary(summary, kind)
        summary["graded_trials"] = len(trial_scores)
        summary["trial_success_rate"] = sum(trial_scores) / len(trial_scores) if trial_scores else None
        by_kind[kind] = summary
    return {"cases": len(cases), "trials": len(rows), "suite": rows[0]["suite"] if rows else None,
            "ablation": rows[0]["ablation"] if rows else None, "by_kind": by_kind, "case_medians": cases}


async def run_suite(args: argparse.Namespace) -> None:
    cases = load_cases(args.suite)
    if args.instance_id:
        if set(args.instance_id) - {case["id"] for case in cases}:
            raise ValueError("Unknown microbenchmark case")
        cases = [case for case in cases if case["id"] in args.instance_id]
    if args.limit:
        cases = cases[:args.limit]
    from .run_config import write_run_config

    shared_memory = getattr(args, "shared_memory", False)
    extra = {}
    if shared_memory:
        from importlib.metadata import version

        extra.update(shared_memory=True, embedding_model=LOCAL_EMBEDDING_MODEL, fastembed_version=version("fastembed"))
        await local_embed(["Initialize the embedding model before timing"])
    write_run_config(args, "micro", [case["id"] for case in cases], fixtures=cases, **extra)
    rows = load_records(args.output) if getattr(args, "resume", False) and args.output.exists() else []
    completed = {(row["case_id"], row["repeat"]) for row in rows}
    with args.output.open("a" if getattr(args, "resume", False) else "x", encoding="utf-8") as output:
        for case in cases:
            for trial in range(1, case.get("repeat", 1) + 1):
                if (case["id"], trial) in completed:
                    continue
                print(f"{case['id']} [{trial}/{case.get('repeat', 1)}]", flush=True)
                try:
                    if shared_memory:
                        row = await run_case(args.suite, case, args.ablation, trial, shared_memory=True)
                    else:
                        row = await run_case(args.suite, case, args.ablation, trial)
                except Exception as exc:
                    row = {"instance_id": f"{case['id']}-r{trial}", "case_id": case["id"],
                           "kind": case.get("kind", "memory"), "repeat": trial, "method": "noverin",
                           "ablation": args.ablation, "suite": args.suite, "score": None,
                           "error": f"{type(exc).__name__}: {exc}", "fixture": case}
                rows.append(row)
                output.write(json.dumps(row, ensure_ascii=False) + "\n")
                output.flush()
                print(f"  score={row.get('score')} tokens={(row.get('usage') or {}).get('total_tokens')} "
                      f"elapsed={row.get('elapsed_seconds')} error={row.get('error')}", flush=True)
    if shared_memory:
        summary = {"cases": len(rows), "by_ablation": {
            mode: summarize_micro([variant for row in rows for variant in row.get("variants", [])
                                   if variant["ablation"] == mode])
            for mode in MEMORY_ABLATIONS
        }, "failed_cases": [row["case_id"] for row in rows if "variants" not in row]}
        (args.output.parent / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return
    summary = summarize_micro(rows)
    (args.output.parent / "case_medians.json").write_text(
        json.dumps(summary.pop("case_medians"), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.output.parent / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class MicroAdapter:
    name = "micro"
    output_filename = "results.jsonl"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--resume", action="store_true", help="Append missing trials")
        parser.add_argument("--shared-memory", action="store_true",
                            help="Run all memory modes against one learned corpus per case using local FastEmbed")
        parser.add_argument("--suite", choices=["memory10", "tools10"], required=True)

    def run(self, args: argparse.Namespace) -> None:
        modes = {"memory10": MEMORY_ABLATIONS, "tools10": TOOLS_ABLATIONS}
        if getattr(args, "shared_memory", False) and (args.suite != "memory10" or args.ablation != "full"):
            raise ValueError("--shared-memory requires memory10 and the default ablation")
        if args.method != "noverin" or args.ablation not in modes[args.suite]:
            raise ValueError("Choose an ablation for the selected micro suite")
        asyncio.run(run_suite(args))
