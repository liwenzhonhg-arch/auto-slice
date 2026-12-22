"""Container identity and runtime directory checks."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import container_runtime as runtime


@unittest.skipUnless(sys.platform == "linux", "Linux identity handling required")
class ContainerRuntimeTests(unittest.TestCase):
    def test_account_creation_and_root_rejection(self):
        entry = SimpleNamespace(pw_uid=1234, pw_gid=1234, pw_name="autoslice")
        with mock.patch("pwd.getpwnam", side_effect=[KeyError(), entry]), \
                mock.patch.object(runtime.shutil, "which", return_value="/usr/sbin/useradd"), \
                mock.patch.object(runtime.subprocess, "run") as run:
            self.assertIs(runtime.account("autoslice"), entry)
            self.assertIn("--no-create-home", run.call_args.args[0])
            self.assertNotIn("sudo", run.call_args.args[0])
        with self.assertRaises(ValueError):
            runtime.account("root")
        with mock.patch("pwd.getpwnam", side_effect=KeyError()), \
                mock.patch.object(runtime.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                runtime.account("autoslice", create=False)
            run.assert_not_called()
        with mock.patch("pwd.getpwnam", return_value=SimpleNamespace(pw_uid=0, pw_gid=1)):
            with self.assertRaises(ValueError):
                runtime.account("autoslice")

    def test_directory_rejects_project_and_symlinks(self):
        import pwd
        entry = pwd.getpwuid(os.geteuid())
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "link"
            link.symlink_to(ROOT, target_is_directory=True)
            for path in (ROOT, link, Path("/"), Path("relative")):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    runtime.safe_directory(path, entry)

    @unittest.skipUnless(getattr(os, "geteuid", lambda: -1)() == 0, "Root needed to verify UID transition")
    def test_root_drops_identity_and_scopes_private_files(self):
        import pwd
        try:
            entry = pwd.getpwnam("nobody")
        except KeyError:
            self.skipTest("No nobody account available")
        with tempfile.TemporaryDirectory(prefix="autoslice-root-test-") as tmp:
            root = Path(tmp)
            root.chmod(0o755)
            config = root / "web.json"
            config.write_text(json.dumps({"data_dir": str(root / "data"),
                                          "log_dir": str(root / "logs")}), encoding="utf-8")
            config.chmod(0o600)
            token = root / "manager.token"
            token.write_text("x" * 40, encoding="utf-8")
            token.chmod(0o600)
            state = root / "state"
            env = dict(os.environ, AUTOSLICE_IN_CONTAINER="1", AUTOSLICE_RUN_USER="nobody",
                       AUTOSLICE_CONTAINER_STATE=str(state), FLASHRT_CONFIG=str(config),
                       AUTOSLICE_MANAGER_TOKEN_FILE=str(token))
            code = ("import os,json,sys; from pathlib import Path; "
                    "p=Path(os.environ['FLASHRT_DATA_DIR'])/'created'; p.write_text('ok'); "
                    "print(json.dumps([os.geteuid(),os.getgroups(),sys.executable,"
                    "os.environ['FLASHRT_CONFIG'],os.environ['AUTOSLICE_MANAGER_TOKEN_FILE']]))")
            command = [sys.executable, "-B", str(ROOT / "scripts/container_runtime.py"),
                       "--purpose", "production", "--", sys.executable, "-B", "-c", code]
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            uid, groups, executable, copied_config, copied_token = json.loads(result.stdout)
            self.assertEqual((uid, groups, executable), (entry.pw_uid, [], sys.executable))
            for path in (Path(copied_config), Path(copied_token), root / "data/created"):
                self.assertEqual(path.stat().st_uid, entry.pw_uid)
                self.assertEqual(path.stat().st_mode & 0o077, 0)
            self.assertEqual(config.stat().st_uid, 0)
            self.assertEqual(token.stat().st_uid, 0)

            demo_code = ("import os,json; print(json.dumps([os.geteuid(),"
                         "'FLASHRT_CONFIG' in os.environ,'AUTOSLICE_MANAGER_TOKEN_FILE' in os.environ]))")
            command = [sys.executable, "-B", str(ROOT / "scripts/container_runtime.py"),
                       "--purpose", "demo", "--", sys.executable, "-B", "-c", demo_code]
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [entry.pw_uid, False, False])

    @unittest.skipUnless(getattr(os, "geteuid", lambda: -1)() == 0 and shutil.which("ffmpeg")
                         and shutil.which("ffprobe"), "Root and FFmpeg required")
    def test_root_demo_and_direct_fixture_exit_cleanly(self):
        import pwd
        try:
            pwd.getpwnam("nobody")
        except KeyError:
            self.skipTest("No nobody account available")
        with tempfile.TemporaryDirectory(prefix="autoslice-demo-test-") as tmp:
            root = Path(tmp)
            root.chmod(0o755)
            env = dict(os.environ, AUTOSLICE_IN_CONTAINER="1", AUTOSLICE_RUN_USER="nobody",
                       AUTOSLICE_CONTAINER_STATE=str(root / "state"), AUTOSLICE_PYTHON=sys.executable,
                       AUTOSLICE_MANAGER_URL="http://127.0.0.1:1")
            commands = (["bash", str(ROOT / "bin/start_gui_demo.sh")],
                        [sys.executable, "-B", str(ROOT / "tests/gui_fixture.py")])
            for index, command in enumerate(commands):
                with self.subTest(command=command[0]):
                    log_path = root / ("demo-" + str(index) + ".log")
                    with log_path.open("w") as log:
                        proc = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT,
                                                start_new_session=True)
                        try:
                            deadline = time.monotonic() + 120
                            address = None
                            while time.monotonic() < deadline and proc.poll() is None:
                                for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                                    if line.startswith("GUI fixture:"):
                                        address = line.split()[2]
                                        break
                                if address:
                                    break
                                time.sleep(.2)
                            self.assertIsNotNone(address, log_path.read_text(encoding="utf-8", errors="replace"))
                            with urllib.request.urlopen(address + "/healthz", timeout=5) as response:
                                self.assertEqual(response.status, 200)
                            os.killpg(proc.pid, signal.SIGINT)
                            self.assertEqual(proc.wait(timeout=30), 0)
                            with self.assertRaises(OSError):
                                urllib.request.urlopen(address + "/healthz", timeout=2)
                        finally:
                            if proc.poll() is None:
                                proc.terminate()
                                try:
                                    proc.wait(timeout=30)
                                except subprocess.TimeoutExpired:
                                    proc.kill()
                                    proc.wait()

    @unittest.skipUnless(getattr(os, "geteuid", lambda: -1)() == 0, "Root needed to verify production startup")
    def test_root_production_connects_to_external_manager(self):
        import pwd
        try:
            entry = pwd.getpwnam("nobody")
        except KeyError:
            self.skipTest("No nobody account available")
        token = "x" * 40

        class Manager(BaseHTTPRequestHandler):
            def do_GET(self):
                authorized = (self.path == "/v1/status" and
                              self.headers.get("Authorization", "").startswith("Bearer " + token + "."))
                self.send_response(200 if authorized else 401)
                self.end_headers()
                self.wfile.write(b'{"status":"idle"}')

            def log_message(self, *_):
                pass

        manager = ThreadingHTTPServer(("127.0.0.1", 0), Manager)
        thread = threading.Thread(target=manager.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="autoslice-production-test-") as tmp:
                root = Path(tmp)
                root.chmod(0o755)
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                config, key = root / "web.json", root / "manager.token"
                config.write_text(json.dumps({"host": "127.0.0.1", "port": port, "api_keys": ["test-key"],
                                              "data_dir": str(root / "data"), "log_dir": str(root / "logs")}))
                key.write_text(token)
                config.chmod(0o600)
                key.chmod(0o600)
                env = {k: v for k, v in os.environ.items()
                       if not k.startswith(("FLASHRT_", "AUTOSLICE_", "SMARTSLICE_"))}
                env.update(AUTOSLICE_IN_CONTAINER="1", AUTOSLICE_RUN_USER="nobody",
                           AUTOSLICE_CONTAINER_STATE=str(root / "state"), AUTOSLICE_PYTHON=sys.executable,
                           AUTOSLICE_GUI_ENV="/dev/null", FLASHRT_CONFIG=str(config),
                           AUTOSLICE_MANAGER_URL=f"http://127.0.0.1:{manager.server_port}",
                           AUTOSLICE_MANAGER_TOKEN_FILE=str(key))

                def script(name):
                    return subprocess.run(["bash", str(ROOT / "bin" / name)], env=env,
                                          capture_output=True, text=True, timeout=90)

                result = script("stop_gui_linux.sh")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse((root / "state").exists())
                try:
                    result = script("start_gui_linux.sh")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    pid_file = root / "state/gui/web.pid"
                    pid = int(pid_file.read_text().split()[0])
                    self.assertEqual(Path(f"/proc/{pid}").stat().st_uid, entry.pw_uid)
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
                        self.assertEqual(response.status, 200)
                    self.assertFalse((root / "state/gui/manager.pid").exists())
                finally:
                    result = script("stop_gui_linux.sh")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                request = urllib.request.Request(f"http://127.0.0.1:{manager.server_port}/v1/status",
                                                 headers={"Authorization": "Bearer " + token + ".test"})
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
        finally:
            manager.shutdown()
            manager.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
