"""Import only revalidated partial ASR checkpoints into a new job directory."""
import json
import math
import shutil
import tempfile
import wave
from pathlib import Path

from asr_pipeline import read_checkpoint, save_checkpoint
from asr_timing import ESTIMATED, parse, validate_result
from cache_migration import compatible_settings
from state import digest_data, digest_file, write_json
from subtitles import sentence_words

V431_BASELINE_STEP1 = "94adae285c6f6792dfaf0100a798a45b4a3ee11ad46fa3943c3792bbaa4ee7a7"
BASELINE_STATE = "a4823ce4681d38e10f38624a841c3867e9f9a3d1c19844dfcde5de5773405ad2"
NEW_SETTINGS = {"asr_timing_policy"}


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def is_baseline_output(output):
    try:
        identity = read(Path(output) / "_中间文件/job_state.json")["identity"]
        return identity["stages"]["1"]["sources"] == {"step1_asr.py": V431_BASELINE_STEP1, "state.py": BASELINE_STATE}
    except (OSError, ValueError, KeyError, TypeError):
        return False


def legacy_result(result, length, mode):
    """Legacy chunks lack hashes. Reject ambiguous timings and rebuild from their fields."""
    source = result.get("timing_source")
    segments, words = result.get("segments"), result.get("words")
    if not isinstance(segments, list) or not isinstance(words, list):
        raise ValueError("Invalid legacy ASR shape")
    if source == "silence":
        # Recheck the audio instead of trusting an unhashed legacy silence marker.
        raise ValueError("Legacy silence requires audio verification")
    if not segments or any(not isinstance(s, dict) or not isinstance(s.get("text"), str) for s in segments):
        raise ValueError("Invalid legacy ASR segments")
    qualities = [s.get("timing_source", source) for s in segments]
    if any(q in ESTIMATED for q in qualities):
        # Reprocess mixed or estimated legacy data instead of upgrading its quality.
        raise ValueError("Legacy estimated timing requires new inference")
    if source not in ("word", "segment", "split") or any(q not in ("word", "segment") for q in qualities):
        raise ValueError("Unknown legacy ASR timing")
    text = "".join(s["text"] for s in segments)
    required = "strict" if source == "word" or "word" in qualities else mode
    parsed = parse({"text": text, "words": words, "segments": segments}, length, required)
    if mode == "strict" and parsed["timing_source"] != "word":
        raise ValueError("Legacy ASR has no verified word timing")
    if source == "split":
        quality = "split_" + parsed["timing_source"]
        attached = sentence_words(parsed["segments"], parsed["words"])
        parsed["segments"] = [dict(s, timing_source=quality, **({"words": w} if w else {}))
                              for s, w in zip(parsed["segments"], attached)]
        parsed["timing_source"] = "split"
    return validate_result(parsed, length, mode)


