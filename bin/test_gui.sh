#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
export AUTOSLICE_GUI_SKIP_ENV=1
source "$ROOT/bin/gui_environment.sh"
AUTOSLICE_PYTHON="$(gui_python "$ROOT")"
export AUTOSLICE_PYTHON
gui_drop_root "$ROOT" test 0 "$0" "$@"
gui_test_environment
cd "$ROOT"
exec "$AUTOSLICE_PYTHON" -m unittest discover -s tests -p test_gui_v4.py -v "$@"
