#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
source "$ROOT/bin/gui_environment.sh"
if gui_is_container; then
  echo "Run the real Model Manager on the host as an ordinary user" >&2
  exit 1
fi
CONFIG="${1:-${AUTOSLICE_MANAGER_CONFIG:-$HOME/.config/auto-slice-v4/manager.json}}"
exec "$ROOT/bin/start_manager.sh" "$CONFIG"
