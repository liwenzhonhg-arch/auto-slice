import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stderr
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import host.manager_service as service


class ManagerServiceTests(unittest.TestCase):
    def test_systemd_unit_is_user_scoped_and_restarts_on_failure(self):
        document = service.unit_document(Path("/tmp/manager config.json"))
        self.assertIn("Restart=on-failure", document)
        self.assertIn("RestartSec=5s", document)
        self.assertIn("NoNewPrivileges=yes", document)
        self.assertIn("KillMode=control-group", document)
        self.assertIn("WantedBy=default.target", document)
        self.assertIn("--config", document)

    def test_systemd_quoting_escapes_unit_metacharacters(self):
        value = service.systemd_quote('path with space/%"/file')
        self.assertEqual(value, '"path with space/%%\\\"/file"')
        with self.assertRaises(ValueError):
            service.systemd_quote("bad\npath")

    @unittest.skipUnless(sys.platform == "linux", "Linux host service required")
    def test_manager_service_refuses_to_run_inside_the_container(self):
        output = io.StringIO()
        with patch.dict(os.environ, {"AUTOSLICE_IN_CONTAINER": "1"}), redirect_stderr(output):
            with self.assertRaises(SystemExit) as raised:
                service.main(["doctor"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("宿主机普通用户", output.getvalue())

    @unittest.skipUnless(sys.platform == "linux", "Linux loginctl required")
    def test_linger_state_is_read_from_loginctl_without_enabling_privilege(self):
        with patch.object(service.shutil, "which", return_value="/usr/bin/loginctl"), \
             patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess(
                 ["loginctl"], 0, stdout="yes\n", stderr="")) as run:
            self.assertTrue(service.linger_state())
        self.assertEqual(run.call_args.args[0][:2], ["/usr/bin/loginctl", "show-user"])

    def test_fallback_record_rejects_a_different_uid(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = {"state_dir": Path(temp)}
            record_path, _ = service.fallback_paths(cfg)
            record_path.write_text('{"identity":{"uid":999999,"pid":123,"group":123,"session":123}}',
                                   encoding="utf-8")
            with patch.object(service, "same_process", return_value=True):
                self.assertIsNone(service.fallback_record(cfg))

    def test_stop_does_not_signal_unowned_process(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = {"state_dir": Path(temp)}
            with patch.object(service, "fallback_record", return_value=None), \
                    patch.object(service.os, "killpg") as killpg:
                service.fallback_stop(cfg)
                killpg.assert_not_called()

    @unittest.skipUnless(shutil.which("bash") and os.name == "posix", "requires Linux/macOS bash")
    def test_user_install_creates_global_entry_and_profile_path(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            env = dict(os.environ, HOME=str(home), AUTOSLICE_IN_CONTAINER="0")
            env.pop("AUTOSLICE_RUN_USER", None)
            result = subprocess.run(["bash", str(ROOT / "bin/install_cli.sh")], cwd=ROOT,
                                    env=env, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)
            installed = home / ".local/bin/autoslice"
            self.assertTrue(installed.is_symlink())
            self.assertEqual(installed.resolve(), ROOT / "bin/autoslice")
            profile = (home / ".profile").read_text(encoding="utf-8")
            self.assertIn("Auto-Slice user command path", profile)
            launch_env = dict(env, PATH=str(installed.parent) + os.pathsep + env.get("PATH", ""))
            help_result = subprocess.run([str(installed), "--help"], cwd=home, env=launch_env,
                                         capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn("启动应用", help_result.stdout)
            version_result = subprocess.run([str(installed), "--version"], cwd=home, env=launch_env,
                                            capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(version_result.returncode, 0, version_result.stderr)
            self.assertEqual(version_result.stdout.strip(), "Auto-Slice 4.5.1")

    @unittest.skipUnless(shutil.which("bash") and os.name == "posix", "requires Linux/macOS bash")
    def test_container_cli_never_routes_to_host_manager_or_docker(self):
        env = dict(os.environ, AUTOSLICE_IN_CONTAINER="1")
        for command, message in (("manager", "宿主机普通用户"), ("host", "不能从容器调用")):
            with self.subTest(command=command):
                result = subprocess.run(["bash", str(ROOT / "bin/autoslice"), command], cwd=ROOT,
                                        env=env, capture_output=True, text=True, encoding="utf-8", timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)


if __name__ == "__main__":
    unittest.main()
