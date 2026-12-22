#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
CONFIG="${1:-${AUTOSLICE_MANAGER_CONFIG:-$HOME/.config/auto-slice-v4/manager.json}}"
exec "$ROOT/bin/start_manager.sh" "$CONFIG"
