"""Linux-only local GUI fixture with simulated models and real FFmpeg."""
import http.cookiejar
import json
import os
import signal
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import unittest
from pathlib import Path

import test_v4 as fixture
import test_models_v4 as models

ROOT = Path(__file__).resolve().parents[1]
API_KEY = "gui-test-key-local-only"


class GuiFixture(unittest.TestCase):
    start_manager = fixture.V4Integration.start_manager
    stop_manager = fixture.V4Integration.stop_manager
    rows = fixture.V4Integration.rows
    assert_exclusive = fixture.V4Integration.assert_exclusive
    configure_registry = models.ModelIntegration.configure_registry
    media = models.ModelIntegration.media

    def setUp(self):
        fixture.V4Integration.setUp(self)
        self.materials = self.root / "materials"
        self.materials.mkdir()
        self.web_port = fixture.free_port()
        self.web_url = f"http://127.0.0.1:{self.web_port}"
        self.web = None
        self.web_log = (self.root / "web.log").open("w+")
        self.web_config = self.root / "web.json"
        self.web_config.write_text(json.dumps({
            "host": "127.0.0.1", "port": self.web_port, "data_dir": str(self.root / "data"),
            "log_dir": str(self.root / "logs"), "allowed_input_dirs": [str(self.materials)],
            "api_keys": [API_KEY]}), encoding="utf-8")
        self.web_env = dict(self.env, FLASHRT_CONFIG=str(self.web_config),
                            AUTOSLICE_MANAGER_URL=self.url, AUTOSLICE_MANAGER_TOKEN_FILE=str(self.token),
                            AUTOSLICE_PRESET_DIR=str(self.root / "presets"))
        self.cookies = http.cookiejar.CookieJar()
        self.browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
        self.start_web()

    def start_web(self):
        self.web = subprocess.Popen([sys.executable, str(ROOT / "code/service_v4.py")],
                                    env=self.web_env, stdout=self.web_log, stderr=subprocess.STDOUT)
        try:
            fixture.wait_for(lambda: self.call("/healthz")[0] == 200)
        except AssertionError:
            self.web_log.flush()
            self.web_log.seek(0)
            self.fail("Web service failed: " + self.web_log.read())

    def stop_web(self):
        if self.web and self.web.poll() is None:
            self.web.terminate()
            try:
                self.web.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.web.kill()
                self.web.wait()
        self.web = None

    def tearDown(self):
        self.stop_web()
        self.web_log.close()
        fixture.V4Integration.tearDown(self)

    def call(self, path, method="GET", data=None, headers=None, raw=False):
        h = {"X-AutoSlice-CSRF": "1"}
        if headers:
            h.update(headers)
        if data is not None and not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.web_url + path, data=data, method=method, headers=h)
        try:
            response = self.browser.open(req, timeout=120)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            body = response.read()
            if not raw:
                try:
                    body = json.loads(body)
                except ValueError:
                    pass
            return response.status, body, response.headers

    def login(self):
        status, _, _ = self.call("/ui/session", "POST", {"key": API_KEY})
        self.assertEqual(status, 200)

    def video(self, name):
        path = self.media(name, video=True)
        dest = self.materials / path.name
        path.rename(dest)
        return dest

    def wait_job(self, jid, states=("done", "failed", "cancelled")):
        return fixture.wait_for(lambda: (j if (j := self.call("/v1/jobs/" + jid)[1])["status"] in states else None),
                                seconds=120)


def run_demo():
    if sys.platform != "linux":
        raise SystemExit("The GUI demo requires Linux")
    if os.geteuid() == 0:
        sys.path.insert(0, str(ROOT))
        from scripts.container_runtime import run_as_container_user
        try:
            run_as_container_user("demo", [sys.executable, "-B", str(Path(__file__).resolve()), *sys.argv[1:]])
        except (OSError, ValueError, RuntimeError) as exc:
            raise SystemExit("Auto-Slice container startup: " + str(exc)) from None
    # Never let a demo use a production endpoint, token, or output directory.
    for key in list(os.environ):
        if key.startswith(("FLASHRT_", "AUTOSLICE_", "SMARTSLICE_")):
            del os.environ[key]
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    test = GuiFixture()
    test.proc = test.web = test.log = test.web_log = test.temp = None
    try:
        test.setUp()
        test.stop_web()
        test.stop_manager()
        test.configure_registry()
        test.stop_manager()
        parameters = test.config["model_registry"]["editor"]["parameters"]
        parameters["accuracy"] = parameters.pop("quality")
        test.start_manager()
        for name in ("示例视频一", "示例视频二", "示例视频三"):
            test.video(name)
        test.start_web()
        print("GUI fixture:", test.web_url, "API key:", API_KEY, flush=True)
        while True:
            signal.pause()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            test.stop_web()
        finally:
            try:
                test.stop_manager()
            finally:
                for stream in (test.web_log, test.log):
                    if stream:
                        stream.close()
                if test.temp:
                    test.temp.cleanup()


if __name__ == "__main__":
    run_demo()
