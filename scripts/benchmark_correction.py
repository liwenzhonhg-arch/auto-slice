"""Compare correction variants against one body/glossary using the configured FlashRT service."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("body", type=Path, help="Verified body.jsonl")
    p.add_argument("glossary", type=Path, help="Identical verified glossary.json for every run")
    p.add_argument("output", type=Path, help="New, empty benchmark directory")
    p.add_argument("--sizes", type=int, nargs="+", default=[5, 10, 20, 40])
    p.add_argument("--modes", nargs="+", choices=["standard", "fast", "optimized", "off"], default=["standard"])
    args = p.parse_args()
    if any(mode != "off" for mode in args.modes) and not (args.glossary.parent / "glossary_identity.json").is_file():
        p.error("非 off 模式需要 V4.4.1 生成且可校验的 glossary_identity.json，避免每组重新提取术语")
    args.output.mkdir(parents=True, exist_ok=False)
    results = []
    for mode in args.modes:
        for output in ("full", "sparse"):
            for size in args.sizes:
                folder = args.output / f"{mode}-{output}-{size}"
                folder.mkdir()
                shutil.copyfile(args.body, folder / "body.jsonl")
                shutil.copyfile(args.glossary, folder / "glossary.json")
                identity = args.glossary.parent / "glossary_identity.json"
                if identity.is_file():
                    shutil.copyfile(identity, folder / "glossary_identity.json")
                env = dict(os.environ, FLASHRT_CORRECTION_MODE=mode, FLASHRT_CORRECTION_OUTPUT=output,
                           FLASHRT_CORRECTION_BATCH_SIZE=str(size), FLASHRT_METRICS_PATH=str(folder / "metrics.jsonl"),
                           FLASHRT_STAGE="3", PYTHONIOENCODING="utf-8")
                t = time.monotonic()
                proc = subprocess.run([sys.executable, str(ROOT / "code" / "step3_correct.py"), str(folder), "correction"], env=env)
                elapsed = time.monotonic() - t
                path = folder / "metrics.jsonl"
                events = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
                req = [e for e in events if e.get("kind") == "http" and e.get("service") == "llm"]
                usage = [e for e in events if e.get("kind") == "llm_usage"]
                def tokens(key):
                    values = [e[key] for e in usage if type(e.get(key)) is int]
                    return sum(values) if values else None
                results.append({"mode": mode, "output": output, "batch_size": size, "exit_code": proc.returncode,
                    "elapsed_seconds": elapsed, "http_attempts": len(req),
                    "mean_http_seconds": sum(e["elapsed_seconds"] for e in req) / len(req) if req else None,
                    "input_tokens": tokens("input_tokens"), "output_tokens": tokens("output_tokens"),
                    "json_errors": sum(e.get("kind") == "json_error" for e in events),
                    "validation_errors": sum(e.get("kind") == "validation_error" for e in events),
                    "http_retries": sum(e.get("attempt", 1) > 1 for e in req),
                    "splits": sum(e.get("kind") in ("correction_fallback", "correction_budget") for e in events),
                    "empty_batches": sum(e.get("kind") == "correction_empty" for e in events),
                    "quality": None, "quality_note": "Manual review against source and reference required"})
                (args.output / "benchmark.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    if any(r["exit_code"] for r in results):
        raise SystemExit(1)

if __name__ == "__main__":
    main()
