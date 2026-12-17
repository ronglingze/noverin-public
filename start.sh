#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
source ./scripts/launcher-common.sh
launcher_init "${1:-native}"

if [[ "$mode" == docker ]]; then
  if [[ -n "${NOVERIN_DOCKER_IMAGE:-}" ]]; then
    docker compose up -d --no-build --wait noverin
  else
    docker compose up -d --build --wait noverin
  fi
  echo "Noverin 已启动：http://$(docker compose port noverin 8765)"
  exit 0
fi

command -v node >/dev/null && command -v npm >/dev/null || { echo "需要 Node.js 和 npm。" >&2; exit 1; }
electron_pid="$state_dir/native-electron.pid"
electron_log="$state_dir/native-electron.log"
if launcher_running "$electron_pid"; then
  echo "Noverin 桌面端已在运行。"
  exit 0
fi

cd -- "$repo_dir/backend"
if [[ -z "${NOVERIN_REMOTE_URL:-}" ]]; then
  export PYTHONUTF8=1 PYTHONNOUSERSITE=1
  if [[ "$(uname -s)" == Darwin && "$(locale charmap 2>/dev/null || true)" != UTF-8 ]]; then
    export LC_ALL=en_US.UTF-8
  fi
  if [[ -n "${NOVERIN_PYTHON:-}" ]]; then
    host_python=("$NOVERIN_PYTHON")
  else
    conda_exe="${CONDA_EXE:-conda}"
    command -v "$conda_exe" >/dev/null || { echo "本地 Host 需要 Conda，或通过 NOVERIN_PYTHON 指定 Python。" >&2; exit 1; }
    host_python=("$conda_exe" run --no-capture-output --name "${NOVERIN_CONDA_ENV:-noverin}" python)
  fi
  python_path="$("${host_python[@]}" -c 'import sys; print(sys.executable)')"
  manifest="$(printf '%s\n' "$python_path"; cat pyproject.toml constraints.txt)"
  if [[ ! -f .build/host-environment || "$(cat .build/host-environment)" != "$manifest" ]] ||
    ! "${host_python[@]}" -c 'import noverin, pathspec' >/dev/null 2>&1; then
    "${host_python[@]}" -s -m pip install --no-user -c constraints.txt -e .
    "${host_python[@]}" -s -m pip check
    mkdir -p -- .build
    printf '%s\n' "$manifest" > .build/host-environment
  fi
  export NOVERIN_DATA_DIR="${NOVERIN_DATA_DIR:-$PWD/.noverin}"
fi

cd -- "$repo_dir/frontend"
if ! npm ls --depth=0 >/dev/null 2>&1 ||
   [[ ! -x node_modules/.bin/tsc ]] ||
   ! electron_bin="$(node -p "require('electron')" 2>/dev/null)" ||
   [[ ! -x "$electron_bin" ]]; then
  npm ci
  electron_bin="$(node -p "require('electron')")"
fi
npm run build
export NOVERIN_READY_FILE="$state_dir/native-ready"
: > "$NOVERIN_READY_FILE"
launcher_spawn "$electron_pid" "$electron_log" "$electron_bin" . "--user-data-dir=$state_dir/native-profile"
if [[ -z "${NOVERIN_REMOTE_URL:-}" ]]; then
  for attempt in {1..60}; do
    if ! launcher_running "$electron_pid"; then break; fi
    if read -r native_url < "$NOVERIN_READY_FILE"; then
      echo "Noverin 已启动。"
      exit 0
    fi
    sleep 0.5
  done
  echo "Noverin Host 未就绪，日志位于 $electron_log" >&2
  exit 1
fi
echo "Noverin 正在连接远程 Host。"
