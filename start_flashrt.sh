#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"
VENV="${FLASHRT_VENV:-$ROOT/runtime/venv}"
cd "$ROOT"
[[ -x "$VENV/bin/python" ]] || { echo "Run install_flashrt.sh inside the container first." >&2; exit 2; }
"$VENV/bin/python" code/envcheck.py --local-only
"$VENV/bin/python" -c 'import sys; sys.path.insert(0,"code"); import config; print("Auto-Slice: http://%s:%s" % (config._cfg["host"], config._cfg["port"]))'
exec "$VENV/bin/python" code/service.py
