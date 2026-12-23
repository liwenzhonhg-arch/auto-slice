#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
export AUTOSLICE_GUI_SKIP_ENV=1
source "$ROOT/bin/gui_environment.sh"
if gui_is_container && [[ "$(id -un)" == "${AUTOSLICE_RUN_USER:-autoslice}" ]]; then
  CLI_BASE="${AUTOSLICE_CONTAINER_STATE:-/var/lib/auto-slice-v4}/cli"
  export AUTOSLICE_CLI_CONFIG="${AUTOSLICE_CLI_CONFIG:-$CLI_BASE/config.json}"
  export AUTOSLICE_CLI_STATE="${AUTOSLICE_CLI_STATE:-$CLI_BASE/runs}"
  export AUTOSLICE_PRESET_DIR="${AUTOSLICE_PRESET_DIR:-$CLI_BASE/../presets}"
fi
if [[ -z "${AUTOSLICE_PYTHON:-}" && -z "${VIRTUAL_ENV:-}" && ! -x "$ROOT/.venv/bin/python" \
      && -x /workspace/venvs/auto-slice-v4.2/bin/python ]]; then
  AUTOSLICE_PYTHON=/workspace/venvs/auto-slice-v4.2/bin/python
fi
AUTOSLICE_PYTHON="$(gui_python "$ROOT")"
export AUTOSLICE_PYTHON
gui_drop_root "$ROOT" cli 0 "$0" "$@"
cd -- "$ROOT"
exec "$AUTOSLICE_PYTHON" -B -m v4_runtime.cli_agent "$@"
