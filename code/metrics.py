"""Append non-sensitive application measurements to a job-local JSONL file."""
import json
import os
import time
from pathlib import Path

def record(kind, **values):
    path = os.environ.get("FLASHRT_METRICS_PATH")
    if not path:
        return
    row = {"kind": kind, "stage": os.environ.get("FLASHRT_STAGE"), "time": time.time(), **values}
    with Path(path).open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
