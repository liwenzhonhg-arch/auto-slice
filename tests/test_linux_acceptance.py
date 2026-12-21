"""Linux/Windows FFmpeg integration for strict silent-gap chapter planning."""
import json
import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
import audio_export
import segmenter
import step4_chapters
from state import write_json


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class StrictFFmpegAcceptance(unittest.TestCase):
    def test_real_silence_detection_planning_and_export(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            media = root / "source.wav"
            sound = (10000).to_bytes(2, "little", signed=True) * 16000
            with wave.open(str(media), "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                wav.writeframes(sound + b"\0\0" * (16000 * 10) + sound)
            shutil.copyfile(media, work / "audio.wav")
            rows = [{"id": 0, "start": 0.1, "end": 0.9, "text": "开头。"},
                    {"id": 1, "start": 11.1, "end": 11.9, "text": "结尾。"}]
            (work / "body_fixed.jsonl").write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in rows), encoding="utf-8")
            write_json(work / "options.json", {"target": [4, 6], "chapter_mode": "strict", "subtitles": True})
            with patch.object(segmenter, "embed", return_value=[[1.0, 0.0], [1.0, 0.0]]):
                step4_chapters.make_plan(work)
            plan = json.loads((work / "chapter_plan.json").read_text(encoding="utf-8"))
            self.assertTrue(plan["cuts"])
            self.assertTrue(all(c["kind"] == "silence" and 1 <= c["time"] <= 11 for c in plan["cuts"]))
            step4_chapters.describe_plan(work, generate=False)
            out = root / "out"
            audio_export.main(media, work, out)
            result = json.loads((out / "timestamps.json").read_text(encoding="utf-8"))
            chapters = result["chapters"]
            self.assertEqual((chapters[0]["start_seconds"], chapters[-1]["end_seconds"]), (0, 12))
            self.assertTrue(all(a["end_seconds"] == b["start_seconds"] for a, b in zip(chapters, chapters[1:])))
            self.assertTrue(all(4 <= c["duration_seconds"] <= 6 for c in chapters))
            self.assertTrue(all(c["warnings"] for c in chapters[1:]))


if __name__ == "__main__":
    unittest.main()
