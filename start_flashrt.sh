#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"
VENV="${FLASHRT_VENV:-$ROOT/runtime/venv}"
cd "$ROOT"
export AUTOSLICE_PYTHON="${AUTOSLICE_PYTHON:-$VENV/bin/python}"
[[ -x "$AUTOSLICE_PYTHON" ]] || { echo "Configure AUTOSLICE_PYTHON or the project venv first." >&2; exit 2; }
"$AUTOSLICE_PYTHON" code/envcheck.py --local-only
exec bash "$ROOT/bin/start_service_v4.sh"
