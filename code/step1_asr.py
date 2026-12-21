"""Extract 16 kHz mono audio, split at silence, and transcribe via FlashRT."""
import array
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import config
from flashrt_client import FlashRTClient, ResponseError, performance
from metrics import record
from state import digest_data, digest_file, write_json, write_text
from subtitles import sentence_words

NOISE_DB = config._cfg["asr_noise_db"]
MIN_SIL = config._cfg["asr_min_silence"]
MIN_SEG = config._cfg["asr_min_segment"]
MAX_SEG = config._cfg["asr_max_segment"]

def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")

def extract_audio(video, wav):
    if wav.exists():
        return
    src = video
    tmp = wav.with_name("audio.partial.wav")
    r = run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
             "-c:a", "pcm_s16le", str(tmp)])
    if r.returncode or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise RuntimeError("Audio extraction failed: " + r.stderr[-500:])
    os.replace(tmp, wav)

def duration(wav):
    with wave.open(str(wav), "rb") as f:
        return f.getnframes() / f.getframerate()

def silences(wav):
    r = run(["ffmpeg", "-hide_banner", "-i", str(wav), "-af",
             f"silencedetect=noise={NOISE_DB}dB:d=0.15", "-f", "null", "-"])
    if r.returncode:
        raise RuntimeError("Silence detection failed: " + r.stderr[-500:])
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.\-]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    return list(zip(starts, ends))

def build_segments(sil, total):
    pad = 0.15
    cuts = [(a, b) for a, b in sil if b - a >= MIN_SIL]
    pieces, cur = [], 0.0
    for a, b in cuts:
        pieces.append((cur, min(a + pad, total)))
        cur = max(b - pad, 0.0)
    pieces.append((cur, total))
    pieces = [(a, b) for a, b in pieces if b - a > 0.3]
    merged = []
    for a, b in pieces:
        if merged and merged[-1][1] - merged[-1][0] < MIN_SEG and b - merged[-1][0] <= MAX_SEG:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    inner = [(a, b) for a, b in sil if b - a >= 0.15]
    out = []
    for a, b in merged:
        stack = [(a, b)]
        while stack:
            x, y = stack.pop()
            if y - x <= MAX_SEG + 1e-3:
                out.append((x, y))
                continue
            cand = [(p, q) for p, q in inner if x + 3 < (p + q) / 2 < y - 3
                    and (p + q) / 2 - x <= MAX_SEG]
            if cand:
                p, q = max(cand, key=lambda t: t[1] - t[0] - abs(sum(t) / 2 - (x + y) / 2) / 100)
                m = (p + q) / 2
            else:
                m = x + MAX_SEG - 0.01
            stack.extend([(m, y), (x, m)])
    return sorted(out)

def write_clip(source, target, start, end):
    with wave.open(str(source), "rb") as src:
        if src.getnchannels() != 1 or src.getsampwidth() != 2 or src.getframerate() != 16000:
            raise ValueError("Expected mono 16 kHz PCM16 WAV")
        rate = src.getframerate()
        src.setpos(min(round(start * rate), src.getnframes()))
        data = src.readframes(max(0, round(end * rate) - round(start * rate)))
        with wave.open(str(target), "wb") as dst:
            dst.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            dst.writeframes(data)
    samples = array.array("h")
    samples.frombytes(data)
    if sys.byteorder != "little":
        samples.byteswap()
    return not samples or max(abs(x) for x in samples) < 32768 * 10 ** (NOISE_DB / 20)

def _span(item, length):
    if not isinstance(item, dict) or not isinstance(item.get("text", item.get("word")), str):
        raise ResponseError("Invalid ASR timestamp item")
    a = item.get("start", item.get("start_time"))
    b = item.get("end", item.get("end_time"))
    if (isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, (int, float))
            or not isinstance(b, (int, float)) or not math.isfinite(a) or not math.isfinite(b)
            or a < -0.25 or b > length + 0.25 or b < a):
        raise ResponseError("ASR timestamp outside audio segment")
    return {"start": max(0.0, a), "end": min(length, b), "text": item.get("text", item.get("word"))}

