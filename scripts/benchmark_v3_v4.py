"""Run V3 sequentially and V4 as a batch through the same Model Manager."""
import argparse
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from v4_runtime.client import ManagerClient
from v4_runtime.scheduler import configure_models
from compare_runs import compare


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("inputs", nargs="+", type=Path)
    p.add_argument("--v3-project", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path, help="New directory")
    p.add_argument("--manager-url", default=os.environ.get("AUTOSLICE_MANAGER_URL", "http://127.0.0.1:8799"))
    p.add_argument("--token-file")
    p.add_argument("--chapter-mode", choices=("balanced", "strict", "semantic"), default="balanced")
    p.add_argument("--target-min", type=float)
    p.add_argument("--target-max", type=float)
    p.add_argument("--timestamps-only", action="store_true")
    p.add_argument("--descriptions", action="store_true")
    p.add_argument("--no-subtitles", action="store_true")
    p.add_argument("--conditions", default="", help="Record hardware and model warm-up conditions")
    p.add_argument("--order", choices=("v3-first", "v4-first"), default="v3-first")
    a = p.parse_args()
    if (a.target_min is None) != (a.target_max is None):
        p.error("Provide both duration limits")
    inputs = [x.resolve() for x in a.inputs]
    if len(set(inputs)) != len(inputs) or not all(x.is_file() for x in inputs):
        p.error("Provide distinct existing media files")
    v3 = a.v3_project.resolve() / "code" / "run.py"
    if not v3.is_file():
        p.error("V3 project does not contain code/run.py")
    out = a.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    client = ManagerClient(a.manager_url, token_file=a.token_file)
    info = client.request("/v1/status")
    timeout = configure_models(client, info)
    flags = ["--chapter-mode", a.chapter_mode]
    if a.target_min is not None:
        flags += ["--target-min", str(a.target_min), "--target-max", str(a.target_max)]
    for attr in ("timestamps_only", "descriptions", "no_subtitles"):
        if getattr(a, attr):
            flags.append("--" + attr.replace("_", "-"))
    result = {"conditions": a.conditions, "platform": platform.platform(), "models": info["models"],
              "order": a.order, "inputs": [str(x) for x in inputs], "v3_sessions": [], "comparisons": []}
    v3_outputs = {}

    def run_v3():
        start = time.monotonic()
        for i, media in enumerate(inputs):
            dest = out / "v3" / f"{i+1:02d}-{media.stem[:40]}"
            v3_outputs[str(media)] = dest
            tid = f"{i+1:020x}"
            env = client.environment(info["models"], tid, timeout)
            env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            client.acquire()
            try:
                # V3 makes its normal HTTP checks and requests. The proxy starts
                # each model on demand, so unused models are never preloaded.
                subprocess.run([sys.executable, str(v3), str(media), str(dest), *flags], env=env, check=True)
            finally:
                result["v3_sessions"].append(client.release())
        result["v3_wall_seconds"] = time.monotonic() - start

    def run_v4():
        start = time.monotonic()
        cmd = [sys.executable, str(ROOT / "code" / "run_v4.py"), "batch", *map(str, inputs),
               "--out-root", str(out / "v4"), "--manager-url", a.manager_url, *flags]
        if a.token_file:
            cmd += ["--token-file", a.token_file]
        subprocess.run(cmd, check=True)
        result["v4_wall_seconds"] = time.monotonic() - start

    try:
        for step in ((run_v3, run_v4) if a.order == "v3-first" else (run_v4, run_v3)):
            step()
        result["models_after"] = client.request("/v1/status")["models"]
        if result["models_after"] != result["models"]:
            raise RuntimeError("Model configuration changed during the benchmark")
        tasks = [json.loads(p.read_text(encoding="utf-8"))
                 for p in (out / "v4" / ".auto-slice-v4" / "tasks").glob("*.json")]
        for task in tasks:
            result["comparisons"].append({"source": task["source"],
                "comparison": compare(v3_outputs[task["source"]], Path(task["out"]))})
        result["quality_review"] = None
        result["note"] = ("V3 runs its normal pipeline through the same manager. V4 uses the batch scheduler. "
                          "Repeat with reversed order to assess warm-up effects. Review outputs manually.")
    finally:
        write(out / "benchmark.json", result)


if __name__ == "__main__":
    main()
