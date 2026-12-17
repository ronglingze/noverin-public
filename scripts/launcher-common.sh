# Shared process ownership and launch locking for start.sh and stop.sh.

launcher_init() {
  mode="${1:-native}"
  case "$mode" in
    native|docker) ;;
    *)
      echo "用法：$0 [native|docker]" >&2
      exit 2
      ;;
  esac

  repo_dir="$(pwd -P)"
  state_dir="$repo_dir/backend/.noverin/desktop-launcher"
  lock_dir="$state_dir/lock-$mode"
  mkdir -p -- "$state_dir"
  if ! mkdir -- "$lock_dir" 2>/dev/null; then
    echo "另一个 $mode 模式的启停操作正在进行。" >&2
    exit 1
  fi
  trap 'rmdir -- "$lock_dir"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
}

launcher_running() {
  local pid token
  [[ -r "$1" ]] || return 1
  read -r pid token < "$1" || return 1
  [[ "$pid" =~ ^[1-9][0-9]*$ && -n "$token" ]] &&
    [[ "$(ps -ww -p "$pid" -o command= 2>/dev/null)" == *" --noverin-launcher-id=$token" ]]
}

launcher_spawn() {
  local pid_file="$1" log_file="$2" launch_info
  shift 2
  launch_info="$(node - "$log_file" "$@" <<'NODE'
const { spawn } = require('node:child_process')
const { randomUUID } = require('node:crypto')
const { openSync, closeSync } = require('node:fs')

const [logFile, binary, ...args] = process.argv.slice(2)
const token = randomUUID()
const log = openSync(logFile, 'w')
// Survive the launching terminal independently, with a token for safe shutdown.
const child = spawn(binary, [...args, `--noverin-launcher-id=${token}`], {
  detached: true,
  stdio: ['ignore', log, log],
})
closeSync(log)
child.once('error', error => {
  console.error(error.message)
  process.exitCode = 1
})
child.once('spawn', () => {
  console.log(`${child.pid} ${token}`)
  child.unref()
})
NODE
)" || return 1
  printf '%s\n' "$launch_info" >"$pid_file"
}

launcher_stop() {
  local pid_file="$1" name="$2" pid token attempt
  if launcher_running "$pid_file"; then
    read -r pid token < "$pid_file"
    kill -TERM "$pid" 2>/dev/null || true
    for attempt in {1..40}; do
      launcher_running "$pid_file" || break
      sleep 0.25
    done
  fi
  if launcher_running "$pid_file"; then
    echo "$name 尚未退出，请稍后重新运行关闭脚本。" >&2
    return 1
  fi
  rm -f -- "$pid_file"
}
