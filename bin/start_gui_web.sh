#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
source "$ROOT/bin/gui_environment.sh"
AUTOSLICE_PYTHON="$(gui_python "$ROOT")"
export AUTOSLICE_PYTHON
gui_drop_root "$ROOT" production 0 "$0" "$@"
"$AUTOSLICE_PYTHON" -B "$ROOT/scripts/gui_manager_check.py"
exec "$ROOT/bin/start_service_v4.sh"
