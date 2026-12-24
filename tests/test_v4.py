"""Linux integration tests using exclusive, simulated model processes."""
import hashlib
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from v4_runtime.client import ManagerClient, ManagerClientError
from v4_runtime.processes import fingerprint, same_process

TOKEN = "test-token-" + "a" * 48


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(fn, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = fn()
            if result:
                return result
        except (OSError, RuntimeError, ValueError):
            pass
        time.sleep(.05)
    raise AssertionError("Timed out waiting for condition")


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() != 0, "Linux ordinary user required")
class V4Integration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="autoslice-v4-test-")
        self.root = Path(self.temp.name)
        self.events = self.root / "events.jsonl"
        self.token = self.root / "token"
        self.token.write_text(TOKEN, encoding="utf-8")
        self.token.chmod(0o600)
        ports = []
        while len(ports) < 4:
            port = free_port()
            if port not in ports:
                ports.append(port)
        self.port = ports[0]
        self.ports = dict(zip(("asr", "llm", "embedding"), ports[1:]))
        self.url = f"http://127.0.0.1:{self.port}"
        self.cfg = self.root / "manager.json"
        weights = {}
        for role in self.ports:
            path = self.root / (role + ".weights")
            path.write_bytes((role + " weights").encode())
            weights[role] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        self.config = {
            "listen_host": "127.0.0.1", "listen_port": self.port, "token_file": str(self.token),
            "state_dir": str(self.root / "state"), "startup_timeout": 4, "stop_timeout": .5,
            "kill_timeout": 1, "request_timeout": 8, "drain_seconds": .1, "lease_seconds": 5,
            "external_process_names": ["flashcli"],
            "models": {r: {"base_url": f"http://127.0.0.1:{self.ports[r]}", "model_id": "mock-" + r,
                "revision": "test-revision-" + r, "weights": [weights[r]],
                "argv": [sys.executable, str(ROOT / "tests" / "fake_model.py"),
                "--role", r, "--port", str(self.ports[r]), "--events", str(self.events),
                "--lock", str(self.root / "resource.lock"), "--weights", weights[r]["path"]]} for r in self.ports}}
        self.proc = None
        self.log = (self.root / "manager.log").open("w+")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("FLASHRT_", "AUTOSLICE_", "SMARTSLICE_"))}
        self.env.update(AUTOSLICE_MANAGER_TOKEN=TOKEN, PYTHONDONTWRITEBYTECODE="1",
                        FLASHRT_DATA_DIR=str(self.root / "data"), FLASHRT_LOG_DIR=str(self.root / "logs"))
        self.start_manager()

    def start_manager(self):
        self.cfg.write_text(json.dumps(self.config), encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "host" / "model_manager.py"),
            "--config", str(self.cfg)], env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        self.client = ManagerClient(self.url, token=TOKEN)

        def ready():
            if self.proc.poll() is not None:
                raise AssertionError("Manager process exited")
            return self.client.request("/v1/status")

        try:
            wait_for(ready)
        except AssertionError:
            self.log.flush()
            self.log.seek(0)
            self.fail("Manager failed: " + self.log.read())

    def stop_manager(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None

    def tearDown(self):
        self.stop_manager()
        self.log.close()
        self.temp.cleanup()

    def rows(self):
        if not self.events.exists():
            return []
        return [json.loads(line) for line in self.events.read_text().splitlines() if line]

    def assert_exclusive(self):
        active = set()
        for row in self.rows():
            if row["kind"] == "start":
                self.assertFalse(active, row)
                active.add(row["pid"])
            elif row["kind"] == "stop":
                active.discard(row["pid"])
            elif row["kind"] == "overlap":
                self.fail("Model resources overlapped")
        self.assertFalse(active)

    def test_lease_auth_singleton_and_external_listener(self):
        with self.assertRaises(ManagerClientError) as e:
            ManagerClient(self.url, token="x" * 40).request("/v1/status")
        self.assertEqual(e.exception.status, 401)
        other = ManagerClient(self.url, token=TOKEN)
        self.client.acquire()
        with self.assertRaises(ManagerClientError) as e:
            other.request("/v1/lease/acquire", "POST")
        self.assertEqual(e.exception.status, 409)
        second = subprocess.run([sys.executable, str(ROOT / "host" / "model_manager.py"),
            "--config", str(self.cfg)], env=self.env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(second.returncode, 0)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", self.ports["asr"]))
            sock.listen()
            self.assertIn("asr", self.client.request("/v1/status")["external_listeners"])
            with self.assertRaises(ManagerClientError) as e:
                self.client.activate("asr", "a" * 20, 8)
            self.assertEqual(e.exception.status, 409)
            self.assertEqual(sock.getsockname()[1], self.ports["asr"])
        self.client.release()
        self.assertFalse(self.rows())

    def test_switch_waits_for_inflight_request(self):
        self.stop_manager()
        self.config["models"]["llm"]["argv"] += ["--delay", "1.0"]
        self.start_manager()
        self.client.acquire()
        self.client.activate("llm", "a" * 20, 8)
        req = urllib.request.Request(self.url + "/llm/v1/chat/completions",
            data=json.dumps({"model": "mock-llm", "messages": [{"role": "user", "content": "测试"}]}).encode(),
            headers={"Authorization": "Bearer " + self.client.credential("a" * 20),
                     "Content-Type": "application/json"})
        errors = []
        def inference():
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    r.read()
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=inference)
        thread.start()
        wait_for(lambda: any(r["kind"] == "request_start" for r in self.rows()))
        switch = threading.Thread(target=lambda: self.client.activate("embedding", "b" * 20, 8))
        switch.start()
        time.sleep(.2)
        self.assertFalse(any(r["kind"] == "start" and r["role"] == "embedding" for r in self.rows()))
        thread.join(10)
        switch.join(10)
        self.assertFalse(errors)
        result = self.client.release()
        self.assertEqual(result["loads"], 2)
        self.assertEqual(result["resident_hits"], 0)
        self.assertEqual(result["switches"], 1)
        self.assertGreater(result["inference_seconds"], .9)
        self.assertEqual(result["by_task"]["a" * 20]["output_tokens"], 10)
        self.assert_exclusive()

    def test_sse_relay_forwards_content_before_upstream_finishes_and_keeps_status_live(self):
        self.stop_manager()
        self.config["models"]["llm"]["argv"] += ["--stream-delay", ".2"]
        self.start_manager()
        self.client.acquire()
        task = "c" * 20
        self.client.activate("llm", task, 8)
        req = urllib.request.Request(self.url + "/llm/v1/chat/completions",
            data=json.dumps({"model": "mock-llm", "messages": [{"role": "user", "content": "stream test"}],
                             "stream": True}).encode(),
            headers={"Authorization": "Bearer " + self.client.credential(task),
                     "Content-Type": "application/json", "Accept": "text/event-stream"})
        started = time.monotonic()
        first_content_at = None
        with urllib.request.urlopen(req, timeout=8) as response:
            self.assertTrue(response.headers.get("Content-Type", "").startswith("text/event-stream"))
            while True:
                line = response.readline()
                self.assertTrue(line, "stream ended before first content")
                if not line.startswith(b"data:"):
                    continue
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    self.fail("upstream finished before forwarding its first content token")
                event = json.loads(payload)
                choices = event.get("choices", [])
                content = choices[0].get("delta", {}).get("content") if choices else None
                if content:
                    first_content_at = time.monotonic()
                    break
            self.assertGreater(first_content_at - started, .25)
            self.assertLess(first_content_at - started, 1.5)
            self.assertFalse(any(row["kind"] == "request_end" for row in self.rows()))
            status_started = time.monotonic()
            self.assertTrue(self.client.request("/v1/status")["model_process"]["running"])
            self.assertIn("system_memory", self.client.request("/v1/resources"))
            self.assertLess(time.monotonic() - status_started, .5)
            tail = response.read()
            self.assertIn(b"[DONE]", tail)
        self.assertTrue(any(row["kind"] == "request_end" for row in self.rows()))
        result = self.client.release()
        self.assertEqual(result["input_tokens"], 22)
        self.assertEqual(result["output_tokens"], 2)
        manager_events = [json.loads(line) for line in (self.root / "state" / "events.jsonl").read_text().splitlines()]
        inference = [row for row in manager_events if row.get("kind") == "inference"][-1]
        self.assertGreater(inference["stream_ttft_seconds"], .25)
        self.assertEqual(inference["server_metrics"]["timing"]["native_call_count"], 4)
        self.assert_exclusive()

    def test_sse_timeout_closes_partial_stream_and_reclaims_uncertain_model(self):
        self.stop_manager()
        self.config.update(request_timeout=.4, drain_seconds=.1)
        self.config["models"]["llm"]["argv"] += ["--stream-delay", "2"]
        self.start_manager()
        self.client.acquire()
        task = "d" * 20
        self.client.activate("llm", task, 8)
        req = urllib.request.Request(self.url + "/llm/v1/chat/completions",
            data=json.dumps({"model": "mock-llm", "messages": [{"role": "user", "content": "timeout"}],
                             "stream": True}).encode(),
            headers={"Authorization": "Bearer " + self.client.credential(task),
                     "Content-Type": "application/json", "Accept": "text/event-stream"})
        with urllib.request.urlopen(req, timeout=8) as response:
            self.assertTrue(response.readline().startswith(b"data:"))
            tail = response.read()
            self.assertNotIn(b"[DONE]", tail)
        wait_for(lambda: self.client.request("/v1/status")["model_process"]["running"] is False)
        events = [json.loads(line) for line in (self.root / "state" / "events.jsonl").read_text().splitlines()]
        self.assertTrue(any(row.get("kind") == "upstream_error" and row.get("reason") == "TimeoutError"
                            for row in events))
        self.client.release()
        self.assert_exclusive()

    def test_sse_client_disconnect_is_logged_without_stopping_the_model(self):
        self.stop_manager()
        self.config["models"]["llm"]["argv"] += ["--stream-delay", ".25"]
        self.start_manager()
        self.client.acquire()
        task = "e" * 20
        self.client.activate("llm", task, 8)
        req = urllib.request.Request(self.url + "/llm/v1/chat/completions",
            data=json.dumps({"model": "mock-llm", "messages": [{"role": "user", "content": "disconnect"}],
                             "stream": True}).encode(),
            headers={"Authorization": "Bearer " + self.client.credential(task),
                     "Content-Type": "application/json", "Accept": "text/event-stream"})
        response = urllib.request.urlopen(req, timeout=8)
        self.assertTrue(response.readline().startswith(b"data:"))
        response.fp.raw._sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        response.close()
        wait_for(lambda: any(json.loads(line).get("outcome") == "client_disconnected"
                             for line in (self.root / "state" / "events.jsonl").read_text().splitlines()), seconds=5)
        self.assertTrue(self.client.request("/v1/status")["model_process"]["running"])
        self.client.release()
        self.assert_exclusive()

    def test_resident_llm_and_embedding_are_reused_and_released(self):
        self.stop_manager()
        self.config.update(resident_mode="resident", max_resident_models=2, memory_reserve_bytes=0)
        for role in ("llm", "embedding"):
            self.config["models"][role]["resident_peak_bytes"] = 1
            self.config["models"][role]["argv"].append("--allow-resident")
        self.start_manager()
        self.client.acquire()
        llm_task, plan_task = "a" * 20, "b" * 20
        self.client.bind(llm_task, self.client.validate())
        self.client.bind(plan_task, self.client.validate())
        self.client.activate("llm", llm_task, 8)
        self.client.activate("embedding", plan_task, 8)
        status = self.client.request("/v1/status")
        self.assertEqual(status["resident_mode"], "resident")
        self.assertEqual({row["role"] for row in status["resident_processes"]}, {"llm", "embedding"})
        before = len([row for row in self.rows() if row["kind"] == "start"])
        self.client.activate("llm", llm_task, 8)
        self.assertEqual(len([row for row in self.rows() if row["kind"] == "start"]), before)
        result = self.client.release()
        self.assertEqual(result["loads"], 2)
        self.assertFalse([row for row in self.rows() if row["kind"] == "overlap"])
        self.assertEqual(len([row for row in self.rows() if row["kind"] == "start"]),
                         len([row for row in self.rows() if row["kind"] == "stop"]))

    def test_resident_mode_refuses_single_model_below_reserved_memory(self):
        self.stop_manager()
        self.config.update(resident_mode="resident", max_resident_models=2,
                           memory_reserve_bytes=10**15)
        for role in ("llm", "embedding"):
            self.config["models"][role]["resident_peak_bytes"] = 1
        self.start_manager()
        self.client.acquire()
        self.client.bind("a" * 20, self.client.validate())
        with self.assertRaises(ManagerClientError) as error:
            self.client.activate("llm", "a" * 20, 8)
        self.assertEqual(error.exception.status, 503)
        status = self.client.request("/v1/status")
        self.assertEqual(status["resident_processes"], [])
        result = self.client.release()
        self.assertEqual(result["resident_fallbacks"], 1)
        events = [json.loads(line) for line in (self.root / "state" / "events.jsonl").read_text().splitlines()]
        self.assertTrue(any(row["kind"] == "resident_rejected" for row in events))
        self.assertFalse([row for row in self.rows() if row["kind"] == "start"])

    def test_manager_restart_recovers_all_resident_process_groups(self):
        self.stop_manager()
        self.config.update(resident_mode="resident", max_resident_models=2, memory_reserve_bytes=0)
        for role in ("llm", "embedding"):
            self.config["models"][role]["resident_peak_bytes"] = 1
            self.config["models"][role]["argv"].append("--allow-resident")
        self.start_manager()
        self.client.acquire()
        self.client.bind("a" * 20, self.client.validate())
        self.client.bind("b" * 20, self.client.validate())
        self.client.activate("llm", "a" * 20, 8)
        self.client.activate("embedding", "b" * 20, 8)
        pids = {row["pid"] for row in self.client.request("/v1/status")["resident_processes"]}
        self.proc.kill()
        self.proc.wait(timeout=5)
        self.proc = None
        self.start_manager()
        stopped = {row["pid"] for row in self.rows() if row["kind"] == "stop"}
        self.assertTrue(pids <= stopped, (pids, stopped))
        self.assertEqual(self.client.request("/v1/status")["resident_processes"], [])

    def test_switch_failure_and_recovery(self):
        self.stop_manager()
        self.config["models"]["llm"]["argv"].append("--fail-start")
        self.start_manager()
        self.client.acquire()
        self.client.activate("asr", "a" * 20, 8)
        with self.assertRaises(ManagerClientError) as e:
            self.client.activate("llm", "a" * 20, 8)
        self.assertEqual(e.exception.status, 503)
        self.assertIsNone(self.client.request("/v1/status")["role"])
        self.client.activate("embedding", "b" * 20, 8)
        self.client.release()
        self.assert_exclusive()

    def test_launch_configuration_changes_identity(self):
        before = self.client.request("/v1/status")["models"]["asr"]
        self.stop_manager()
        self.config["models"]["asr"]["argv"] += ["--delay", "1"]
        self.start_manager()
        after = self.client.request("/v1/status")["models"]["asr"]
        self.assertEqual(before["revision"], after["revision"])
        self.assertNotEqual(before["launch_sha256"], after["launch_sha256"])

    def test_readiness_requires_successful_inference(self):
        self.stop_manager()
        self.config["models"]["asr"]["argv"] += ["--fail-probe"]
        self.start_manager()
        self.client.acquire()
        with self.assertRaises(ManagerClientError) as e:
            self.client.activate("asr", "a" * 20, 8)
        self.assertEqual(e.exception.status, 503)
        self.assertIsNone(self.client.request("/v1/status")["role"])
        self.client.activate("embedding", "b" * 20, 8)
        stats = self.client.release()
        self.assertGreater(stats["readiness_inference_seconds"], 0)
        self.assertEqual(stats["inference_requests"], 0)
        self.assert_exclusive()

    def test_status_reports_exited_model(self):
        self.client.acquire()
        self.client.activate("asr", "a" * 20, 8)
        status = self.client.request("/v1/status")
        self.assertTrue(status["model_process"]["running"])
        os.kill(status["model_process"]["pid"], signal.SIGTERM)
        wait_for(lambda: self.client.request("/v1/status")["role"] is None)
        self.client.activate("embedding", "b" * 20, 8)
        self.client.release()
        self.assert_exclusive()

    def test_resource_route_reports_owned_process_rss_and_memavailable(self):
        self.client.acquire()
        try:
            self.client.activate("llm", "a" * 20, 8)
            resources = self.client.request("/v1/resources")
            self.assertEqual(resources["role"], "llm")
            self.assertIsInstance(resources["process_usage"]["rss_bytes"], int)
            self.assertGreater(resources["process_usage"]["rss_bytes"], 0)
            available = resources["system_memory"]["mem_available_bytes"]
            self.assertTrue(available is None or type(available) is int)
        finally:
            self.client.release()

    def test_llm_benchmark_records_managed_cold_requests(self):
        output = self.root / "llm-benchmark.json"
        result = subprocess.run([sys.executable, str(ROOT / "scripts/benchmark_llm.py"),
                                 "--manager-url", self.url, "--token-file", str(self.token),
                                 "--prompt", "fixed diagnostic prompt", "--repeat", "2",
                                 "--warmup", "0", "--cold-each", "--output", str(output)],
                                capture_output=True, text=True, encoding="utf-8", timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["metadata"]["model_id"], "mock-llm")
        self.assertEqual([x["run_mode"] for x in report["calls"]], ["cold", "cold"])
        self.assertEqual(report["summary"]["input_tokens"], 40)
        self.assertEqual(report["summary"]["output_tokens"], 20)
        self.assertGreater(report["resource_samples"]["peak_process_group_rss_bytes"], 0)
        self.assertGreaterEqual(len(report["manager_sessions"]), 2)
        self.assert_exclusive()

    def test_unresponsive_owned_model_is_stopped_before_switch(self):
        self.stop_manager()
        self.config["models"]["asr"]["argv"].append("--ignore-term")
        self.start_manager()
        self.client.acquire()
        self.client.activate("asr", "a" * 20, 8)
        identity = fingerprint(self.client.request("/v1/status")["model_process"]["pid"])
        self.client.activate("embedding", "b" * 20, 8)
        self.assertFalse(same_process(identity))
        self.client.release()
        self.assertFalse(any(r["kind"] == "overlap" for r in self.rows()))

    def test_manager_crash_recovers_only_owned_process(self):
        self.client.acquire()
        self.client.activate("asr", "a" * 20, 8)
        old_pid = next(r["pid"] for r in self.rows() if r["kind"] == "start")
        self.client.stop_heartbeat.set()
        self.proc.kill()
        self.proc.wait()
        self.proc = None
        self.start_manager()
        self.client.acquire()
        self.client.activate("embedding", "b" * 20, 8)
        self.client.release()
        self.assertTrue(any(r["kind"] == "stop" and r["pid"] == old_pid for r in self.rows()))
        self.assert_exclusive()

    def test_unverified_process_group_is_never_stopped(self):
        self.stop_manager()
        external = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        owned = self.root / "state" / "owned.json"
        try:
            identity = fingerprint(external.pid)
            identity["start"] -= 1
            owned.write_text(json.dumps({"role": "asr", "identity": identity}), encoding="utf-8")
            result = subprocess.run([sys.executable, str(ROOT / "host" / "model_manager.py"),
                "--config", str(self.cfg)], env=self.env, capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIsNone(external.poll())
        finally:
            owned.unlink(missing_ok=True)
            external.terminate()
            external.wait(timeout=5)

    def test_request_timeout_stops_owned_model_before_switch(self):
        self.stop_manager()
        self.config["request_timeout"] = .4
        self.config["models"]["llm"]["argv"] += ["--delay", "2"]
        self.start_manager()
        self.client.acquire()
        self.client.activate("llm", "a" * 20, 8)
        req = urllib.request.Request(self.url + "/llm/v1/chat/completions",
            data=json.dumps({"model": "mock-llm", "messages": [{"role": "user", "content": "test"}]}).encode(),
            headers={"Authorization": "Bearer " + self.client.credential("a" * 20),
                     "Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=8)
        self.assertEqual(e.exception.code, 504)
        self.assertIsNone(self.client.request("/v1/status")["role"])
        self.client.activate("embedding", "b" * 20, 8)
        self.client.release()
        self.assertFalse(any(r["kind"] == "overlap" for r in self.rows()))

    def test_expired_lease_unloads(self):
        self.client.acquire()
        self.client.activate("asr", "a" * 20, 8)
        self.client.stop_heartbeat.set()
        wait_for(lambda: self.client.request("/v1/status")["role"] is None, seconds=9)
        other = ManagerClient(self.url, token=TOKEN)
        other.acquire()
        other.release()
        self.assert_exclusive()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_single_batch_cache_failure_and_retry(self):
        media = self.root / "sample.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:duration=1.2",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=1.2", "-shortest",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(media)], check=True)
        inputs = []
        for n in range(5):
            path = self.root / f"input-{n}.mp4"
            shutil.copyfile(media, path)
            inputs.append(path)
        script = ROOT / "code" / "run_v4.py"
        def run(args, success=True):
            p = subprocess.run([sys.executable, str(script), *map(str, args), "--manager-url", self.url,
                "--token-file", str(self.token)], env=self.env, capture_output=True, text=True, timeout=180)
            if success and p.returncode:
                self.fail(p.stdout[-5000:] + "\n" + p.stderr[-2000:])
            if not success:
                self.assertNotEqual(p.returncode, 0, p.stdout)
            return p
        single = self.root / "single" / "out"
        run(["single", media, single])
        self.assertTrue(list(single.glob("*/*.mp4")))
        self.assertTrue((single / "task_metrics_v4.json").is_file())
        before = len([r for r in self.rows() if r["kind"] == "start"])
        run(["single", media, single])
        self.assertEqual(before, len([r for r in self.rows() if r["kind"] == "start"]))
        for count in (3, 5):
            out = self.root / f"batch-{count}"
            before = len([r for r in self.rows() if r["kind"] == "start"])
            run(["batch", *inputs[:count], "--out-root", out])
            starts = [r for r in self.rows() if r["kind"] == "start"][before:]
            self.assertEqual([r["role"] for r in starts], ["asr", "llm", "embedding", "llm"])
            for folder in [p for p in out.iterdir() if p.is_dir() and not p.name.startswith(".")]:
                self.assertTrue(list(folder.glob("*/*.mp4")))
                self.assertEqual(json.loads((folder / "task_metrics_v4.json").read_text())["status"], "completed")
        broken = self.root / "broken.mp4"
        broken.write_bytes(b"not a video")
        out = self.root / "mixed"
        run(["batch", inputs[0], broken, inputs[1], "--out-root", out], success=False)
        tasks = [json.loads(p.read_text()) for p in (out / ".auto-slice-v4" / "tasks").glob("*.json")]
        self.assertEqual(sorted(t["status"] for t in tasks), ["completed", "completed", "failed"])
        self.assert_exclusive()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_controlled_v3_v4_benchmark(self):
        media = self.root / "sample.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=16000:duration=1.2", str(media)], check=True)
        output = self.root / "benchmark"
        cmd = [sys.executable, str(ROOT / "scripts" / "benchmark_v3_v4.py"), str(media),
               "--v3-project", os.environ.get("AUTOSLICE_TEST_V3_ROOT", str(ROOT)),
               "--output", str(output), "--manager-url", self.url,
               "--token-file", str(self.token), "--conditions", "Mock integration"]
        result = subprocess.run(cmd, env=self.env, capture_output=True, timeout=120)
        if result.returncode:
            self.fail(result.stdout.decode(errors="replace")[-4000:] + result.stderr.decode(errors="replace")[-2000:])
        report = json.loads((output / "benchmark.json").read_text())
        self.assertTrue(report["comparisons"][0]["comparison"]["comparison_valid"])
        self.assertIsNone(report["quality_review"])
        old = output / "v3" / "01-sample"
        dest = self.root / "imported" / "out"
        before = len([r for r in self.rows() if r["kind"] == "start"])
        imported = subprocess.run([sys.executable, str(ROOT / "code" / "run_v4.py"), "single", str(media), str(dest),
            "--reuse-from", str(old), "--trust-legacy-runtime-config", "--manager-url", self.url,
            "--token-file", str(self.token)], env=self.env, capture_output=True, timeout=120)
        if imported.returncode:
            self.fail(imported.stdout.decode(errors="replace")[-4000:] + imported.stderr.decode(errors="replace")[-2000:])
        starts = [r["role"] for r in self.rows() if r["kind"] == "start"][before:]
        self.assertNotIn("asr", starts)
        self.assertNotIn("embedding", starts)
        self.assert_exclusive()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_http_service_uses_v4_scheduler(self):
        import urllib.parse
        media = self.root / "sample.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=16000:duration=1.2", str(media)], check=True)
        port = free_port()
        cfg = self.root / "app.json"
        cfg.write_text(json.dumps({"host": "127.0.0.1", "port": port, "data_dir": str(self.root / "data"),
            "log_dir": str(self.root / "logs"), "allowed_input_dirs": [str(self.root)],
            "api_keys": ["test-app-key"]}), encoding="utf-8")
        env = dict(self.env, FLASHRT_CONFIG=str(cfg), AUTOSLICE_MANAGER_URL=self.url,
                   AUTOSLICE_MANAGER_TOKEN_FILE=str(self.token))
        def request(path, data=None):
            req = urllib.request.Request(f"http://127.0.0.1:{port}" + path, data=data,
                                         headers={"Authorization": "Bearer test-app-key"})
            with urllib.request.urlopen(req, timeout=5) as response:
                return json.loads(response.read())
        with (self.root / "service.log").open("w") as log:
            proc = subprocess.Popen([sys.executable, str(ROOT / "code" / "service_v4.py")],
                                    env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                wait_for(lambda: request("/healthz").get("ok"))
                self.assertTrue(request("/v1/health")["ok"])
                job = request("/v1/jobs", urllib.parse.urlencode({"video_path": str(media)}).encode())
                final = wait_for(lambda: (j if (j := request("/v1/jobs/" + job["id"]))["status"]
                                         in ("done", "failed") else None), seconds=90)
                self.assertEqual(final["status"], "done", final)
                chapters = request("/v1/jobs/" + job["id"] + "/chapters")
                self.assertTrue(chapters["timestamps_only"])
                self.assertTrue((self.root / "data" / "jobs" / job["id"] / "out" / "task_metrics_v4.json").exists())
            finally:
                proc.terminate()
                proc.wait(timeout=20)
        self.assert_exclusive()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_scheduler_crash_recovers_owned_child(self):
        self.stop_manager()
        self.config["models"]["asr"]["argv"] += ["--delay", "1.5"]
        self.start_manager()
        media = self.root / "sample.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=16000:duration=1.2", str(media)], check=True)
        out = self.root / "jobs"
        cmd = [sys.executable, str(ROOT / "code" / "run_v4.py"), "batch", str(media),
               "--out-root", str(out), "--manager-url", self.url, "--token-file", str(self.token)]
        with (self.root / "scheduler.log").open("w") as log:
            proc = subprocess.Popen(cmd, env=self.env, stdout=log, stderr=subprocess.STDOUT)
            try:
                wait_for(lambda: any(r["kind"] == "request_start" for r in self.rows()), seconds=45)
                proc.kill()
                proc.wait()
                result = subprocess.run(cmd, env=self.env, capture_output=True, timeout=120)
                if result.returncode:
                    self.fail(result.stdout.decode(errors="replace")[-4000:] + result.stderr.decode(errors="replace")[-2000:])
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait()
        task = json.loads(next((out / ".auto-slice-v4" / "tasks").glob("*.json")).read_text())
        self.assertEqual(task["status"], "completed")
        self.assertTrue(any(r["status"] == "interrupted" for r in task["phase_runs"]))
        self.assert_exclusive()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_changed_source_fails_only_its_task(self):
        self.stop_manager()
        self.config["models"]["asr"]["argv"] += ["--delay", "1.0"]
        self.start_manager()
        media = self.root / "changed.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=16000:duration=1.2", str(media)], check=True)
        other = self.root / "other.wav"
        shutil.copyfile(media, other)
        out = self.root / "jobs"
        cmd = [sys.executable, str(ROOT / "code" / "run_v4.py"), "batch", str(media), str(other),
               "--out-root", str(out), "--manager-url", self.url, "--token-file", str(self.token)]
        with (self.root / "scheduler.log").open("w") as log:
            proc = subprocess.Popen(cmd, env=self.env, stdout=log, stderr=subprocess.STDOUT)
            try:
                wait_for(lambda: any(r["kind"] == "request_start" for r in self.rows()), seconds=45)
                with media.open("ab") as f:
                    f.write(b"changed")
                proc.wait(timeout=90)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=30)
        tasks = [json.loads(p.read_text()) for p in (out / ".auto-slice-v4" / "tasks").glob("*.json")]
        self.assertEqual({Path(t["source"]).name: t["status"] for t in tasks},
                         {"changed.wav": "failed", "other.wav": "completed"})
        self.assert_exclusive()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_failed_start_retry_and_cancel_resume(self):
        self.stop_manager()
        fail_start = self.root / "fail-start"
        fail_start.touch()
        self.config["models"]["asr"]["argv"] += ["--fail-start-file", str(fail_start), "--delay", "1.5"]
        self.start_manager()
        media = self.root / "sample.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=16000:duration=1.2", str(media)], check=True)
        out = self.root / "jobs"
        base = [sys.executable, str(ROOT / "code" / "run_v4.py")]
        args = ["batch", str(media), "--out-root", str(out), "--manager-url", self.url, "--token-file", str(self.token)]
        result = subprocess.run(base + args, env=self.env, capture_output=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        fail_start.unlink()
        log = (self.root / "scheduler.log").open("w")
        p = subprocess.Popen(base + args + ["--retry-failed"], env=self.env, stdout=log, stderr=subprocess.STDOUT)
        wait_for(lambda: any(r["kind"] == "request_start" for r in self.rows()), seconds=45)
        taskfile = next((out / ".auto-slice-v4" / "tasks").glob("*.json"))
        tid = taskfile.stem
        subprocess.run(base + ["cancel", "--out-root", str(out), "--task", tid], env=self.env, check=True)
        p.wait(timeout=30)
        log.close()
        task = json.loads(taskfile.read_text())
        self.assertEqual(task["status"], "cancelled", json.dumps(task, ensure_ascii=False) + "\n" +
                         (self.root / "scheduler.log").read_text(errors="replace")[-3000:])
        result = subprocess.run(base + args + ["--retry", tid], env=self.env, capture_output=True, timeout=120)
        if result.returncode:
            self.fail(result.stdout.decode(errors="replace")[-4000:] + result.stderr.decode(errors="replace")[-2000:])
        self.assertEqual(json.loads(taskfile.read_text())["status"], "completed")
        self.assert_exclusive()


if __name__ == "__main__":
    unittest.main()
