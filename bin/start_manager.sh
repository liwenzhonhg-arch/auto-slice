#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
export AUTOSLICE_GUI_SKIP_ENV=1
source "$ROOT/bin/gui_environment.sh"
if gui_is_container; then
  echo "Run the real Model Manager on the host as an ordinary user" >&2
  exit 1
fi
CONFIG="${1:?Usage: start_manager.sh /path/to/manager.json}"
exec "${AUTOSLICE_HOST_PYTHON:-python3}" "$ROOT/host/model_manager.py" --config "$CONFIG"
