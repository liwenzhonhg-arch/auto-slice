import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from benchmark_llm import ResourceSampler


class MockLLM(BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        type(self).requests.append(request)
        if request.get("stream"):
            chunks = [
                {"choices": [{"delta": {"role": "assistant"}}]},
                {"choices": [{"delta": {"content": ""}}]},
                {"choices": [{"delta": {"content": "测"}}]},
                {"choices": [{"delta": {"content": "试"}}]},
                {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 2},
                 "timing": {"prefill_tps": 13.5, "decode_tps": 2.1, "native_call_count": 4}},
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for item in chunks:
                self.wfile.write(("data: " + json.dumps(item, ensure_ascii=False) + "\n\n").encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            return
        body = {"model": request["model"], "choices": [{"message": {"content": "測試輸出"}}],
                "usage": {"prompt_tokens": 18, "completion_tokens": 3},
                "timing": {"ttft_ms": 120, "prefill_tps": 8.5, "decode_tps": 2.4,
                           "native_call_count": 5}}
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class LLMBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        MockLLM.requests.clear()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), MockLLM)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def run_tool(self, args):
        return subprocess.run([sys.executable, str(ROOT / "scripts/benchmark_llm.py"), *args],
                              cwd=ROOT, capture_output=True, text=True, encoding="utf-8")

    def test_resource_sampler_sums_resident_model_rss(self):
        class Client:
            def request(self, *_args, **_kwargs):
                return {"resident_processes": [
                    {"usage": {"rss_bytes": 100}}, {"usage": {"rss_bytes": 80}}],
                    "system_memory": {"mem_available_bytes": 500}}
        sampler = ResourceSampler(Client())
        report = sampler.close()
        self.assertEqual(report["peak_resident_rss_bytes"], 180)
        self.assertEqual(report["peak_resident_model_count"], 2)
        self.assertEqual(report["minimum_mem_available_bytes"], 500)

    def test_non_stream_records_exact_usage_and_omits_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "report.json"
            result = self.run_tool(["--url", self.url, "--model", "mock-qwen", "--prompt", "private sample",
                                    "--repeat", "2", "--warmup", "0", "--output", str(out)])
            self.assertEqual(result.returncode, 0, result.stderr)
            report_text = out.read_text(encoding="utf-8")
            report = json.loads(report_text)
            self.assertEqual(report["summary"]["input_tokens"], 36)
            self.assertEqual(report["summary"]["output_tokens"], 6)
            self.assertEqual(report["calls"][0]["native_call_count"], 5)
            self.assertNotIn("private sample", report_text)
            self.assertFalse(report["calls"][0]["raw_response"])
            self.assertEqual(MockLLM.requests[-1]["stream"], False)

    def test_stream_records_client_ttft_and_exact_usage(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "stream.json"
            result = self.run_tool(["--url", self.url, "--model", "mock-qwen", "--prompt", "stream sample",
                                    "--repeat", "1", "--warmup", "0", "--stream", "--output", str(out)])
            self.assertEqual(result.returncode, 0, result.stderr)
            call = json.loads(out.read_text(encoding="utf-8"))["calls"][0]
            self.assertGreater(call["ttft_seconds"], 0)
            self.assertEqual(call["input_tokens"], 12)
            self.assertEqual(call["output_tokens"], 2)
            self.assertEqual(call["prefill_tokens_per_second"], 13.5)
            self.assertEqual(call["decode_tokens_per_second"], 2.1)
            self.assertEqual(call["native_call_count"], 4)
            self.assertEqual(call["retry_count"], 0)
            self.assertTrue(call["stream_done_seen"])
        self.assertEqual(MockLLM.requests[-1]["stream"], True)
        self.assertEqual(MockLLM.requests[-1]["stream_options"], {"include_usage": True})

    def test_stream_without_done_is_failed_and_usage_is_unavailable(self):
        class BrokenStream(MockLLM):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n')
                self.wfile.flush()

        server = ThreadingHTTPServer(("127.0.0.1", 0), BrokenStream)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                out = Path(temp) / "broken.json"
                result = self.run_tool(["--url", f"http://127.0.0.1:{server.server_port}", "--model", "mock",
                                        "--prompt", "partial", "--repeat", "1", "--warmup", "0",
                                        "--stream", "--output", str(out)])
                self.assertEqual(result.returncode, 1)
                call = json.loads(out.read_text(encoding="utf-8"))["calls"][0]
                self.assertEqual(call["status"], "failed")
                self.assertFalse(call["stream_done_seen"])
                self.assertIsNone(call["input_tokens"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
