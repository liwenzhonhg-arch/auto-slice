"""Run the five business stages with content-verified checkpoints."""
import argparse
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import config
import envcheck
from metrics import record
from state import digest_data, digest_file, write_json
from source_identity import check_snapshot, source_digest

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

def media_type(path):
    result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:stream_disposition=attached_pic",
                             "-of", "json", str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode:
        raise ValueError("Cannot probe input media: " + result.stderr[-300:])
    streams = json.loads(result.stdout).get("streams", [])
    if not any(x.get("codec_type") == "audio" for x in streams):
        raise ValueError("Input has no audio stream")
    video = any(x.get("codec_type") == "video" and not x.get("disposition", {}).get("attached_pic", 0)
                for x in streams)
    return "video" if video else "audio"


def stage_outputs(work, number, video, out):
    if number < 5:
        return [work / name for name in STAGES[number][3]]
    options = load_json(work / "options.json") if (work / "options.json").exists() else {}
    if options.get("timestamps_only"):
        names = ["timestamps.csv", "timestamps.json", "transcript.txt", "review_report.md"]
        if options.get("subtitles", True):
            names.append("subtitles.srt")
        if options.get("descriptions") and not options.get("no_descriptions"):
            names.append("chapter_descriptions.md")
        return [out / name for name in names]
    chapters = load_json(work / "chapters.json")["chapters"]
    files = [out / "复核报告.md"]
    for c in chapters:
        from step5_export import safe
        stem = f"{c['idx']:02d}_{safe(c['title'])}"
        folder = out / stem
        suffixes = [".mp4"]
        if options.get("subtitles", True):
            suffixes.append(".srt")
        if not options.get("no_titles"):
            suffixes.append("_标题.txt")
        if not options.get("no_descriptions"):
            suffixes.append("_导读.txt")
        files.extend(folder / (stem + suffix) for suffix in suffixes)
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
            return all(p.is_file() and (p.stat().st_size > 0 or p.suffix in (".txt", ".srt")) for p in paths)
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

def identity(video, target, chapter_mode=None, output_options=None, video_sha256=None, model_snapshot=None):
    from cache_migration import embedding_contract, scoped, symbols
    settings = config.inference_identity(task_base=True)
    overrides = (model_snapshot or {}).get("stages", {})

    def stage_settings(phase):
        model = overrides.get(phase)
        if not model:
            return settings
        result = dict(settings)
        role = model["role"]
        result[role + "_model"] = model["model_id"]
        result[role + "_bundle"] = model["revision"]
        result[role + "_launch_sha256"] = model["launch_sha256"]
        result.update(model.get("application_parameters", {}))
        return result

    def stage_model_identity(phase):
        model = overrides.get(phase)
        if model:
            return {key: model.get(key) for key in
                    ("id", "role", "model_id", "revision", "launch_sha256", "parameters", "application_parameters")}
        return None

    def sources(*names):
        return {name: source_digest(HERE / name) for name in names}
    stages = {}
    stages["1"] = {"sources": sources("step1_asr.py", "state.py", "asr_timing.py", "asr_pipeline.py", "asr_diagnostics.py"),
                   "settings": scoped(stage_settings("asr"), "asr"),
                   "client": symbols("flashrt_client.py", ["_json_object", "_multipart",
                       "FlashRTClient._request", "FlashRTClient.transcribe"]),
                   "words": symbols("subtitles.py", ["normalized", "sentence_words"])}
    stages["2"] = {"upstream": digest_data(stages["1"]), "sources": sources("step2_filter.py", "state.py")}
    stages["3"] = {"upstream": digest_data(stages["2"]),
                   "sources": sources("step3_correct.py", "glossary_cache.py", "term_fixes.json", "llm.py", "flashrt_client.py"),
                   "settings": scoped(stage_settings("correction"), "llm"), "domain": config._cfg["correction_domain"],
                   "terms": config.correction_terms(), "batch_size": config._cfg["correction_batch_size"],
                   "batch_strategy": config._cfg["correction_batch_strategy"],
                    "batch_measure": config._cfg["correction_batch_measure"],
                    "batch_char_limit": config._cfg["correction_batch_char_limit"],
                    "batch_token_limit": config._cfg["correction_batch_token_limit"],
                   "mode": config._cfg["correction_mode"], "output": config._cfg["correction_output"],
                    "validation_policy": config._cfg["correction_validation_policy"],
                    "failure_policy": config._cfg["correction_failure_policy"],
                   "retries": [config._cfg["json_retries"], config._cfg["validation_retries"]]}
    glossary_identity = stage_model_identity("glossary")
    if glossary_identity is not None:
        stages["3"]["glossary_model"] = glossary_identity
    contract = embedding_contract()
    stages["4"] = {"upstream": digest_data(stages["3"]), "sources": sources("step4_chapters.py", "segmenter.py", "strict_chapters.py"),
                   "embedding_contract": contract, "settings": scoped(stage_settings("plan"), "embedding"),
                   "llm": scoped(stage_settings("describe"), "llm"), "target": target, "chapter_mode": chapter_mode or config._cfg["chapter_mode"]}
    stages["5"] = {"upstream": digest_data(stages["4"]), "sources": sources("step5_export.py", "subtitles.py", "titles.py", "strict_chapters.py")}
    if "titles" in overrides or "describe" in overrides:
        stages["5"]["titles_llm"] = scoped(stage_settings("titles"), "llm")
    stages["4"]["output_options"] = output_options or {}
    stages["5"]["output_options"] = output_options or {}
    if output_options and output_options.get("timestamps_only"):
        stages["5"]["audio_export"] = source_digest(HERE / "audio_export.py")
    return {"format": 2, "video_sha256": video_sha256 or digest_file(video), "target": target, "inference": settings,
            "stages": stages, "embedding_contract": contract}

