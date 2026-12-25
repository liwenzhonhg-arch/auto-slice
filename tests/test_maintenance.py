"""Regression tests for K3 compatibility and application behavior."""
import importlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
import urllib.error
import urllib.request
import wave
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "code"), str(ROOT / "tests")]
import cache_migration
import config
import llm
import multipart_support
import run
import segmenter
import step3_correct as correction
import step4_chapters as chapters
import step5_export
import subtitles
from flashrt_client import ResponseError, performance
from mock_flashrt import MODELS, start
from state import digest_data, digest_file, write_json
from titles import make_title


class MaintenanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = start()
        cls.cfg = dict(config._cfg)
        for kind in MODELS:
            cls.cfg[kind + "_base_url"] = f"http://127.0.0.1:{cls.server.server_port}/{kind}"
            cls.cfg[kind + "_model"] = MODELS[kind]
            cls.cfg[kind + "_bundle"] = "mock-" + kind
        cls.cfg.update(json_retries=1, validation_retries=1, correction_batch_size=5)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="autoslice-test-")
        self.path = Path(self.temp.name)
        self.events = self.path / "events.jsonl"
        self.config_patch = patch.dict(config._cfg, self.cfg, clear=True)
        self.config_patch.start()
        self.env_patch = patch.dict(os.environ, {"FLASHRT_METRICS_PATH": str(self.events)})
        self.env_patch.start()
        self.server.mode = ""
        self.server.offline.clear()
        self.server.calls.clear()

    def tearDown(self):
        self.env_patch.stop()
        self.config_patch.stop()
        self.temp.cleanup()

    def events_read(self):
        return [json.loads(s) for s in self.events.read_text(encoding="utf-8").splitlines()] if self.events.exists() else []

    def test_debian_multipart_and_route(self):
        original = importlib.import_module
        def debian(name):
            if name.startswith("multipart"):
                raise ImportError("no compatibility alias")
            return original(name)
        with patch.object(multipart_support.importlib, "import_module", side_effect=debian):
            self.assertEqual(multipart_support.multipart_module(), "python_multipart")
        bad = types.SimpleNamespace(__version__="1")
        with patch.object(multipart_support.importlib, "import_module", return_value=bad):
            with self.assertRaises(RuntimeError):
                multipart_support.multipart_module()
        with patch.dict(sys.modules, {"multipart": None, "multipart.multipart": None}):
            self.assertEqual(multipart_support.ensure_multipart_compat(), "python_multipart")
            self.assertIs(sys.modules["multipart"], sys.modules["python_multipart"])
        self.assertTrue(multipart_support.upload_route())

    def test_http_upload_route_without_media_tools(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cfg = self.path / "config.json"
        write_json(cfg, dict(self.cfg, port=port, data_dir=str(self.path / "data"),
                             log_dir=str(self.path / "logs"), api_keys=["test-key"]))
        env = dict(os.environ, FLASHRT_CONFIG=str(cfg))
        with (self.path / "service.log").open("w", encoding="utf-8") as log:
            proc = subprocess.Popen([sys.executable, str(ROOT / "code" / "service.py")],
                                    env=env, stdout=log, stderr=log)
            try:
                base = f"http://127.0.0.1:{port}"
                deadline = time.monotonic() + 45
                while True:
                    try:
                        with urllib.request.urlopen(base + "/healthz", timeout=2) as response:
                            self.assertTrue(json.load(response)["ok"])
                        break
                    except (OSError, urllib.error.URLError):
                        if proc.poll() is not None or time.monotonic() > deadline:
                            self.fail("Service did not start: " + (self.path / "service.log").read_text(encoding="utf-8"))
                        time.sleep(.2)
                boundary = "test-boundary"
                data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"sample.mp4\"\r\n"
                        "Content-Type: video/mp4\r\n\r\n").encode() + b"synthetic" + f"\r\n--{boundary}--\r\n".encode()
                request = urllib.request.Request(base + "/v1/jobs", data=data, headers={
                    "Authorization": "Bearer test-key", "Content-Type": "multipart/form-data; boundary=" + boundary})
                with urllib.request.urlopen(request, timeout=10) as response:
                    self.assertIn("id", json.load(response))
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    def test_ids_and_safety(self):
        batch = [{"id": 0}, {"id": 1}]
        for ids in ([0, 1], ["0", "1"], [0, "1"]):
            self.assertEqual(correction.validate_fixed({"fixed": [{"id": i, "text": "文本"} for i in ids]}, batch),
                             ["文本", "文本"])
        for ids in ([True, 1], [0, 0], [1, 0], [0, 2], [None, 1], ["-1", 1], ["1.0", 1], [0], [0, "x"]):
            with self.subTest(ids=ids), self.assertRaises(ResponseError):
                correction.validate_fixed({"fixed": [{"id": i, "text": "文本"} for i in ids]}, batch)
        with self.assertRaises(ResponseError):
            correction.validate_fixed({"fixed": [{"text": "缺编号"}, {"id": 1, "text": "文本"}]}, batch)
        with self.assertRaises(ResponseError):
            correction.validate_fixed({"fixed": [{"id": 0, "text": 2}, {"id": 1, "text": "文本"}]}, batch)
        self.assertFalse(correction.safe_edit("原始句子", "原始句子增加很多内容"))

    def test_incremental_edits_are_exact_and_local(self):
        batch = [{"id": 0, "text": "技术讨论技术讨论。"}, {"id": 1, "text": "后续技术讨论。"}]
        audit = []
        fixed = correction.validate_edits({"edits": [
            {"sentence_id": 9, "original": "错字", "replacement": "正字"},
            {"sentence_id": 0, "original": "技术讨论", "replacement": "工程讨论"},
            {"sentence_id": 1, "original": "技术讨论", "replacement": "工程讨论"}]}, batch,
            batch_id="batch-a", audit=audit)
        self.assertEqual(fixed, ["技术讨论技术讨论。", "后续工程讨论。"])
        self.assertEqual([row["reason"] for row in audit if row["status"] == "rejected"],
                         ["unknown_sentence_id", "source_not_unique_or_missing"])
        self.assertEqual(sum(row["status"] == "accepted" for row in audit), 1)

    def test_incremental_numeric_claim_and_entity_changes_are_rejected(self):
        batch = [{"id": 0, "text": "患者使用10mg药物。"},
                 {"id": 1, "text": "检查结果为阳性。"},
                 {"id": 2, "text": "使用Qwen模型。"}]
        audit = []
        fixed = correction.validate_edits({"edits": [
            {"sentence_id": 0, "original": "10mg", "replacement": "20mg"},
            {"sentence_id": 1, "original": "阳性", "replacement": "阴性"},
            {"sentence_id": 2, "original": "Qwen", "replacement": "Spark"}]}, batch,
            audit=audit)
        self.assertEqual(fixed, [row["text"] for row in batch])
        self.assertEqual({row["reason"] for row in audit},
                         {"numeric_content_changed", "sensitive_claim_marker_changed",
                          "entity_change_not_in_reference_terms"})

    def test_usage_calibration_is_optional_model_scoped_and_reserves_output(self):
        llm.reset_usage_calibration()
        self.addCleanup(llm.reset_usage_calibration)
        config._cfg.update(llm_context_limit=750, llm_max_tokens=200,
                           llm_context_safety_tokens=128, llm_token_budget_mode="safe-bytes",
                           llm_prompt_compaction=False, llm_response_format="none",
                           llm_model="mock-qwen", llm_bundle="mock-v1", llm_launch_sha256="launch-a")
        prompt = "中" * 200
        self.assertFalse(llm.fits(prompt, ""))
        config._cfg["llm_token_budget_mode"] = "usage-calibrated"
        self.assertFalse(llm.fits(prompt, ""), "calibration must not be invented before a real usage sample")
        llm.observe_usage(len((prompt + llm.JSON_INSTRUCTION).encode("utf-8")), 120, "test")
        self.assertTrue(llm.fits(prompt, ""), "a usage-derived Chinese density should reduce byte overestimation")
        config._cfg["llm_launch_sha256"] = "launch-b"
        self.assertFalse(llm.fits(prompt, ""), "calibration must not cross launch identities")
        config._cfg["llm_launch_sha256"] = "launch-a"
        config._cfg["llm_prompt_compaction"] = True
        compact = "中" * 130
        config._cfg["llm_token_budget_mode"] = "safe-bytes"
        self.assertTrue(llm.fits(compact, ""), "compaction removes only the duplicated generic JSON suffix")
        config._cfg["llm_context_safety_tokens"] = 4096
        self.assertFalse(llm.fits("短", ""), "input safety reserve remains separate from output-token reserve")

    def test_glossary_sampling_selects_complete_sentences_across_the_transcript(self):
        rows = [{"id": i, "text": f"第{i:02d}句" + "医学相关内容。" * 10} for i in range(20)]
        selected, size = correction.glossary_sample(rows, 600)
        self.assertEqual([row["id"] for row in selected], [0, 19])
        self.assertEqual(size, sum(len(row["text"].encode("utf-8")) for row in selected))
        self.assertTrue(all("医学相关内容。" * 10 in row["text"] for row in selected))

    def test_glossary_sampling_rechecks_the_rendered_prompt_budget(self):
        work = self.path / "glossary-budget"
        work.mkdir()
        rows = [{"id": i, "text": f"第{i:02d}句" + "医学内容。" * 12} for i in range(12)]
        (work / "body.jsonl").write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows),
                                         encoding="utf-8")
        prompts = []
        def exact_fit(prompt, system="", **kwargs):
            return len(prompt) <= 250
        def fake_chat(prompt, system, validate, operation):
            prompts.append(prompt)
            return {"topic": "医学", "terms": []}
        with patch.object(correction, "fits", side_effect=exact_fit), patch.object(correction, "chat", side_effect=fake_chat):
            correction.ensure_glossary(work, rows)
        self.assertEqual(len(prompts), 1)
        self.assertLessEqual(len(prompts[0]), 250)
        self.assertIn("第", prompts[0])

    def test_hybrid_rules_and_suspect_detection_are_explicit(self):
        fixed, edits = correction.apply_hybrid_rules("A  I 诊断，，", {})
        self.assertEqual(fixed, "AI 诊断，")
        self.assertTrue(edits)
        self.assertIn("near_glossary_term", correction.hybrid_suspect("阿尔茨海默症", ["阿尔茨海默病"]))

    def test_hybrid_only_sends_suspect_sentences_to_the_model(self):
        config._cfg["correction_mode"] = "hybrid"
        config._cfg["correction_domain"] = "general"
        work = self.path / "hybrid"
        work.mkdir()
        rows = [{"id": 0, "start": 0, "end": 1, "text": "普通课程内容。"},
                {"id": 1, "start": 1, "end": 2, "text": "阿尔茨海默症"}]
        (work / "body.jsonl").write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows),
                                         encoding="utf-8")
        calls = []
        def fake_fix(batch, previous, terms, topic, strategy=None, **kwargs):
            calls.append([row["id"] for row in batch])
            return [row["text"] for row in batch]
        with patch.object(correction, "ensure_glossary",
                          return_value={"topic": "医学", "terms": ["阿尔茨海默病"]}), \
                patch.object(correction, "fix_batch", side_effect=fake_fix):
            correction.main(work)
        self.assertEqual(calls, [[1]])
        output = [json.loads(line) for line in (work / "body_fixed.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["id"] for row in output], [0, 1])
        self.assertEqual([(row["start"], row["end"]) for row in output], [(0, 1), (1, 2)])

    def test_llm_workflow_benchmark_reuses_body_and_keeps_variants_isolated(self):
        work = self.path / "benchmark-input"
        work.mkdir()
        body = [{"id": i, "start": i, "end": i + 1, "text": f"第{i}句技术讨论内容。"} for i in range(2)]
        source = work / "body.jsonl"
        source.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in body) + "\n",
                          encoding="utf-8")
        output = self.path / "workflow-benchmark"
        command = [sys.executable, str(ROOT / "scripts" / "benchmark_llm_workflow.py"), str(source),
                   str(output), "--url", f"http://127.0.0.1:{self.server.server_port}/llm",
                   "--model", MODELS["llm"], "--expected-sha256", digest_file(source),
                   "--modes", "optimized", "--sizes", "1", "2"]
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + "\\n" + result.stderr)
        report = json.loads((output / "benchmark.json").read_text(encoding="utf-8"))
        self.assertEqual(len(report["results"]), 2)
        self.assertEqual(len({row["output_dir"] for row in report["results"]}), 2)
        for row in report["results"]:
            self.assertEqual(row["status"], "ok")
            self.assertTrue(row["sentence_integrity"])
            self.assertTrue(row["timestamps_complete"])
            self.assertEqual(row["model_identity"]["correction"]["model_id"], MODELS["llm"])
        self.assertFalse(any(kind == "asr" for _, kind, _ in self.server.calls))

    def test_token_measure_uses_usage_estimates_and_keeps_sentence_order(self):
        config._cfg["correction_mode"] = "standard"
        config._cfg["correction_batch_measure"] = "tokens"
        config._cfg["correction_batch_token_limit"] = 100
        work = self.path / "token-batches"
        work.mkdir()
        rows = [{"id": i, "text": f"第{i}条普通内容。"} for i in range(4)]
        (work / "body.jsonl").write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows),
                                         encoding="utf-8")
        batch_sizes = []
        def estimate(prompt, *args, **kwargs):
            count = len([line for line in prompt.splitlines() if "\t" in line and line.split("\t", 1)[0].isdigit()])
            return count * 100
        def fake_fix(batch, previous, terms, topic, strategy=None, **kwargs):
            batch_sizes.append(len(batch))
            return [row["text"] for row in batch]
        with patch.object(correction, "ensure_glossary", return_value={"topic": "测试", "terms": []}), \
                patch.object(correction, "estimated_input_tokens", side_effect=estimate), \
                patch.object(correction, "fix_batch", side_effect=fake_fix):
            correction.main(work)
        self.assertEqual(batch_sizes, [1, 1, 1, 1])
        output = [json.loads(line) for line in (work / "body_fixed.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["id"] for row in output], [0, 1, 2, 3])

    def test_character_measure_splits_at_full_prompt_boundary(self):
        config._cfg.update(correction_mode="standard", correction_batch_measure="characters",
                           correction_batch_char_limit=1, correction_batch_size=5)
        work = self.path / "character-batches"
        work.mkdir()
        rows = [{"id": i, "text": f"第{i}条普通内容。"} for i in range(3)]
        (work / "body.jsonl").write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows),
                                         encoding="utf-8")
        batch_sizes = []
        def fake_fix(batch, previous, terms, topic, strategy=None, **kwargs):
            batch_sizes.append(len(batch))
            return [row["text"] for row in batch]
        with patch.object(correction, "ensure_glossary", return_value={"topic": "测试", "terms": []}):
            with patch.object(correction, "fix_batch", side_effect=fake_fix):
                correction.main(work)
        self.assertEqual(batch_sizes, [1, 1, 1])
        self.assertTrue(any(event["kind"] == "correction_batch_measure_exceeded"
                            for event in self.events_read()))

    def test_checkpoint_identity_rejects_changed_correction_settings(self):
        config._cfg["correction_mode"] = "optimized"
        work = self.path / "checkpoint-identity"
        work.mkdir()
        row = {"id": 0, "start": 0, "end": 1, "text": "保持输入内容。"}
        (work / "body.jsonl").write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
        with patch.object(correction, "ensure_glossary", return_value={"topic": "测试", "terms": []}):
            with patch.object(correction, "fix_batch", return_value=[row["text"]]):
                correction.main(work)
                config._cfg["correction_batch_size"] += 1
                with self.assertRaisesRegex(ValueError, "checkpoint identity"):
                    correction.main(work)

    def test_conservative_rejection_preserves_sentence_and_writes_review_record(self):
        config._cfg["correction_mode"] = "optimized"
        work = self.path / "review"
        work.mkdir()
        original = {"id": 7, "start": 12.0, "end": 13.5, "text": "这是医学术语的原始识别。"}
        (work / "body.jsonl").write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
        with patch.object(correction, "ensure_glossary", return_value={"topic": "医学", "terms": []}), \
                patch.object(correction, "fix_batch", return_value=["完全不同且更长的改写正文和额外内容。"]):
            correction.main(work)
        fixed = json.loads((work / "body_fixed.jsonl").read_text(encoding="utf-8"))
        self.assertEqual((fixed["id"], fixed["start"], fixed["end"], fixed["text"]),
                         (7, 12.0, 13.5, original["text"]))
        review = json.loads((work / "correction_review.jsonl").read_text(encoding="utf-8"))
        self.assertEqual((review["id"], review["raw"], review["reason"]),
                         (7, original["text"], "edit_too_broad"))

    def test_optimized_correction_and_standard_fallback(self):
        config._cfg["correction_mode"] = "optimized"
        config._cfg["correction_output"] = "full"
        rows = self.run_correction("optimized", "", 3)
        self.assertEqual(rows[0]["text"], "这是第0句工程讨论内容。")
        self.server.mode = "bad_edits"
        rows = self.run_correction("optimized_fallback", "malformed_edits", 3)
        self.assertEqual(rows[0]["text"], "这是第0句技术讨论内容。")
        events = self.events_read()
        self.assertTrue(any(e["kind"] == "correction_incremental_batch" for e in events))
        self.assertTrue(any(e["kind"] == "correction_optimized_fallback" for e in events))

    def test_adaptive_batch_reduces_after_capacity_error(self):
        config._cfg["correction_batch_strategy"] = "adaptive"
        rows = self.run_correction("adaptive", "batch_http_error", 3)
        self.assertEqual(len(rows), 3)
        self.assertTrue(any(e["kind"] == "correction_batch_adapted" and e.get("next_size") == 1
                            for e in self.events_read()))

    def test_chapter_context_recovery_summarizes_fragments_without_child_titles(self):
        calls = []
        def fake_chat(prompt, system, validate, operation):
            calls.append(operation)
            if operation == "chapter_description" and "原始长内容" in prompt:
                raise chapters.ContextLimitError("long chapter")
            if operation == "chapter_fragment_summary":
                return "压缩后的章节内容摘要"
            return "主题标题", "最终导读"
        with patch.object(chapters, "chat", side_effect=fake_chat):
            self.assertEqual(chapters.describe("原始长内容" * 100), ("主题标题", "最终导读"))
        self.assertEqual(calls, ["chapter_description", "chapter_fragment_summary", "chapter_description"])

    def test_optional_chapter_summary_join_avoids_extra_merge_request(self):
        config._cfg["llm_chapter_join_summaries"] = True
        calls = []
        def fake_chat(prompt, system, validate, operation):
            calls.append(operation)
            if (operation == "chapter_description" and "原始长内容" in prompt
                    or operation == "chapter_fragment_summary" and len(prompt) > 500):
                raise chapters.ContextLimitError("long chapter")
            if operation == "chapter_fragment_summary":
                return "对应片段的事实摘要"
            return "主题标题", "最终导读"
        with patch.object(chapters, "chat", side_effect=fake_chat):
            self.assertEqual(chapters.describe("原始长内容" * 100), ("主题标题", "最终导读"))
        self.assertEqual(calls, ["chapter_description", "chapter_fragment_summary",
                                 "chapter_fragment_summary", "chapter_fragment_summary", "chapter_description"])

    def run_correction(self, name, mode, size):
        work = self.path / name
        work.mkdir()
        body = [{"id": i, "text": f"这是第{i}句技术讨论内容。", "start": i, "end": i+1} for i in range(3)]
        (work / "body.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in body), encoding="utf-8")
        config._cfg["correction_batch_size"] = size
        self.server.mode = mode
        correction.main(work)
        return [json.loads(x) for x in (work / "body_fixed.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_batch_single_and_fallback(self):
        self.assertEqual(len(self.run_correction("single", "string_ids", 1)), 3)
        self.assertEqual(len(self.run_correction("batch", "string_ids", 5)), 3)
        rows = self.run_correction("fallback", "bad_batch", 5)
        self.assertEqual([r["id"] for r in rows], [0, 1, 2])
        self.assertEqual(len(self.run_correction("http_fallback", "batch_http_error", 5)), 3)
        events = self.events_read()
        self.assertTrue(any(e["kind"] == "correction_fallback" for e in events))
        self.assertTrue(any(e["kind"] == "validation_error" for e in events))
        self.assertTrue(any(e["kind"] == "llm_usage" for e in events))

    def test_title_fallback_and_manual_files(self):
        self.server.mode = "bad_title"
        chapter = {"idx": 1, "title": "经过验证的章节", "summary": "章节导读"}
        self.assertEqual(make_title(chapter), chapter["title"])
        events = self.events_read()
        self.assertEqual(sum(e["kind"] == "validation_error" for e in events), 2)
        self.assertTrue(any(e["kind"] == "title_fallback" and e["reason"] for e in events))
        work, out = self.path / "work", self.path / "out"
        work.mkdir()
        write_json(work / "chapters.json", {"chapters": [dict(chapter, start=0, end=2, start_id=0, end_id=0)],
                                            "refine_notes": []})
        (work / "body_fixed.jsonl").write_text('{"id":0,"start":0,"end":2,"text":"字幕"}', encoding="utf-8")
        stem = "01_" + chapter["title"]
        folder = out / stem
        folder.mkdir(parents=True)
        for suffix, text in ((".srt", "edited subtitles"), ("_标题.txt", "edited title"), (".mp4", "existing video")):
            (folder / (stem + suffix)).write_text(text, encoding="utf-8")
        with patch("titles.make_title", side_effect=AssertionError("must preserve edited title")):
            step5_export.main("video.mp4", work, out)
        self.assertEqual((folder / (stem + ".srt")).read_text(encoding="utf-8"), "edited subtitles")
        self.assertEqual((folder / (stem + "_标题.txt")).read_text(encoding="utf-8"), "edited title")

    def test_targets_and_semantic_segmentation(self):
        self.assertEqual(run.resolve_target({}), [120, 210])
        self.assertEqual(run.resolve_target({"target": [60, 90]}), [60, 90])
        self.assertEqual(run.resolve_target({"target": [60, 90]}, 120, 210), [120, 210])
        self.assertIsNone(run.resolve_target({}, semantic_only=True))
        self.assertIsNone(run.resolve_target({"target": None}))
        with self.assertRaises(ValueError):
            run.resolve_target({}, 120, None)
        S = [{"id": i, "start": i*4, "end": min(392, (i+1)*4), "text": "这是完整的技术讨论句子。"}
             for i in range(98)]
        E = [[1.0, 0.0] if i < 46 else [0.0, 1.0] for i in range(len(S))]
        selected = segmenter.choose(S, {}, E, 392, target=[120, 210])
        edges = [0] + [S[k]["start"] for k, _, _ in selected] + [392]
        self.assertTrue(all(120 <= b-a <= 210 for a, b in zip(edges, edges[1:])), edges)
        self.assertIn(184, edges)
        self.assertEqual(segmenter.choose(S[:10], {}, E[:10], 40, target=None), [])

    def test_subtitles_and_alignment(self):
        text = "使用Codex和HyperFrames连接Claude Code进行AI开发。"
        lines = step5_export.split_text(text, 8)
        self.assertEqual("".join(lines).replace(" ", ""), text.replace(" ", ""))
        for term in ("Codex", "HyperFrames", "Claude", "Code", "AI"):
            self.assertTrue(any(term in line for line in lines), lines)
        spans = [{"start": 0, "end": 2, "text": "使用Codex。"}]
        words = [{"start": .1, "end": .8, "text": "使用"}, {"start": .9, "end": 1.8, "text": "Codex"}]
        self.assertTrue(subtitles.sentence_words(spans, words)[0])
        sentence = dict(spans[0], raw="使用Codex。", words=words)
        self.assertIsNotNone(subtitles.word_clock(sentence))
        self.assertIsNone(subtitles.word_clock(dict(sentence, text="使用Claude Code。")))
        corrected = dict(sentence, text="使用Codex！")
        self.assertIsNotNone(subtitles.word_clock(corrected))
        long = [{"start": 0, "end": 4, "text": text}, {"start": 3, "end": 6, "text": "后续内容。"}]
        cues = subtitles.subtitle_cues(long, 0, 5, 8)
        self.assertTrue(all(0 <= a < b <= 5000 for a, b, _ in cues))
        self.assertTrue(all(a[1] <= b[0] for a, b in zip(cues, cues[1:])))
        timed = subtitles.subtitle_cues([sentence], 0, 2, 2)
        self.assertEqual(timed[0][0], 100)

    def test_performance_units(self):
        p = performance({"timing": {"ttft_ms": 250, "prefill_tps": 80, "decode_tps": 12},
                         "x_gateway": {"provider": {"e2e_seconds": 2}}})
        self.assertEqual((p["ttft_seconds"], p["prefill_tokens_per_second"], p["decode_tokens_per_second"],
                          p["server_e2e_seconds"]), (.25, 80, 12, 2))
        self.assertIsNone(performance({"timing": {"e2e_seconds": 2}})["decode_tokens_per_second"])

    def test_verified_legacy_cache_import_and_invalidation(self):
        source, dest = self.path / "old", self.path / "new"
        work = source / "_中间文件"
        work.mkdir(parents=True)
        video = self.path / "video.bin"
        video.write_bytes(b"synthetic input")
        ident = run.identity(video, [120, 210])
        old = {"format": 1, "video_sha256": ident["video_sha256"], "inference": config.inference_identity(),
               "sources": cache_migration.LEGACY}
        write_json(work / "job_state.json", {"identity": old})
        with wave.open(str(work / "audio.wav"), "wb") as f:
            f.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            f.writeframes(b"\0\0" * 16000)
        write_json(work / "segments.json", [[0, 1]])
        (work / "sentences.jsonl").write_text('{"id":0,"start":0,"end":1,"text":"文本"}\n', encoding="utf-8")
        write_json(work / "asr_identity.json", digest_data({"video_sha256": ident["video_sha256"],
                   "asr": cache_migration.scoped(old["inference"], "asr"), "format": 1}))
        names = ("audio.wav", "segments.json", "sentences.jsonl")
        write_json(work / "stage_1.json", {"outputs": {n: digest_file(work / n) for n in names}})
        texts = ["文本"]
        settings = cache_migration.scoped(old["inference"], "embedding")
        write_json(work / "embeddings.json", {"identity": digest_data({"version": 2, "texts": texts, "settings": settings}),
                                               "emb": [[1, 2]]})
        write_json(work / "stage_4_plan.json", {"outputs": {"embeddings.json": digest_file(work / "embeddings.json")}})
        target = dest / "_中间文件"
        result = cache_migration.import_caches(source, target, ident)
        self.assertIn("复用", result["asr"])
        with patch("segmenter.FlashRTClient", side_effect=AssertionError("cache should hit")):
            self.assertEqual(segmenter.embed(texts, target / "embeddings.json"), [[1, 2]])
        self.assertNotEqual(digest_file(work / "embeddings.json"), digest_file(target / "embeddings.json"))
        (work / "sentences.jsonl").write_text("tampered", encoding="utf-8")
        result = cache_migration.import_caches(source, self.path / "other", ident)
        self.assertIn("哈希", result["asr"])
        config._cfg["embedding_bundle"] += "-changed"
        result = cache_migration.import_caches(source, self.path / "other2", run.identity(video, [120, 210]))
        self.assertIn("重新运行", result["embedding"])
        with self.assertRaises(ValueError):
            cache_migration.import_caches(source, self.path / "other3", dict(ident, video_sha256="wrong"))


if __name__ == "__main__":
    unittest.main()
