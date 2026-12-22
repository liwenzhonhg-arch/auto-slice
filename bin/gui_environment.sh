#!/usr/bin/env bash
# Source a user-owned local configuration when present.
GUI_ENV="${AUTOSLICE_GUI_ENV:-${XDG_CONFIG_HOME:-$HOME/.config}/auto-slice-v4/gui.env}"
if [[ -f "$GUI_ENV" ]]; then
  set -a
  source "$GUI_ENV"
  set +a
fi
