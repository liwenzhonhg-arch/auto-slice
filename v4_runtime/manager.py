"""Single-owner FlashRT process manager and authenticated local HTTP proxy.

Linux only. All model commands come from the host configuration.
"""
import argparse
from collections import OrderedDict
import fcntl
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .model_registry import ModelRegistry
from .processes import (external_processes, fingerprint, group_processes, group_usage,
                        member_identities, process_info, same_process, verified_members)

ROLES = ("asr", "llm", "embedding")
ROUTES = {
    "asr": {("GET", "/v1/models"), ("GET", "/v1/audio/spec"), ("POST", "/v1/audio/transcriptions")},
    "llm": {("GET", "/v1/models"), ("POST", "/v1/chat/completions")},
    "embedding": {("GET", "/v1/models"), ("POST", "/v1/embeddings")},
}
MAX_BODY = 32 * 1024 * 1024
MAX_RESPONSE = 128 * 1024 * 1024


class ManagerError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def atomic_json(path, value):
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, allow_nan=False)
        f.write("\n")
    os.replace(tmp, path)


def mem_available_bytes():
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                fields = line.split()
                return int(fields[1]) * 1024 if len(fields) >= 2 else None
    except (OSError, ValueError):
        pass
    return None


def read_config(path):
    path = Path(path).resolve()
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict) or set(cfg.get("models", {})) != set(ROLES):
        raise ValueError("Configure exactly asr, llm and embedding models")
    host = ipaddress.ip_address(cfg.get("listen_host", "127.0.0.1"))
    if host.is_unspecified or host.is_multicast or not (host.is_loopback or host.is_private):
        raise ValueError("Listen on a specific loopback or private host address")
    networks = [ipaddress.ip_network(n) for n in cfg.get("allowed_clients", ["127.0.0.0/8", "::1/128"])]
    if not networks:
        raise ValueError("At least one allowed client network is required")
    runtime_env = {k: v for k, v in os.environ.items()
                   if (k.startswith(("FLASHRT_", "SPERT_", "SPACEMIT_")) or k in ("LD_LIBRARY_PATH", "LD_PRELOAD"))
                   and not re.search(r"(TOKEN|KEY|PASSWORD|SECRET)", k, re.IGNORECASE)}
    for role, model in cfg["models"].items():
        url = urlsplit(model["base_url"])
        if (url.scheme != "http" or not url.hostname or not ipaddress.ip_address(url.hostname).is_loopback
                or not url.port or url.path not in ("", "/") or url.query or url.fragment or url.username):
            raise ValueError(role + ": base_url must be a loopback HTTP address with a port")
        model["base_url"] = model["base_url"].rstrip("/")
        if not all(isinstance(model.get(k), str) and model[k].strip() for k in ("model_id", "revision")):
            raise ValueError(role + ": model_id and revision are required")
        argv = model.get("argv")
        if not isinstance(argv, list) or not argv or any(not isinstance(a, str) or not a or "\0" in a for a in argv):
            raise ValueError(role + ": argv must be a nonempty string array")
        launch = json.dumps({"argv": argv, "runtime_env": runtime_env}, sort_keys=True, separators=(",", ":"))
        model["launch_sha256"] = hashlib.sha256(launch.encode("utf-8")).hexdigest()
        if role == "asr" and model.get("probe_audio"):
            audio = Path(model["probe_audio"]).expanduser()
            audio = (path.parent / audio).resolve() if not audio.is_absolute() else audio.resolve()
            if not audio.is_file() or audio.stat().st_size > 2 * 1024 * 1024:
                raise ValueError("ASR probe_audio must be a WAV file of at most 2 MiB")
            model["probe_audio"] = str(audio)
    urls = [m["base_url"] for m in cfg["models"].values()]
    if len(set(urls)) != len(urls):
        raise ValueError("Each model needs a distinct endpoint")
    cfg["listen_host"] = str(host)
    cfg["allowed_clients"] = networks
    cfg["listen_port"] = int(cfg.get("listen_port", 8799))
    if not 1 <= cfg["listen_port"] <= 65535:
        raise ValueError("Invalid listen_port")
    for key, default in (("startup_timeout", 180), ("stop_timeout", 30), ("kill_timeout", 10),
                         ("request_timeout", 600), ("drain_seconds", 30), ("lease_seconds", 120)):
        value = cfg.get(key, default)
        if type(value) not in (int, float) or not 0 < value <= 86400:
            raise ValueError("Invalid " + key)
        cfg[key] = value
    cfg["resident_mode"] = cfg.get("resident_mode", "serial")
    if cfg["resident_mode"] not in ("serial", "resident"):
        raise ValueError("resident_mode must be serial or resident")
    cfg["max_resident_models"] = cfg.get("max_resident_models", 2)
    if type(cfg["max_resident_models"]) is not int or not 1 <= cfg["max_resident_models"] <= len(ROLES):
        raise ValueError("max_resident_models must be between 1 and 3")
    cfg["memory_reserve_bytes"] = cfg.get("memory_reserve_bytes", 1024 * 1024 * 1024)
    if type(cfg["memory_reserve_bytes"]) is not int or cfg["memory_reserve_bytes"] < 0:
        raise ValueError("memory_reserve_bytes must be a nonnegative integer")
    state = Path(cfg.get("state_dir", "~/.local/state/auto-slice-v4")).expanduser()
    cfg["state_dir"] = (path.parent / state).resolve() if not state.is_absolute() else state.resolve()
    token = os.environ.get("AUTOSLICE_MANAGER_TOKEN")
    if not token:
        token_path = Path(cfg["token_file"]).expanduser()
        if not token_path.is_absolute():
            token_path = path.parent / token_path
        st = token_path.stat()
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("Token file must be owned by the current user and private")
        token = token_path.read_text(encoding="utf-8").strip()
    if len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise ValueError("Manager token must contain at least 32 URL-safe characters")
    cfg["token"] = token
    cfg["external_process_names"] = cfg.get("external_process_names", ["flashcli"])
    cfg["config_dir"] = path.parent
    cfg["runtime_env"] = runtime_env
    return cfg


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def open_upstream(url, method="GET", data=None, content_type=None, timeout=5, key=None, probe=False,
                  accept="application/json"):
    headers = {"Accept": accept}
    if content_type:
        headers["Content-Type"] = content_type
    if key:
        headers["Authorization"] = "Bearer " + key
    if probe:
        headers["X-Auto-Slice-Readiness"] = "1"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        return OPENER.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        return exc


