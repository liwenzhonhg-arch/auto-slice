#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
exec bash "$ROOT/bin/cli_entry.sh" diagnose-asr "$@"