def parse_transcript(obj, length):
    text = obj.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ResponseError("ASR returned no text for non-silent audio")
    raw_words = obj.get("words") or obj.get("time_stamps") or []
    if isinstance(raw_words, dict):
        raw_words = raw_words.get("words", [])
    if not isinstance(raw_words, list):
        raise ResponseError("Invalid ASR words")
    words = [_span(w, length) for w in raw_words]
    if any(w["end"] <= w["start"] for w in words):
        raise ResponseError("ASR returned invalid word timestamps")
    raw_segments = obj.get("segments") or []
    if not isinstance(raw_segments, list):
        raise ResponseError("Invalid ASR segments")
    if raw_segments:
        spans = [_span(s, length) for s in raw_segments]
        source = "segment"
    elif words:
        # Align punctuation to the word spans without inventing timestamps.
        spans, cursor, start_char, first, last, aligned = [], 0, 0, None, None, True
        for word in words:
            token = word["text"].strip()
            pos = text.find(token, cursor) if token else -1
            if pos < 0:
                aligned = False
                break
            if first is None:
                first = word
            last = word
            end = pos + len(token)
            next_punct = re.match(r"[，。！？!?；;、,.…\s]*", text[end:]).group(0)
            stop = end + len(next_punct)
            cursor = end
            if any(c in next_punct for c in "。！？!?；;…"):
                spans.append({"start": first["start"], "end": word["end"], "text": text[start_char:stop].strip()})
                start_char, cursor, first = stop, stop, None
        if aligned and first is not None and last is not None:
            spans.append({"start": first["start"], "end": last["end"], "text": text[start_char:].strip()})
        # Word timestamps are retained even when punctuation cannot be aligned.
        # Use the known clip boundary for a single sentence if no segments exist.
        if not aligned or not spans:
            spans = [{"start": 0.0, "end": length, "text": text}]
            source = "chunk"
        else:
            source = "word"
    else:
        spans = [{"start": 0.0, "end": length, "text": text}]
        source = "chunk"
    spans = [s for s in spans if s["text"].strip()]
    if not spans or any(s["end"] <= s["start"] for s in spans):
        raise ResponseError("ASR returned empty or invalid segments")
    if any(b["start"] < a["start"] for a, b in zip(spans, spans[1:])):
        raise ResponseError("ASR segments are out of order")
    if "".join("".join(s["text"].split()) for s in spans) != "".join(text.split()):
        raise ResponseError("ASR segments do not cover the transcript text")
    return {"segments": spans, "words": words, "timing_source": source}

def transcribe_interval(client, wav, a, b, chunks, segment, depth=0, identity=None):
    """Retry malformed responses, then split; never represent estimates as word timing."""
    key = digest_data({"identity": identity, "bounds": [a, b]}) if identity and depth else None
    checkpoint = chunks / ("split-" + key + ".json") if key else None
    if checkpoint and checkpoint.exists():
        try:
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            result = saved["result"]
            if saved.get("key") != key or saved.get("result_hash") != digest_data(result):
                raise ValueError("split cache identity mismatch")
            if result.get("timing_source") not in ("word", "segment", "silence", "chunk_estimate", "split"):
                raise ValueError("invalid split cache timing")
            if any(_span(item, b-a)["end"] <= _span(item, b-a)["start"] for item in result["segments"] + result["words"]):
                raise ValueError("invalid split cache spans")
            record("asr_split_cache_hit", segment=segment, duration_seconds=b-a)
            return result
        except (OSError, ValueError, KeyError, TypeError, ResponseError):
            record("cache_miss", cache="asr_split", reason="invalid split checkpoint")
    def finish(result):
        if checkpoint:
            write_json(checkpoint, {"key": key, "result_hash": digest_data(result), "result": result})
        return result
    fd, name = tempfile.mkstemp(suffix=".wav", dir=chunks)
    os.close(fd)
    try:
        if write_clip(wav, name, a, b):
            record("asr_silence", segment=segment, duration_seconds=b-a)
            return finish({"segments": [], "words": [], "timing_source": "silence"})
        obj = None
        for attempt in range(config._cfg["asr_alignment_retries"] + 1):
            start = time.monotonic()
            obj = client.transcribe(name)
            elapsed = time.monotonic() - start
            perf = performance(obj)
            server_asr = perf["server_asr_seconds"]
            record("asr_chunk", segment=segment, depth=depth, source_start=a, source_end=b,
                   duration_seconds=b-a, elapsed_seconds=elapsed,
                   application_rtf=elapsed/(b-a), server_asr_seconds=server_asr,
                   server_asr_rtf=perf["server_asr_rtf"],
                   server_reported_e2e_seconds=perf["server_e2e_seconds"], performance_raw=perf["raw"])
            try:
                parsed = parse_transcript(obj, b-a)
                if parsed["timing_source"] == "chunk":
                    raise ResponseError("ASR response has no reliable sentence alignment")
                return finish(parsed)
            except ResponseError as exc:
                reason = str(exc)
                record("asr_invalid", segment=segment, attempt=attempt+1, reason=reason)
                if attempt < config._cfg["asr_alignment_retries"]:
                    record("asr_retry", segment=segment, reason=reason)
        if depth < config._cfg["asr_split_depth"] and b-a >= config._cfg["asr_split_min_seconds"]:
            mid = (a+b)/2
            record("asr_split", segment=segment, start=a, end=b, reason=reason)
            left = transcribe_interval(client, wav, a, mid, chunks, segment, depth+1, identity)
            right = transcribe_interval(client, wav, mid, b, chunks, segment, depth+1, identity)
            merged = {"segments": [], "words": [], "timing_source": "split"}
            for part, offset in ((left, 0), (right, mid-a)):
                for item in part["segments"]:
                    merged["segments"].append(dict(item, start=item["start"]+offset, end=item["end"]+offset,
                                                   timing_source=item.get("timing_source", part["timing_source"])))
                for word in part["words"]:
                    merged["words"].append(dict(word, start=word["start"]+offset, end=word["end"]+offset))
            return finish(merged)
        text = obj.get("text") if isinstance(obj, dict) else None
        if not config._cfg["asr_allow_chunk_fallback"] or not isinstance(text, str) or not text.strip():
            raise ResponseError(reason)
        record("asr_fallback", segment=segment, reason=reason, timing_source="chunk_estimate")
        return finish({"segments": [{"start": 0.0, "end": b-a, "text": text}], "words": [],
                       "timing_source": "chunk_estimate"})
    finally:
        Path(name).unlink(missing_ok=True)


