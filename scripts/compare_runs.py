"""Compare two completed Auto-Slice runs without inventing quality scores."""
import argparse
import difflib
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
from source_identity import normalize_recorded, normalize_sources


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def normalized(value):
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in value.items()
                if not k.endswith(("_base_url", "_launch_sha256"))}
    if isinstance(value, list):
        return [normalized(v) for v in value]
    return value


def normalized_identity(identity):
    result = normalized(identity)
    stages = result.get("stages", {})
    for stage in stages.values():
        if "sources" in stage:
            stage["sources"] = normalize_sources(stage["sources"])
        if "audio_export" in stage:
            stage["audio_export"] = normalize_recorded("audio_export.py", stage["audio_export"])
    for current, previous in (("2", "1"), ("3", "2"), ("4", "3"), ("5", "4")):
        if current in stages and previous in stages:
            raw = json.dumps(stages[previous], ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
            stages[current]["upstream"] = hashlib.sha256(raw).hexdigest()
    return result


def rows(path):
    return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]


def inspect(root):
    work = root / "_中间文件"
    state = read(work / "job_state.json")
    metrics = read(root / "task_metrics.json")
    chapters = read(work / "chapters.json")["chapters"]
    texts = [r["text"] for r in rows(work / "body_fixed.jsonl")]
    videos = []
    if shutil.which("ffprobe"):
        for path in sorted(root.glob("*/*.mp4")):
            if path.stem.endswith("_竖屏"):
                continue
            result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                     "-of", "json", str(path)], capture_output=True, text=True)
            videos.append({"file": str(path.relative_to(root)), "probe_ok": result.returncode == 0,
                           "duration": json.loads(result.stdout).get("format", {}).get("duration")
                           if result.returncode == 0 else None})
    return {"state": state, "metrics": metrics, "chapters": chapters, "texts": texts, "videos": videos}


def compare(a, b):
    x, y = inspect(a), inspect(b)
    ix, iy = x["state"]["identity"], y["state"]["identity"]
    same = normalized_identity(ix) == normalized_identity(iy)
    launches_x = {k: v for k, v in ix.get("inference", {}).items() if k.endswith("_launch_sha256")}
    launches_y = {k: v for k, v in iy.get("inference", {}).items() if k.endswith("_launch_sha256")}
    common = launches_x.keys() & launches_y.keys()
    launch_match = (False if any(launches_x[k] != launches_y[k] for k in common) else
                    True if len(common) == 3 else None)
    boundaries = lambda z: [(c["start"], c["end"]) for c in z["chapters"]]
    def coverage(z):
        bounds = boundaries(z)
        return {"starts_at_zero": bool(bounds) and abs(bounds[0][0]) < .01,
                "contiguous": all(abs(p[1]-q[0]) < .01 for p, q in zip(bounds, bounds[1:])),
                "chapters": len(bounds), "end_seconds": bounds[-1][1] if bounds else None}
    def stats(z):
        m = z["metrics"]
        return {"status": m.get("status"), "active_stage_seconds": m.get("active_seconds"),
                "requests": m.get("requests"), "llm": m.get("llm"), "outputs": m.get("outputs"),
                "stage_runs": m.get("stage_runs")}
    return {"same_input": ix.get("video_sha256") == iy.get("video_sha256"),
            "same_pipeline_identity_except_endpoints_and_launch_metadata": same,
            "launch_configuration_match": launch_match,
            "comparison_valid": same and launch_match is not False and
                                x["state"].get("status") == y["state"].get("status") == "done",
            "v3": stats(x), "v4": stats(y), "coverage": {"v3": coverage(x), "v4": coverage(y)},
            "same_chapter_boundaries": boundaries(x) == boundaries(y),
            "text_sequence_similarity": difflib.SequenceMatcher(None, x["texts"], y["texts"], autojunk=False).ratio(),
            "video_probe": {"v3": x["videos"], "v4": y["videos"]},
            "quality_review": None,
            "note": "A null launch comparison means a run did not record host launch settings. "
                    "Text similarity and duration do not establish quality. Review cuts, subtitles and titles against the source. "
                    "Active stage time excludes model startup outside V3 and may exclude pauses."}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("v3", type=Path)
    p.add_argument("v4", type=Path)
    p.add_argument("--output", type=Path)
    args = p.parse_args()
    result = compare(args.v3, args.v4)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as f:
            f.write(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
