#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$ROOT"
export PYTHONDONTWRITEBYTECODE=1
exec "${AUTOSLICE_PYTHON:-python3}" -m unittest discover -s tests -p test_gui_v4.py -v
