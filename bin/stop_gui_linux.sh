#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
source "$ROOT/bin/gui_environment.sh"
CONTAINER="${AUTOSLICE_CONTAINER:-}"
CONTAINER_ROOT="${AUTOSLICE_CONTAINER_ROOT:-/workspace/apps/auto-slice-v4}"
if [[ -n "$CONTAINER" ]]; then
  args=()
  if [[ -n "${AUTOSLICE_GUI_STATE:-}" ]]; then args+=(-e AUTOSLICE_GUI_STATE); fi
  docker exec "${args[@]}" "$CONTAINER" bash "$CONTAINER_ROOT/bin/gui_process.sh" stop web
else
  bash "$ROOT/bin/gui_process.sh" stop web
fi
bash "$ROOT/bin/gui_process.sh" stop manager
