"""Client for the local Model Manager lease API."""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit


class ManagerClientError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class ManagerClient:
    def __init__(self, url, token=None, token_file=None):
        parsed = urlsplit(url)
        if (parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in ("", "/")):
            raise ValueError("Manager URL must be a plain HTTP origin")
        self.url = url.rstrip("/")
        token_file = token_file or os.environ.get("AUTOSLICE_MANAGER_TOKEN_FILE")
        self.token = token or (Path(token_file).read_text(encoding="utf-8").strip() if token_file else
                               os.environ.get("AUTOSLICE_MANAGER_TOKEN", ""))
        if len(self.token) < 32 or not re.fullmatch(r"[A-Za-z0-9_-]+", self.token):
            raise ValueError("Set AUTOSLICE_MANAGER_TOKEN or provide a manager token file")
        self.session = uuid.uuid4().hex
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        self.stop_heartbeat = threading.Event()
        self.thread = None
        self.leased = False
        self.release_timeout = 900

    def credential(self, task=None):
        return ".".join([self.token, self.session] + ([task] if task else []))

    def request(self, path, method="GET", timeout=10, task=None, payload=None):
        headers = {"Authorization": "Bearer " + self.credential(task)}
        data = b"" if method == "POST" else None
        if payload is not None:
            data = json.dumps(payload, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, method=method,
                                     data=data, headers=headers)
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return json.loads(r.read(1024 * 1024))
        except urllib.error.HTTPError as exc:
            try:
                message = json.loads(exc.read(65536)).get("error", "Manager request failed")
            except (ValueError, AttributeError):
                message = "Manager request failed"
            raise ManagerClientError(message, exc.code) from exc
        except (OSError, urllib.error.URLError, ValueError) as exc:
            raise ManagerClientError("Cannot reach Model Manager: " + type(exc).__name__) from exc

    def catalog(self):
        return self.request("/v1/registry")["models"]

    def validate(self, selection=None, snapshot=None, stages=None):
        payload = ({"snapshot": snapshot} if snapshot is not None else
                   {"models": {} if selection is None else selection, "stages": {} if stages is None else stages})
        return self.request("/v1/models/validate", "POST", timeout=600, payload=payload)

    def bind(self, task, snapshot):
        return self.request("/v1/tasks/bind", "POST", timeout=600, task=task, payload={"snapshot": snapshot})

    def acquire(self, wait_seconds=300):
        end = time.monotonic() + wait_seconds
        while True:
            try:
                reply = self.request("/v1/lease/acquire", "POST", timeout=5)
                break
            except ManagerClientError as exc:
                if exc.status != 409 or time.monotonic() >= end:
                    raise
                time.sleep(min(1, max(0, end - time.monotonic())))
        self.leased = True
        interval = max(.2, reply["lease_seconds"] / 3)
        self.stop_heartbeat.clear()

        def heartbeat():
            while not self.stop_heartbeat.wait(interval):
                try:
                    self.request("/v1/lease/renew", "POST", timeout=min(5, interval))
                except ManagerClientError:
                    # An inference request holds the server lock until it has drained.
                    pass

        self.thread = threading.Thread(target=heartbeat, daemon=True)
        self.thread.start()

    def activate(self, role, task, timeout):
        return self.request("/v1/models/activate/" + role, "POST", timeout=timeout, task=task)

    def release(self):
        if not self.leased:
            return None
        self.stop_heartbeat.set()
        if self.thread:
            self.thread.join(timeout=6)
        try:
            return self.request("/v1/lease/release", "POST", timeout=self.release_timeout)
        finally:
            self.leased = False

    def environment(self, models, task, timeout=900, stage_model=None):
        env = dict(os.environ)
        env.pop("AUTOSLICE_V4_STAGE_MODEL", None)
        for role, model in models.items():
            prefix = "FLASHRT_" + role.upper() + "_"
            env[prefix + "BASE_URL"] = self.url + "/" + role
            env[prefix + "MODEL"] = model["model_id"]
            env[prefix + "BUNDLE"] = model["revision"]
            env[prefix + "LAUNCH_SHA256"] = model["launch_sha256"]
            env[prefix + "API_KEY"] = self.credential(task)
            for key, value in model.get("application_parameters", {}).items():
                env["FLASHRT_" + key.upper()] = json.dumps(value) if not isinstance(value, str) else value
        env["FLASHRT_REQUEST_TIMEOUT"] = str(timeout)
        if stage_model:
            env["AUTOSLICE_V4_STAGE_MODEL"] = json.dumps(stage_model, allow_nan=False)
        return env
