#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
source "$ROOT/bin/gui_environment.sh"
if gui_is_container; then
  AUTOSLICE_PYTHON="$(gui_python "$ROOT")"
  export AUTOSLICE_PYTHON
  gui_drop_root "$ROOT" production 0 "$0" "$@"
  export AUTOSLICE_IN_CONTAINER=1
  bash "$ROOT/bin/gui_process.sh" start web
  echo "Open ${AUTOSLICE_GUI_URL:-http://127.0.0.1:8000/}"
  exit 0
fi
CONTAINER="${AUTOSLICE_CONTAINER:-}"
CONTAINER_ROOT="${AUTOSLICE_CONTAINER_ROOT:-/workspace/apps/$(basename -- "$ROOT")}"
if [[ -n "$CONTAINER" ]]; then
  command -v docker >/dev/null
  docker inspect --format 'Network={{.HostConfig.NetworkMode}} Privileged={{.HostConfig.Privileged}}' "$CONTAINER"
fi
manager_started=0
if ! bash "$ROOT/bin/gui_process.sh" status manager >/dev/null 2>&1; then
  bash "$ROOT/bin/gui_process.sh" start manager
  manager_started=1
fi
if [[ -n "$CONTAINER" ]]; then
  args=()
  for key in AUTOSLICE_MANAGER_URL AUTOSLICE_MANAGER_TOKEN_FILE AUTOSLICE_MANAGER_TOKEN AUTOSLICE_PYTHON FLASHRT_CONFIG SMARTSLICE_API_KEYS AUTOSLICE_GUI_STATE; do
    if [[ -n "${!key:-}" ]]; then args+=(-e "$key"); fi
  done
  if ! docker exec "${args[@]}" "$CONTAINER" bash "$CONTAINER_ROOT/bin/gui_process.sh" start web; then
    if (( manager_started )); then bash "$ROOT/bin/gui_process.sh" stop manager; fi
    exit 1
  fi
else
  if ! bash "$ROOT/bin/gui_process.sh" start web; then
    if (( manager_started )); then bash "$ROOT/bin/gui_process.sh" stop manager; fi
    exit 1
  fi
fi
echo "Open ${AUTOSLICE_GUI_URL:-http://127.0.0.1:8000/}"
