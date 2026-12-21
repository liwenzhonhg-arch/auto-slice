"""Run independent audio inputs sequentially, preserving a separate resumable job per file."""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def file_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("inputs", nargs="+", type=Path)
    p.add_argument("--out-root", required=True, type=Path)
    p.add_argument("--chapter-mode", choices=("balanced", "strict", "semantic"), default="balanced")
    p.add_argument("--descriptions", action="store_true")
    p.add_argument("--no-subtitles", action="store_true")
    a = p.parse_args()
    a.out_root.mkdir(parents=True, exist_ok=True)
    results = []
    for item in a.inputs:
        item = item.resolve()
        if not item.is_file():
            results.append({"source": str(item), "error": "file does not exist"})
            continue
        stem = re.sub(r'[^\w.-]+', '_', item.stem, flags=re.UNICODE).strip('._') or 'media'
        folder = a.out_root / (stem[:60] + '-' + file_hash(item)[:12])
        cmd = [sys.executable, str(ROOT / 'code' / 'run.py'), str(item), str(folder),
               '--timestamps-only', '--chapter-mode', a.chapter_mode]
        if a.descriptions:
            cmd.append('--descriptions')
        if a.no_subtitles:
            cmd.append('--no-subtitles')
        code = subprocess.run(cmd).returncode
        results.append({"source": str(item), "output": str(folder), "exit_code": code})
    report = a.out_root / ('batch-summary-' + str(time.time_ns()) + '.json')
    report.write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('Batch report:', report)
    if any(r.get('exit_code') != 0 for r in results):
        raise SystemExit(1)

if __name__ == '__main__':
    main()
