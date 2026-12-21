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
import strict_chapters
import step4_chapters
import step5_export
import audio_export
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

    def test_no_speech_strict_plan_covers_silence(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            work = Path(temp)
            (work / "body_fixed.jsonl").write_text("", encoding="utf-8")
            write_json(work / "options.json", {"target": [120, 210], "chapter_mode": "strict"})
            with patch.object(step1_asr, "duration", return_value=400), \
                 patch.object(step1_asr, "silences", return_value=[(0, 400)]):
                step4_chapters.make_plan(work)
            step4_chapters.describe_plan(work, generate=False)
            chapters = json.loads((work / "chapters.json").read_text(encoding="utf-8"))["chapters"]
            self.assertEqual(chapters[0]["start"], 0)
            self.assertEqual(chapters[-1]["end"], 400)
            self.assertTrue(all(a["end"] == b["start"] for a, b in zip(chapters, chapters[1:])))
            self.assertTrue(all(120 <= c["end"]-c["start"] <= 210 for c in chapters))

    def test_asr_metrics_do_not_double_count_retry_and_split_audio(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            media = root / "input.bin"
            media.write_bytes(b"fixture")
            events = [{"kind": "asr_chunk", "duration_seconds": b-a, "source_start": a, "source_end": b,
                       "elapsed_seconds": elapsed} for a, b, elapsed in [(0, 10, 1), (0, 10, 2), (0, 5, 1)]]
            path = work / "metrics.jsonl"
            path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
            state = {"status": "paused", "identity": {"video_sha256": "x"}, "stage_runs": []}
            run.summary(work, media, root, state)
            asr = json.loads((root / "task_metrics.json").read_text(encoding="utf-8"))["asr"]
            self.assertEqual(asr["new_audio_seconds"], 10)
            self.assertEqual(asr["attempted_audio_seconds"], 25)
            self.assertEqual(asr["application_rtf"], 0.4)
            self.assertEqual(asr["attempt_weighted_rtf"], 0.16)
            events.append({"kind": "asr_chunk", "duration_seconds": 5, "elapsed_seconds": 1})
            path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
            run.summary(work, media, root, state)
            asr = json.loads((root / "task_metrics.json").read_text(encoding="utf-8"))["asr"]
            self.assertIsNone(asr["new_audio_seconds"])
            self.assertIsNone(asr["application_rtf"])
            self.assertEqual(asr["attempted_audio_seconds"], 30)

    def test_metrics_by_operation_and_unknown_interruption(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            media = root / "input.bin"
            media.write_bytes(b"fixture")
            events = [{"kind": "llm_call", "operation": "correction", "status": "ok", "elapsed_seconds": 2.0},
                      {"kind": "llm_usage", "operation": "correction", "input_tokens": 10, "output_tokens": 4}]
            (work / "metrics.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
            state = {"status": "paused", "identity": {"video_sha256": "x"},
                     "stage_runs": [{"status": "interrupted", "seconds": None}]}
            run.summary(work, media, root, state)
            metrics = json.loads((root / "task_metrics.json").read_text(encoding="utf-8"))
            self.assertEqual(metrics["interrupted_runs"], 1)
            self.assertEqual(metrics["llm"]["by_operation"]["correction"]["input_tokens"], 10)
            self.assertIsNone(metrics["asr"]["server_model_rtf"])
            self.assertIsNone(metrics["asr"]["application_seconds"])
            self.assertIsNone(metrics["asr"]["audio_extract_seconds"])
            self.assertIsNone(metrics["asr"]["segment_detection_seconds"])

    def test_interrupted_stage_does_not_invent_duration(self):
        state = {"stage_runs": [{"stage": 3, "status": "running", "started_at": 1, "seconds": None},
                                {"stage": 1, "status": "done", "seconds": 2}]}
        run.mark_interrupted(state)
        self.assertEqual(state["stage_runs"][0]["status"], "interrupted")
        self.assertIsNone(state["stage_runs"][0]["seconds"])
        self.assertEqual(state["stage_runs"][1]["seconds"], 2)

    def test_word_cut_plan_export_preserves_text(self):
        words = [{"text": "字", "start": float(i), "end": i + 0.8} for i in range(400)]
        sentence = {"id": 0, "start": 0, "end": 399.8, "text": "字" * 400, "words": words, "timing_source": "word"}
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            work = Path(temp) / "work"
            work.mkdir()
            out = Path(temp) / "out"
            media = Path(temp) / "sample.flac"
            media.write_bytes(b"fixture")
            (work / "body_fixed.jsonl").write_text(json.dumps(sentence, ensure_ascii=False), encoding="utf-8")
            write_json(work / "options.json", {"target": [120, 210], "chapter_mode": "strict", "subtitles": True})
            with patch.object(step1_asr, "duration", return_value=400), \
                 patch.object(step1_asr, "silences", return_value=[]), \
                 patch.object(segmenter, "embed", return_value=[[1.0]]):
                step4_chapters.make_plan(work)
            step4_chapters.describe_plan(work, generate=False)
            plan = json.loads((work / "chapter_plan.json").read_text(encoding="utf-8"))
            chapters = json.loads((work / "chapters.json").read_text(encoding="utf-8"))["chapters"]
            parts = [strict_chapters.chapter_sentences([sentence], plan["cuts"], c["start"], c["end"]) for c in chapters]
            self.assertEqual("".join(x["text"] for rows in parts for x in rows), sentence["text"])
            self.assertEqual("".join(x["text"] for rows in parts for x in rows),
                             "".join(text for rows in parts for _, _, text in step5_export.subtitle_cues(rows, rows[0]["start"], rows[-1]["end"], 12)))
            audio_export.main(media, work, out)
            exported = json.loads((out / "timestamps.json").read_text(encoding="utf-8"))
            self.assertEqual(len(exported["chapters"]), len(chapters))
            self.assertTrue(all(c["warnings"] for c in exported["chapters"][1:]))

    def test_embedding_batch_resume(self):
        class Client:
            calls = 0
            fail = True
            def embeddings(self, batch, single=False):
                self.calls += 1
                if self.fail and self.calls == 2:
                    raise RuntimeError("simulated interruption")
                return [[float(len(t)), 1.0] for t in batch]
        with tempfile.TemporaryDirectory(dir=ROOT) as temp, \
             patch.dict(config._cfg, {"embedding_batch_size": 2, "embedding_batch_supported": True}), \
             patch.object(segmenter, "FlashRTClient", return_value=Client()) as factory:
            cache = Path(temp) / "embeddings.json"
            texts = ["a", "bb", "ccc"]
            client = factory.return_value
            with self.assertRaises(RuntimeError):
                segmenter.embed(texts, cache)
            client.fail = False
            client.calls = 0
            self.assertEqual(len(segmenter.embed(texts, cache)), 3)
            self.assertEqual(client.calls, 1)

    def test_strict_word_fallback_and_text_integrity(self):
        words = [{"text": "字", "start": float(i), "end": i + 0.8} for i in range(400)]
        sentence = {"id": 0, "start": 0, "end": 399.8, "text": "字" * 400, "words": words, "timing_source": "word"}
        cuts = strict_chapters.strict_cuts([sentence], {}, [[1.0]], [], 400, [120, 210])
        self.assertTrue(cuts)
        self.assertTrue(all(c["kind"] == "word" for c in cuts))
        edges = [0] + [c["time"] for c in cuts] + [400]
        self.assertTrue(all(120 <= b-a <= 210 for a, b in zip(edges, edges[1:])))
        chunks = [strict_chapters.chapter_sentences([sentence], cuts, a, b) for a, b in zip(edges, edges[1:])]
        self.assertEqual("".join(row["text"] for part in chunks for row in part), sentence["text"])
        self.assertEqual(sum(len(row["words"]) for part in chunks for row in part), 400)
        sentence["timing_precision"] = "unknown_legacy"
        self.assertEqual(strict_chapters.word_boundaries([sentence], 400), [])

    def test_strict_silence_fallback_does_not_cut_speech(self):
        sentences = [{"id": 0, "start": 0, "end": 10, "text": "开头。"},
                     {"id": 1, "start": 390, "end": 400, "text": "结尾。"}]
        cuts = strict_chapters.strict_cuts(sentences, {}, [[1.0], [1.0]], [(10, 390)], 400, [120, 210])
        self.assertTrue(cuts)
        self.assertTrue(all(c["kind"] == "silence" and 10 <= c["time"] <= 390 for c in cuts))
        edges = [0] + [c["time"] for c in cuts] + [400]
        self.assertTrue(all(120 <= b-a <= 210 for a, b in zip(edges, edges[1:])))
        self.assertIsNone(strict_chapters.strict_cuts(sentences, {}, [[1.0], [1.0]], [], 400, [120, 210]))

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
            previous = dict(ident, stages=dict(ident["stages"], **{"1": dict(ident["stages"]["1"],
                                sources=cache_migration.V3_PREVIOUS_ASR_SOURCES)}),
                            embedding_contract="49c008c423d240b22508ee3b3885a43d750ab8b8c8f865559109b7b417dca371")
            write_json(source / "job_state.json", {"identity": previous})
            write_json(source / "asr_identity.json", digest_data({"video_sha256": ident["video_sha256"],
                       "asr": cache_migration.scoped(ident["inference"], "asr"), "format": 1}))
            emb_settings = cache_migration.scoped(ident["inference"], "embedding")
            old_embedding = digest_data({"version": 3, "texts": ["文本"], "settings": emb_settings,
                                         "contract": previous["embedding_contract"]})
            write_json(source / "embeddings.json", {"identity": old_embedding, "emb": [[1.0, 2.0]]})
            write_json(source / "stage_4_plan.json", {"outputs": {"embeddings.json": digest_file(source / "embeddings.json")}})
            previous_dest = root / "previous" / "_中间文件"
            previous_result = cache_migration.import_caches(root / "old", previous_dest, ident)
            self.assertIn("复用", previous_result["asr"])
            with patch.object(segmenter, "FlashRTClient", side_effect=AssertionError("must reuse vectors")):
                self.assertEqual(segmenter.embed(["文本"], previous_dest / "embeddings.json"), [[1.0, 2.0]])
            previous["stages"]["1"]["sources"] = cache_migration.V3_E16_ASR_SOURCES
            write_json(source / "job_state.json", {"identity": previous})
            latest_dest = root / "latest" / "_中间文件"
            self.assertIn("复用", cache_migration.import_caches(root / "old", latest_dest, ident)["asr"])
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

    def test_split_asr_resume_reuses_completed_child(self):
        invalid = {"text": "啊。", "segments": [{"start": 0, "end": 0, "text": "啊。"}]}
        valid = {"text": "好。", "segments": [{"start": 0.2, "end": 1, "text": "好。"}]}
        class Client:
            def __init__(self, fail): self.calls, self.fail = 0, fail
            def transcribe(self, path):
                self.calls += 1
                if self.fail and self.calls == 3:
                    raise RuntimeError("interrupted")
                return invalid if self.calls == 1 else valid
        with tempfile.TemporaryDirectory(dir=ROOT) as temp, \
             patch.dict(config._cfg, {"asr_alignment_retries": 0, "asr_split_depth": 1,
                                      "asr_split_min_seconds": 8, "asr_allow_chunk_fallback": False}), \
             patch.object(step1_asr, "write_clip", return_value=False):
            folder = Path(temp)
            with self.assertRaises(RuntimeError):
                step1_asr.transcribe_interval(Client(True), "unused", 0, 10, folder, 0, identity="same")
            client = Client(False)
            result = step1_asr.transcribe_interval(client, "unused", 0, 10, folder, 0, identity="same")
            self.assertEqual(client.calls, 2)
            self.assertEqual(len(result["segments"]), 2)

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
