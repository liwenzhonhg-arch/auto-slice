"""Bounded ASR retries, split checkpoints and explicit timing degradation."""
import json
import os
import tempfile
import time
from pathlib import Path

import config
from asr_diagnostics import Diagnostics
from asr_timing import AlignmentError, WORD_SOURCES, parse, validate_result
from flashrt_client import FlashRTError, ResponseError, performance
from metrics import record
from state import digest_data, write_json
from subtitles import sentence_words


class AsrFailure(ResponseError):
    pass


def policy():
    value = config._cfg["asr_timing_policy"]
    # The older opt-in remains an explicit request for estimated timing.
    return "estimate" if value == "compatible" and config._cfg["asr_allow_chunk_fallback"] else value


def read_checkpoint(path, key, length, mode):
    saved = json.loads(path.read_text(encoding="utf-8"))
    result = saved["result"]
    if saved.get("format") != 2 or saved.get("identity") != key or saved.get("result_hash") != digest_data(result):
        raise ValueError("ASR checkpoint identity or hash mismatch")
    return validate_result(result, length, mode)


def save_checkpoint(path, key, result, length, mode):
    validate_result(result, length, mode)
    write_json(path, {"format": 2, "identity": key, "result_hash": digest_data(result), "result": result})


def merge_parts(left, right, offset):
    segments, words = [], []
    for part, shift in ((left, 0), (right, offset)):
        aligned = sentence_words(part["segments"], part.get("words", []))
        for item, attached in zip(part["segments"], aligned):
            quality = item.get("timing_source", part["timing_source"])
            if quality in ("word", "segment"):
                quality = "split_" + quality
            row = dict(item, start=item["start"]+shift, end=item["end"]+shift, timing_source=quality)
            attached = item.get("words", attached) if quality in WORD_SOURCES else []
            if attached:
                row["words"] = [dict(w, start=w["start"]+shift, end=w["end"]+shift) for w in attached]
                words.extend(row["words"])
            segments.append(row)
    text = " ".join(p["text"] for p in (left, right) if p.get("text"))
    return {"text": text, "segments": segments, "words": words,
            "timing_source": "split" if segments else "silence"}


def transcribe_interval(client, wav, a, b, chunks, segment, clip, depth=0, identity=None,
                        diagnostics=None, source_offset=0):
    mode = policy()
    diagnostics = diagnostics or Diagnostics()
    start, end = a + source_offset, b + source_offset
    key = digest_data({"identity": identity, "bounds": [a, b]}) if identity and depth else None
    checkpoint = chunks / ("split-" + key + ".json") if key else None
    if checkpoint and checkpoint.exists():
        try:
            result = read_checkpoint(checkpoint, key, b-a, mode)
            record("asr_split_cache_hit", segment=segment, duration_seconds=b-a)
            diagnostics.event("split_cache_hit", segment, start, end, depth, 0)
            return result
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            record("cache_miss", cache="asr_split", reason="invalid checkpoint")

    def finish(result):
        validate_result(result, b-a, mode)
        if checkpoint:
            save_checkpoint(checkpoint, key, result, b-a, mode)
        return result

    fd, name = tempfile.mkstemp(suffix=".wav", dir=chunks)
    os.close(fd)
    try:
        if clip(wav, name, a, b):
            record("asr_silence", segment=segment, duration_seconds=b-a)
            diagnostics.event("silence", segment, start, end, depth, 0)
            return finish({"text": "", "segments": [], "words": [], "timing_source": "silence"})
        text, reason = None, "no usable transcript"
        for attempt in range(1, config._cfg["asr_alignment_retries"] + 2):
            text = None
            tick = time.monotonic()
            try:
                obj = client.transcribe(name)
                diagnostics.raw(obj, segment, depth, attempt)
                perf = performance(obj) if isinstance(obj, dict) else performance({})
                elapsed = time.monotonic() - tick
                record("asr_chunk", segment=segment, depth=depth, source_start=start, source_end=end,
                       duration_seconds=b-a, elapsed_seconds=elapsed, application_rtf=elapsed/(b-a),
                       server_asr_seconds=perf["server_asr_seconds"], server_asr_rtf=perf["server_asr_rtf"],
                       server_reported_e2e_seconds=perf["server_e2e_seconds"], performance_raw=perf["raw"])
                if isinstance(obj, dict) and isinstance(obj.get("text"), str) and obj["text"].strip():
                    text = obj["text"]
                parsed = parse(obj, b-a, mode)
                diagnostics.event("aligned", segment, start, end, depth, attempt,
                                  timing_source=parsed["timing_source"], **parsed["diagnostics"])
                return finish(parsed)
            except ResponseError as exc:
                reason = str(exc) if isinstance(exc, AlignmentError) else type(exc).__name__
                report = exc.report if isinstance(exc, AlignmentError) else {"counts": {}, "samples": []}
                diagnostics.event("invalid", segment, start, end, depth, attempt, reason=reason, **report)
                record("asr_invalid", segment=segment, attempt=attempt, reason=reason)
                if attempt <= config._cfg["asr_alignment_retries"]:
                    record("asr_retry", segment=segment, reason=reason)
                    diagnostics.event("retry", segment, start, end, depth, attempt)
            except FlashRTError as exc:
                diagnostics.event("service_failure", segment, start, end, depth, attempt, reason=type(exc).__name__)
                raise AsrFailure(f"ASR segment {segment} [{start:.3f}, {end:.3f}] service failure "
                                 f"after {attempt} attempt(s), depth {depth} ({type(exc).__name__})") from exc
        if depth < config._cfg["asr_split_depth"] and b-a >= config._cfg["asr_split_min_seconds"]:
            mid = (a+b)/2
            record("asr_split", segment=segment, start=start, end=end, reason=reason)
            diagnostics.event("split", segment, start, end, depth, attempt, reason=reason)
            def child(x, y):
                return transcribe_interval(client, wav, x, y, chunks, segment, clip, depth+1, identity,
                                           diagnostics, source_offset)
            return finish(merge_parts(child(a, mid), child(mid, b), mid-a))
        if mode == "estimate" and text and any(ch.isalnum() for ch in text):
            record("asr_fallback", segment=segment, reason=reason, timing_source="chunk_estimate")
            diagnostics.event("estimated", segment, start, end, depth, attempt, reason=reason)
            return finish({"text": text, "segments": [{"start": 0.0, "end": b-a, "text": text}],
                           "words": [], "timing_source": "chunk_estimate"})
        diagnostics.event("failed", segment, start, end, depth, attempt, reason=reason)
        raise AsrFailure(f"ASR segment {segment} [{start:.3f}, {end:.3f}] failed after {attempt} attempt(s), depth {depth}: {reason}")
    finally:
        Path(name).unlink(missing_ok=True)
