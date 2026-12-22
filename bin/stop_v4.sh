#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
exec "${AUTOSLICE_PYTHON:-python3}" "$ROOT/code/run_v4.py" cancel "$@"
