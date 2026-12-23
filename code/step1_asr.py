"""Extract 16 kHz mono audio, split at silence, and transcribe via FlashRT."""
import array
import json
import math
import os
import re
import subprocess
import sys
import time
import wave
from pathlib import Path

import config
from flashrt_client import FlashRTClient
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

from asr_diagnostics import Diagnostics
from asr_pipeline import policy, read_checkpoint, save_checkpoint, transcribe_interval as process_interval
from asr_timing import AlignmentError, TimingReport, parse, span


def _span(item, length):
    report = TimingReport()
    result = span(item, length, report, "span", 0)
    if result is None or result.get("ignored"):
        raise AlignmentError("Invalid ASR timestamp item", report)
    return result


def parse_transcript(obj, length, timing_policy=None):
    return parse(obj, length, timing_policy or policy())


def transcribe_interval(client, wav, a, b, chunks, segment, depth=0, identity=None,
                        diagnostics=None, source_offset=0):
    return process_interval(client, wav, a, b, chunks, segment, write_clip, depth, identity,
                            diagnostics, source_offset)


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
    diagnostics = Diagnostics(work / "asr_diagnostics.jsonl", work / "asr_raw" if config._cfg["asr_save_raw"] else None)
    client, sentences = FlashRTClient(), []
    for i, (a, b) in enumerate(segs):
        p = chunks / f"{i:06d}.json"
        key = digest_data({"identity": identity, "bounds": [a, b]})
        parsed = None
        if p.exists():
            try:
                parsed = read_checkpoint(p, key, b-a, policy())
                record("asr_cache_hit", segment=i)
                diagnostics.event("cache_hit", i, a, b, 0, 0)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                record("cache_miss", cache="asr", reason="invalid checkpoint", segment=i)
                diagnostics.event("invalid_cache", i, a, b, 0, 0)
        if parsed is None:
            parsed = transcribe_interval(client, wav, a, b, chunks, i, identity=identity, diagnostics=diagnostics)
            save_checkpoint(p, key, parsed, b-a, policy())
        aligned = sentence_words(parsed["segments"], parsed.get("words", []))
        for item, words in zip(parsed["segments"], aligned):
            words = item.get("words", words)
            row = {"id": len(sentences), "start": a + item["start"],
                   "end": a + item["end"], "text": item["text"],
                   "timing_source": item.get("timing_source", parsed["timing_source"])}
            if words and row["timing_source"] in ("word", "split_word"):
                row["words"] = [dict(w, start=a+w["start"], end=a+w["end"]) for w in words]
            sentences.append(row)
        print(f"进度 {i+1}/{len(segs)}", flush=True)
    if any(b["start"] < a["end"] - 1e-6 for a, b in zip(sentences, sentences[1:])):
        raise ValueError("ASR sentences overlap or are out of order across chunks")
    if not sentences:
        record("asr_no_speech", reason="all analyzed chunks were silent")
        print("未检测到语音，将输出无转录的静音结果。", flush=True)
    write_text(work / "sentences.jsonl", "".join(json.dumps(s, ensure_ascii=False) + "\n" for s in sentences))
    print("DONE", flush=True)

if __name__ == "__main__":
    main()
