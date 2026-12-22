"""Run audio inputs through the V4 batch scheduler in timestamp mode."""
import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path)
    parser.add_argument("--out-root", required=True, type=Path)
    parser.add_argument("--chapter-mode", choices=("balanced", "strict", "semantic"), default="balanced")
    parser.add_argument("--descriptions", action="store_true")
    parser.add_argument("--no-subtitles", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    command = [sys.executable, str(ROOT / "code" / "run_v4.py"), "batch", *map(str, args.inputs),
               "--out-root", str(args.out_root), "--chapter-mode", args.chapter_mode, "--timestamps-only"]
    for flag in ("descriptions", "no_subtitles", "retry_failed"):
        if getattr(args, flag):
            command.append("--" + flag.replace("_", "-"))
    return subprocess.run(command).returncode


if __name__ == "__main__":
    raise SystemExit(main())
