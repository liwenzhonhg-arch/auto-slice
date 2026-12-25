"""CLI interaction, scheduler integration and container identity checks."""
import json
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from contextlib import redirect_stdout
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import test_v4 as fixture
import test_models_v4 as models
from v4_runtime import cli_agent as ui, cli_tasks as tasks
from v4_runtime import scheduler


class CliInteractionTests(unittest.TestCase):
    def test_plan_displays_scheduler_order_and_load_count(self):
        snapshot = {"models": {"asr": {"id": "asr", "model_id": "测试模型"}}}
        spec = tasks.TaskSpec("single", ["/test.mp4"], "/out", snapshot, {}, {})
        plan = {"phases": [{"phase": "prepare", "action": "local"},
                           {"phase": "asr", "action": "model"}],
                "model_load_order": [{"id": "asr"}]}
        output = io.StringIO()
        with redirect_stdout(output):
            ui.show_plan(spec, [{"path": "/test.mp4", "duration": 2}], plan, ["/out/test"])
        self.assertIn("预计模型加载次数 1", output.getvalue())
        self.assertIn("预计模型加载顺序 测试模型", output.getvalue())
        self.assertNotIn("标题生成", output.getvalue())

    @unittest.skipUnless(sys.platform == "linux", "Linux process identity required")
    def test_real_progress_and_child_failure_reason(self):
        self.assertIsNone(scheduler.output_progress("asr", "进度 3/2"))
        self.assertEqual(scheduler.output_progress("asr", "进度 1/2")["completed"], 1)
        self.assertEqual(scheduler.output_progress("asr", "已完成，跳过。")["event"], "cache")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events = []
            with scheduler.DirectoryLock(root / "scheduler.lock") as lock:
                result = scheduler.execute(
                    [sys.executable, "-c", "print('进度 1/2', flush=True); raise ValueError('test failure')"],
                    dict(os.environ, PYTHONIOENCODING="utf-8"), root / "log", lambda: False, lock,
                    root / "active_child.json",
                    lambda line: events.append(scheduler.output_progress("asr", line)))
            self.assertEqual(result["status"], "failed")
            self.assertIn("test failure", result["error"])
            self.assertIn({"event": "progress", "completed": 1, "total": 2}, events)

    def test_selection_validation_and_paths(self):
        self.assertEqual(ui.numbers("3,1-2，2", 3), [2, 0, 1])
        for value in ("0", "4", "2-1", "x", ""):
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                ui.numbers(value, 3)
        self.assertEqual(ui.path_input('"中文 空格.mp4"').name, "中文 空格.mp4")
        with mock.patch("builtins.input", side_effect=["bad", "2"]):
            self.assertEqual(ui.pick(["一", "二"]), 1)
        with mock.patch("builtins.input", return_value="0"), self.assertRaises(ui.Back):
            ui.pick(["一"])
        with mock.patch("builtins.input", side_effect=["99", "2"]):
            self.assertEqual(ui.parameter_value("quality", {"type": "int", "default": 1, "min": 1, "max": 3}), 2)

    def test_menu_and_creation_cancel(self):
        cfg = {"manager_url": "http://127.0.0.1:1", "token_file": "/missing",
               "materials": "/missing", "output": "/tmp"}
        with mock.patch.object(ui, "read_config", return_value=cfg), \
             mock.patch.object(ui, "startup_config", return_value=cfg), \
             mock.patch.object(ui, "client_for") as client, \
             mock.patch.object(ui, "local_checks", return_value=[]), \
             mock.patch.object(tasks, "list_runs", return_value=[]), \
             mock.patch.object(ui, "create_task") as create, \
             mock.patch("builtins.input", side_effect=["x", "1", "2", "0"]):
            self.assertEqual(ui.interactive(), 0)
            self.assertEqual(create.call_args_list, [mock.call(cfg, "single"), mock.call(cfg, "batch")])
            self.assertTrue(client.called)
        spec = tasks.TaskSpec("single", ["/tmp/a.mp4"], "/tmp/out", {}, {}, {})
        with mock.patch.object(tasks, "preview", return_value={}) as preview, \
             mock.patch.object(ui, "show_plan"), mock.patch.object(ui, "yes", return_value=False), \
             mock.patch.object(tasks, "launch") as launch:
            ui.prepare_and_launch(spec, [], cfg, ["/tmp/out/a"])
            preview.assert_called_once()
            launch.assert_not_called()

    def test_startup_blocks_missing_dependencies_before_connecting(self):
        cfg = {"manager_url": "http://127.0.0.1:8799", "token_file": "/token",
               "materials": "/media", "output": "/out"}
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cli.json"
            path.write_text("{}", encoding="utf-8")
            with mock.patch.object(ui, "config_path", return_value=path), \
                 mock.patch.object(ui, "read_config", return_value=cfg), \
                 mock.patch.object(ui, "local_checks", return_value=[("bad", "Pillow", "missing")]), \
                 mock.patch.object(ui, "wait_for_manager") as wait, redirect_stdout(output):
                self.assertIsNone(ui.startup_config())
        wait.assert_not_called()
        self.assertIn("Pillow", output.getvalue())
        self.assertIn("autoslice doctor", output.getvalue())

    def test_startup_waits_for_manager_restart_without_loading_a_model(self):
        from v4_runtime.client import ManagerClientError
        cfg = {"manager_url": "http://127.0.0.1:8799", "token_file": "/token"}
        client = mock.Mock()
        client.request.side_effect = [ManagerClientError("Cannot reach Model Manager: URLError"),
                                      {"status": "idle", "role": None}]
        with mock.patch.object(ui, "client_for", return_value=client), mock.patch.object(ui.time, "sleep"):
            self.assertEqual(ui.wait_for_manager(cfg)["status"], "idle")
        self.assertEqual(client.request.call_count, 2)
        client.request.assert_called_with("/v1/status", timeout=2)

    def test_resume_command_and_python_version_option(self):
        cfg = {"manager_url": "http://127.0.0.1:8799"}
        run_id = "0123456789ab"
        with mock.patch.object(ui, "startup_config", return_value=cfg), \
             mock.patch.object(ui, "resume_history", return_value=0) as resume:
            self.assertEqual(ui.main(["resume", run_id]), 0)
        resume.assert_called_once_with(cfg, run_id)
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            ui.main(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("Auto-Slice 4.5.1", output.getvalue())

    def test_resume_history_reuses_existing_task_snapshot_and_output(self):
        media = "/tmp/恢复素材.mp4"
        old = tasks.TaskSpec("single", [media], "/tmp/results", {"models": {}},
                             {"chapter_mode": "balanced"}, {"asr_timing_policy": "compatible"})
        record = {"id": "0123456789ab", "status": "failed", "spec": old.document(),
                  "outputs": ["/tmp/results/恢复素材"]}
        rows = [{"status": "failed", "source": media, "out": record["outputs"][0]}]
        client = mock.Mock()
        client.validate.return_value = old.snapshot
        with mock.patch.object(tasks, "load_run", return_value=record), \
             mock.patch.object(tasks, "task_states", return_value=rows), \
             mock.patch.object(ui, "client_for", return_value=client), \
             mock.patch.object(ui, "probe_media", return_value={"path": media}), \
             mock.patch.object(ui, "prepare_and_launch") as launch, \
             mock.patch("builtins.input", return_value="a"):
            self.assertEqual(ui.resume_history({}, record["id"]), 0)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0].sources, [media])
        self.assertEqual(launch.call_args.args[3], record["outputs"])
        self.assertTrue(launch.call_args.kwargs["retry"])

    def test_parameter_definitions_and_offline_doctor(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch("envcheck.check_processing", return_value=[]):
            root = Path(tmp)
            with mock.patch.object(sys, "executable", str(root / "auto-slice-v3-venv/bin/python")):
                self.assertFalse(any(row[0] == "bad" and row[1] == "旧版配置" for row in ui.local_checks()))
            os.environ["FLASHRT_CONFIG"] = str(root / "auto-slice-v3/code/config.json")
            self.assertTrue(any(row[1] == "旧版配置" for row in ui.local_checks()))
        with mock.patch("builtins.input", side_effect=["bad", "true"]):
            self.assertTrue(ui.parameter_value("enabled", {"type": "bool", "default": False}))
        with mock.patch("builtins.input", side_effect=["0.8", "0.9"]):
            self.assertEqual(ui.parameter_value("accuracy", {"type": "float", "default": 1.0,
                                                            "choices": [0.9, 1.0]}), 0.9)
        with mock.patch.object(ui, "local_checks", return_value=[]), \
             mock.patch.object(ui, "client_for", side_effect=ValueError("offline")):
            self.assertEqual(ui.doctor({"manager_url": "http://localhost"}), 1)

    @unittest.skipUnless(sys.platform == "linux", "Linux host launchers required")
    def test_host_launchers_reject_container(self):
        env = dict(os.environ, AUTOSLICE_IN_CONTAINER="1")
        for script in ("start_manager.sh", "setup_host_cli.sh"):
            with self.subTest(script=script):
                result = subprocess.run(["bash", str(ROOT / "bin" / script)], env=env,
                                        capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("host" if script == "start_manager.sh" else "宿主机", result.stderr)

    @unittest.skipUnless(sys.platform == "linux", "Linux host configuration required")
    def test_host_configuration_wizard_pins_weights(self):
        from host import setup_cli
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            answers = [sys.executable]
            for role in ("asr", "llm", "embedding"):
                weight = root / (role + ".weights")
                weight.write_bytes(role.encode())
                answers += [str(weight), role, "", json.dumps([sys.executable, str(weight)]), ""]
            answers.append("yes")
            config = root / "private/manager.json"
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch("builtins.input", side_effect=answers):
                setup_cli.initialize(config)
                setup_cli.check(config)
            self.assertTrue(config.is_file())
            self.assertEqual((config.parent / "manager.token").stat().st_mode & 0o077, 0)


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() != 0 and shutil.which("ffmpeg")
                     and shutil.which("ffprobe"), "Linux ordinary user and FFmpeg required")
class CliIntegration(unittest.TestCase):
    setUp = fixture.V4Integration.setUp
    start_manager = fixture.V4Integration.start_manager
    stop_manager = fixture.V4Integration.stop_manager
    tearDown = fixture.V4Integration.tearDown
    rows = fixture.V4Integration.rows
    assert_exclusive = fixture.V4Integration.assert_exclusive
    configure_registry = models.ModelIntegration.configure_registry
    media = models.ModelIntegration.media

    def setUp(self):
        fixture.V4Integration.setUp(self)
        self.env_patch = mock.patch.dict(os.environ, dict(self.env,
            AUTOSLICE_CLI_STATE=str(self.root / "cli-state"),
            AUTOSLICE_PRESET_DIR=str(self.root / "presets")), clear=True)
        self.env_patch.start()
        self.manager = {"url": self.url, "token_file": str(self.token)}

    def tearDown(self):
        self.env_patch.stop()
        fixture.V4Integration.tearDown(self)

    def wait_run(self, run_id, states=("completed", "failed", "cancelled", "interrupted")):
        record = fixture.wait_for(lambda: (r if (r := tasks.load_run(run_id))["status"] in states else None),
                                  seconds=180)
        if record["status"] == "failed":
            print((tasks.run_directory(run_id) / "worker.log").read_text(encoding="utf-8")[-5000:])
        return record

    def spec(self, paths, options=None, snapshot=None):
        return tasks.TaskSpec("single" if len(paths) == 1 else "batch", list(map(str, paths)),
            str(self.root / "results"), snapshot or self.client.validate(),
            options or {"chapter_mode": "balanced", "target": [120, 210], "timestamps_only": False,
                        "descriptions": False, "no_descriptions": True, "no_titles": True,
                        "no_subtitles": True},
            {"correction_mode": "standard", "correction_output": "full",
             "correction_domain": "general", "correction_batch_size": 5})

    def test_batch_plan_outputs_and_cached_reuse(self):
        paths = [self.media(name, video=True) for name in ("中文 视频一", "中文 视频二")]
        self.assertEqual([r["type"] for r in ui.scan_media(self.root)], ["视频", "视频"])
        spec = self.spec(paths)
        outputs = spec.outputs()
        plan = tasks.preview(spec, self.manager, outputs)
        self.assertFalse(self.rows())
        self.assertEqual([r["role"] for r in plan["model_load_order"]], ["asr", "llm", "embedding"])
        run_id = tasks.launch(spec, self.manager, plan, outputs)
        record = self.wait_run(run_id)
        self.assertEqual(record["status"], "completed", record)
        self.assertTrue(all(r["status"] == "completed" for r in tasks.task_states(record)))
        for output in map(Path, outputs):
            self.assertTrue(list(output.glob("*/*.mp4")))
            self.assertFalse(list(output.glob("*/*.srt")))
            self.assertFalse(list(output.glob("*/*_标题.txt")))
            self.assertFalse(list(output.glob("*/*_导读.txt")))
        count = len(self.rows())
        cached = tasks.preview(spec, self.manager, outputs)
        self.assertEqual(cached["model_load_order"], [])
        self.assertEqual(self.wait_run(tasks.launch(spec, self.manager, cached, outputs))["status"], "completed")
        self.assertEqual(len(self.rows()), count)
        self.assert_exclusive()

    def test_dynamic_models_presets_and_title_only(self):
        self.configure_registry()
        client = self.client
        answers = ["", "1", "2", "n", "999", "2", "128", "", "", ""]
        with mock.patch("builtins.input", side_effect=answers):
            snapshot = ui.custom_models(client)
        self.assertEqual(snapshot["stages"]["correction"]["id"], "editor")
        self.assertEqual(snapshot["stages"]["correction"]["parameters"]["quality"], 2)
        ui.PresetStore().save("daily", snapshot)
        with mock.patch("builtins.input", side_effect=["2", "1"]):
            self.assertEqual(ui.choose_models({"manager_url": self.url, "token_file": str(self.token)}), snapshot)
        path = self.media("只生成标题", video=True)
        options = {"chapter_mode": "semantic", "target": None, "timestamps_only": False,
                   "descriptions": False, "no_descriptions": True, "no_subtitles": False}
        spec = self.spec([path], options, snapshot)
        plan = tasks.preview(spec, self.manager)
        self.assertEqual([r["phase"] for r in plan["model_load_order"]],
                         ["asr", "glossary", "correction", "plan", "titles"])
        record = self.wait_run(tasks.launch(spec, self.manager, plan, spec.outputs()))
        self.assertEqual(record["status"], "completed", record)
        out = Path(record["outputs"][0])
        self.assertTrue(list(out.glob("*/*_标题.txt")))
        self.assertTrue(list(out.glob("*/*.srt")))
        self.assertFalse(list(out.glob("*/*_导读.txt")))
        self.assert_exclusive()

    def test_timestamps_with_guide(self):
        path = self.media("音频导读")
        options = {"chapter_mode": "semantic", "target": None, "timestamps_only": True,
                   "descriptions": True, "no_titles": True, "no_subtitles": False}
        spec = self.spec([path], options)
        plan = tasks.preview(spec, self.manager)
        record = self.wait_run(tasks.launch(spec, self.manager, plan, spec.outputs()))
        self.assertEqual(record["status"], "completed", record)
        out = Path(record["outputs"][0])
        self.assertTrue((out / "chapter_descriptions.md").is_file())
        self.assertTrue((out / "timestamps.json").is_file())
        self.assertTrue((out / "subtitles.srt").is_file())
        self.assert_exclusive()

    def test_failed_retry_and_cancel(self):
        fail = self.root / "fail"
        fail.touch()
        self.configure_registry(fail)
        snapshot = self.client.validate(stages={"correction": {"id": "editor"}})
        path = self.media("失败重试")
        spec = self.spec([path], snapshot=snapshot)
        plan = tasks.preview(spec, self.manager)
        first = self.wait_run(tasks.launch(spec, self.manager, plan, spec.outputs()))
        self.assertEqual(first["status"], "failed")
        fail.unlink()
        before = len(self.rows())
        old_runs = {r["id"] for r in tasks.list_runs()}
        cfg = {"manager_url": self.url, "token_file": str(self.token)}
        with mock.patch("builtins.input", return_value="a"), mock.patch.object(ui, "yes", return_value=True):
            self.assertEqual(ui.resume_history(cfg, first["id"]), 0)
        resumed = [r for r in tasks.list_runs() if r["id"] not in old_runs]
        self.assertEqual(len(resumed), 1)
        retry = self.wait_run(resumed[0]["id"])
        self.assertEqual(retry["status"], "completed", retry)
        self.assertFalse(any(r["kind"] == "start" and r["role"] == "asr" for r in self.rows()[before:]))
        self.assert_exclusive()

        self.stop_manager()
        self.config["models"]["asr"]["argv"] += ["--delay", "2"]
        self.start_manager()
        slow = self.spec([self.media("取消")])
        plan = tasks.preview(slow, self.manager)
        next_spec = self.spec([self.media("排队")])
        next_plan = tasks.preview(next_spec, self.manager)
        before_slow = len(self.rows())
        run_id = tasks.launch(slow, self.manager, plan, slow.outputs())
        fixture.wait_for(lambda: any(r["kind"] == "request_start" and r["role"] == "asr"
                                     for r in self.rows()[before_slow:]), seconds=45)
        queued = tasks.launch(next_spec, self.manager, next_plan, next_spec.outputs())
        self.assertEqual(tasks.load_run(queued)["status"], "queued")
        tasks.cancel(queued)
        self.assertEqual(self.wait_run(queued)["status"], "cancelled")
        tasks.cancel(run_id)
        cancelled = self.wait_run(run_id)
        self.assertEqual(cancelled["status"], "cancelled", cancelled)
        self.assert_exclusive()

    def test_worker_crash_recovers_owned_child(self):
        self.stop_manager()
        self.config["models"]["asr"]["argv"] += ["--delay", "4"]
        self.start_manager()
        spec = self.spec([self.media("中断恢复")])
        plan = tasks.preview(spec, self.manager)
        run_id = tasks.launch(spec, self.manager, plan, spec.outputs())
        fixture.wait_for(lambda: any(r["kind"] == "request_start" and r["role"] == "asr"
                                     for r in self.rows()), seconds=45)
        directory = tasks.run_directory(run_id)
        self.assertTrue(tasks.worker_alive(directory))
        os.kill(tasks.worker_identity(directory)["pid"], signal.SIGKILL)
        fixture.wait_for(lambda: tasks.load_run(run_id)["status"] == "interrupted")
        retry_plan = tasks.preview(spec, self.manager, spec.outputs())
        result = self.wait_run(tasks.launch(spec, self.manager, retry_plan, spec.outputs(), retry=True))
        self.assertEqual(result["status"], "completed", result)
        self.assert_exclusive()


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() == 0, "Root container simulation required")
class CliRootTests(unittest.TestCase):
    def test_root_setup_doctor_and_start_as_ordinary_user(self):
        import pwd
        entry = pwd.getpwnam("nobody")
        token = "x" * 48
        models = {role: {"id": role, "role": role, "model_id": role, "revision": "test",
                         "weight_verification": "verified", "parameters": {}}
                  for role in ("asr", "llm", "embedding")}

        class Handler(BaseHTTPRequestHandler):
            def respond(self):
                if not self.headers.get("Authorization", "").startswith("Bearer " + token + "."):
                    self.send_error(401)
                    return
                data = ({ "models": list(models.values())} if self.path == "/v1/registry" else
                        {"format": 1, "models": models} if self.path == "/v1/models/validate" else {})
                raw = json.dumps(data).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(raw)

            do_GET = respond
            do_POST = respond

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="autoslice-cli-root-") as tmp:
                root = Path(tmp)
                root.chmod(0o755)
                materials = root / "materials"
                materials.mkdir(mode=0o755)
                env = {k: v for k, v in os.environ.items() if not k.startswith(("AUTOSLICE_", "FLASHRT_"))}
                env.update(AUTOSLICE_IN_CONTAINER="1", AUTOSLICE_RUN_USER=entry.pw_name,
                           AUTOSLICE_CONTAINER_STATE=str(root / "state"), AUTOSLICE_PYTHON=sys.executable)
                command = ["bash", str(ROOT / "bin/setup_cli.sh"), "--non-interactive", "--token-stdin",
                           "--manager-url", f"http://127.0.0.1:{server.server_port}",
                           "--materials", str(materials), "--output", str(root / "state/cli/results")]
                result = subprocess.run(command, input=token + "\n", env=env, capture_output=True,
                                        text=True, encoding="utf-8", timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                config = root / "state/cli/config.json"
                secret = root / "state/cli/config.token"
                self.assertEqual(config.stat().st_uid, entry.pw_uid)
                self.assertEqual(secret.stat().st_mode & 0o077, 0)
                for script, stdin in (("doctor_cli.sh", ""), ("start_cli.sh", "0\n")):
                    result = subprocess.run(["bash", str(ROOT / "bin" / script)], input=stdin, env=env,
                                            capture_output=True, text=True, encoding="utf-8", timeout=30)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertNotIn(token, result.stdout + result.stderr)
                if shutil.which("runuser"):
                    result = subprocess.run(["runuser", "-u", entry.pw_name, "--", "bash",
                        str(ROOT / "bin/start_cli.sh")], input="0\n", env=env, capture_output=True,
                        text=True, encoding="utf-8", timeout=30)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("K3 AGENT", result.stdout)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
