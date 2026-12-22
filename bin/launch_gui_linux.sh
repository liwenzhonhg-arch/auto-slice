#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
source "$ROOT/bin/gui_environment.sh"
bash "$ROOT/bin/start_gui_linux.sh"
exec xdg-open "${AUTOSLICE_GUI_URL:-http://127.0.0.1:8000/}"
