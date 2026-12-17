#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
source ./scripts/launcher-common.sh
launcher_init "${1:-native}"
if [[ "$mode" == docker ]]; then
  docker compose stop noverin
else
  launcher_stop "$state_dir/native-electron.pid" Noverin
fi
