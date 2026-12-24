"""Exercise the GUI API with real FFmpeg and exclusive simulated models."""
import os
import shutil
import subprocess
import sys
import unittest
import urllib.parse
import uuid
import zipfile
import io

import gui_fixture as gui
import test_v4 as fixture


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() != 0 and shutil.which("ffmpeg")
                     and shutil.which("ffprobe"), "Linux ordinary user and FFmpeg required")
class GuiIntegration(gui.GuiFixture):
    def test_auth_upload_and_path_boundaries(self):
        self.assertEqual(self.call("/v1/gui/bootstrap")[0], 401)
        self.assertEqual(self.call("/ui/session", "POST", {"key": "错误"})[0], 401)
        self.login()
        status, session, _ = self.call("/ui/session")
        self.assertEqual((status, session["authenticated"]), (200, True))
        self.assertEqual(self.call("/v1/gui/settings", "PUT", {}, {"X-AutoSlice-CSRF": "0"})[0], 403)
        self.assertEqual(self.call("/v1/gui/uploads?name=..%2Fbad.mp4", "POST", b"x")[0], 422)
        self.assertEqual(self.call("/v1/gui/uploads?name=bad.exe", "POST", b"x")[0], 422)
        self.assertEqual(self.call("/v1/gui/uploads?name=empty.mp4", "POST", b"")[0], 422)
        status, upload, _ = self.call("/v1/gui/uploads?name=clip.mp4", "POST", b"some media")
        self.assertEqual((status, upload["size"]), (200, 10))
        outside = self.root / "outside.mp4"
        outside.write_bytes(b"outside")
        (self.materials / "link.mp4").symlink_to(outside)
        listed = self.call("/v1/gui/materials?" + urllib.parse.urlencode({"path": str(self.materials)}))[1]
        self.assertEqual(listed["entries"], [])
        self.assertEqual(self.call("/v1/gui/materials?" + urllib.parse.urlencode({"path": str(self.root)}))[0], 403)
        bad = {"mode": "single", "items": [{"video_path": str(outside)}]}
        self.assertEqual(self.call("/v1/gui/plan", "POST", bad)[0], 403)
        self.assertEqual(self.call("/ui/session", "DELETE")[0], 200)
        self.assertEqual(self.call("/v1/gui/bootstrap")[0], 401)

    def test_single_plan_result_cache_and_download(self):
        self.configure_registry()
        self.login()
        video = self.video("sample")
        body = {"mode": "single", "items": [{"video_path": str(video)}],
                "model_config": {"stages": {"correction": {"id": "editor", "parameters": {"quality": 2}}}}}
        status, plan, _ = self.call("/v1/gui/plan", "POST", body)
        self.assertEqual(status, 200, plan)
        self.assertTrue(plan["model_load_order"])
        key = uuid.uuid4().hex
        status, job, _ = self.call("/v1/gui/jobs", "POST", body, {"Idempotency-Key": key})
        self.assertEqual(status, 200, job)
        self.assertEqual(self.call("/v1/gui/jobs", "POST", body, {"Idempotency-Key": key})[1]["id"], job["id"])
        finished = self.wait_job(job["id"])
        self.assertEqual(finished["status"], "done", finished)
        detail = self.call("/v1/gui/jobs/" + job["id"] + "/detail")[1]
        self.assertEqual(detail["tasks"][0]["phase_progress"]["completed"], 8)
        result = self.call("/v1/gui/jobs/" + job["id"] + "/results")[1]["tasks"][0]
        chapter = result["chapters"][0]
        self.assertTrue(chapter["video"])
        path = urllib.parse.urlencode({"path": chapter["video"]})
        status, data, headers = self.call("/v1/gui/jobs/" + job["id"] + "/file?" + path,
                                          headers={"Range": "bytes=0-31"}, raw=True)
        self.assertEqual((status, len(data)), (206, 32))
        self.assertIn("bytes 0-31/", headers["Content-Range"])
        self.assertEqual(self.call("/v1/gui/jobs/" + job["id"] + "/file?path=..%2Fjob.json")[0], 404)
        sub = urllib.parse.urlencode({"path": chapter["subtitle"]})
        self.assertTrue(self.call("/v1/gui/jobs/" + job["id"] + "/subtitle?" + sub, raw=True)[1].startswith(b"WEBVTT"))
        archive = self.call("/v1/gui/jobs/" + job["id"] + "/export", raw=True)[1]
        self.assertTrue(zipfile.ZipFile(io.BytesIO(archive)).namelist())
        logs = self.call("/v1/gui/jobs/" + job["id"] + "/logs")[1]["logs"]
        self.assertIn("service", logs)
        self.assertEqual(self.call("/v1/gui/jobs/" + job["id"] + "/log?name=service")[0], 200)
        status, again, _ = self.call("/v1/gui/plan", "POST", body)
        self.assertEqual((status, again["reuse_job_id"], again["model_load_order"]), (200, job["id"], []))
        status, reused, _ = self.call("/v1/gui/jobs", "POST", body, {"Idempotency-Key": uuid.uuid4().hex})
        self.assertEqual((status, reused["id"], reused["gui_reused"]), (200, job["id"], True))
        changed = dict(body, model_config={"stages": {"correction": {"id": "editor", "parameters": {"quality": 1}}}})
        self.assertNotIn("reuse_job_id", self.call("/v1/gui/plan", "POST", changed)[1])
        self.assert_exclusive()

    def test_batch_presets_switch_failure_and_resume(self):
        fail = self.root / "fail-editor"
        fail.touch()
        self.configure_registry(fail)
        self.login()
        videos = [self.video("video" + str(i)) for i in range(3)]
        config = {"stages": {"correction": {"id": "editor", "parameters": {"quality": 2}}}}
        self.assertEqual(self.call("/v1/model-presets/selection", "PUT", config)[0], 200)
        self.assertEqual(self.call("/v1/gui/models/validate", "POST", {"role": "llm", "id": "editor"})[0], 200)
        body = {"mode": "batch", "items": [{"video_path": str(p)} for p in videos],
                "model_preset": "selection", "timestamps_only": True, "descriptions": False}
        body["items"][1]["model_config"] = {"stages": {"correction": {"id": "editor", "parameters": {"quality": 3}}}}
        status, plan, _ = self.call("/v1/gui/plan", "POST", body)
        self.assertEqual(status, 200, plan)
        self.assertFalse(any(m["phase"] in ("describe", "titles") for m in plan["model_load_order"]))
        bad = dict(body, model_config={"stages": {"asr": {"id": "editor"}}})
        del bad["model_preset"]
        self.assertEqual(self.call("/v1/gui/plan", "POST", bad)[0], 422)
        status, job, _ = self.call("/v1/gui/jobs", "POST", body, {"Idempotency-Key": uuid.uuid4().hex})
        self.assertEqual(status, 200, job)
        failed = self.wait_job(job["id"])
        self.assertEqual(failed["status"], "failed", failed)
        detail = self.call("/v1/gui/jobs/" + job["id"] + "/detail")[1]
        self.assertTrue(any(t["status"] == "failed" for t in detail["tasks"]))
        fail.unlink()
        self.assertEqual(self.call("/v1/jobs/" + job["id"] + "/resume", "POST")[0], 200)
        done = self.wait_job(job["id"])
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(len(self.call("/v1/gui/jobs/" + job["id"] + "/results")[1]["tasks"]), 3)
        self.assert_exclusive()

    def test_cancel_restart_and_resume_uploaded_video(self):
        self.stop_manager()
        self.config["models"]["asr"]["argv"] += ["--delay", "2"]
        self.start_manager()
        self.login()
        video = self.video("uploaded")
        status, upload, _ = self.call("/v1/gui/uploads?name=uploaded.mp4", "POST", video.read_bytes())
        self.assertEqual(status, 200)
        body = {"mode": "single", "items": [{"upload_id": upload["upload_id"]}]}
        status, job, _ = self.call("/v1/gui/jobs", "POST", body, {"Idempotency-Key": uuid.uuid4().hex})
        self.assertEqual(status, 200, job)
        jid = job["id"]
        fixture.wait_for(lambda: self.client.request("/v1/status")["role"] == "asr", seconds=30)
        self.assertEqual(self.call("/v1/jobs/" + jid + "/cancel", "POST")[0], 200)
        self.wait_job(jid, ("cancelled",))
        fixture.wait_for(lambda: self.call("/v1/jobs/" + jid + "/resume", "POST")[0] == 200, seconds=30)
        fixture.wait_for(lambda: self.client.request("/v1/status")["role"] == "asr", seconds=30)
        self.stop_web()
        self.start_web()
        self.login()
        done = self.wait_job(jid)
        self.assertEqual(done["status"], "done", done)
        self.assert_exclusive()

    def test_linux_launcher_owns_only_its_processes(self):
        self.stop_web()
        self.stop_manager()
        env = dict(self.web_env, AUTOSLICE_GUI_ENV=str(self.root / "missing.env"),
                   AUTOSLICE_GUI_STATE=str(self.root / "launcher"),
                   AUTOSLICE_MANAGER_CONFIG=str(self.cfg), AUTOSLICE_CONTAINER="",
                   AUTOSLICE_IN_CONTAINER="0",
                   AUTOSLICE_PYTHON=sys.executable, AUTOSLICE_HOST_PYTHON=sys.executable)
        def script(name):
            return subprocess.run(["bash", str(gui.ROOT / "bin" / name)], env=env,
                                  capture_output=True, text=True, timeout=90)
        try:
            result = script("start_gui_linux.sh")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.call("/healthz")[0], 200)
            result = script("stop_gui_linux.sh")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        finally:
            script("stop_gui_linux.sh")

    def test_container_launcher_connects_to_external_manager(self):
        self.stop_web()
        manager_pid = self.proc.pid
        env = dict(self.web_env, AUTOSLICE_GUI_ENV=str(self.root / "missing.env"),
                   AUTOSLICE_GUI_STATE=str(self.root / "container-launcher"),
                   AUTOSLICE_IN_CONTAINER="1", AUTOSLICE_PYTHON=sys.executable)

        def script(name):
            return subprocess.run(["bash", str(gui.ROOT / "bin" / name)], env=env,
                                  capture_output=True, text=True, timeout=90)

        try:
            result = script("start_gui_linux.sh")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.call("/healthz")[0], 200)
            self.assertFalse((self.root / "container-launcher/manager.pid").exists())
            self.assertEqual(self.proc.pid, manager_pid)
            self.assertIsNone(self.proc.poll())
            result = script("stop_gui_linux.sh")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIsNone(self.proc.poll())
            self.assertTrue(self.client.request("/v1/status"))
        finally:
            script("stop_gui_linux.sh")

    def test_web_reports_unreachable_external_manager(self):
        env = dict(self.web_env, AUTOSLICE_IN_CONTAINER="1", AUTOSLICE_PYTHON=sys.executable,
                   AUTOSLICE_GUI_ENV=str(self.root / "missing.env"),
                   AUTOSLICE_MANAGER_URL=f"http://127.0.0.1:{fixture.free_port()}")
        result = subprocess.run(["bash", str(gui.ROOT / "bin/start_gui_web.sh")], env=env,
                                capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("configured host Model Manager", result.stderr)
        self.assertIsNone(self.proc.poll())