def main(video=None, work=None):
    if video is None:
        video, work = Path(sys.argv[1]), Path(sys.argv[2])
    video, work = Path(video), Path(work)
    work.mkdir(parents=True, exist_ok=True)
    identity = digest_data({"video_sha256": digest_file(video), "asr": {
        k: v for k, v in config.inference_identity().items() if k.startswith("asr_")}, "format": 1})
    manifest = work / "asr_identity.json"
    if manifest.exists():
        if json.loads(manifest.read_text(encoding="utf-8")) != identity:
            raise ValueError("ASR cache belongs to a different video or model configuration; use a new output directory")
    else:
        if any((work / n).exists() for n in ("audio.wav", "segments.json", "sentences.jsonl", "asr_chunks")):
            raise ValueError("Unverified ASR cache; use a new output directory")
        write_json(manifest, identity)
    wav = work / "audio.wav"
    t = time.monotonic()
    existed = wav.exists()
    extract_audio(video, wav)
    record("audio_extract", elapsed_seconds=time.monotonic() - t, cached=existed)
    total = duration(wav)
    probe = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)])
    try:
        video_seconds = float(probe.stdout.strip()) if probe.returncode == 0 else None
    except ValueError:
        video_seconds = None
    record("video_input", duration_seconds=video_seconds, bytes=video.stat().st_size)
    segs_path = work / "segments.json"
    segment_started = time.monotonic()
    cached_segments = segs_path.exists()
    if cached_segments:
        segs = json.loads(segs_path.read_text(encoding="utf-8"))
    else:
        segs = build_segments(silences(wav), total)
        write_json(segs_path, segs)
    record("asr_segment_detection", cached=cached_segments, elapsed_seconds=time.monotonic()-segment_started)
    if not segs and total > 0:
        segs = [(0.0, total)] if total <= MAX_SEG else [(a, min(a + MAX_SEG, total)) for a in range(0, math.ceil(total), int(MAX_SEG))]
        write_json(segs_path, segs)
    print(f"音频 {total/60:.1f} 分钟，切成 {len(segs)} 段", flush=True)
    record("asr_audio", duration_seconds=total, segments=len(segs))
    chunks = work / "asr_chunks"
    chunks.mkdir(exist_ok=True)
    client, sentences = FlashRTClient(), []
    for i, (a, b) in enumerate(segs):
        p = chunks / f"{i:06d}.json"
        if p.exists():
            cached = json.loads(p.read_text(encoding="utf-8"))
            if cached.get("identity") != identity or cached.get("bounds") != [a, b]:
                raise ValueError("ASR chunk cache identity mismatch")
            parsed = cached["result"]
            record("asr_cache_hit", segment=i)
        else:
            parsed = transcribe_interval(client, wav, a, b, chunks, i, identity=identity)
            write_json(p, {"identity": identity, "bounds": [a, b], "result": parsed})
        aligned = sentence_words(parsed["segments"], parsed.get("words", []))
        for item, words in zip(parsed["segments"], aligned):
            row = {"id": len(sentences), "start": round(a + item["start"], 3),
                   "end": round(a + item["end"], 3), "text": item["text"],
                   "timing_source": item.get("timing_source", parsed["timing_source"])}
            if words and row["timing_source"] != "chunk_estimate":
                row["words"] = [dict(w, start=round(a+w["start"], 3), end=round(a+w["end"], 3)) for w in words]
            sentences.append(row)
        print(f"进度 {i+1}/{len(segs)}", flush=True)
    if any(b["start"] < a["start"] for a, b in zip(sentences, sentences[1:])):
        raise ValueError("ASR sentences are out of order across chunks")
    if not sentences:
        record("asr_no_speech", reason="all analyzed chunks were silent")
    write_text(work / "sentences.jsonl", "".join(json.dumps(s, ensure_ascii=False) + "\n" for s in sentences))
    print("DONE", flush=True)

if __name__ == "__main__":
    main()