def upstream(url, method="GET", data=None, content_type=None, timeout=5, key=None, probe=False):
    response = open_upstream(url, method, data, content_type, timeout, key, probe)
    with response:
        body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("Upstream response exceeds the size limit")
        return response.status, body, response.headers.get("Content-Type", "application/json")


def set_response_timeout(response, seconds):
    """Bound the next blocking read on urllib's underlying socket."""
    root = getattr(response, "fp", None)
    pending, seen = [root], set()
    while pending:
        obj = pending.pop()
        if obj is None or id(obj) in seen:
            continue
        seen.add(id(obj))
        sock = getattr(obj, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(max(0.001, seconds))
            return True
        for name in ("fp", "raw", "_sock"):
            child = getattr(obj, name, None)
            if child is not None and not hasattr(child, "settimeout"):
                pending.append(child)
    return False


class SSEMetrics:
    """Observe OpenAI-compatible SSE without changing bytes sent to the client."""
    def __init__(self):
        self.pending = bytearray()
        self.data = []
        self.first_content_seconds = None
        self.usage = {}
        self.server_metrics = {}
        self.done_seen = False
        self.finish_reasons = []
        self.error_event = False

    def feed(self, chunk, started):
        self.pending.extend(chunk)
        while b"\n" in self.pending:
            line, _, rest = self.pending.partition(b"\n")
            self.pending = bytearray(rest)
            line = line.rstrip(b"\r")
            if not line:
                self.finish_event(started)
            elif line.startswith(b"data:"):
                self.data.append(line[5:].lstrip(b" "))

    def finish_event(self, started):
        if not self.data:
            return
        payload = b"\n".join(self.data)
        self.data.clear()
        if payload == b"[DONE]":
            self.done_seen = True
            return
        try:
            event = json.loads(payload.decode("utf-8"))
        except (UnicodeError, ValueError):
            return
        if not isinstance(event, dict):
            return
        if isinstance(event.get("error"), dict):
            self.error_event = True
        usage = event.get("usage")
        if isinstance(usage, dict):
            self.usage = usage
        for key in ("timing", "timings", "performance", "metrics"):
            value = event.get(key)
            if isinstance(value, dict):
                self.server_metrics[key] = value
        for key in ("ttft_ms", "ttft_seconds", "prefill_tps", "decode_tps",
                    "prefill_tokens_per_second", "decode_tokens_per_second",
                    "native_call_count", "native_calls", "native_invocations"):
            if key in event:
                self.server_metrics[key] = event[key]
        choices = event.get("choices")
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            reason = choice.get("finish_reason")
            if isinstance(reason, str) and reason:
                self.finish_reasons.append(reason)
            delta = choice.get("delta")
            content = delta.get("content") if isinstance(delta, dict) else None
            if isinstance(content, str) and content:
                if self.first_content_seconds is None:
                    self.first_content_seconds = time.monotonic() - started
                break


def probe_wav():
    """A short valid PCM input for the ASR readiness request."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(b"".join(struct.pack("<h", int(3000 * math.sin(2 * math.pi * 440 * n / 16000)))
                                   for n in range(16000)))
    return buf.getvalue()


def probe_request(role, model):
    if role == "asr":
        audio = Path(model["probe_audio"]).read_bytes() if model.get("probe_audio") else probe_wav()
        boundary = "autoslice-probe-" + uuid.uuid4().hex
        fields = [("model", model["model_id"]), ("response_format", "verbose_json"),
                  ("timestamp_granularities[]", "word"), ("timestamp_granularities[]", "segment")]
        parts = [(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
                 for k, v in fields]
        parts += [(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"probe.wav\"\r\n"
                   "Content-Type: audio/wav\r\n\r\n").encode(), audio, f"\r\n--{boundary}--\r\n".encode()]
        return "/v1/audio/transcriptions", b"".join(parts), "multipart/form-data; boundary=" + boundary
    body = ({"model": model["model_id"], "messages": [{"role": "user", "content": "Hello"}],
             "max_tokens": 1, "stream": False} if role == "llm" else
            {"model": model["model_id"], "input": "ready"})
    return ("/v1/chat/completions" if role == "llm" else "/v1/embeddings",
            json.dumps(body).encode(), "application/json")


class Controller:
    def __init__(self, cfg):
        self.cfg = cfg
        self.registry = ModelRegistry(cfg, cfg["config_dir"], cfg["runtime_env"])
        # Linux abstract sockets share the host network namespace and are
        # released automatically if the manager exits.
        self.singleton = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.singleton.bind("\0auto-slice-v4-flashrt-manager")
        except OSError as exc:
            self.singleton.close()
            raise RuntimeError("Another Auto-Slice Model Manager is running") from exc
        self.current_cpu = None
        self.ready_at = None
        self.last_external_check = 0
        self.root = cfg["state_dir"]
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = self.root.stat()
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("Manager state directory must be owned by the current user and private")
        self.lock_file = (self.root / "manager.lock").open("a+")
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.lock_file.close()
            raise RuntimeError("Another Model Manager owns this state directory") from exc
        self.lock = threading.RLock()
        self.owner = None
        self.deadline = 0
        self.role = None
        self.active_model = None
        self.operation = None
        self.bindings = {}
        self.proc = None
        self.identity = None
        self.residents = OrderedDict()
        self.log_handle = None
        self.last_role = None
        self.last_model = None
        self.stats = {}
        self.owned_path = self.root / "owned.json"
        self.pid_path = self.root / "manager.json"
        self.recover_owned()
        atomic_json(self.pid_path, fingerprint(os.getpid()))

    def event(self, kind, task=None, **fields):
        row = {"time": time.time(), "kind": kind, "session": self.owner, "task": task, **fields}
        with (self.root / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")

    def recover_owned(self):
        if not self.owned_path.exists():
            return
        saved = json.loads(self.owned_path.read_text(encoding="utf-8"))
        records = saved.get("models") if isinstance(saved, dict) else None
        if records is None:
            records = [saved]
        for row in records:
            ident = row.get("identity")
            if same_process(ident):
                if ident["uid"] != os.getuid() or ident["group"] != ident["pid"] or ident["session"] != ident["pid"]:
                    raise RuntimeError("Invalid saved process identity; manual inspection required")
                self.residents[self.process_key(row["role"], {"model_id": str(ident["pid"]),
                    "revision": "recovery", "launch_sha256": str(ident["start"])})] = {
                        "role": row["role"], "model": {}, "model_id": None,
                        "proc": None, "log_handle": None, "identity": ident, "estimate_bytes": None}
            elif group_processes(ident["pid"]):
                raise RuntimeError("An unverified process group remains; inspect it before starting the manager")
        while self.residents:
            key = next(iter(self.residents))
            self._select_resident(key)
            self.stop_model("recover")
        self.owned_path.unlink(missing_ok=True)

    def task_stats(self, task):
        return self.stats["by_task"].setdefault(task, {"loads": 0, "load_seconds": 0.0,
            "http_requests": 0, "readiness_probes": 0, "inference_requests": 0,
            "resident_hits": 0, "resident_fallbacks": 0,
            "readiness_inference_seconds": 0.0,
            "inference_seconds": 0.0, "input_tokens": None, "output_tokens": None})

    def sample(self):
        proc = self.proc
        usage = group_usage(proc.pid) if proc else None
        residents = self.resident_processes()
        if usage:
            self.current_cpu = max(self.current_cpu or 0, usage["cpu_seconds"])
            if self.owner and self.stats:
                total_rss = sum(row["usage"]["rss_bytes"] for row in residents) or usage["rss_bytes"]
                self.stats["peak_model_rss_bytes"] = max(self.stats["peak_model_rss_bytes"] or 0, total_rss)
        return usage

    @staticmethod
    def process_key(role, model):
        return role, model["model_id"], model["revision"], model["launch_sha256"]

    def resident_processes(self):
        rows, seen = [], set()
        for record in tuple(self.residents.values()):
            ident = record.get("identity")
            if ident and ident["pid"] not in seen and same_process(ident):
                usage = group_usage(ident["pid"])
                if usage:
                    rows.append(dict(role=record["role"], model_id=record.get("model_id"),
                                     pid=ident["pid"], usage=usage,
                                     estimate_bytes=record.get("estimate_bytes")))
                    seen.add(ident["pid"])
        if self.identity and self.identity["pid"] not in seen and same_process(self.identity):
            usage = group_usage(self.identity["pid"])
            if usage:
                model = self.active_model or {}
                rows.append(dict(role=self.role, model_id=model.get("model_id"), pid=self.identity["pid"],
                                 usage=usage, estimate_bytes=model.get("resident_peak_bytes")))
        return rows

    def _write_owned(self):
        records = []
        for row in self.residents.values():
            if row.get("identity"):
                records.append({"role": row["role"], "identity": row["identity"]})
        if self.identity and self.role and not any(r["identity"]["pid"] == self.identity["pid"] for r in records):
            records.append({"role": self.role, "identity": self.identity})
        if records:
            atomic_json(self.owned_path, {"models": records})
        else:
            self.owned_path.unlink(missing_ok=True)

    def _remember_active(self):
        if not self.identity or not self.active_model:
            return
        key = self.process_key(self.role, self.active_model)
        self.residents[key] = {"role": self.role, "model": self.active_model,
                               "model_id": self.active_model["model_id"],
                               "estimate_bytes": self.active_model.get("resident_peak_bytes"),
                               "proc": self.proc, "log_handle": self.log_handle,
                               "identity": self.identity, "ready_at": self.ready_at}
        self.residents.move_to_end(key)
        self._write_owned()

    def _select_resident(self, key):
        row = self.residents[key]
        self.proc, self.log_handle = row["proc"], row["log_handle"]
        self.identity, self.role, self.active_model = row["identity"], row["role"], row["model"]
        self.ready_at = row.get("ready_at")
        self.residents.move_to_end(key)

    def stop_all_models(self, reason):
        while self.residents:
            key = next(iter(self.residents))
            self._select_resident(key)
            self.stop_model(reason)
        if self.identity:
            self.stop_model(reason)

    def resident_admission(self, model):
        estimate = model.get("resident_peak_bytes")
        available = mem_available_bytes()
        if type(estimate) is not int or estimate <= 0 or available is None:
            return False
        current = {p["pid"]: p["usage"]["rss_bytes"] for p in self.resident_processes()}
        growth = estimate
        for row in self.residents.values():
            peak = row.get("estimate_bytes")
            ident = row.get("identity")
            if type(peak) is not int or peak <= 0 or not ident:
                return False
            growth += max(0, peak - current.get(ident["pid"], 0))
        return available >= self.cfg["memory_reserve_bytes"] + growth

    def stop_model(self, reason):
        previous = self.operation
        self.operation = {"state": "unloading", "role": self.role, "started_at": time.time(), "reason": reason}
        try:
            return self._stop_model(reason)
        finally:
            self.operation = previous

    def _stop_model(self, reason):
        if not self.identity:
            return
        ident, role = self.identity, self.role
        self.sample()
        group = ident["pid"]
        members = group_processes(group)
        if members:
            if not same_process(ident) or any(p["uid"] != os.getuid() for p in members):
                raise ManagerError(503, "Cannot verify ownership of the remaining model process group")
            known = member_identities(members)
            start = time.monotonic()
            try:
                os.killpg(group, signal.SIGTERM)
            except ProcessLookupError:
                pass
            end = start + self.cfg["stop_timeout"]
            while group_processes(group) and time.monotonic() < end:
                time.sleep(.05)
            remaining = group_processes(group)
            if remaining:
                if not verified_members(remaining, known, os.getuid()):
                    raise ManagerError(503, "Cannot verify the remaining model process group before stopping it")
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                end = time.monotonic() + self.cfg["kill_timeout"]
                while group_processes(group) and time.monotonic() < end:
                    time.sleep(.05)
            if group_processes(group):
                raise ManagerError(503, "Owned model process group did not exit")
            elapsed = time.monotonic() - start
        else:
            elapsed = 0.0
        if self.proc:
            self.proc.poll()
        if self.log_handle:
            self.log_handle.close()
        stopped_pid = ident["pid"]
        for key, row in list(self.residents.items()):
            if row.get("identity", {}).get("pid") == stopped_pid:
                self.residents.pop(key)
        self.proc = self.log_handle = self.identity = self.role = None
        self.active_model = None
        self.ready_at = None
        self._write_owned()
        if self.owner and self.stats:
            self.stats["unload_seconds"] += elapsed
            if self.current_cpu is not None:
                self.stats["model_cpu_seconds_sampled"] = (self.stats["model_cpu_seconds_sampled"] or 0) + self.current_cpu
        self.current_cpu = None
        self.event("unload", role=role, seconds=elapsed, reason=reason)

    def check_external(self, owned_group=None, owned_role=None):
        owned_groups = {row["identity"]["pid"] for row in self.residents.values() if row.get("identity")}
        if owned_group:
            owned_groups.add(owned_group)
        found = external_processes(self.cfg["external_process_names"], owned_groups)
        if found:
            raise ManagerError(409, "External FlashRT serving processes detected: " + json.dumps(found))
        owned_roles = {row["role"] for row in self.residents.values()}
        if owned_role:
            owned_roles.add(owned_role)
        for role, model in self.cfg["models"].items():
            if role in owned_roles:
                continue
            url = urlsplit(model["base_url"])
            try:
                with socket.create_connection((url.hostname, url.port), timeout=.25):
                    raise ManagerError(409, f"External listener on the {role} endpoint")
            except OSError:
                pass

    def model_key(self, role):
        model = self.active_model or self.cfg["models"][role]
        name = model.get("api_key_env")
        return os.environ.get(name) if name else None

    def ready(self, role, task):
        model = self.active_model
        for path in (("/v1/models", "/v1/audio/spec") if role == "asr" else ("/v1/models",)):
            try:
                self.stats["http_requests"] += 1
                self.stats["readiness_probes"] += 1
                if task:
                    ts = self.task_stats(task)
                    ts["http_requests"] += 1
                    ts["readiness_probes"] += 1
                status, body, _ = upstream(model["base_url"] + path, timeout=1, key=self.model_key(role))
                if status in (404, 405):
                    continue
                if status != 200:
                    return False
                obj = json.loads(body)
                rows = obj.get("data") if path == "/v1/models" else obj.get("models")
                return isinstance(rows, list) and any(isinstance(r, dict) and r.get("id") == model["model_id"] for r in rows)
            except (OSError, ValueError, urllib.error.URLError, AttributeError):
                return False
        return False

    def confirm_inference(self, role, task, deadline):
        model = self.active_model
        path, body, content_type = probe_request(role, model)
        self.stats["http_requests"] += 1
        self.stats["readiness_probes"] += 1
        ts = self.task_stats(task) if task else None
        if ts:
            ts["http_requests"] += 1
            ts["readiness_probes"] += 1
        started = time.monotonic()
        try:
            remaining = deadline - started
            if remaining <= 0:
                raise ManagerError(503, f"{role} startup timeout before inference readiness check")
            try:
                status, data, _ = upstream(model["base_url"] + path, "POST", body, content_type,
                                           min(remaining, self.cfg["request_timeout"]), self.model_key(role), probe=True)
            except (OSError, ValueError, urllib.error.URLError) as exc:
                time.sleep(self.cfg["drain_seconds"])
                raise ManagerError(503, f"{role} readiness request failed") from exc
            try:
                obj = json.loads(data)
                if status != 200 or not isinstance(obj, dict):
                    raise ValueError("Invalid response")
                if role == "asr":
                    valid = isinstance(obj.get("text"), str)
                    actual = (obj.get("x_gateway") or {}).get("model")
                elif role == "llm":
                    valid = (isinstance(obj.get("choices"), list) and bool(obj["choices"])
                             and isinstance(obj["choices"][0].get("message"), dict))
                    actual = obj.get("model")
                else:
                    rows = obj.get("data")
                    vector = rows[0].get("embedding") if isinstance(rows, list) and rows else None
                    valid = (isinstance(vector, list) and bool(vector) and any(vector)
                             and all(type(v) in (int, float) and math.isfinite(v) for v in vector))
                    actual = obj.get("model")
                if not valid or actual and actual != model["model_id"]:
                    raise ValueError("Invalid response")
            except (ValueError, TypeError, AttributeError, KeyError) as exc:
                raise ManagerError(503, f"{role} inference readiness check returned an invalid response (HTTP {status})") from exc
        finally:
            elapsed = time.monotonic() - started
            self.stats["readiness_inference_seconds"] += elapsed
            if ts:
                ts["readiness_inference_seconds"] += elapsed
            self.event("readiness_inference", task, role=role, seconds=elapsed)

    def resolve_task_model(self, role, task):
        snapshot = self.bindings.get(task)
        choice = snapshot["models"][role] if snapshot else None
        try:
            return self.registry.resolve(role, choice, verify=True)
        except ValueError as exc:
            raise ManagerError(422, str(exc)) from exc

    def ensure(self, role, task=None):
        previous = self.operation
        self.operation = {"state": "checking", "role": role, "started_at": time.time(), "task": task}
        try:
            return self._ensure(role, task)
        finally:
            self.operation = previous

    def _ensure(self, role, task=None):
        model = self.resolve_task_model(role, task)
        identity = (role, model["model_id"], model["revision"], model["launch_sha256"])
        if self.cfg["resident_mode"] == "resident":
            self._remember_active()
            if identity in self.residents:
                self._select_resident(identity)
                if self.proc and self.proc.poll() is None and same_process(self.identity):
                    if time.monotonic() - self.last_external_check > 2:
                        try:
                            self.check_external(self.proc.pid, self.role)
                        except ManagerError:
                            self.stop_all_models("external_resource_detected")
                            raise
                        self.last_external_check = time.monotonic()
                    self.active_model = model
                    self.residents[identity]["model"] = model
                    return
                self.stop_model("process_exited")
            if not self.resident_admission(model):
                self.stop_all_models("resident_memory_fallback")
                if self.owner and self.stats:
                    self.stats["resident_fallbacks"] += 1
                    if task:
                        self.task_stats(task)["resident_fallbacks"] += 1
                self.event("resident_fallback", task, role=role, reason="memory estimate or MemAvailable budget")
                estimate = model.get("resident_peak_bytes")
                available = mem_available_bytes()
                if (type(estimate) is int and estimate > 0 and available is not None
                        and available < self.cfg["memory_reserve_bytes"] + estimate):
                    self.event("resident_rejected", task, role=role,
                               available_bytes=available, estimate_bytes=estimate,
                               reserve_bytes=self.cfg["memory_reserve_bytes"])
                    raise ManagerError(503, "Insufficient MemAvailable for the model and configured reserve")
                return self._start_model(role, task, model, identity, keep_resident=False)
            # A role has one configured endpoint, so two identities for that role cannot coexist.
            for key, row in list(self.residents.items()):
                if row["role"] == role:
                    self._select_resident(key)
                    self.stop_model("resident_same_role_switch")
            while len(self.residents) >= self.cfg["max_resident_models"]:
                key = next(iter(self.residents))
                self._select_resident(key)
                self.stop_model("resident_capacity")
            return self._start_model(role, task, model, identity, keep_resident=True)
        if self.residents:
            self.stop_all_models("serial_policy")
        return self._ensure_single(role, task, model, identity)

    def _ensure_single(self, role, task, model, identity):
        active = self.active_model
        active_identity = ((self.role, active["model_id"], active["revision"], active["launch_sha256"])
                           if active else None)
        if active_identity == identity and self.proc and self.proc.poll() is None:
            if time.monotonic() - self.last_external_check > 2:
                try:
                    self.check_external(self.proc.pid, self.role)
                except ManagerError:
                    self.stop_model("external_resource_detected")
                    raise
                self.last_external_check = time.monotonic()
            self.active_model = model
            return
        if self.identity:
            self.stop_model("switch" if active_identity != identity else "process_exited")
        return self._start_model(role, task, model, identity, keep_resident=False)

    def _start_model(self, role, task, model, identity, keep_resident):
        self.operation = {"state": "loading", "role": role, "started_at": time.time(), "task": task}
        self.check_external()
        start = time.monotonic()
        log = (self.root / (role + ".log")).open("ab", buffering=0)
        try:
            env = {k: v for k, v in os.environ.items()
                   if k not in ("AUTOSLICE_MANAGER_TOKEN", "AUTOSLICE_MANAGER_TOKEN_FILE")}
            proc = subprocess.Popen(model["argv"], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True, close_fds=True, env=env)
        except OSError as exc:
            log.close()
            self.event("load_failed", task, role=role, reason=type(exc).__name__)
            raise ManagerError(503, f"Cannot start {role}: {type(exc).__name__}") from exc
        self.proc, self.log_handle, self.role, self.active_model = proc, log, role, model
        try:
            self.identity = fingerprint(proc.pid)
            self._write_owned()
            deadline = start + self.cfg["startup_timeout"]
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise ManagerError(503, f"{role} exited during startup, code {proc.returncode}")
                if self.ready(role, task):
                    self.confirm_inference(role, task, deadline)
                    elapsed = time.monotonic() - start
                    self.ready_at = time.time()
                    self.stats["loads"] += 1
                    self.stats["load_seconds"] += elapsed
                    if task:
                        ts = self.task_stats(task)
                        ts["loads"] += 1
                        ts["load_seconds"] += elapsed
                    self.sample()
                    self.last_external_check = time.monotonic()
                    if self.last_model and self.last_model != identity:
                        self.stats["switches"] += 1
                    self.last_role = role
                    self.last_model = identity
                    self.event("load", task, role=role, model_id=model["model_id"],
                               launch_sha256=model["launch_sha256"], seconds=elapsed, usage=group_usage(proc.pid))
                    if keep_resident:
                        self._remember_active()
                    return
                time.sleep(.1)
            raise ManagerError(503, f"{role} did not become ready before the startup timeout")
        except Exception as exc:
            if self.identity:
                self.stop_model("startup_failed")
            else:
                # The child exited before its identity could be recorded.
                proc.poll()
                log.close()
                self.proc = self.log_handle = self.role = self.active_model = None
            self.event("load_failed", task, role=role, reason=type(exc).__name__)
            if isinstance(exc, ManagerError):
                raise
            raise ManagerError(503, f"Cannot verify {role} startup") from exc

    def expire(self):
        if self.owner and time.monotonic() >= self.deadline:
            self.stop_all_models("lease_expired")
            self.event("lease_expired")
            self.owner = self.last_role = self.last_model = None
            self.bindings.clear()
            self.stats = {}

    def require_owner(self, session):
        self.expire()
        if self.owner != session:
            raise ManagerError(409, "Acquire the model lease before using the service")

    def touch(self):
        self.deadline = time.monotonic() + self.cfg["lease_seconds"]

    def acquire(self, session):
        if not self.lock.acquire(blocking=False):
            raise ManagerError(409, "Model Manager is busy")
        try:
            self.expire()
            if self.owner and self.owner != session:
                raise ManagerError(409, "Model lease is held by another task")
            if not self.owner:
                self.owner, self.last_role, self.last_model = session, None, None
                self.stats = {"loads": 0, "switches": 0, "load_seconds": 0.0, "unload_seconds": 0.0,
                              "inference_seconds": 0.0, "http_requests": 0, "input_tokens": None,
                              "output_tokens": None, "peak_model_rss_bytes": None,
                              "resident_hits": 0, "resident_fallbacks": 0,
                              "model_cpu_seconds_sampled": None, "readiness_probes": 0,
                              "readiness_inference_seconds": 0.0,
                              "inference_requests": 0, "by_task": {}}
                self.event("lease_acquired")
            self.touch()
            return {"lease_seconds": self.cfg["lease_seconds"]}
        finally:
            self.lock.release()

    def activate(self, session, task, role):
        with self.lock:
            self.require_owner(session)
            model = self.resolve_task_model(role, task)
            key = self.process_key(role, model)
            resident = self.residents.get(key) if self.cfg["resident_mode"] == "resident" else None
            resident_pid = resident["identity"]["pid"] if resident and resident.get("identity") else None
            self.ensure(role, task)
            if resident_pid and self.identity and self.identity["pid"] == resident_pid:
                self.stats["resident_hits"] += 1
                if task:
                    self.task_stats(task)["resident_hits"] += 1
                self.event("resident_hit", task, role=role, model_id=model["model_id"])
            self.touch()
            return {"role": role}

    def validate(self, request):
        try:
            return self.registry.snapshot(request)
        except (ValueError, TypeError) as exc:
            raise ManagerError(422, str(exc)) from exc

    def bind(self, session, task, request):
        with self.lock:
            self.require_owner(session)
            snapshot = self.validate(request)
            if task in self.bindings and self.bindings[task] != snapshot:
                raise ManagerError(409, "Task model snapshot is already bound")
            self.bindings[task] = snapshot
            self.touch()
            return snapshot

    def renew(self, session):
        with self.lock:
            self.require_owner(session)
            self.touch()
            return {"lease_seconds": self.cfg["lease_seconds"]}

    def release(self, session):
        with self.lock:
            self.require_owner(session)
            self.stop_all_models("lease_released")
            self.event("lease_released")
            result = dict(self.stats)
            self.owner = self.last_role = self.last_model = None
            self.bindings.clear()
            self.stats = {}
            return result

    def relay_sse(self, response, handler, started):
        tracker = SSEMetrics()
        total = 0
        reader = getattr(response, "read1", None) or response.read
        deadline = started + self.cfg["request_timeout"]
        handler.begin_sse(response.status, response.headers.get("Content-Type", "text/event-stream"))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Upstream stream exceeded the request deadline")
            set_response_timeout(response, remaining)
            chunk = reader(16384)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_RESPONSE:
                raise ValueError("Upstream response exceeds the size limit")
            tracker.feed(chunk, started)
            try:
                handler.write_sse(chunk)
            except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
                return {"client_disconnected": True, "usage": tracker.usage,
                        "ttft_seconds": tracker.first_content_seconds,
                        "server_metrics": tracker.server_metrics,
                        "done_seen": tracker.done_seen, "finish_reasons": tracker.finish_reasons,
                        "upstream_error_event": tracker.error_event}
        return {"client_disconnected": False, "usage": tracker.usage,
                "ttft_seconds": tracker.first_content_seconds,
                "server_metrics": tracker.server_metrics,
                "done_seen": tracker.done_seen, "finish_reasons": tracker.finish_reasons,
                "upstream_error_event": tracker.error_event}

    def proxy(self, session, task, role, method, path, body, content_type, stream_handler=None):
        with self.lock:
            self.require_owner(session)
            self.ensure(role, task)
            self.touch()
            started = time.monotonic()
            streamed = False
            stream_result = None
            usage_report = None
            try:
                if stream_handler is not None and method == "POST":
                    response = open_upstream(self.active_model["base_url"] + path, method, body,
                                             content_type, self.cfg["request_timeout"], self.model_key(role),
                                             accept="text/event-stream")
                    ctype = response.headers.get("Content-Type", "application/json")
                    if ctype.lower().split(";", 1)[0].strip() == "text/event-stream":
                        with response:
                            status = response.status
                            stream_result = self.relay_sse(response, stream_handler, started)
                        streamed = True
                        usage_report = stream_result["usage"]
                    else:
                        with response:
                            status = response.status
                            data = response.read(MAX_RESPONSE + 1)
                            if len(data) > MAX_RESPONSE:
                                raise ValueError("Upstream response exceeds the size limit")
                else:
                    status, data, ctype = upstream(self.active_model["base_url"] + path, method,
                                                   body if method == "POST" else None, content_type,
                                                   self.cfg["request_timeout"], self.model_key(role))
            except (OSError, ValueError, urllib.error.URLError) as exc:
                elapsed = time.monotonic() - started
                if method == "POST":
                    self.stats["inference_seconds"] += elapsed
                    self.stats["inference_requests"] += 1
                    self.task_stats(task)["inference_seconds"] += elapsed
                    self.task_stats(task)["inference_requests"] += 1
                self.event("upstream_error", task, role=role, reason=type(exc).__name__, seconds=elapsed)
                if method == "POST":
                    # The server may still be computing after a transport timeout.
                    # Wait for the configured drain interval, then stop and verify exit.
                    time.sleep(self.cfg["drain_seconds"])
                    self.stop_model("uncertain_request")
                self.touch()
                raise ManagerError(504, "Upstream request failed; owned model was stopped after draining") from exc
            finally:
                self.stats["http_requests"] += 1
                self.task_stats(task)["http_requests"] += 1
            elapsed = time.monotonic() - started
            usage = group_usage(self.proc.pid) if self.proc else None
            if usage:
                self.stats["peak_model_rss_bytes"] = max(self.stats["peak_model_rss_bytes"] or 0, usage["rss_bytes"])
            tokens = {}
            if method == "POST":
                self.stats["inference_seconds"] += elapsed
                self.stats["inference_requests"] += 1
                self.task_stats(task)["inference_seconds"] += elapsed
                self.task_stats(task)["inference_requests"] += 1
                try:
                    report = usage_report if streamed else json.loads(data).get("usage", {})
                    if not isinstance(report, dict):
                        report = {}
                    for src, dst in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
                        if type(report.get(src)) is int and report[src] >= 0:
                            tokens[dst] = report[src]
                            self.stats[dst] = (self.stats[dst] or 0) + report[src]
                            ts = self.task_stats(task)
                            ts[dst] = (ts[dst] or 0) + report[src]
                except (ValueError, AttributeError):
                    pass
            self.event("inference" if method == "POST" else "probe", task, role=role, status=status,
                       seconds=elapsed, usage=usage, streamed=streamed,
                       stream_ttft_seconds=(stream_result.get("ttft_seconds") if stream_result else None),
                       server_metrics=(stream_result.get("server_metrics") if stream_result else None),
                       stream_done_seen=(stream_result.get("done_seen") if stream_result else None),
                       upstream_error_event=(stream_result.get("upstream_error_event") if stream_result else None),
                       finish_reasons=(stream_result.get("finish_reasons") if stream_result else None),
                       outcome=("client_disconnected" if stream_result and stream_result["client_disconnected"] else
                                "upstream_error_event" if stream_result and stream_result["upstream_error_event"] else
                                "complete" if stream_result and stream_result["done_seen"] else
                                "upstream_eof_without_done" if stream_result else "complete"),
                       **tokens)
            self.touch()
            if streamed:
                return None, None, ctype
            return status, data, ctype

    def status(self):
        # Read-only metadata must remain available during a long inference.
        proc = self.proc
        info = process_info(proc.pid) if proc else None
        running = bool(info and info["state"] != "Z" and self.identity and same_process(self.identity))
        owned_groups = {row["pid"] for row in self.resident_processes()}
        external = external_processes(self.cfg["external_process_names"], owned_groups)
        listeners = []
        owned_roles = {row["role"] for row in self.resident_processes()}
        for role, model in self.cfg["models"].items():
            if role in owned_roles:
                continue
            url = urlsplit(model["base_url"])
            try:
                with socket.create_connection((url.hostname, url.port), timeout=.1):
                    listeners.append(role)
            except OSError:
                pass
        return {"role": self.role if running else None, "leased": self.owner is not None,
                "operation": self.operation,
                "active_model": self.active_model["public"] if running and self.active_model else None,
                "model_process": {"pid": proc.pid if proc else None, "running": running,
                                  "state": ("ready" if self.ready_at else "starting") if running
                                           else ("exited" if proc else "stopped"),
                                  "ready_last_confirmed_at": self.ready_at if running else None},
                "external_processes": external,
                "external_listeners": listeners,
                "resident_mode": self.cfg["resident_mode"],
                "max_resident_models": self.cfg["max_resident_models"],
                "resident_processes": self.resident_processes(),
                "models": {r: {k: v for k, v in self.registry.resolve(r)["public"].items()
                               if k in ("model_id", "revision", "launch_sha256", "launch_parameters")}
                           for r in ROLES},
                "timeouts": {k: self.cfg[k] for k in ("startup_timeout", "stop_timeout", "kill_timeout",
                                                    "request_timeout", "drain_seconds")},
                 "usage": group_usage(proc.pid) if running else None,
                 "system_memory": {"mem_available_bytes": mem_available_bytes()}}

    def resources(self):
        proc = self.proc
        info = process_info(proc.pid) if proc else None
        running = bool(info and info["state"] != "Z" and self.identity and same_process(self.identity))
        return {"role": self.role if running else None,
                "pid": proc.pid if proc and running else None,
                "process_usage": group_usage(proc.pid) if proc and running else None,
                "resident_processes": self.resident_processes(),
                "system_memory": {"mem_available_bytes": mem_available_bytes()},
                "sampled_at": time.time()}

    def close(self):
        with self.lock:
            self.stop_all_models("manager_shutdown")
            self.pid_path.unlink(missing_ok=True)
            fcntl.flock(self.lock_file, fcntl.LOCK_UN)
            self.lock_file.close()
            self.singleton.close()


class Server(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    server_version = "AutoSliceModelManager/4"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)
        self._stream_started = False

    def log_message(self, *args):
        pass

    def reply(self, status, data, ctype="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype.split("\r")[0].split("\n")[0])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def begin_sse(self, status, ctype):
        safe_type = ctype.split("\r")[0].split("\n")[0]
        self.send_response(status)
        self.send_header("Content-Type", safe_type)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self._stream_started = True

    def write_sse(self, data):
        self.wfile.write(data)
        self.wfile.flush()

    def authenticate(self):
        addr = ipaddress.ip_address(self.client_address[0])
        if not any(addr in net for net in self.server.cfg["allowed_clients"]):
            raise ManagerError(403, "Client address is not allowed")
        auth = self.headers.get("Authorization", "")
        parts = auth[7:].split(".") if auth.startswith("Bearer ") else []
        if (len(parts) not in (2, 3) or not hmac.compare_digest(parts[0], self.server.cfg["token"])
                or not re.fullmatch(r"[0-9a-f]{32}", parts[1])
                or len(parts) == 3 and not re.fullmatch(r"[0-9a-f]{20}", parts[2])):
            raise ManagerError(401, "Invalid manager credentials")
        return parts[1], parts[2] if len(parts) == 3 else None

    def read_json(self):
        if self.headers.get("Transfer-Encoding") or not self.headers.get("Content-Type", "").startswith("application/json"):
            raise ManagerError(415, "A JSON request is required")
        try:
            length = int(self.headers.get("Content-Length", "-1"))
            if not 0 < length <= 65536:
                raise ManagerError(413, "Invalid JSON request size")
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete JSON request")
            return json.loads(body)
        except (ValueError, UnicodeError) as exc:
            raise ManagerError(400, "Invalid JSON request") from exc

    def handle_request(self):
        try:
            session, task = self.authenticate()
            path = self.path
            if "?" in path or "#" in path:
                raise ManagerError(404, "Unknown endpoint")
            control = self.server.controller
            if self.command == "GET" and path == "/v1/status":
                return self.reply(200, control.status())
            if self.command == "GET" and path == "/v1/resources":
                return self.reply(200, control.resources())
            if self.command == "GET" and path == "/v1/registry":
                return self.reply(200, {"models": control.registry.catalog()})
            if self.command == "POST" and path == "/v1/models/validate":
                return self.reply(200, control.validate(self.read_json()))
            if self.command == "POST" and path == "/v1/tasks/bind":
                if not task:
                    raise ManagerError(400, "A task identity is required")
                return self.reply(200, control.bind(session, task, self.read_json()))
            if self.command == "POST" and path in ("/v1/lease/acquire", "/v1/lease/renew", "/v1/lease/release"):
                action = path.rsplit("/", 1)[1]
                return self.reply(200, getattr(control, action)(session))
            if self.command == "POST" and path.startswith("/v1/models/activate/"):
                role = path.removeprefix("/v1/models/activate/")
                if role not in ROLES or not task:
                    raise ManagerError(400, "Valid model and task identity required")
                return self.reply(200, control.activate(session, task, role))
            parts = path.split("/", 2)
            if len(parts) != 3 or parts[1] not in ROLES:
                raise ManagerError(404, "Unknown endpoint")
            role, route = parts[1], "/" + parts[2]
            if (self.command, route) not in ROUTES[role]:
                raise ManagerError(404, "Endpoint is not allowed for this model")
            if not task:
                raise ManagerError(400, "A task identity is required for proxy requests")
            body, ctype = None, None
            if self.command == "POST":
                try:
                    length = int(self.headers.get("Content-Length", "-1"))
                except ValueError:
                    length = -1
                if not 0 <= length <= MAX_BODY or self.headers.get("Transfer-Encoding"):
                    raise ManagerError(413, "Invalid request size")
                ctype = self.headers.get("Content-Type", "")
                if not (ctype.startswith("application/json") or ctype.startswith("multipart/form-data;")):
                    raise ManagerError(415, "Unsupported content type")
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ManagerError(400, "Incomplete request body")
            stream_request = False
            if self.command == "POST" and role == "llm" and route == "/v1/chat/completions":
                try:
                    request_json = json.loads(body)
                    stream_request = isinstance(request_json, dict) and request_json.get("stream") is True
                except (ValueError, UnicodeError):
                    pass
            status, data, ctype = control.proxy(session, task, role, self.command, route, body, ctype,
                                                stream_handler=self if stream_request else None)
            if status is not None:
                self.reply(status, data, ctype)
        except ManagerError as exc:
            if not self._stream_started:
                self.reply(exc.code, {"error": str(exc)})
        except (OSError, ValueError, RuntimeError) as exc:
            if not self._stream_started:
                self.reply(503, {"error": "Manager operation failed", "type": type(exc).__name__})

    do_GET = handle_request
    do_POST = handle_request


def stop_manager(cfg):
    path = cfg["state_dir"] / "manager.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    if saved["uid"] != os.getuid() or not same_process(saved):
        raise RuntimeError("Manager process identity no longer matches")
    os.kill(saved["pid"], signal.SIGTERM)
    end = time.monotonic() + cfg["request_timeout"] + cfg["drain_seconds"] + cfg["stop_timeout"] + cfg["kill_timeout"] + 10
    while same_process(saved) and time.monotonic() < end:
        time.sleep(.1)
    if same_process(saved):
        raise RuntimeError("Manager is still draining requests; inspect its logs")
    print("Model Manager stopped")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--stop", action="store_true")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("The host Model Manager requires Linux")
    if os.geteuid() == 0:
        parser.error("Run the host Model Manager as an ordinary user")
    cfg = read_config(args.config)
    if args.stop:
        stop_manager(cfg)
        return
    control = Controller(cfg)
    server = None
    try:
        server_cls = Server
        if ":" in cfg["listen_host"]:
            class IPv6Server(Server):
                address_family = socket.AF_INET6
            server_cls = IPv6Server
        server = server_cls((cfg["listen_host"], cfg["listen_port"]), Handler)
        server.cfg, server.controller = cfg, control

        def shutdown(signum, frame):
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)

        def watchdog():
            while not done.wait(min(1, cfg["lease_seconds"] / 3)):
                control.sample()
                if control.lock.acquire(blocking=False):
                    try:
                        control.expire()
                    except (OSError, ManagerError):
                        pass
                    finally:
                        control.lock.release()

        done = threading.Event()
        thread = threading.Thread(target=watchdog, daemon=True)
        thread.start()
        print(f"Model Manager listening on {cfg['listen_host']}:{cfg['listen_port']}", flush=True)
        try:
            server.serve_forever(poll_interval=.2)
        finally:
            done.set()
            thread.join()
    finally:
        if server:
            server.server_close()
        control.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        print("Model Manager:", exc, file=sys.stderr)
        raise SystemExit(1)
