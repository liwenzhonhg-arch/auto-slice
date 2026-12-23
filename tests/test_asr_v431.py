"""ASR timing, recovery, privacy and isolated probe regressions."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
sys.path.insert(0, str(ROOT))
import asr_recovery
import asr_timing
import config
import run
import step1_asr
import strict_chapters
import subtitles
from asr_diagnostics import Diagnostics, redact
from asr_pipeline import read_checkpoint
from flashrt_client import ResponseError, ServiceUnavailable
from state import digest_data, digest_file, write_json
from v4_runtime import asr_probe, cli_agent
import test_v4 as fixture


def wav_file(path, seconds=2):
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        f.writeframes(b"\x00\x10" * (16000 * seconds))


def response(text="你好，世界。", length=1):
    return {"text": text, "words": [{"word": "你好", "start": .1*length, "end": .4*length},
                                  {"word": "世界", "start": .5*length, "end": .9*length}],
            "segments": [{"text": text, "start": 0, "end": length}]}


class TimingTests(unittest.TestCase):
    def test_invalid_words_use_complete_sentence_without_fabricating_words(self):
        obj = response()
        obj["words"][0]["end"] = .1
        parsed = step1_asr.parse_transcript(obj, 1, "compatible")
        self.assertEqual(parsed["timing_source"], "segment")
        self.assertEqual(parsed["segments"][0]["text"], obj["text"])
        self.assertEqual(parsed["words"], [])
        self.assertIn("words.zero_duration", parsed["diagnostics"]["counts"])
        with self.assertRaises(asr_timing.AlignmentError):
            step1_asr.parse_transcript(obj, 1, "strict")

    def test_boundaries_formats_and_punctuation(self):
        obj = {"text": "你好，世界！", "time_stamps": {"words": [
            {"text": "<|startoftranscript|>", "start": 0, "end": 0},
            {"text": "你好", "start_ms": -20, "end_ms": 400},
            {"text": "，", "start": .4, "end": .4},
            {"text": "世界", "timestamp": [.5, 1.02]},
            {"text": "！", "start": 1, "end": 1}]}}
        result = asr_timing.parse(obj, 1, "strict")
        self.assertEqual(result["timing_source"], "word")
        self.assertEqual(result["segments"][0]["text"], "你好，世界！")
        self.assertEqual([(w["start"], w["end"]) for w in result["words"]], [(0, .4), (.5, 1)])
        counts = result["diagnostics"]["counts"]
        for key in ("words.negative", "words.boundary_clipped", "words.zero_duration", "words.special_token"):
            self.assertIn(key, counts)

    def test_invalid_timestamp_classes_and_coverage(self):
        cases = [(0, 0, "zero_duration"), (-.1, 0, "clipped_zero"), (1, .5, "reversed"),
                 (-1, .5, "outside_audio"), (.5, 2, "outside_audio"), (None, .5, "missing_or_invalid_timestamp"),
                 (float("nan"), .5, "missing_or_invalid_timestamp"), (10**500, .5, "missing_or_invalid_timestamp")]
        for a, b, kind in cases:
            with self.subTest(kind=kind, a=a):
                obj = response()
                obj["words"][0].update(start=a, end=b)
                parsed = asr_timing.parse(obj, 1)
                self.assertEqual(parsed["timing_source"], "segment")
                self.assertIn("words." + kind, parsed["diagnostics"]["counts"])
        for words, issue in (([{"word": "你好", "start": .5, "end": .8},
                               {"word": "世界", "start": .1, "end": .4}], "out_of_order"),
                             ([{"word": "你好", "start": .1, "end": .6},
                               {"word": "世界", "start": .5, "end": .9}], "overlap"),
                             ([{"word": "你", "start": .1, "end": .4}], "text_coverage_mismatch")):
            obj = response(); obj["words"] = words
            result = asr_timing.parse(obj, 1)
            self.assertIn("words." + issue, result["diagnostics"]["counts"])
        obj = {"text": "你好，世界。", "segments": [{"text": "你好。", "start": 0, "end": 1}]}
        with self.assertRaises(asr_timing.AlignmentError) as error:
            asr_timing.parse(obj, 1)
        self.assertIn("segments.text_coverage_mismatch", error.exception.report["counts"])

    def test_sentence_fallback_preserves_punctuation_and_never_invents_words(self):
        obj = {"text": "第一句，继续。第二句！", "words": [{"word": "第一句", "start": 0}], "segments": [
            {"text": "第一句继续", "start_time": 0, "end_time": .9},
            {"text": "第二句", "start_time": 1, "end_time": 2}]}
        result = asr_timing.parse(obj, 2)
        self.assertEqual("".join(s["text"] for s in result["segments"]), obj["text"])
        self.assertFalse(result["words"])
        self.assertEqual(result["timing_source"], "segment")

    def test_estimated_subtitles_and_strict_chapters_do_not_claim_word_timing(self):
        row = {"id": 0, "start": 0, "end": 4, "text": "第一句话。第二句话。", "timing_source": "chunk_estimate"}
        self.assertIsNone(subtitles.word_clock(row))
        cues = subtitles.subtitle_cues([row], 0, 4, 5)
        self.assertEqual("".join(c[2] for c in cues), row["text"])
        self.assertTrue(all(0 <= a < b <= 4000 for a, b, _ in cues))
        self.assertEqual(strict_chapters.word_boundaries([row], 4), [])
        second = dict(row, id=1, start=4, end=8)
        self.assertIsNone(strict_chapters.strict_cuts([row, second], {}, [[1, 0], [1, 0]], [], 8, [3, 5]))


class PipelineTests(unittest.TestCase):
    def test_split_retry_resume_and_explicit_estimate(self):
        class Client:
            def __init__(self, fail=False): self.calls, self.fail = 0, fail
            def transcribe(self, path):
                self.calls += 1
                if self.calls == 1: return {"text": "坏", "words": [{"word": "坏", "start": 0, "end": 0}]}
                if self.fail and self.calls == 3: raise RuntimeError("interrupted")
                return response(length=5)
        settings = {"asr_alignment_retries": 0, "asr_split_depth": 1, "asr_split_min_seconds": 8,
                    "asr_timing_policy": "compatible", "asr_allow_chunk_fallback": False}
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(config._cfg, settings), \
                mock.patch.object(step1_asr, "write_clip", return_value=False):
            folder = Path(temp)
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                step1_asr.transcribe_interval(Client(True), "unused", 10, 20, folder, 4, identity="same")
            client = Client()
            # A fresh invalid parent is followed by a cached left child and one new right child.
            result = step1_asr.transcribe_interval(client, "unused", 10, 20, folder, 4, identity="same")
            self.assertEqual(client.calls, 2)
            self.assertEqual(result["timing_source"], "split")
            self.assertTrue(all(s["timing_source"] == "split_word" for s in result["segments"]))
            self.assertAlmostEqual(result["segments"][-1]["start"], 5.5)
            self.assertEqual("".join(s["text"] for s in result["segments"]), "你好，世界。你好，世界。")
            config._cfg.update(asr_split_depth=0, asr_timing_policy="estimate")
            class Invalid:
                def transcribe(self, path): return {"text": "完整文本。", "words": [{"word": "完整文本", "start": 0, "end": 0}]}
            estimated = step1_asr.transcribe_interval(Invalid(), "unused", 0, 2, folder, 0)
            self.assertEqual(estimated["timing_source"], "chunk_estimate")
            self.assertEqual(estimated["words"], [])
            self.assertEqual(estimated["segments"][0]["text"], "完整文本。")
            class Empty:
                def transcribe(self, path): return {"text": ""}
            with self.assertRaisesRegex(ResponseError, "segment 0"):
                step1_asr.transcribe_interval(Empty(), "unused", 0, 2, folder, 0)
            class LostText:
                def __init__(self): self.calls = 0
                def transcribe(self, path):
                    self.calls += 1
                    return {"text": "无时间戳" if self.calls == 1 else ""}
            config._cfg["asr_alignment_retries"] = 1
            with self.assertRaisesRegex(ResponseError, "segment 0"):
                step1_asr.transcribe_interval(LostText(), "unused", 0, 2, folder, 0)
            class Offline:
                def transcribe(self, path): raise ServiceUnavailable("offline")
            with self.assertRaisesRegex(ResponseError, "service failure"):
                step1_asr.transcribe_interval(Offline(), "unused", 0, 2, folder, 0)

    def test_long_audio_resume_revalidates_chunks(self):
        class Client:
            def __init__(self, fail=False): self.calls, self.fail = 0, fail
            def transcribe(self, path):
                self.calls += 1
                return {"text": ""} if self.fail and self.calls == 2 else response()
        settings = {"asr_alignment_retries": 0, "asr_split_depth": 0, "asr_timing_policy": "compatible"}
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(config._cfg, settings):
            root = Path(temp); audio = root / "中文 音频.wav"; wav_file(audio)
            work = root / "work"
            def extract(src, dst):
                if not dst.exists(): shutil.copy2(src, dst)
            first = Client(True)
            with mock.patch.object(step1_asr, "extract_audio", side_effect=extract), \
                    mock.patch.object(step1_asr, "silences", return_value=[]), \
                    mock.patch.object(step1_asr, "build_segments", return_value=[(0, 1), (1, 2)]), \
                    mock.patch.object(step1_asr, "write_clip", return_value=False), \
                    mock.patch.object(step1_asr, "FlashRTClient", side_effect=[first, Client(), Client()]) as factory:
                with self.assertRaisesRegex(ResponseError, "segment 1"):
                    step1_asr.main(audio, work)
                self.assertTrue((work / "asr_chunks/000000.json").is_file())
                self.assertFalse((work / "sentences.jsonl").exists())
                resumed = Client()
                factory.side_effect = None; factory.return_value = resumed
                step1_asr.main(audio, work)
                self.assertEqual(resumed.calls, 1)
                rows = [json.loads(s) for s in (work / "sentences.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertEqual("".join(s["text"] for s in rows), "你好，世界。你好，世界。")
                path = work / "asr_chunks/000000.json"
                damaged = json.loads(path.read_text(encoding="utf-8")); damaged["result"]["text"] = "篡改"
                write_json(path, damaged)
                step1_asr.main(audio, work)
                self.assertEqual(resumed.calls, 2)


class RecoveryTests(unittest.TestCase):
    def test_baseline_partial_import_checks_hashes_and_quality(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); video = root / "音频.wav"; wav_file(video)
            oldout = root / "旧输出"; work = oldout / "_中间文件"; work.mkdir(parents=True)
            shutil.copy2(video, work / "audio.wav")
            bounds = [[0, 1], [1, 2]]; write_json(work / "segments.json", bounds)
            identity = run.identity(video, [120, 210])
            new_stage = identity["stages"]["1"]
            settings = {k: v for k, v in new_stage["settings"].items() if k != "asr_timing_policy"}
            old_key = digest_data({"video_sha256": identity["video_sha256"], "asr": settings, "format": 1})
            stage = dict(new_stage, sources={"step1_asr.py": asr_recovery.V431_BASELINE_STEP1,
                                             "state.py": asr_recovery.BASELINE_STATE}, settings=settings)
            old = dict(identity, stages=dict(identity["stages"], **{"1": stage}))
            write_json(work / "job_state.json", {"identity": old, "status": "failed"})
            write_json(work / "asr_identity.json", old_key)
            write_json(work / "preprocess_v4.json", {"identity": old_key, "outputs": {
                n: digest_file(work / n) for n in ("audio.wav", "segments.json")}})
            chunks = work / "asr_chunks"; chunks.mkdir()
            good = {"timing_source": "segment", "segments": [{"start": 0, "end": 1, "text": "完整内容。"}], "words": []}
            bad = {"timing_source": "segment", "segments": [{"start": 0, "end": 0, "text": "错误。"}], "words": []}
            for i, result in enumerate((good, bad)):
                write_json(chunks / f"{i:06d}.json", {"identity": old_key, "bounds": bounds[i], "result": result})
            self.assertTrue(asr_recovery.is_baseline_output(oldout))
            dest = root / "新输出" / "_中间文件"
            stats = asr_recovery.import_partial(oldout, dest, identity, "compatible")
            self.assertEqual(stats, {"accepted": 1, "skipped": 1})
            self.assertFalse((dest / "asr_chunks/000001.json").exists())
            new_key = digest_data({"video_sha256": identity["video_sha256"], "asr": new_stage["settings"], "format": 1})
            key = digest_data({"identity": new_key, "bounds": bounds[0]})
            self.assertEqual(read_checkpoint(dest / "asr_chunks/000000.json", key, 1, "compatible")["segments"][0]["text"], "完整内容。")
            self.assertEqual(json.loads((chunks / "000000.json").read_text())["identity"], old_key)
            via_cli = root / "命令恢复"
            with mock.patch.object(run, "media_type", return_value="audio"), mock.patch.dict(os.environ):
                run.main([str(video), str(via_cli), "--reuse-partial-asr-from", str(oldout), "--prepare-only"])
            restored = via_cli / "_中间文件"
            self.assertEqual(json.loads((restored / "job_state.json").read_text())["status"], "paused")
            self.assertTrue((restored / "asr_chunks/000000.json").is_file())
            self.assertFalse((restored / "asr_chunks/000001.json").exists())
            (work / "segments.json").write_text("[]", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                asr_recovery.import_partial(oldout, root / "other", identity, "compatible")

    def test_diagnostics_exclude_text_and_redact_raw(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(config._cfg, {
                "asr_api_key": "private-secret-value", "api_keys": ["private-web-key"]}):
            root = Path(temp)
            diag = Diagnostics(root / "diag.jsonl", root / "raw")
            report = asr_timing.TimingReport(); report.add("zero_duration", "words", 2, (1, 1), (1, 1))
            report.add("special_token", "words", 3)
            diag.event("invalid", 3, 5, 6, 1, 2, **report.document())
            diag.raw({"text": "私人内容 private-secret-value", "authorization": "Bearer other-secret",
                      "words": [{"token": "识别词", "start": 0, "end": 1}]}, 3, 1, 2)
            self.assertNotIn("私人内容", (root / "diag.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(json.loads((root / "diag.jsonl").read_text(encoding="utf-8"))["counts"]["words.special_token"], 1)
            self.assertNotIn("private-web-key", redact("private-web-key"))
            raw = next((root / "raw").glob("*.json")).read_text(encoding="utf-8")
            self.assertIn("私人内容", raw); self.assertNotIn("private-secret-value", raw)
            self.assertNotIn("other-secret", raw)
            self.assertIn("识别词", raw)
            if os.name == "posix":
                self.assertEqual((root / "diag.jsonl").stat().st_mode & 0o077, 0)

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe required")
    def test_recursive_chinese_media_scan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); (root / "audio/原始 素材").mkdir(parents=True)
            wav_file(root / "audio/原始 素材/录音 甲.wav", 1)
            rows = cli_agent.scan_media(root)
            self.assertEqual(len(rows), 1)
            self.assertIn("录音 甲.wav", rows[0]["display"])
            self.assertAlmostEqual(rows[0]["duration"], 1, places=2)


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() != 0 and shutil.which("ffmpeg"), "Linux ordinary user and FFmpeg required")
class ProbeIntegration(unittest.TestCase):
    setUp = fixture.V4Integration.setUp
    tearDown = fixture.V4Integration.tearDown
    start_manager = fixture.V4Integration.start_manager
    stop_manager = fixture.V4Integration.stop_manager
    rows = fixture.V4Integration.rows

    def test_probe_compares_variants_and_releases_lease(self):
        audio = self.root / "中文 音频.wav"; wav_file(audio, 2)
        args = asr_probe.parser().parse_args(["--audio", str(audio), "--start", "0", "--duration", "2",
            "--variant", "asr", "--variant", "asr={}", "--output", str(self.root / "probe")])
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(asr_probe.run(args, {"manager_url": self.url, "token_file": str(self.token)}), 0)
        summary = json.loads((self.root / "probe/summary.json").read_text(encoding="utf-8"))
        self.assertTrue(summary["lease_released"])
        self.assertEqual(len(summary["results"]), 2)
        self.assertTrue(all(r["text_characters"] > 0 for r in summary["results"]))
        self.assertFalse((self.root / "probe/variant-01/raw").exists())
        self.assertIsNone(self.client.request("/v1/status").get("role"))
        self.assertFalse(any(r["role"] in ("llm", "embedding") for r in self.rows()))
        self.assertNotIn(fixture.TOKEN, (self.root / "probe/summary.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
