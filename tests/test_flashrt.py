"""Run with: python -m unittest discover -s tests -v."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "code"), str(ROOT / "tests")]
import config
import segmenter
from flashrt_client import FlashRTClient, FlashRTError, OutputLimitError, RequestError, ResponseError, ServiceUnavailable
import llm
from llm import ContextLimitError, chat, parse_json
from step1_asr import parse_transcript
from mock_flashrt import MODELS, start

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

class FlashRTTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = start()
        cls.temp = tempfile.TemporaryDirectory(prefix="autoslice-test-")
        cls.tmp = Path(cls.temp.name)
        base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.cfg = dict(config._cfg)
        for kind in MODELS:
            cls.cfg[kind + "_base_url"] = base + "/" + kind
            cls.cfg[kind + "_model"] = MODELS[kind]
            cls.cfg[kind + "_bundle"] = "mock-" + kind + "-v1"
        cls.cfg.update(request_timeout=3, http_retries=0, json_retries=1,
                       embedding_batch_size=2, embedding_batch_supported=True,
                       data_dir=str(cls.tmp / "data"), log_dir=str(cls.tmp / "logs"),
                       api_keys=["test-key"])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.temp.cleanup()

    def setUp(self):
        self.server.mode = ""
        self.server.offline.clear()
        self.server.calls.clear()

    def test_http_contracts_and_failures(self):
        client = FlashRTClient(self.cfg)
        for kind in MODELS:
            self.assertTrue(client.check(kind)["model_verified"])
        self.server.mode = "mismatch"
        with self.assertRaises(RequestError):
            client.check("llm")
        self.server.mode = "spec_only"
        self.assertTrue(client.check("asr")["model_verified"])
        self.server.mode = ""
        self.server.offline.add("embedding")
        with self.assertRaises(ServiceUnavailable):
            client.check("embedding")
        self.server.offline.clear()
        for mode in ("http_error", "bad_json", "empty", "nan", "dimension", "count", "duplicate"):
            self.server.mode = mode
            with self.subTest(mode=mode), self.assertRaises(FlashRTError):
                client.embeddings(["a", "b"])
        self.server.mode = "batch_limit"
        with self.assertRaises(RequestError):
            client.embeddings(["a", "b"])
        self.assertEqual(len(client.embeddings(["a"], single=True)), 1)
        self.server.mode = "timeout"
        short = FlashRTClient(dict(self.cfg, request_timeout=0.05))
        before = len(self.server.calls)
        with self.assertRaises(ServiceUnavailable):
            short.embeddings(["a"])
        self.assertEqual(len(self.server.calls) - before, 1)
        self.server.mode = "rate_limit_once"
        retry = FlashRTClient(dict(self.cfg, http_retries=1))
        self.assertEqual(len(retry.embeddings(["a"])), 1)

    def test_json_and_cache(self):
        with patch.dict(config._cfg, self.cfg, clear=True):
            self.server.mode = "invalid_chat_json_once"
            self.assertIsInstance(chat("test"), dict)
            self.assertEqual(parse_json("<think>hidden</think>\n\x60\x60\x60json\n{\"ok\":true}\n\x60\x60\x60"), {"ok": True})
            with self.assertRaises(ResponseError):
                parse_json("prefix {\"ok\":true}")
            cache = self.tmp / "vectors.json"
            first = segmenter.embed(["a", "bb"], cache)
            n = len(self.server.calls)
            self.assertEqual(first, segmenter.embed(["a", "bb"], cache))
            self.assertEqual(n, len(self.server.calls))
            config._cfg["embedding_bundle"] += "-changed"
            segmenter.embed(["a", "bb"], cache)
            self.assertGreater(len(self.server.calls), n)
            config._cfg["embedding_batch_supported"] = False
            self.server.mode = "batch_limit"
            self.assertEqual(len(segmenter.embed(["a", "bb"], cache)), 2)
            with self.assertRaises(ValueError):
                segmenter.embed([""], cache)

    def test_truncated_chat_is_a_context_failure(self):
        client = FlashRTClient(self.cfg)
        response = {"choices": [{"finish_reason": "length", "message": {"content": "{\\\"ok\\\":"}}]}
        with patch.object(client, "_post", return_value=response):
            with self.assertRaises(OutputLimitError):
                client.chat([{"role": "user", "content": "prompt"}], True)
        with patch.dict(config._cfg, self.cfg, clear=True):
            with patch.object(llm.FlashRTClient, "chat", side_effect=OutputLimitError("truncated")):
                with self.assertRaises(ContextLimitError):
                    llm.chat("prompt")

    def test_asr_timestamps_and_invalid_upload(self):
        parsed = parse_transcript({"text": "第一句。第二句。", "words": [
            {"word": "第一句", "start": 0.1, "end": 0.8},
            {"word": "第二句", "start": 1.0, "end": 1.8}]}, 2.0)
        self.assertEqual([(s["start"], s["end"]) for s in parsed["segments"]], [(0.1, 0.8), (1.0, 1.8)])
        with self.assertRaises(ResponseError):
            parse_transcript({"text": "x", "segments": [{"text": "x", "start": 3, "end": 4}]}, 2)
        with self.assertRaises(ResponseError):
            parse_transcript({"text": ""}, 2)
        with self.assertRaises(ResponseError):
            parse_transcript({"text": "第一句。第二句。", "words": [
                {"word": "第一句", "start": 0.1, "end": 0.8}, {"word": "missing", "start": 1, "end": 1.8}]}, 2)
        with self.assertRaises(ResponseError):
            parse_transcript({"text": "xy", "segments": [{"text": "x", "start": 0, "end": 1}]}, 2)
        bad = self.tmp / "invalid.wav"
        bad.write_bytes(b"not audio")
        with self.assertRaises(RequestError):
            FlashRTClient(self.cfg).transcribe(bad)

    def fixture(self, name):
        folder = self.tmp / name
        folder.mkdir()
        video = folder / "sample.mp4"
        command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10",
                   "-f", "lavfi", "-i", "sine=frequency=600:sample_rate=16000", "-t", "3.2",
                   "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(video)]
        subprocess.run(command, check=True, capture_output=True, timeout=60)
        cfg = folder / "config.json"
        cfg.write_text(json.dumps(dict(self.cfg, port=free_port()), ensure_ascii=False), encoding="utf-8")
        env = dict(os.environ, FLASHRT_CONFIG=str(cfg), PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1",
                   SMARTSLICE_TMP=str(folder))
        return folder, video, cfg, env

    def run_cli(self, video, out, env, *args, success=True):
        p = subprocess.run([sys.executable, str(ROOT / "code" / "run.py"), str(video), str(out), *args],
                           env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        if success:
            self.assertEqual(p.returncode, 0, p.stdout + "\n" + p.stderr)
        else:
            self.assertNotEqual(p.returncode, 0, p.stdout)
        return p

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_silent_audio_exports_without_llm_or_embedding(self):
        folder, video, _, env = self.fixture("silent_pipeline")
        audio = folder / "silent.wav"
        with wave.open(str(audio), "wb") as f:
            f.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            f.writeframes(b"\0\0" * 32000)
        self.server.offline = {"llm", "embedding"}
        out = folder / "silent_out"
        self.run_cli(audio, out, env)
        result = json.loads((out / "timestamps.json").read_text(encoding="utf-8"))
        self.assertEqual(result["chapters"][0]["start_seconds"], 0)
        self.assertEqual(result["chapters"][0]["end_seconds"], 2)
        self.assertTrue(result["chapters"][0]["warnings"])
        self.assertEqual((out / "subtitles.srt").read_text(encoding="utf-8"), "")
        self.run_cli(audio, out, env)

    @unittest.skipUnless(os.name != "nt" and shutil.which("ffmpeg") and shutil.which("ffprobe"), "Linux/FFmpeg required")
    def test_sigkill_stage_resume_records_unknown_duration(self):
        folder, video, _, env = self.fixture("kill_resume")
        out = folder / "out"
        self.server.mode = "slow"
        proc = subprocess.Popen([sys.executable, str(ROOT / "code" / "run.py"), str(video), str(out), "--stop-after", "1"],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            deadline = time.monotonic() + 60
            while not any(c == ("POST", "asr", "/v1/audio/transcriptions") for c in self.server.calls):
                if proc.poll() is not None or time.monotonic() > deadline:
                    self.fail("Job did not reach ASR before interruption")
                time.sleep(0.1)
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=15)
            self.server.mode = ""
        self.run_cli(video, out, env, "--stop-after", "1")
        work = out / "_中间文件"
        state = json.loads((work / "job_state.json").read_text(encoding="utf-8"))
        interrupted = [row for row in state["stage_runs"] if row["status"] == "interrupted"]
        self.assertEqual(len(interrupted), 1)
        self.assertIsNone(interrupted[0]["seconds"])
        self.assertTrue((work / "stage_1.json").is_file())
        metrics = json.loads((out / "task_metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(metrics["interrupted_runs"], 1)
        self.assertEqual(metrics["resume_count"], 1)
        self.assertEqual(metrics["status"], "paused")
        self.assertGreater(metrics["asr"]["new_audio_seconds"], 0)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_audio_timestamp_pipeline_and_resume(self):
        folder, video, _, env = self.fixture("audio_pipeline")
        audio = folder / "original.flac"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vn", str(audio)], check=True)
        env["FLASHRT_CORRECTION_MODE"] = "off"
        self.server.offline = {"llm"}
        out = folder / "audio_out"
        self.run_cli(audio, out, env)
        for filename in ("timestamps.json", "timestamps.csv", "subtitles.srt", "transcript.txt", "review_report.md", "task_metrics.json"):
            self.assertTrue((out / filename).is_file(), filename)
        result = json.loads((out / "timestamps.json").read_text(encoding="utf-8"))
        self.assertEqual(result["source"]["name"], "original.flac")
        self.assertEqual(result["chapters"][0]["start_seconds"], 0)
        self.assertFalse(list(out.rglob("*.mp4")))
        state = json.loads((out / "_中间文件" / "job_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "done")
        calls = len(self.server.calls)
        self.run_cli(audio, out, env)
        self.assertEqual(len(self.server.calls), calls)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_pipeline_phases_resume_and_identity(self):
        folder, video, _, env = self.fixture("pipeline")
        out = folder / "out"
        self.server.mode = "http_error"
        self.run_cli(video, out, env, "--stop-after", "1", success=False)
        self.server.mode = ""
        self.server.offline = {"llm", "embedding"}
        self.run_cli(video, out, env, "--stop-after", "1")
        work = out / "_中间文件"
        sentences = [json.loads(x) for x in (work / "sentences.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(sentences), 2)
        self.assertLess(sentences[0]["end"], sentences[1]["start"])
        self.server.offline = {"asr", "llm", "embedding"}
        before = len(self.server.calls)
        imported_out = folder / "import-only"
        self.run_cli(video, imported_out, env, "--reuse-from", str(out), "--import-only")
        self.assertEqual(len(self.server.calls), before)
        imported_work = imported_out / "_中间文件"
        report = json.loads((imported_work / "cache_import.json").read_text(encoding="utf-8"))
        self.assertIn("复用", report["results"]["asr"])
        self.assertEqual(json.loads((imported_work / "job_state.json").read_text(encoding="utf-8"))["status"], "paused")
        self.run_cli(video, imported_out, env, "--from-stage", "2", "--stop-after", "2")
        self.server.offline = {"asr", "embedding"}
        self.run_cli(video, out, env, "--from-stage", "2", "--stop-after", "3")
        self.server.offline = {"asr", "llm"}
        self.run_cli(video, out, env, "--from-stage", "4", "--stop-after", "4", "--chapter-phase", "plan")
        self.assertTrue((work / "chapter_plan.json").exists())
        self.assertFalse((work / "chapters.json").exists())
        self.server.offline = {"asr", "embedding"}
        self.run_cli(video, out, env, "--from-stage", "4", "--stop-after", "4", "--chapter-phase", "describe")
        self.run_cli(video, out, env, "--from-stage", "5")
        chapters = json.loads((work / "chapters.json").read_text(encoding="utf-8"))["chapters"]
        self.assertEqual(chapters[0]["start"], 0)
        self.assertGreater(chapters[-1]["end"], 3)
        self.assertEqual(len(list(out.glob("*/*.mp4"))), len(chapters))
        self.assertTrue(list(out.glob("*/*.srt")))
        metrics = json.loads((out / "task_metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(metrics["status"], "done")
        self.assertTrue(metrics["resumed"])
        self.assertEqual(metrics["llm"]["ttft_seconds"], .25)
        self.assertEqual(metrics["llm"]["decode_tokens_per_second"], 12)
        self.run_cli(video, out, env)
        changed = folder / "changed.mp4"
        changed.write_bytes(video.read_bytes() + b"changed")
        self.run_cli(changed, out, env, success=False)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_service_upload_and_queue(self):
        folder, video, cfg, env = self.fixture("service")
        port = json.loads(cfg.read_text(encoding="utf-8"))["port"]
        base = f"http://127.0.0.1:{port}"
        def request(path, data=None, auth=True, content_type=None, method=None):
            headers = {"Authorization": "Bearer test-key"} if auth else {}
            if content_type:
                headers["Content-Type"] = content_type
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())
        log = (folder / "service.log").open("w", encoding="utf-8")
        proc = subprocess.Popen([sys.executable, str(ROOT / "code" / "service.py")], env=env, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    self.assertTrue(request("/healthz", auth=False)["ok"])
                    break
                except (OSError, urllib.error.URLError):
                    if proc.poll() is not None or time.monotonic() > deadline:
                        self.fail("Service did not start")
                    time.sleep(0.2)
            with self.assertRaises(urllib.error.HTTPError) as err:
                request("/v1/jobs", auth=False)
            self.assertEqual(err.exception.code, 401)
            err.exception.close()
            boundary = "test-upload-boundary"
            body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"sample.mp4\"\r\n"
                    "Content-Type: video/mp4\r\n\r\n").encode() + video.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
            job = request("/v1/jobs", body, content_type="multipart/form-data; boundary=" + boundary)
            jid = job["id"]
            deadline = time.monotonic() + 180
            while True:
                state = request("/v1/jobs/" + jid)
                if state["status"] in ("done", "failed", "cancelled"):
                    break
                if time.monotonic() > deadline:
                    self.fail("Job timed out")
                time.sleep(0.5)
            self.assertEqual(state["status"], "done", str(state) + "\n" + str(request("/v1/jobs/" + jid + "/log")))
            self.assertTrue(request("/v1/jobs/" + jid + "/chapters")["ready"])
            self.assertTrue(request("/v1/jobs/" + jid + "/log")["lines"])
            self.server.calls.clear()
            self.server.mode = "slow"
            self.server.video_bytes = video.read_bytes()
            url = f"http://127.0.0.1:{self.server.server_port}/asr/video?token=private-test"
            form = urllib.parse.urlencode({"video_url": url}).encode()
            second_job = request("/v1/jobs", form, content_type="application/x-www-form-urlencoded")
            self.assertNotIn("private-test", second_job["name"])
            second = second_job["id"]
            deadline = time.monotonic() + 60
            while not any(c == ("POST", "asr", "/v1/audio/transcriptions") for c in self.server.calls[-3:]):
                if time.monotonic() > deadline:
                    self.fail("Second job did not reach ASR")
                time.sleep(0.1)
            self.assertEqual(request("/v1/jobs/" + second + "/cancel", b"")["status"], "cancelled")
            self.server.mode = ""
            deadline = time.monotonic() + 60
            while True:
                try:
                    request("/v1/jobs/" + second + "/resume", b"")
                    break
                except urllib.error.HTTPError as exc:
                    exc.close()
                    if exc.code != 409 or time.monotonic() > deadline:
                        raise
                    time.sleep(0.2)
            deadline = time.monotonic() + 180
            while True:
                state = request("/v1/jobs/" + second)
                if state["status"] in ("done", "failed", "cancelled"):
                    break
                if time.monotonic() > deadline:
                    self.fail("Resumed job timed out")
                time.sleep(0.5)
            self.assertEqual(state["status"], "done", str(state))
            self.assertEqual(request("/v1/jobs/" + second, method="DELETE")["deleted"], second)
            audio = folder / "source-name.flac"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vn", str(audio)], check=True)
            audio_body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"source-name.flac\"\r\n"
                          "Content-Type: audio/flac\r\n\r\n").encode() + audio.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
            third = request("/v1/jobs", audio_body, content_type="multipart/form-data; boundary=" + boundary)["id"]
            deadline = time.monotonic() + 180
            while True:
                state = request("/v1/jobs/" + third)
                if state["status"] in ("done", "failed", "cancelled"):
                    break
                if time.monotonic() > deadline:
                    self.fail("Audio job timed out")
                time.sleep(0.5)
            self.assertEqual(state["status"], "done", str(state) + str(request("/v1/jobs/" + third + "/log")))
            listing = request("/v1/jobs/" + third + "/chapters")
            self.assertTrue(listing["timestamps_only"])
            self.assertTrue(listing["chapters"])
            self.assertIn("timestamps.json", listing["files"])
            self.assertEqual(state["params"]["source_name"], "source-name.flac")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            log.close()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_vertical_render(self):
        folder, video, _, env = self.fixture("vertical")
        clips = folder / "clips"
        clips.mkdir()
        clip = clips / "01_test.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-t", "0.5", "-c", "copy", str(clip)],
                       check=True, capture_output=True, timeout=30)
        (clips / "01_test_标题.txt").write_text("测试标题", encoding="utf-8")
        (clips / "01_test.srt").write_text("1\n00:00:00,000 --> 00:00:00,400\n测试字幕\n", encoding="utf-8")
        p = subprocess.run([sys.executable, str(ROOT / "code" / "step6_vertical.py"), str(clips)], env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        out = clips / "01_test_竖屏.mp4"
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=width,height", "-of", "json", str(out)], check=True, capture_output=True, text=True)
        stream = json.loads(probe.stdout)["streams"][0]
        self.assertEqual((stream["width"], stream["height"]), (1080, 1920))

if __name__ == "__main__":
    unittest.main()
