#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
ACTION="${1:-}"
KIND="${2:-}"
case "$ACTION:$KIND" in
  start:web|stop:web|status:web|start:manager|stop:manager|status:manager) ;;
  *) echo "Usage: gui_process.sh {start|stop|status} {web|manager}" >&2; exit 2 ;;
esac
STATE="${AUTOSLICE_GUI_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/auto-slice-v4/gui}"
umask 077
mkdir -p -- "$STATE"
exec 9>"$STATE/control.lock"
flock -x 9
PIDFILE="$STATE/$KIND.pid"
BOOT="$(cat /proc/sys/kernel/random/boot_id)"
if [[ "$KIND" == web ]]; then
  EXPECTED="$ROOT/code/service_v4.py"
  COMMAND="$ROOT/bin/start_gui_web.sh"
  HEALTH_PYTHON="${AUTOSLICE_PYTHON:-python3}"
else
  EXPECTED="$ROOT/host/model_manager.py"
  COMMAND="$ROOT/bin/start_gui_manager.sh"
  HEALTH_PYTHON="${AUTOSLICE_HOST_PYTHON:-python3}"
fi
process_start_ticks() {
  local stat rest
  [[ -r "/proc/$1/stat" ]] || return 1
  IFS= read -r stat < "/proc/$1/stat" || return 1
  rest="${stat##*) }"
  local -a fields
  read -r -a fields <<< "$rest"
  [[ "${fields[0]:-Z}" != Z && -n "${fields[19]:-}" ]] || return 1
  printf '%s' "${fields[19]}"
}
owned_process() {
  local pid saved_boot ticks current arg found=0
  [[ -r "$PIDFILE" ]] || return 1
  read -r pid saved_boot ticks < "$PIDFILE" || return 1
  [[ "$pid" =~ ^[0-9]+$ && "$saved_boot" == "$BOOT" ]] || return 1
  current="$(process_start_ticks "$pid")" || return 1
  [[ "$current" == "$ticks" && -r "/proc/$pid/cmdline" ]] || return 1
  while IFS= read -r -d '' arg; do
    [[ "$arg" == "$EXPECTED" ]] && found=1
  done < "/proc/$pid/cmdline"
  [[ "$found" == 1 ]] || return 1
  OWNED_PID="$pid"
}
case "$ACTION" in
  status)
    if owned_process; then echo "$KIND running ($OWNED_PID)"; else echo "$KIND stopped"; exit 1; fi
    ;;
  start)
    if owned_process; then echo "$KIND already running ($OWNED_PID)"; exit 0; fi
    rm -f -- "$PIDFILE"
    nohup bash "$COMMAND" >> "$STATE/$KIND.log" 2>&1 9>&- < /dev/null &
    pid=$!
    ticks="$(process_start_ticks "$pid")" || { echo "$KIND failed; see $STATE/$KIND.log" >&2; exit 1; }
    printf '%s %s %s\n' "$pid" "$BOOT" "$ticks" > "$PIDFILE"
    for attempt in {1..120}; do
      if owned_process && "$HEALTH_PYTHON" "$ROOT/scripts/gui_health.py" "$KIND" "$OWNED_PID" >/dev/null 2>&1; then
        echo "$KIND started ($OWNED_PID)"; exit 0
      fi
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.25
    done
    if owned_process; then kill -TERM "$OWNED_PID"; fi
    echo "$KIND failed to start; see $STATE/$KIND.log" >&2
    exit 1
    ;;
  stop)
    if ! owned_process; then echo "$KIND is not owned by this launcher"; exit 0; fi
    pid="$OWNED_PID"
    kill -TERM "$pid"
    for attempt in {1..300}; do
      if ! owned_process; then rm -f -- "$PIDFILE"; echo "$KIND stopped"; exit 0; fi
      sleep 0.1
    done
    echo "$KIND is still stopping; inspect $STATE/$KIND.log" >&2
    exit 1
    ;;
esac
