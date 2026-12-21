import json
import sys
import tempfile
import unittest
import wave
import math
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
import config
import cache_migration
import run
import segmenter
from state import digest_data, digest_file, write_json
import step1_asr
import step3_correct as correction
from flashrt_client import ResponseError

class V3Tests(unittest.TestCase):
    def test_sparse_ids_and_unchanged_text(self):
        batch = [{"id": 3, "text": "原文"}, {"id": 4, "text": "第二句"}]
        self.assertEqual(correction.validate_fixed({"fixed": [{"id": "4", "text": "第二句修正"}]}, batch, True), ["原文", "第二句修正"])
        self.assertEqual(correction.validate_fixed({"fixed": []}, batch, True), ["原文", "第二句"])
        for fixed in ([{"id": 7, "text": "x"}], [{"id": 3, "text": "x"}, {"id": "3", "text": "y"}],
                      [{"id": 3, "text": " "}], [{"id": 3, "text": 2}]):
            with self.subTest(fixed=fixed), self.assertRaises(ResponseError):
                correction.validate_fixed({"fixed": fixed}, batch, True)

    def test_off_does_not_call_model_and_preserves_timing(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp, patch.dict(config._cfg, {"correction_mode": "off"}), \
             patch.object(correction, "chat", side_effect=AssertionError("must not call model")):
            work = Path(temp)
            original = {"id": 1, "start": 1.25, "end": 3.5, "text": "测试"}
            (work / "body.jsonl").write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
            correction.main(work)
            actual = json.loads((work / "body_fixed.jsonl").read_text(encoding="utf-8"))
            self.assertTrue(all(actual[k] == v for k, v in original.items()))
            self.assertTrue((work / "glossary.json").exists())

    def test_strict_global_plan_and_semantic_mode(self):
        sentences = [{"id": i, "start": i * 10, "end": i * 10 + 8, "text": "完整句子。"} for i in range(40)]
        vectors = [[1.0, 0.0] for _ in sentences]
        strict = segmenter.choose(sentences, {}, vectors, 400, [120, 210], mode="strict")
        edges = [0] + [sentences[k]["start"] for k, _, _ in strict] + [400]
        self.assertTrue(all(120 <= b-a <= 210 for a, b in zip(edges, edges[1:])), edges)
        short = sentences[:2]
        self.assertIsNone(segmenter.strict_sentence_plan(short, [], 120, 210, 1800))
        self.assertEqual(segmenter.choose(short, {}, vectors[:2], 1800, None, mode="semantic"), [])

    def test_v2_cache_verified_and_legacy_timing_unknown(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            root = Path(temp)
            media = root / "input.bin"
            media.write_bytes(b"v2 fixture")
            source = root / "old" / "_中间文件"
            source.mkdir(parents=True)
            ident = run.identity(media, [120, 210])
            settings = {k: v for k, v in ident["inference"].items() if k not in cache_migration.V3_ASR_OPTIONS}
            old_stage = dict(ident["stages"]["1"], sources=cache_migration.V2_ASR_SOURCES,
                             settings=cache_migration.scoped(settings, "asr"))
            old = dict(ident, inference=settings, stages=dict(ident["stages"], **{"1": old_stage}))
            write_json(source / "job_state.json", {"identity": old})
            with wave.open(str(source / "audio.wav"), "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                f.writeframes(b"\0\0" * 16000)
            write_json(source / "segments.json", [[0, 1]])
            row = {"id": 0, "start": 0, "end": 1, "text": "文本", "timing_source": "segment",
                   "words": [{"text": "文本", "start": 0, "end": 1}]}
            (source / "sentences.jsonl").write_text(json.dumps(row), encoding="utf-8")
            write_json(source / "asr_identity.json", digest_data({"video_sha256": ident["video_sha256"],
                       "asr": cache_migration.scoped(settings, "asr"), "format": 1}))
            write_json(source / "stage_1.json", {"outputs": {n: digest_file(source / n) for n in
                       ("audio.wav", "segments.json", "sentences.jsonl")}})
            dest = root / "new" / "_中间文件"
            report = cache_migration.import_caches(root / "old", dest, ident)
            self.assertIn("复用", report["asr"])
            imported = json.loads((dest / "sentences.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(imported["timing_precision"], "unknown_legacy")
            self.assertNotIn("words", imported)
            self.assertEqual(json.loads((source / "sentences.jsonl").read_text(encoding="utf-8")), row)
            (source / "sentences.jsonl").write_text("tampered", encoding="utf-8")
            self.assertIn("哈希", cache_migration.import_caches(root / "old", root / "other", ident)["asr"])

    def test_asr_invalid_response_split_preserves_offsets(self):
        invalid = {"text": "啊。", "segments": [{"start": 0, "end": 0, "text": "啊。"}]}
        valid = {"text": "好。", "segments": [{"start": 0.2, "end": 1, "text": "好。"}]}
        class Client:
            def __init__(self): self.calls = 0
            def transcribe(self, path):
                self.calls += 1
                return invalid if self.calls == 1 else valid
        with tempfile.TemporaryDirectory(dir=ROOT) as temp, \
             patch.dict(config._cfg, {"asr_alignment_retries": 0, "asr_split_depth": 1,
                                      "asr_split_min_seconds": 8, "asr_allow_chunk_fallback": False}), \
             patch.object(step1_asr, "write_clip", return_value=False):
            client = Client()
            result = step1_asr.transcribe_interval(client, "unused", 10, 20, Path(temp), 0)
            self.assertEqual(client.calls, 3)
            self.assertEqual([x["start"] for x in result["segments"]], [0.2, 5.2])
            self.assertEqual([x["timing_source"] for x in result["segments"]], ["segment", "segment"])

    def test_asr_fallback_requires_opt_in_and_has_no_words(self):
        class Client:
            def transcribe(self, path): return {"text": "啊。", "segments": [{"start": 0, "end": 0, "text": "啊。"}]}
        with tempfile.TemporaryDirectory(dir=ROOT) as temp, \
             patch.dict(config._cfg, {"asr_alignment_retries": 0, "asr_split_depth": 0,
                                      "asr_allow_chunk_fallback": False}), \
             patch.object(step1_asr, "write_clip", return_value=False):
            with self.assertRaises(ResponseError):
                step1_asr.transcribe_interval(Client(), "unused", 0, 10, Path(temp), 0)
            config._cfg["asr_allow_chunk_fallback"] = True
            result = step1_asr.transcribe_interval(Client(), "unused", 0, 10, Path(temp), 0)
            self.assertEqual(result["timing_source"], "chunk_estimate")
            self.assertEqual(result["words"], [])

    def test_zero_length_word_is_not_accepted_as_real_timing(self):
        obj = {"text": "啊。", "segments": [{"start": 0, "end": 0, "text": "啊。"}],
               "words": [{"word": "啊", "start": 0, "end": 0}]}
        with self.assertRaises(ResponseError):
            step1_asr.parse_transcript(obj, 27.99)

if __name__ == "__main__":
    unittest.main()
