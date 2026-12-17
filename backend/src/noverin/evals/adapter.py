"""Minimal contract shared by benchmark-specific adapters."""

from __future__ import annotations

import argparse
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from ..config import ABLATIONS


class BenchmarkAdapter(Protocol):
    name: str
    output_filename: str

    def add_arguments(self, parser: argparse.ArgumentParser) -> None: ...

    def run(self, args: argparse.Namespace) -> None: ...


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--method", choices=["noverin", "react"], default="noverin",
                        help="Production Harness or independent ReAct baseline")
    parser.add_argument("--ablation", choices=ABLATIONS, default="full",
                        help="Disable one Harness module; not applicable to independent ReAct")
    parser.add_argument("--run-id", help="Named evaluation run (default: generated ID)")
    parser.add_argument("--output", type=Path, help="Explicit output path inside backend/evaluation/ (optional)")
    parser.add_argument("--instance-id", action="append", default=[])
    parser.add_argument("--limit", type=int)


def evaluation_root() -> Path:
    # CLI is normally launched from the repository root, but also supports subdirectories.
    cwd = Path.cwd()
    for directory in (cwd, *cwd.parents):
        if (directory / "backend" / "pyproject.toml").is_file() and (directory / "Dockerfile").is_file():
            return directory / "backend" / "evaluation"
    # For standalone invocations without a checkout, keep the same relative layout.
    return cwd / "backend" / "evaluation"


def validate_run_id(run_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", run_id):
        raise ValueError("Run ID must be 1-80 safe characters, starting with a letter or digit")
    return run_id


def run_directory(benchmark: str, run_id: str) -> Path:
    return evaluation_root() / benchmark / validate_run_id(run_id)


def configure_output(adapter: BenchmarkAdapter, args: argparse.Namespace) -> None:
    if getattr(args, "resume", False) and not (args.run_id or args.output):
        raise ValueError("--resume requires --run-id or --output")
    args.run_id = validate_run_id(args.run_id or
        datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8])
    root = evaluation_root().resolve()
    if args.output is None:
        args.output = run_directory(adapter.name, args.run_id) / adapter.output_filename
    args.output = args.output.resolve()
    if not args.output.is_relative_to(root):
        raise ValueError("--output must be inside the evaluation directory")
    if args.output.exists() and not getattr(args, "resume", False):
        raise ValueError(f"Output already exists: {args.output}. Choose a new run ID.")
    if getattr(args, "trace_output", None) is not None:
        args.trace_output = args.trace_output.resolve()
        if not args.trace_output.is_relative_to(root):
            raise ValueError("--trace-output must be inside the evaluation directory")
    elif getattr(args, "trace", False) and hasattr(args, "trace_output"):
        args.trace_output = args.output.with_suffix(".trace.jsonl")
    args.output.parent.mkdir(parents=True, exist_ok=True)


def run_adapter(adapter: BenchmarkAdapter, parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    prefetch_only = getattr(args, "prefetch_only", False)
    if getattr(args, "method", "noverin") == "react" and getattr(args, "ablation", "full") != "full":
        parser.error("Ablations require --method noverin")
    if not prefetch_only and not os.environ.get("NOVERIN_API_KEY"):
        parser.error("NOVERIN_API_KEY is required")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.limit is None and not args.instance_id and not getattr(args, "suite", None):
        parser.error("Specify --limit, --instance-id, or a supported --suite explicitly")
    if prefetch_only:
        try:
            adapter.run(args)
        except ValueError as exc:
            parser.error(str(exc))
        return
    try:
        configure_output(adapter, args)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"Evaluation output: {args.output}", flush=True)
    try:
        adapter.run(args)
    except ValueError as exc:
        parser.error(str(exc))


def adapter_main(adapter: BenchmarkAdapter) -> None:
    parser = argparse.ArgumentParser(description=f"Noverin {adapter.name} evaluation")
    add_common_arguments(parser)
    adapter.add_arguments(parser)
    run_adapter(adapter, parser, parser.parse_args())