def import_partial(source_out, work, identity, mode):
    source, work = Path(source_out).resolve() / "_中间文件", Path(work)
    old = read(source / "job_state.json")["identity"]
    new_stage = identity["stages"]["1"]
    old_stage = old.get("stages", {}).get("1", {})
    old_sources = old_stage.get("sources", {})
    baseline = old_sources == {"step1_asr.py": V431_BASELINE_STEP1, "state.py": BASELINE_STATE}
    same_code = all(old_stage.get(k) == new_stage.get(k) for k in ("sources", "client", "words"))
    if (old.get("video_sha256") != identity["video_sha256"] or not (baseline or same_code)
            or old_stage.get("client") != new_stage.get("client") or old_stage.get("words") != new_stage.get("words")):
        raise ValueError("Partial ASR source or implementation is incompatible")
    old_settings, new_settings = old_stage["settings"], new_stage["settings"]
    def comparable(settings):
        return {k: v for k, v in settings.items() if k not in NEW_SETTINGS}
    if not compatible_settings(comparable(old_settings), comparable(new_settings), "asr"):
        raise ValueError("Partial ASR model or settings differ")
    old_key = digest_data({"video_sha256": identity["video_sha256"], "asr": old_settings, "format": 1})
    new_key = digest_data({"video_sha256": identity["video_sha256"], "asr": new_settings, "format": 1})
    if read(source / "asr_identity.json") != old_key:
        raise ValueError("Partial ASR identity does not match the source job")
    prep = read(source / "preprocess_v4.json")
    if prep.get("identity") != old_key or set(prep.get("outputs", {})) != {"audio.wav", "segments.json"}:
        raise ValueError("Partial ASR preprocessing identity is invalid")
    for name, expected in prep["outputs"].items():
        if digest_file(source / name) != expected:
            raise ValueError("Partial ASR preprocessing hash mismatch")
    with wave.open(str(source / "audio.wav"), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000) or not wav.getnframes():
            raise ValueError("Invalid partial ASR audio format")
        duration = wav.getnframes() / wav.getframerate()
    bounds = read(source / "segments.json")
    previous = 0.0
    if not isinstance(bounds, list) or not bounds:
        raise ValueError("Invalid partial ASR segment bounds")
    for pair in bounds:
        if (not isinstance(pair, list) or len(pair) != 2 or any(type(x) not in (int, float) or not math.isfinite(x) for x in pair)
                or not previous - 1e-6 <= pair[0] < pair[1] <= duration + .001):
            raise ValueError("Invalid partial ASR segment bounds")
        previous = pair[1]
    accepted, skipped = 0, 0
    work.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="asr-import-", dir=work.parent) as temp:
        staging = Path(temp)
        chunks = staging / "asr_chunks"
        chunks.mkdir()
        for i, (a, b) in enumerate(bounds):
            path = source / "asr_chunks" / f"{i:06d}.json"
            if not path.is_file():
                continue
            try:
                if baseline:
                    saved = read(path)
                    if saved.get("identity") != old_key or saved.get("bounds") != [a, b]:
                        raise ValueError("Legacy chunk identity mismatch")
                    result = legacy_result(saved["result"], b-a, mode)
                else:
                    result = read_checkpoint(path, digest_data({"identity": old_key, "bounds": [a, b]}), b-a, mode)
                save_checkpoint(chunks / path.name, digest_data({"identity": new_key, "bounds": [a, b]}), result, b-a, mode)
                accepted += 1
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
                skipped += 1
        # Split checkpoints have their own content hash and are keyed by exact bounds.
        depth_limit = old_settings.get("asr_split_depth", 0)
        def split_bounds(a, b, depth):
            if depth > depth_limit:
                return
            mid = (a+b)/2
            for x, y in ((a, mid), (mid, b)):
                yield x, y
                yield from split_bounds(x, y, depth+1)
        for a, b in bounds:
            for x, y in split_bounds(a, b, 1):
                old_hash = digest_data({"identity": old_key, "bounds": [x, y]})
                path = source / "asr_chunks" / ("split-" + old_hash + ".json")
                if not path.is_file():
                    continue
                try:
                    saved = read(path)
                    if baseline:
                        result = saved["result"]
                        if saved.get("key") != old_hash or saved.get("result_hash") != digest_data(result):
                            raise ValueError("Legacy split hash mismatch")
                        result = legacy_result(result, y-x, mode)
                    else:
                        result = read_checkpoint(path, old_hash, y-x, mode)
                    new_hash = digest_data({"identity": new_key, "bounds": [x, y]})
                    save_checkpoint(chunks / ("split-" + new_hash + ".json"), new_hash, result, y-x, mode)
                    accepted += 1
                except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
                    skipped += 1
        for name in ("audio.wav", "segments.json"):
            shutil.copy2(source / name, staging / name)
        write_json(staging / "asr_identity.json", new_key)
        write_json(staging / "preprocess_v4.json", {"identity": new_key, "outputs": prep["outputs"]})
        write_json(staging / "asr_import.json", {"accepted": accepted, "skipped": skipped,
                   "legacy": baseline, "source": str(source.parent)})
        work.mkdir(parents=True, exist_ok=True)
        if any(work.iterdir()):
            raise ValueError("Partial ASR destination must be empty")
        for path in staging.iterdir():
            shutil.move(str(path), work / path.name)
    return {"accepted": accepted, "skipped": skipped}
