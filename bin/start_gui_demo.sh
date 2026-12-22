#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
export AUTOSLICE_GUI_SKIP_ENV=1
source "$ROOT/bin/gui_environment.sh"
AUTOSLICE_PYTHON="$(gui_python "$ROOT")"
export AUTOSLICE_PYTHON
gui_drop_root "$ROOT" demo 0 "$0" "$@"
exec "$AUTOSLICE_PYTHON" -B "$ROOT/tests/gui_fixture.py" "$@"
