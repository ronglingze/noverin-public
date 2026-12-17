#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
export LC_ALL="${NOVERIN_EVAL_LOCALE:-en_US.UTF-8}"

python_bin="${NOVERIN_EVAL_PYTHON:-python}"
evaluation=backend/evaluation
prefix="${NOVERIN_EVAL_PREFIX:-}"
host="${NOVERIN_EVAL_SSH_HOST:-eval-worker}"
docker_context="${NOVERIN_EVAL_DOCKER_CONTEXT:-eval-worker}"
docker=(--docker-mode remote --docker-context "$docker_context")
task_workers="${NOVERIN_EVAL_TASK_WORKERS:-2}"
score_workers="${NOVERIN_EVAL_SCORE_WORKERS:-2}"
api_concurrency="${NOVERIN_EVAL_API_CONCURRENCY:-}"
selection="$evaluation/logs/api-concurrency-selected.json"
if [[ -z "$api_concurrency" && -s "$selection" ]]; then
  api_concurrency=$("$python_bin" - "$selection" <<'PY_API'
import json
import sys
from pathlib import Path

value = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["api_concurrency"]
if type(value) is not int or not 1 <= value <= 8:
    raise SystemExit("Selected API concurrency must be an integer from 1 to 8")
print(value)
PY_API
  )
fi
scheduler_args=(--task-workers "$task_workers" --api-concurrency "${api_concurrency:-2}")
if [[ -n "${NOVERIN_EVAL_MAX_NEW_TASKS:-}" ]]; then
  scheduler_args+=(--max-new-tasks "$NOVERIN_EVAL_MAX_NEW_TASKS")
fi

swe_status() {
  "$python_bin" - "$evaluation" "$1" "$2" "${3:-}" "${4:-1}" <<'PY_STATUS'
import json
import sys
from pathlib import Path

from noverin.evals.docker import _infrastructure_retry_budgets

root = Path(sys.argv[1])
run_id, suite, score_id = sys.argv[2:5]
retry_limit = int(sys.argv[5])
run = root / "swebench" / run_id

def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))

def read_records(name):
    return [json.loads(line) for line in (run / name).read_text(encoding="utf-8").splitlines()
            if line.strip()]

ids = set(read_json(root / "suites" / f"{suite}.json")["instance_ids"])
try:
    predictions = [row["instance_id"] for row in read_records("predictions.jsonl")]
    attempts = read_records("predictions.metrics.jsonl")
    latest = {row["instance_id"]: row for row in attempts}
except FileNotFoundError:
    print("run")
    sys.exit()

if (len(predictions) != len(ids) or set(predictions) != ids or set(latest) != ids
        or any((run / ".sample-results").glob("*.json"))
        or any(row.get("docker_cleanup_pending") or row.get("docker_cleanup_error")
               for row in latest.values())):
    print("run")
    sys.exit()

recovered_patch = (run / ".trace-patch-recovered").exists()
if not recovered_patch or score_id:
    runs = ([run.parent / score_id] if score_id else
            [run, *run.parent.glob(f"{run_id}-retry-*")])
    for score_run in runs:
        for path in (score_run / "official").glob("*.json"):
            try:
                report = read_json(path)
            except (OSError, ValueError):
                continue
            if (isinstance(report, dict) and report.get("submitted_instances") == len(ids)
                    and isinstance(report.get("submitted_ids"), list)
                    and set(report["submitted_ids"]) == ids
                    and "resolved_ids" in report
                    and not any(report.get(key) for key in (
                        "infra_failure_instances", "error_instances", "incomplete_instances",
                        "infra_failure_ids", "error_ids", "incomplete_ids"))):
                print("complete")
                sys.exit()

retries, _ = _infrastructure_retry_budgets(attempts, retry_limit)
print("run" if retries else "score")
PY_STATUS
}

swe() {
  local id="$1" suite="$2" retries="$3"
  shift 3
  local results="$evaluation/swebench/$id" status grade_id="$id"
  status=$(swe_status "$id" "$suite" "" "$retries")
  if [[ "$status" == run ]]; then
    "$python_bin" -m noverin.benchmark swebench "${docker[@]}" --suite "$suite" \
      --run-id "$id" --resume --trace --infra-retries "$retries" "${scheduler_args[@]}" "$@"
    status=$(swe_status "$id" "$suite" "" "$retries")
  fi
  case "$status" in
    complete) return ;;
    run)
      echo "SWE-bench $id has unfinished inference, retries, or cleanup. Resume this Run ID." >&2
      return 1 ;;
  esac
  if [[ -d "$results/official" ]]; then
    grade_id="$id-retry-$(date +%s)"
  fi
  "$python_bin" -m noverin.evals.score "${docker[@]}" --predictions "$results/predictions.jsonl" \
    --run-id "$grade_id" --workers "$score_workers"
  if [[ "$(swe_status "$id" "$suite" "$grade_id" "$retries")" != complete ]]; then
    echo "Official score for $id is incomplete. Resume for a new scoring attempt." >&2
    return 1
  fi
  rm -f "$results/.trace-patch-recovered"
}

