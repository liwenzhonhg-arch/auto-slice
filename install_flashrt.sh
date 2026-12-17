#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"
VENV="${FLASHRT_VENV:-$ROOT/runtime/venv}"
cd "$ROOT"

if [[ ! -f /.dockerenv ]]; then
  echo "Run this installer inside the existing Docker container." >&2
  exit 2
fi
. /etc/os-release
if [[ "$ID" != debian || "$VERSION_ID" != 13 || "$(uname -m)" != riscv64 ]]; then
  echo "This installer targets Debian 13 riscv64." >&2
  exit 2
fi
command -v python3 >/dev/null || { echo "Python 3 is required." >&2; exit 2; }
echo "Debian 13 riscv64 container. Project: $ROOT; venv: $VENV"
echo "Only missing application packages will be installed inside this container."
packages=()
command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null || packages+=(ffmpeg)
command -v fc-list >/dev/null || packages+=(fontconfig)
if ! command -v fc-list >/dev/null || [[ -z "$(fc-list :lang=zh family 2>/dev/null)" ]]; then
  packages+=(fonts-noto-cjk)
fi
for pair in fastapi:python3-fastapi uvicorn:python3-uvicorn PIL:python3-pil; do
  module="${pair%%:*}"; package="${pair#*:}"
  if ! python3 -c "import $module" >/dev/null 2>&1 && ! { [[ -x "$VENV/bin/python" ]] && "$VENV/bin/python" -c "import $module" >/dev/null 2>&1; }; then
    packages+=("$package")
  fi
done
if ! python3 code/multipart_support.py --module-only >/dev/null 2>&1 && ! { [[ -x "$VENV/bin/python" ]] && "$VENV/bin/python" code/multipart_support.py --module-only >/dev/null 2>&1; }; then
  packages+=(python3-python-multipart)
fi
if [[ ! -x "$VENV/bin/python" ]]; then
  python3 -c 'import venv, ensurepip' >/dev/null 2>&1 || packages+=(python3-venv)
fi
if (( ${#packages[@]} )); then
  if [[ "$(id -u)" != 0 ]]; then
    echo "Root inside the container is needed to install: ${packages[*]}" >&2
    exit 2
  fi
  apt-get update
  apt-get install -y --no-install-recommends "${packages[@]}"
fi
if [[ ! -e "$VENV" ]]; then
  python3 -m venv --system-site-packages "$VENV"
elif [[ ! -x "$VENV/bin/python" || ! -f "$VENV/pyvenv.cfg" ]]; then
  echo "Existing venv is incomplete; inspect it before continuing: $VENV" >&2
  exit 2
else
  system_version="$(python3 -c 'import sys; print(sys.version_info[:2])')"
  venv_version="$("$VENV/bin/python" -c 'import sys; print(sys.version_info[:2])')"
  [[ "$system_version" == "$venv_version" ]] || { echo "Python versions differ; cannot use system packages." >&2; exit 2; }
  if grep -q '^include-system-site-packages = false' "$VENV/pyvenv.cfg"; then
    echo "Enabling container system packages in the existing project venv."
    python3 -c 'from pathlib import Path; import sys; p=Path(sys.argv[1]); p.write_text(p.read_text().replace("include-system-site-packages = false", "include-system-site-packages = true"))' "$VENV/pyvenv.cfg"
  fi
fi
if ! "$VENV/bin/python" -c 'import fastapi, uvicorn, PIL' >/dev/null 2>&1; then
  "$VENV/bin/python" -m pip install --only-binary=:all: -r requirements.txt
fi
if ! "$VENV/bin/python" code/multipart_support.py >/dev/null 2>&1; then
  echo "Installing compatible FastAPI and python-multipart in the project venv."
  "$VENV/bin/python" -m pip install --only-binary=:all: --upgrade "fastapi>=0.110" "python-multipart>=0.0.18"
fi
"$VENV/bin/python" code/multipart_support.py
"$VENV/bin/python" code/envcheck.py --local-only
echo "Application dependencies checked. Configure model IDs and API keys before starting."
