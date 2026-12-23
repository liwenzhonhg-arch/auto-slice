"""Run one isolated ASR probe using the manager-provided environment."""
import argparse
from collections import Counter
from pathlib import Path

import step1_asr
from asr_diagnostics import Diagnostics, redact
from flashrt_client import FlashRTError
from state import write_json


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("wav", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("offset", type=float)
    parser.add_argument("--raw", action="store_true")
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    diag = Diagnostics(args.directory / "diagnostics.jsonl", args.directory / "raw" if args.raw else None)
    length = step1_asr.duration(args.wav)
    try:
        result = step1_asr.transcribe_interval(step1_asr.FlashRTClient(), args.wav, 0, length, args.directory,
                                              0, diagnostics=diag, source_offset=args.offset)
        quality = Counter(s.get("timing_source", result["timing_source"]) for s in result["segments"])
        row = {"status": "completed", "timing_source": result["timing_source"], "segment_quality": dict(quality),
               "segments": len(result["segments"]), "text_characters": len(result["text"])}
        if not result["text"].strip():
            row.update(status="failed", error="No usable transcript")
    except (FlashRTError, OSError, ValueError, RuntimeError) as exc:
        row = {"status": "failed", "error": redact(str(exc)), "error_type": type(exc).__name__}
    write_json(args.directory / "result.json", row)
    return int(row["status"] != "completed")


if __name__ == "__main__":
    raise SystemExit(main())
