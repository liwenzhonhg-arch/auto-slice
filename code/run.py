"""Run the five business stages with content-verified checkpoints."""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import config
import envcheck
from metrics import record
from state import digest_data, digest_file, write_json

HERE = Path(__file__).resolve().parent
STAGES = {
    1: ("语音转写", "step1_asr.py", ("asr",), ("audio.wav", "segments.json", "sentences.jsonl")),
    2: ("整理句子", "step2_filter.py", (), ("body.jsonl",)),
    3: ("术语纠错", "step3_correct.py", ("llm",), ("body_fixed.jsonl", "corrections.txt", "glossary.json")),
    4: ("分章 + 导读", "step4_chapters.py", (), ("chapters.json", "embeddings.json", "chapter_plan.json")),
    5: ("文字稿 + 切视频", "step5_export.py", (), ()),
}

def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))

def resolve_target(job, minimum=None, maximum=None, semantic_only=False):
    if (minimum is None) != (maximum is None):
        raise ValueError("--target-min and --target-max must be supplied together")
    if semantic_only and minimum is not None:
        raise ValueError("--semantic-only cannot be combined with duration targets")
    target = job.get("target", config._cfg["default_target"])
    if semantic_only:
        target = None
    elif minimum is not None:
        target = [minimum, maximum]
    if target is not None and (not isinstance(target, list) or len(target) != 2
            or any(type(x) not in (int, float) for x in target) or not 0 < target[0] < target[1] < float("inf")):
        raise ValueError("Invalid target duration")
    return target

def stage_outputs(work, number, video, out):
    if number < 5:
        return [work / name for name in STAGES[number][3]]
    chapters = load_json(work / "chapters.json")["chapters"]
    files = [out / "复核报告.md"]
    for c in chapters:
        from step5_export import safe
        stem = f"{c['idx']:02d}_{safe(c['title'])}"
        folder = out / stem
        files.extend(folder / (stem + suffix) for suffix in (".mp4", ".srt", "_标题.txt", "_导读.txt"))
    return files

def hashes(paths):
    if not all(p.is_file() for p in paths):
        return None
    return {str(p.name): digest_file(p) for p in paths}

def valid_stage(work, number, video, out):
    marker = work / f"stage_{number}.json"
    if not marker.exists():
        return False
    try:
        stored = load_json(marker)
        paths = stage_outputs(work, number, video, out)
        if number == 5:
            # User-editable captions and titles may change after export.
            return all(p.is_file() and (p.stat().st_size > 0 or p.suffix == ".txt") for p in paths)
        return hashes(paths) == stored["outputs"] and stored["outputs"] is not None
    except (ValueError, OSError, KeyError):
        return False

def valid_plan(work):
    marker = work / "stage_4_plan.json"
    try:
        outputs = hashes([work / "embeddings.json", work / "chapter_plan.json"])
        return marker.exists() and outputs is not None and load_json(marker)["outputs"] == outputs
    except (ValueError, OSError, KeyError):
        return False

def check_models(models):
    for kind in models:
        status, _, msg = envcheck.check_model(kind)
        print(f"[{status}] {kind}: {msg}", flush=True)
        if status == "bad":
            raise RuntimeError(msg)