def unique_asr_seconds(events):
    """Union observed request intervals; old or mixed schemas have unknown coverage."""
    if not events:
        return None
    spans = []
    for event in events:
        a, b = event.get("source_start"), event.get("source_end")
        if (type(a) not in (int, float) or type(b) not in (int, float)
                or not math.isfinite(a) or not math.isfinite(b) or not 0 <= a < b):
            return None
        spans.append((a, b))
    spans.sort()
    total, left, right = 0.0, *spans[0]
    for a, b in spans[1:]:
        if a <= right:
            right = max(right, b)
        else:
            total += right-left
            left, right = a, b
    return total + right-left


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
    detections = [e for e in events if e.get("kind") == "asr_segment_detection"]
    duration = sum(e["duration_seconds"] for e in asr)
    unique_duration = unique_asr_seconds(asr)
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
    plan = load_json(work / "chapter_plan.json") if (work / "chapter_plan.json").exists() else None
    chapter_data = load_json(work / "chapters.json") if (work / "chapters.json").exists() else None
    chapters = chapter_data.get("chapters", []) if chapter_data else []
    target = plan.get("target") if plan else None
    in_target = sum(target[0] <= c["end"]-c["start"] <= target[1] for c in chapters) if target else None
    audio_seconds = audio[-1].get("duration_seconds") if audio else None
    audio_duration_source = "application_event" if audio_seconds is not None else "unavailable"
    if audio_seconds is None and (work / "audio.wav").exists():
        import wave
        with wave.open(str(work / "audio.wav"), "rb") as wav:
            audio_seconds = wav.getnframes() / wav.getframerate()
        audio_duration_source = "decoded_wav_metadata"
    active = sum(r.get("seconds") or 0 for r in state["stage_runs"])
    calls = [e for e in events if e.get("kind") == "llm_call"]
    operations = {}
    for operation in sorted({e.get("operation") or "unknown" for e in calls + usage}):
        c = [e for e in calls if (e.get("operation") or "unknown") == operation]
        u = [e for e in usage if (e.get("operation") or "unknown") == operation]
        def total_tokens(key):
            vals = [e[key] for e in u if type(e.get(key)) is int]
            return sum(vals) if vals else None
        operations[operation] = {"calls": len(c), "failed_calls": sum(x.get("status") != "ok" for x in c),
                                 "application_seconds": sum(x["elapsed_seconds"] for x in c),
                                 "input_tokens": total_tokens("input_tokens"), "output_tokens": total_tokens("output_tokens")}
    data = {"status": state["status"], "failed_stage": state.get("failed_stage"),
            "created_at": state.get("created"),
            "video": {"name": video.name, "bytes": video.stat().st_size, "sha256": state["identity"]["video_sha256"],
                      "duration_seconds": video_events[-1].get("duration_seconds") if video_events else None},
            "models": {k: config._cfg[k + "_model"] for k in ("asr", "llm", "embedding")},
            "stage_runs": state["stage_runs"], "active_seconds": active,
            "successful_stage_seconds": sum(r.get("seconds") or 0 for r in state["stage_runs"] if r.get("status") == "done"),
            "active_to_audio_ratio": active / audio_seconds if audio_seconds else None,
            "cache_import": load_json(work / "cache_import.json") if (work / "cache_import.json").exists() else None,
            "chapters": {"count": len(chapters), "target": target, "within_target": in_target,
                         "duration_compliance": in_target / len(chapters) if in_target is not None and chapters else None,
                         "low_confidence_cuts": sum("低置信度" in n.get("reason", "") for n in (plan.get("notes", []) if plan else [])),
                         "warnings": plan.get("target_warnings", []) if plan else None},
            "resumed": state.get("resumed", False), "resume_count": state.get("resume_count", 0),
            "interrupted_runs": sum(r.get("status") == "interrupted" for r in state["stage_runs"]), "requests": stats,
            "asr": {"audio_seconds": audio_seconds, "audio_duration_source": audio_duration_source,
                    "segments": audio[-1].get("segments") if audio else (len(load_json(work / "segments.json")) if (work / "segments.json").exists() else None),
                    "inference_attempts": len([e for e in requests if e.get("service") == "asr"]),
                    "cache_hits": events_by_kind.get("asr_cache_hit", 0),
                    "split_cache_hits": events_by_kind.get("asr_split_cache_hit", 0),
                    "silence_skips": events_by_kind.get("asr_silence", 0),
                    "invalid_responses": events_by_kind.get("asr_invalid", 0),
                    "alignment_retries": events_by_kind.get("asr_retry", 0),
                    "splits": events_by_kind.get("asr_split", 0),
                    "timestamp_fallbacks": events_by_kind.get("asr_fallback", 0),
                    "audio_extract_seconds": (sum(e["elapsed_seconds"] for e in extracts if not e.get("cached"))
                                              if extracts else None),
                    "segment_detection_seconds": (sum(e["elapsed_seconds"] for e in detections if not e.get("cached"))
                                                  if detections else None),
                    "new_audio_seconds": unique_duration, "attempted_audio_seconds": duration if asr else None,
                    "application_seconds": wall if asr else None,
                    "application_rtf": wall / unique_duration if unique_duration else None,
                    "attempt_weighted_rtf": wall / duration if duration else None,
                    "server_model_rtf": (sum(e["server_asr_rtf"] * e["duration_seconds"] for e in server_rtf_rows)
                                         / server_audio if server_audio else None),
                    "server_e2e_seconds": mean(asr, "server_reported_e2e_seconds")},
            "llm": {"by_operation": operations, "input_tokens": token_sum("input_tokens"), "output_tokens": token_sum("output_tokens"),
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
            "metrics_note": "ASR application RTF uses unique source coverage and includes repeated successful attempts; attempted audio includes repeats. Older events without source bounds have null coverage and RTF. HTTP wall time includes transport. Reported server rates are averaged across available responses; null means unavailable. Raw server fields and units are in metrics.jsonl. Interrupted stages have unknown duration and are excluded from active_seconds. Host model memory is not measured here."}
    write_json(out / "task_metrics.json", data)

def mark_interrupted(state):
    """On resume, mark starts without a recorded finish as interrupted, without guessing duration."""
    for prior in state.get("stage_runs", []):
        if prior.get("status") == "running":
            prior.update(status="interrupted", ended_at=None, seconds=None,
                         reason="process ended without recording completion; duration unavailable")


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
    parser.add_argument("--timestamps-only", action="store_true", help="Export timestamps without encoding video")
    parser.add_argument("--descriptions", action="store_true", help="Generate chapter titles and descriptions with LLM")
    parser.add_argument("--no-subtitles", action="store_true", help="Do not export SRT in timestamps-only mode")
    parser.add_argument("--chapter-mode", choices=("balanced", "strict", "semantic"), help="Chapter planning mode")
    parser.add_argument("--semantic-only", action="store_true", help="Disable duration targets")
    parser.add_argument("--reuse-from", type=Path, help="Import verified ASR and embedding caches from an older output directory")
    parser.add_argument("--reuse-partial-asr-from", type=Path, help="Import revalidated partial ASR into a new output directory")
    parser.add_argument("--trust-legacy-runtime-config", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--import-only", action="store_true", help="Import and inspect caches without contacting models or running stages")
    parser.add_argument("--prepare-only", action="store_true", help="Prepare audio and segments without inference")
    parser.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.import_only and not args.reuse_from:
        parser.error("--import-only requires --reuse-from")
    if args.reuse_from and args.reuse_partial_asr_from:
        parser.error("Choose either full cache import or partial ASR import")
    if args.trust_legacy_runtime_config and not args.reuse_from:
        parser.error("--trust-legacy-runtime-config requires --reuse-from")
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
    chapter_mode = "semantic" if args.semantic_only or target is None else (args.chapter_mode or job.get("chapter_mode") or config._cfg["chapter_mode"])
    if chapter_mode not in ("balanced", "strict", "semantic"):
        parser.error("Invalid chapter mode")
    if chapter_mode == "semantic":
        target = None
    detected = job.get("media_type") if args.scheduled else media_type(video)
    if detected not in ("video", "audio"):
        raise ValueError("Invalid scheduled media type")
    output_options = {"timestamps_only": bool(args.timestamps_only or job.get("timestamps_only") or detected == "audio"),
                      "descriptions": bool(args.descriptions or job.get("descriptions")),
                      "subtitles": not (args.no_subtitles or job.get("no_subtitles", False)),
                      "source_name": job.get("source_name") or video.name,
                      "source_id": job.get("source_id") or None}
    for key in ("no_descriptions", "no_titles"):
        if job.get(key):
            output_options[key] = True
    out = out or video.parent / ("输出_" + video.stem)
    work = out / "_中间文件"
    state_path = work / "job_state.json"
    if out.exists() and not state_path.exists() and any(out.iterdir()):
        raise ValueError("Output directory is not empty and has no verified job state; choose a new output directory")
    video_sha256 = None
    if args.scheduled:
        check_snapshot(video, job.get("source_snapshot"))
        video_sha256 = job.get("video_sha256")
        if not isinstance(video_sha256, str) or len(video_sha256) != 64:
            raise ValueError("Scheduled job has no verified source hash")
    ident = identity(video, target, chapter_mode, output_options, video_sha256,
                     job.get("model_snapshot") if args.scheduled else None)
    if state_path.exists():
        if args.reuse_from or args.reuse_partial_asr_from:
            parser.error("--reuse-from requires a new output directory")
        state = load_json(state_path)
        if state.get("identity") != ident:
            old = state.get("identity", {})
            changed = [k for k, v in ident["stages"].items() if old.get("stages", {}).get(k) != v]
            raise ValueError("Input, configuration or stages changed (" + ",".join(changed or ["identity"]) +
                             "); use a new output directory with --reuse-from to import compatible caches")
        if not (args.scheduled and state.get("status") in ("paused", "done")):
            state["resumed"] = True
            state["resume_count"] = state.get("resume_count", 0) + 1
        mark_interrupted(state)
    else:
        state = {"identity": ident, "created": time.time(), "stage_runs": [], "status": "running", "resumed": False}
        work.mkdir(parents=True, exist_ok=True)
        if args.reuse_from:
            from cache_migration import import_caches
            if args.reuse_from.resolve() == out.resolve():
                parser.error("Cache source and destination must differ")
            import_caches(args.reuse_from, work, ident, trust_legacy=args.trust_legacy_runtime_config)
        if args.reuse_partial_asr_from:
            if args.reuse_partial_asr_from.resolve() == out.resolve():
                parser.error("Partial ASR import requires a new output directory")
            from asr_recovery import import_partial
            from asr_pipeline import policy
            result = import_partial(args.reuse_partial_asr_from, work, ident, policy())
            print(f"部分 ASR 缓存已校验，复用 {result['accepted']}，重新识别 {result['skipped']}。", flush=True)
        write_json(state_path, state)
    write_json(work / "options.json", {"target": target, "chapter_mode": chapter_mode, **output_options})
    if args.import_only:
        state["status"] = "paused"
        write_json(state_path, state)
        summary(work, video, out, state)
        print("缓存检查完成，请查看 ->", work / "cache_import.json", flush=True)
        return
    if args.prepare_only:
        if valid_stage(work, 1, video, out):
            if state.get("status") != "done":
                state["status"] = "paused"
                write_json(state_path, state)
            print("预处理和转写已完成，跳过。", flush=True)
            return
        from preprocess_v4 import prepare
        os.environ["FLASHRT_METRICS_PATH"] = str(work / "metrics.jsonl")
        started = time.monotonic()
        row = {"stage": "preprocess", "name": "视频预处理", "started_at": time.time(),
               "ended_at": None, "seconds": None, "status": "running"}
        state["stage_runs"].append(row)
        state["status"] = "running"
        write_json(state_path, state)
        try:
            prepare(video, work, ident["video_sha256"])
            row["status"], state["status"] = "done", "paused"
        except BaseException:
            row["status"], state["status"] = "failed", "failed"
            state["failed_stage"] = "preprocess"
            raise
        finally:
            row.update(ended_at=time.time(), seconds=time.monotonic()-started)
            write_json(state_path, state)
            summary(work, video, out, state)
        return
    for n in range(1, args.from_stage):
        if not valid_stage(work, n, video, out):
            raise ValueError(f"Stage {n} is incomplete; resume from that stage")
    if not args.scheduled:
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
            no_speech = (work / "body.jsonl").is_file() and not (work / "body.jsonl").stat().st_size
            check_models(() if n == 3 and (config._cfg["correction_mode"] == "off" or no_speech) else models)
            if n == 5 and output_options["timestamps_only"]:
                script = "audio_export.py"
            cmd = [sys.executable, str(HERE / script)]
            cmd += [str(video), str(work)] if n == 1 else ([str(video), str(work), str(out)] if n == 5 else [str(work)])
            started_at = time.time()
            start = time.monotonic()
            stage_run = {"stage": n, "name": name, "started_at": started_at,
                         "ended_at": None, "seconds": None, "status": "running"}
            state["stage_runs"].append(stage_run)
            write_json(state_path, state)
            try:
                if n == 4:
                    if not valid_plan(work):
                        if args.chapter_phase == "describe":
                            raise ValueError("Chapter plan is incomplete; run the plan phase first")
                        cached_embedding = False
                        if args.scheduled and not no_speech:
                            from cache_v4 import verified_embedding
                            cached_embedding = verified_embedding(work)
                        if not no_speech and not cached_embedding:
                            check_models(("embedding",))
                        execute(cmd + ["plan"], "4-plan")
                        plan_hashes = hashes([work / "embeddings.json", work / "chapter_plan.json"])
                        if plan_hashes is None:
                            raise RuntimeError("Chapter plan is incomplete")
                        write_json(work / "stage_4_plan.json", {"outputs": plan_hashes})
                    if args.chapter_phase == "plan":
                        status = "done"
                        break
                    describe = not output_options.get("no_descriptions") and (
                        not output_options["timestamps_only"] or output_options["descriptions"])
                    if describe and not no_speech:
                        check_models(("llm",))
                    execute(cmd + ["describe" if describe else "plain"], "4-describe")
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
                stage_run.update(ended_at=time.time(), seconds=time.monotonic()-start, status=status)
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
