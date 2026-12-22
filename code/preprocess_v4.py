"""Prepare V3 audio and segmentation checkpoints before loading any model."""
import json
import math
import time
from pathlib import Path

import config
import step1_asr as asr
from metrics import record
from state import digest_data, digest_file, write_json


def prepare(video, work, video_sha256=None):
    video, work = Path(video), Path(work)
    identity = digest_data({"video_sha256": video_sha256 or digest_file(video), "asr": {
        k: v for k, v in config.inference_identity().items() if k.startswith("asr_")}, "format": 1})
    manifest = work / "asr_identity.json"
    if manifest.exists() and json.loads(manifest.read_text(encoding="utf-8")) != identity:
        raise ValueError("Preprocessing belongs to a different input or model configuration")
    if not manifest.exists():
        if any((work / name).exists() for name in ("audio.wav", "segments.json", "asr_chunks")):
            raise ValueError("Unverified preprocessing files; use a new output directory")
        write_json(manifest, identity)
    checkpoint = work / "preprocess_v4.json"
    if checkpoint.exists():
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        if saved.get("identity") != identity or any(
                not (work / name).is_file() or digest_file(work / name) != value
                for name, value in saved["outputs"].items()):
            raise ValueError("Preprocessing checkpoint failed verification")
        record("preprocess_cache_hit")
        return
    start = time.monotonic()
    wav = work / "audio.wav"
    asr.extract_audio(video, wav)
    extracted = time.monotonic()
    total = asr.duration(wav)
    path = work / "segments.json"
    if not path.exists():
        segments = asr.build_segments(asr.silences(wav), total)
        if not segments and total > 0:
            segments = ([(0.0, total)] if total <= asr.MAX_SEG else
                        [(a, min(a + asr.MAX_SEG, total))
                         for a in range(0, math.ceil(total), int(asr.MAX_SEG))])
        write_json(path, segments)
    end = time.monotonic()
    write_json(checkpoint, {"identity": identity, "outputs": {
        name: digest_file(work / name) for name in ("audio.wav", "segments.json")}})
    record("preprocess", elapsed_seconds=end-start, audio_seconds=total,
           extract_seconds=extracted-start, segmentation_seconds=end-extracted)
    print(f"预处理完成，用时 {end-start:.1f} 秒", flush=True)