def execute(cmd, stage):
    env = dict(os.environ, FLASHRT_STAGE=str(stage), PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    result = subprocess.run(cmd, env=env)
    if result.returncode:
        raise RuntimeError(f"Stage {stage} exited with code {result.returncode}")

def identity(video, target):
    from cache_migration import embedding_contract, scoped, symbols
    settings = config.inference_identity()
    def sources(*names):
        return {name: digest_file(HERE / name) for name in names}
    stages = {}
    stages["1"] = {"sources": sources("step1_asr.py", "state.py"), "settings": scoped(settings, "asr"),
                   "client": symbols("flashrt_client.py", ["_json_object", "_multipart",
                       "FlashRTClient._request", "FlashRTClient.transcribe"]),
                   "words": symbols("subtitles.py", ["normalized", "sentence_words"])}
    stages["2"] = {"upstream": digest_data(stages["1"]), "sources": sources("step2_filter.py", "state.py")}
    stages["3"] = {"upstream": digest_data(stages["2"]),
                   "sources": sources("step3_correct.py", "term_fixes.json", "llm.py", "flashrt_client.py"),
                   "settings": scoped(settings, "llm"), "domain": config._cfg["correction_domain"],
                   "terms": config.correction_terms(), "batch_size": config._cfg["correction_batch_size"],
                   "mode": config._cfg["correction_mode"], "output": config._cfg["correction_output"],
                   "retries": [config._cfg["json_retries"], config._cfg["validation_retries"]]}
    contract = embedding_contract()
    stages["4"] = {"upstream": digest_data(stages["3"]), "sources": sources("step4_chapters.py", "segmenter.py"),
                   "embedding_contract": contract, "settings": scoped(settings, "embedding"),
                   "llm": scoped(settings, "llm"), "target": target}
    stages["5"] = {"upstream": digest_data(stages["4"]), "sources": sources("step5_export.py", "subtitles.py", "titles.py")}
    return {"format": 2, "video_sha256": digest_file(video), "target": target, "inference": settings,
            "stages": stages, "embedding_contract": contract}

def summary(work, video, out, state):
    events_path = work / "metrics.jsonl"
    events = []
    if events_path.exists():
        for line in events_path.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    requests = [e for e in events if e.get("kind") == "http" and e.get("endpoint") != "/v1/models"
                and e.get("endpoint") != "/v1/audio/spec"]
    stats = {}
    for kind in ("asr", "llm", "embedding"):
        rows = [e for e in requests if e.get("service") == kind]
        stats[kind] = {"http_attempts": len(rows), "failed_attempts": sum(e["status"] != "ok" for e in rows),
                       "retries": sum(e["attempt"] > 1 for e in rows),
                       "http_seconds": sum(e["elapsed_seconds"] for e in rows)}
    asr = [e for e in events if e.get("kind") == "asr_chunk"]
    audio = [e for e in events if e.get("kind") == "asr_audio"]
    video_events = [e for e in events if e.get("kind") == "video_input"]
    extracts = [e for e in events if e.get("kind") == "audio_extract"]
    duration = sum(e["duration_seconds"] for e in asr)
    wall = sum(e["elapsed_seconds"] for e in asr)
    usage = [e for e in events if e.get("kind") == "llm_usage"]
    def token_sum(key):
        vals = [e[key] for e in usage if type(e.get(key)) is int]
        return sum(vals) if vals else None
    def mean(rows, key):
        vals = [e[key] for e in rows if type(e.get(key)) in (int, float)]
        return sum(vals) / len(vals) if vals else None
    server_rtf_rows = [e for e in asr if type(e.get("server_asr_rtf")) in (int, float)]
    server_audio = sum(e["duration_seconds"] for e in server_rtf_rows)
    events_by_kind = {}
    for e in events:
        events_by_kind[e.get("kind", "unknown")] = events_by_kind.get(e.get("kind", "unknown"), 0) + 1
    embeds = [e for e in events if e.get("kind") == "embedding"]
    outputs = []
    if (work / "chapters.json").exists():
        for p in stage_outputs(work, 5, video, out):
            if p.suffix == ".mp4" and p.is_file():
                outputs.append({"file": str(p.relative_to(out)), "bytes": p.stat().st_size})
    data = {"status": state["status"], "failed_stage": state.get("failed_stage"),
            "created_at": state.get("created"),
            "video": {"name": video.name, "bytes": video.stat().st_size, "sha256": state["identity"]["video_sha256"],
                      "duration_seconds": video_events[-1].get("duration_seconds") if video_events else None},
            "models": {k: config._cfg[k + "_model"] for k in ("asr", "llm", "embedding")},
            "stage_runs": state["stage_runs"], "active_seconds": sum(r["seconds"] for r in state["stage_runs"]),
            "resumed": state.get("resumed", False), "requests": stats,
            "asr": {"audio_seconds": audio[-1].get("duration_seconds") if audio else None,
                    "segments": audio[-1].get("segments") if audio else None,
                    "inference_attempts": len([e for e in requests if e.get("service") == "asr"]),
                    "cache_hits": events_by_kind.get("asr_cache_hit", 0),
                    "silence_skips": events_by_kind.get("asr_silence", 0),
                    "invalid_responses": events_by_kind.get("asr_invalid", 0),
                    "alignment_retries": events_by_kind.get("asr_retry", 0),
                    "timestamp_fallbacks": events_by_kind.get("asr_fallback", 0),
                    "audio_extract_seconds": sum(e["elapsed_seconds"] for e in extracts if not e.get("cached")),
                    "new_audio_seconds": duration, "application_seconds": wall,
                    "application_rtf": wall / duration if duration else None,
                    "server_model_rtf": (sum(e["server_asr_rtf"] * e["duration_seconds"] for e in server_rtf_rows)
                                         / server_audio if server_audio else None),
                    "server_e2e_seconds": mean(asr, "server_reported_e2e_seconds")},
            "llm": {"input_tokens": token_sum("input_tokens"), "output_tokens": token_sum("output_tokens"),
                    "requests_by_stage": {str(n): sum(e.get("stage") == str(n) and e.get("service") == "llm" for e in requests)
                                          for n in (3, "4-describe", 5)},
                    "ttft_seconds": mean(usage, "ttft_seconds"),
                    "prefill_tokens_per_second": mean(usage, "prefill_tokens_per_second"),
                    "decode_tokens_per_second": mean(usage, "decode_tokens_per_second"),
                    "tokens_per_second": mean(usage, "decode_tokens_per_second"),
                    "server_e2e_seconds": mean(usage, "server_e2e_seconds"),
                    "json_errors": events_by_kind.get("json_error", 0),
                    "validation_errors": events_by_kind.get("validation_error", 0),
                    "correction_splits": events_by_kind.get("correction_fallback", 0),
                    "correction_empty_batches": events_by_kind.get("correction_empty", 0),
                    "correction_rejections": events_by_kind.get("correction_rejected", 0)},
            "embedding": embeds, "event_counts": events_by_kind,
            "outputs": {"video_count": len(outputs), "video_bytes": sum(p["bytes"] for p in outputs), "videos": outputs},
            "video_events": [e for e in events if e.get("kind") in ("subtitle_export", "video_encode", "vertical")],
            "metrics_note": "HTTP wall time includes transport. Reported server rates are averaged across available responses; null means unavailable. Raw server fields and units are in metrics.jsonl. Host model memory is not measured here."}
    write_json(out / "task_metrics.json", data)

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", help="Video path or a JSON job file")
    parser.add_argument("out", nargs="?")
    parser.add_argument("--from-stage", type=int, choices=range(1, 6), default=1)
    parser.add_argument("--stop-after", type=int, choices=range(1, 6), default=5)
    parser.add_argument("--chapter-phase", choices=("all", "plan", "describe"), default="all",
                        help="Run only the embedding plan or LLM description part of stage 4")
    parser.add_argument("--target-min", type=float, help="Minimum chapter duration in seconds")
    parser.add_argument("--target-max", type=float, help="Maximum chapter duration in seconds")
    parser.add_argument("--semantic-only", action="store_true", help="Disable duration targets")
    parser.add_argument("--reuse-from", type=Path, help="Import verified ASR and embedding caches from an older output directory")
    args = parser.parse_args(argv)
    if args.from_stage > args.stop_after:
        parser.error("--from-stage must not exceed --stop-after")
    if args.chapter_phase != "all" and (args.from_stage != 4 or args.stop_after != 4):
        parser.error("--chapter-phase plan/describe requires --from-stage 4 --stop-after 4")
    job = {}
    if args.video.lower().endswith(".json"):
        job = load_json(args.video)
        video = Path(job["video"]).resolve()
        out = Path(job["out"]).resolve() if job.get("out") else None
    else:
        video = Path(args.video).resolve()
        out = Path(args.out).resolve() if args.out else None
    if not video.is_file():
        raise ValueError("Video does not exist")
    try:
        target = resolve_target(job, args.target_min, args.target_max, args.semantic_only)
    except ValueError as exc:
        parser.error(str(exc))
    out = out or video.parent / ("输出_" + video.stem)
    work = out / "_中间文件"
    state_path = work / "job_state.json"
    if out.exists() and not state_path.exists() and any(out.iterdir()):
        raise ValueError("Output directory is not empty and has no verified job state; choose a new output directory")
    ident = identity(video, target)
    if state_path.exists():
        if args.reuse_from:
            parser.error("--reuse-from requires a new output directory")
        state = load_json(state_path)
        if state.get("identity") != ident:
            old = state.get("identity", {})
            changed = [k for k, v in ident["stages"].items() if old.get("stages", {}).get(k) != v]
            raise ValueError("Input, configuration or stages changed (" + ",".join(changed or ["identity"]) +
                             "); use a new output directory with --reuse-from to import compatible caches")
        state["resumed"] = True
    else:
        state = {"identity": ident, "created": time.time(), "stage_runs": [], "status": "running", "resumed": False}
        work.mkdir(parents=True, exist_ok=True)
        if args.reuse_from:
            from cache_migration import import_caches
            if args.reuse_from.resolve() == out.resolve():
                parser.error("Cache source and destination must differ")
            import_caches(args.reuse_from, work, ident)
        write_json(state_path, state)
    write_json(work / "options.json", {"target": target})
    for n in range(1, args.from_stage):
        if not valid_stage(work, n, video, out):
            raise ValueError(f"Stage {n} is incomplete; resume from that stage")
    local_checks = envcheck.check_all(models=())
    bad = [(n, m) for s, n, m in local_checks if s == "bad"]
    if bad:
        raise RuntimeError("Application checks failed: " + str(bad))
    state["status"], state["failed_stage"] = "running", None
    write_json(state_path, state)
    os.environ["FLASHRT_METRICS_PATH"] = str(work / "metrics.jsonl")
    try:
        for n in range(args.from_stage, args.stop_after + 1):
            name, script, models, _ = STAGES[n]
            print(f"\n=== {n}/5 {name} ===", flush=True)
            if valid_stage(work, n, video, out):
                record("stage_cache_hit", stage_number=n)
                print("已完成，跳过。", flush=True)
                continue
            check_models(() if n == 3 and config._cfg["correction_mode"] == "off" else models)
            cmd = [sys.executable, str(HERE / script)]
            cmd += [str(video), str(work)] if n == 1 else ([str(video), str(work), str(out)] if n == 5 else [str(work)])
            started_at = time.time()
            start = time.monotonic()
            try:
                if n == 4:
                    if not valid_plan(work):
                        if args.chapter_phase == "describe":
                            raise ValueError("Chapter plan is incomplete; run the plan phase first")
                        check_models(("embedding",))
                        execute(cmd + ["plan"], "4-plan")
                        plan_hashes = hashes([work / "embeddings.json", work / "chapter_plan.json"])
                        if plan_hashes is None:
                            raise RuntimeError("Chapter plan is incomplete")
                        write_json(work / "stage_4_plan.json", {"outputs": plan_hashes})
                    if args.chapter_phase == "plan":
                        status = "done"
                        break
                    check_models(("llm",))
                    execute(cmd + ["describe"], "4-describe")
                else:
                    execute(cmd, n)
                paths = stage_outputs(work, n, video, out)
                output_hashes = hashes(paths) if n < 5 else None
                if n < 5 and output_hashes is None or n == 5 and not all(p.is_file() for p in paths):
                    raise RuntimeError(f"{name} did not produce all required files")
                write_json(work / f"stage_{n}.json", {"outputs": output_hashes})
                status = "done"
            except BaseException:
                status = "failed"
                raise
            finally:
                state["stage_runs"].append({"stage": n, "name": name, "started_at": started_at,
                                            "ended_at": time.time(), "seconds": time.monotonic()-start, "status": status})
                write_json(state_path, state)
            print(f"（{name} 用时 {time.monotonic()-start:.1f} 秒）", flush=True)
        state["status"] = "done" if args.stop_after == 5 else "paused"
        print("全部完成 ->" if state["status"] == "done" else "已停在阶段边界 ->", out, flush=True)
    except BaseException as exc:
        state["status"], state["failed_stage"] = "failed", n if "n" in locals() else None
        print(f"失败：{type(exc).__name__}: {exc}。修复后使用相同输入和输出目录重试。", flush=True)
        raise
    finally:
        write_json(state_path, state)
        summary(work, video, out, state)

if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as exc:
        print("错误：" + str(exc), file=sys.stderr, flush=True)
        sys.exit(1)
