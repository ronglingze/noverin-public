"""SWE-bench: dataset, checkout, prediction schema and official grading."""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

from ..config import CONTEXT_ABLATIONS
from .adapter import adapter_main, evaluation_root, run_directory, validate_run_id
from .docker import DockerBenchmarkAdapter
from .docker_target import add_docker_arguments, docker_target
from .report import write_summary
from .run_lock import RunDirectoryLock

DATASET = "SWE-bench/SWE-bench_Verified"
REVISION = "78f471bf655a3137b2e8a75af1501690ec009ec3"
SUITE = "verified50"


def fixed_suite(rows: list[dict]) -> list[str]:
    """Validate the committed sample against the pinned dataset, never resample."""
    path = evaluation_root() / "suites" / f"{SUITE}.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    ids = manifest["instance_ids"]
    population = {row["instance_id"] for row in rows}
    if (
        manifest.get("suite") != SUITE or manifest.get("dataset") != DATASET
        or manifest.get("revision") != REVISION or manifest.get("population_size") != 500
        or len(rows) != 500 or len(population) != 500
        or not isinstance(ids, list) or len(ids) != 50
        or any(not isinstance(value, str) for value in ids)
        or len(set(ids)) != 50 or not set(ids) <= population
    ):
        raise ValueError(f"Invalid fixed Verified50 manifest: {path}")
    print(f"Fixed suite: {path} ({len(ids)} tasks)", flush=True)
    return ids


def prefetch_rows(rows: list[dict]) -> None:
    """Prepare official task images without starting a model or task container."""
    images = list(dict.fromkeys(row["image"] for row in rows))
    for index, image in enumerate(images, 1):
        cached = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", image],
            text=True, capture_output=True, check=False, timeout=30,
        )
        if cached.returncode == 0 and cached.stdout.strip() == "linux/amd64":
            print(f"[{index}/{len(images)}] cached {image}", flush=True)
            continue
        print(f"[{index}/{len(images)}] pulling {image}", flush=True)
        subprocess.run(["docker", "pull", "--platform", "linux/amd64", image],
                       check=True, timeout=1800)
    print(f"All {len(images)} task images ready.", flush=True)


def _prediction_ids(payload: bytes) -> list[str]:
    ids = [json.loads(line)["instance_id"] for line in payload.decode("utf-8").splitlines() if line.strip()]
    if not ids or any(not isinstance(value, str) or not value for value in ids) or len(ids) != len(set(ids)):
        raise ValueError("Predictions must contain a nonempty, unique set of instance IDs")
    return ids


def evaluation_command(predictions: Path, run_id: str, workers: int, timeout: int) -> list[str]:
    return [sys.executable, "-m", "noverin.evals.official_grader",
            "--dataset_name", DATASET, "--split", "test",
            "--predictions_path", str(predictions.resolve()), "--max_workers", str(workers),
            "--timeout", str(timeout), "--run_id", run_id, "--instance_ids",
            *_prediction_ids(predictions.read_bytes())]


def prefetch_images(ids: set[str]) -> None:
    """The official v5 grader pulls native images by default; prefetch its x86 images on ARM."""
    if platform.machine().lower() not in {"arm64", "aarch64"}:
        return
    prefetch_rows(SWEBenchAdapter().load_rows(ids, None))


def _official_report(official: Path, ids: set[str]) -> tuple[Path, dict]:
    reports = list(official.glob("*.json")) + list(official.glob("logs/**/results.json"))
    reports += list(official.glob("evaluation_results/**/*.json"))
    matches = []
    for path in reports:
        data = json.loads(path.read_text(encoding="utf-8"))
        if "resolved_ids" in data and set(data.get("submitted_ids", ids)) == ids:
            matches.append((path, data))
    if len(matches) != 1:
        raise RuntimeError(f"Expected one official grading report, found {len(matches)} in {official}")
    return matches[0]


def grade_predictions(predictions: Path, run_id: str, workers: int = 1, timeout: int = 1800,
                      *, resume: bool = False) -> Path:
    from .official_grader import check_remote_sdk, remote_docker, stream_grader, windows_grade

    predictions = predictions.resolve()
    validate_run_id(run_id)
    official = run_directory("swebench", run_id) / "official"
    snapshot = official / "input" / "predictions.jsonl"
    with RunDirectoryLock(official.parent):
        payload = predictions.read_bytes()
        ids = set(_prediction_ids(payload))
        if official.exists():
            if resume and snapshot.is_file() and snapshot.read_bytes() == payload:
                report_path, report = _official_report(official, ids)
                _write_grade_summary(predictions, official.parent, report)
                print(f"Reusing official report: {report_path}", flush=True)
                return report_path
            raise ValueError(f"Official run already exists: {official}. Use a new scoring --run-id.")

        check_remote_sdk()
        windows_native = remote_docker() and bool(os.environ.get("NOVERIN_WINDOWS_GRADER_PYTHON"))
        if not windows_native:
            prefetch_images(ids)
        snapshot.parent.mkdir(parents=True)
        snapshot.write_bytes(payload)
        command = evaluation_command(snapshot, run_id, workers, timeout)
        grade_started = time.monotonic()
        with (official / "console.log").open("w", encoding="utf-8") as log:
            if windows_native:
                windows_grade(command, snapshot, official, run_id, log)
            else:
                stream_grader(command, log, cwd=official)
        report_path, report = _official_report(official, ids)
        _write_grade_summary(predictions, official.parent, report, time.monotonic() - grade_started)
    print(f"Official report: {report_path}", flush=True)
    return report_path