osworld() {
  "$python_bin" -m noverin.benchmark osworld2 --provider-name docker --headless \
    --ssh-host "$host" --ssh-root "${NOVERIN_OSWORLD_ROOT:?Set Windows checkout path}" \
    --ssh-python "${NOVERIN_OSWORLD_PYTHON:?Set Windows OSWorld Python path}" \
    --path-to-vm "${NOVERIN_OSWORLD_VM:?Set Windows OSWorld VM image path}" \
    "${scheduler_args[@]}" "$@"
}

wait_windows() {
  local attempt
  for ((attempt=1; attempt<=${NOVERIN_WINDOWS_RECONNECT_ATTEMPTS:-30}; attempt++)); do
    if "$python_bin" - "$docker_context" <<'PY_CHECK'
import os
import subprocess
import sys

env = {key: value for key, value in os.environ.items() if key not in {"DOCKER_HOST", "DOCKER_CONTEXT"}}
try:
    subprocess.run(
        ["docker", "--context", sys.argv[1], "info", "--format", "{{.ServerVersion}}"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12, check=True,
    )
except (OSError, subprocess.SubprocessError):
    sys.exit(1)
PY_CHECK
    then
      return
    fi
    echo "$(date -Iseconds) Windows Docker unavailable (attempt $attempt)" >&2
    sleep 60
  done
  return 1
}

formal_swe() {
  local method
  for method in noverin react; do
    swe "$prefix-verified50-$method" verified50 "${NOVERIN_SWE_INFRA_RETRIES:-2}" --method "$method"
  done
}

formal_osworld() {
  local method smoke="$evaluation/osworld2/${NOVERIN_OSWORLD_SMOKE_ID:?Set validated OSWorld smoke run ID}/summary.json"
  "$python_bin" - "$smoke" <<'PY_SMOKE'
import json
import sys
from pathlib import Path

try:
    summary = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    if summary["graded_tasks"] == summary["completed_runs"] == 1:
        sys.exit(0)
except (OSError, ValueError, KeyError, TypeError):
    pass
sys.exit("OSWorld requires a completed and officially graded single-task smoke run")
PY_SMOKE
  wait_windows
  for method in noverin react; do
    osworld --suite offline50 --method "$method" --run-id "$prefix-offline50-$method" \
      --max-actions 500 --trace --resume
  done
}

stage="${1:-}"
case "$stage" in
  context|memory|tools|formal|formal-swe|formal-osworld)
    : "${NOVERIN_EVAL_PREFIX:?Set the existing experiment prefix or choose an explicit prefix for a new run}"
    if ! [[ "$prefix" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
      echo "Invalid NOVERIN_EVAL_PREFIX: use letters, numbers, dots, underscores, or hyphens" >&2
      exit 2
    fi
    ;;
esac

case "$stage" in
  context)
    for mode in full no-context rolling-summary progressive-compression hybrid-sync; do
      swe "$prefix-context-$mode" verified10 "${NOVERIN_SWE_INFRA_RETRIES:-1}" --ablation "$mode" --timeout 1200
    done
    ;;
  memory)
    "$python_bin" -m noverin.benchmark micro --suite memory10 --shared-memory \
      --run-id "$prefix-memory-shared" --resume
    ;;
  tools)
    for mode in full no-code-mode no-lazy-mcp no-parallel-tools; do
      "$python_bin" -m noverin.benchmark micro --suite tools10 --ablation "$mode" \
        --run-id "$prefix-tools-$mode" --resume
    done
    ;;
  formal-swe) formal_swe ;;
  formal-osworld) formal_osworld ;;
  formal)
    formal_swe
    formal_osworld
    ;;
  osworld)
    shift
    osworld "$@"
    ;;
  *)
    echo "Usage: bash backend/evaluation/run_windows.sh {context|memory|tools|formal|formal-swe|formal-osworld|osworld}" >&2
    exit 2
    ;;
esac
