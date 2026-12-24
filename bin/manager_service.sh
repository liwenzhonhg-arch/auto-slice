#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")/.." && pwd)"
PYTHON="${AUTOSLICE_HOST_PYTHON:-$(command -v python3 || true)}"
if [[ -z "$PYTHON" ]]; then
  echo "宿主机需要 Python 3。请先安装 Python 3 后运行。" >&2
  exit 1
fi
exec "$PYTHON" -B "$ROOT/host/manager_service.py" "$@"
