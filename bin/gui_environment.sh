#!/usr/bin/env bash
# Source a user-owned local configuration when present.
GUI_ENV="${AUTOSLICE_GUI_ENV:-${XDG_CONFIG_HOME:-$HOME/.config}/auto-slice-v4/gui.env}"
if [[ "${AUTOSLICE_GUI_SKIP_ENV:-0}" != 1 && -f "$GUI_ENV" ]]; then
  set -a
  source "$GUI_ENV"
  set +a
fi

gui_is_container() {
  if [[ -n "${AUTOSLICE_IN_CONTAINER+x}" ]]; then
    [[ "$AUTOSLICE_IN_CONTAINER" == 1 ]]
  else
    [[ -e /.dockerenv || -e /run/.containerenv ]]
  fi
}

gui_python() {
  local root="$1" candidate
  if [[ -n "${AUTOSLICE_PYTHON:-}" ]]; then
    candidate="$(command -v -- "$AUTOSLICE_PYTHON")" || {
      echo "Auto-Slice Python not found: $AUTOSLICE_PYTHON" >&2
      return 1
    }
  elif [[ -n "${VIRTUAL_ENV:-}" && -x "$VIRTUAL_ENV/bin/python" ]]; then
    candidate="$VIRTUAL_ENV/bin/python"
  elif [[ -x "$root/.venv/bin/python" ]]; then
    candidate="$root/.venv/bin/python"
  elif [[ -x "$(dirname -- "$(dirname -- "$root")")/venvs/$(basename -- "$root")/bin/python" ]]; then
    candidate="$(dirname -- "$(dirname -- "$root")")/venvs/$(basename -- "$root")/bin/python"
  else
    candidate="$(command -v python3)" || { echo "Python 3 is required" >&2; return 1; }
  fi
  if [[ "$candidate" != /* ]]; then
    candidate="$(cd -- "$(dirname -- "$candidate")" && pwd)/$(basename -- "$candidate")"
  fi
  printf '%s\n' "$candidate"
}

# Re-exec only inside containers. The helper creates the service account when
# necessary and drops all supplementary groups before executing the script.
gui_drop_root() {
  local root="$1" purpose="$2" existing="$3" script="$4"
  shift 4
  if gui_is_container && [[ "$(id -u)" == 0 ]]; then
    local python
    python="$(gui_python "$root")" || return 1
    export AUTOSLICE_PYTHON="$python"
    if [[ "$existing" == 1 ]]; then
      exec "$python" -B "$root/scripts/container_runtime.py" --purpose "$purpose" --existing -- bash "$script" "$@"
    else
      exec "$python" -B "$root/scripts/container_runtime.py" --purpose "$purpose" -- bash "$script" "$@"
    fi
  fi
  return 0
}

gui_test_environment() {
  local key
  while IFS= read -r key; do
    case "$key" in
      AUTOSLICE_PYTHON|AUTOSLICE_TEST_V3_ROOT|AUTOSLICE_IN_CONTAINER) ;;
      FLASHRT_*|AUTOSLICE_*|SMARTSLICE_*) unset "$key" ;;
    esac
  done < <(compgen -e)
  unset PYTHONPATH PYTHONHOME
  export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 AUTOSLICE_GUI_SKIP_ENV=1
}
