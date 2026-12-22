#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
CONFIG="${1:?Usage: stop_manager.sh /path/to/manager.json}"
exec "${AUTOSLICE_HOST_PYTHON:-python3}" "$ROOT/host/model_manager.py" --config "$CONFIG" --stop
