#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
exec "${AUTOSLICE_HOST_PYTHON:-python3}" -B "$ROOT/host/setup_cli.py" "$@"