def _write_grade_summary(predictions: Path, output: Path, report: dict, elapsed: float | None = None) -> None:
    metrics = predictions.with_suffix(".metrics.jsonl")
    if metrics.is_file():
        summary_path = output / "summary.json"
        summary = write_summary(metrics, summary_path, report)
        if elapsed is not None:
            summary["official_grade_seconds"] = round(elapsed, 3)
            summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def score_main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predictions", type=Path, help="Defaults to the predictions of the named run")
    parser.add_argument("--run-id", required=True, help="Use a new ID whenever predictions change")
    parser.add_argument("--workers", type=int, default=2,
                        help="Parallel official grader Workers; task and model Worker limits are separate")
    parser.add_argument("--timeout", type=int, default=1800)
    add_docker_arguments(parser)
    args = parser.parse_args()
    if args.workers < 1 or args.timeout < 1:
        parser.error("workers and timeout must be positive")
    try:
        predictions = args.predictions or run_directory("swebench", args.run_id) / "predictions.jsonl"
        with docker_target(args):
            grade_predictions(predictions, args.run_id, args.workers, args.timeout)
    except ValueError as exc:
        parser.error(str(exc))


class SWEBenchAdapter(DockerBenchmarkAdapter):
    name = "swebench"
    dataset_name = DATASET
    split = "test"
    revision = REVISION

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        super().add_arguments(parser)
        add_docker_arguments(parser)
        parser.add_argument("--grade", action="store_true", help="Run the official grader after inference")
        parser.add_argument("--score-workers", type=int, default=2,
                            help="Parallel official grader Workers for --grade")
        parser.add_argument("--suite", choices=[SUITE, "verified10", "verified20"], help="Fixed Verified50, Context10, or legacy Verified20")
        parser.add_argument("--prefetch-only", action="store_true", help="Download selected task images without model calls")

    def run(self, args: argparse.Namespace) -> None:
        with docker_target(args):
            self._run_selected(args)

    def _run_selected(self, args: argparse.Namespace) -> None:
        if getattr(args, "suite", None):
            if args.instance_id:
                raise ValueError("--suite cannot be combined with --instance-id")
            ids = fixed_suite(self.load_rows(set(), None))
            if args.suite == "verified10":
                manifest = json.loads((evaluation_root() / "suites" / "verified10.json").read_text(encoding="utf-8"))
                if (manifest.get("revision") != REVISION or manifest.get("instance_ids") != ids[::5]
                        or manifest.get("context_window") != 32768):
                    raise ValueError("Invalid fixed Verified10 manifest")
                args.instance_id = manifest["instance_ids"]
                args.context_window = manifest["context_window"]
                if args.method == "react" or args.ablation not in CONTEXT_ABLATIONS:
                    raise ValueError("verified10 is reserved for Context ablations")
            else:
                args.instance_id = [ids[i * len(ids) // 20] for i in range(20)] if args.suite == "verified20" else ids
        if getattr(args, "prefetch_only", False):
            if args.grade or args.resume:
                raise ValueError("--prefetch-only cannot be combined with --grade or --resume")
            prefetch_rows(self.load_rows(set(args.instance_id), args.limit))
            return
        if args.grade:
            from .official_grader import check_remote_sdk

            if args.score_workers < 1:
                raise ValueError("--score-workers must be positive")
            if getattr(args, "max_new_tasks", None) is not None:
                raise ValueError("Run bounded batches without --grade, then use noverin.evals.score")
            check_remote_sdk()
        cache = os.environ.get("NOVERIN_WINDOWS_TOOL_CACHE")
        if cache:
            args.windows_tool_cache = cache
        super().run(args)
        if args.grade:
            print("Official grading started", flush=True)
            grade_predictions(args.output, args.run_id, workers=args.score_workers, resume=args.resume)

    def worker_command(self, row: dict, args: argparse.Namespace, name: str) -> list[str]:
        return [sys.executable, "-m", "noverin.evals.swebench_worker"]

    def worker_row(self, row: dict) -> dict:
        return {key: row[key] for key in ("instance_id", "repo", "base_commit", "problem_statement", "image")}

    def prediction(self, row: dict, patch: str, model: str, error: str | None) -> dict:
        return {"instance_id": row["instance_id"], "model_patch": patch,
                "model_name_or_path": f"Noverin/{model}"}


def main() -> None:
    adapter_main(SWEBenchAdapter())


if __name__ == "__main__":
    main()
