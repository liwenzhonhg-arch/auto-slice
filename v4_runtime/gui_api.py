"""Local GUI endpoints. All execution goes through the existing V4 service."""
import asyncio
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import Body, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.staticfiles import StaticFiles

from .service_api import manager_client, manager_error, preview, resolve_items

MEDIA = {".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".ts", ".flv",
         ".wav", ".mp3", ".flac", ".m4a", ".ogg", ".aac"}
OUTPUT = {".mp4", ".srt", ".txt", ".md", ".csv", ".json"}
COOKIE = "autoslice_gui_session"
TTL = 8 * 3600
ID = re.compile(r"[0-9a-f]{32}\Z")
TASK_ID = re.compile(r"[0-9a-f]{20}\Z")
STATIC = Path(__file__).resolve().parents[1] / "web"


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=".gui-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, allow_nan=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def within(path, roots):
    return any(path == root or root in path.parents for root in roots)


def origin_guard(request):
    if request.headers.get("x-autoslice-csrf") != "1":
        raise HTTPException(403, "缺少界面请求保护标识")
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme != request.url.scheme or parsed.netloc != request.url.netloc:
            raise HTTPException(403, "不允许跨站请求")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "不允许跨站请求")


class Sessions:
    def __init__(self):
        self.lock = threading.Lock()
        self.tokens = {}
        self.failures = {}

    def valid(self, request):
        token = request.cookies.get(COOKIE, "")
        with self.lock:
            expiry = self.tokens.get(token, 0)
            if expiry <= time.time():
                self.tokens.pop(token, None)
                return False
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin_guard(request)
        return True

    def login(self, request, key, keys):
        origin_guard(request)
        peer = request.client.host if request.client else "unknown"
        now = time.time()
        with self.lock:
            attempts = [t for t in self.failures.get(peer, []) if now - t < 60]
            if len(attempts) >= 10:
                raise HTTPException(429, "登录尝试过多，请稍后重试")
            if (not keys or not isinstance(key, str) or len(key) > 4096
                    or not any(hmac.compare_digest(key.encode(), k.encode()) for k in keys)):
                self.failures[peer] = attempts + [now]
                raise HTTPException(401, "API Key 无效")
            self.failures.pop(peer, None)
            self.tokens = {k: v for k, v in self.tokens.items() if v > now}
            if len(self.tokens) >= 512:
                self.tokens.pop(min(self.tokens, key=self.tokens.get))
            token = secrets.token_urlsafe(32)
            self.tokens[token] = now + TTL
            return token

    def revoke(self, request):
        with self.lock:
            self.tokens.pop(request.cookies.get(COOKIE, ""), None)


def safe_filename(name):
    if (not isinstance(name, str) or not name or len(name.encode("utf-8")) > 200
            or name in (".", "..") or name.startswith(".")
            or any(c in name for c in "/\\") or any(ord(c) < 32 or ord(c) == 127 for c in name)
            or Path(name).suffix.lower() not in MEDIA):
        raise HTTPException(422, "文件名或媒体扩展名无效")
    return name


def upload_path(root, token):
    if not isinstance(token, str) or not ID.fullmatch(token):
        raise HTTPException(422, "上传标识无效")
    folder = root / token
    if root.resolve() not in folder.resolve().parents:
        raise HTTPException(404, "上传文件不存在")
    meta = read_json(folder / "upload.json")
    if not isinstance(meta, dict):
        raise HTTPException(404, "上传文件不存在")
    name = safe_filename(meta.get("name"))
    path = (folder / name).resolve()
    if folder.resolve() not in path.parents or not path.is_file():
        raise HTTPException(404, "上传文件不存在")
    return path, meta


def task_rows(service, jid):
    job = service.load(jid)
    root = service.jdir(jid)
    meta = (root / "out" if job["kind"] == "batch" else root) / ".auto-slice-v4"
    rows = []
    for file in sorted((meta / "tasks").glob("*.json")):
        if not TASK_ID.fullmatch(file.stem):
            continue
        row = read_json(file)
        if not isinstance(row, dict):
            continue
        rows.append(row)
    return job, root, meta, rows


def output_root(root, row):
    if not row.get("out"):
        return None
    path = Path(row["out"]).resolve()
    base = (root / "out").resolve()
    return path if within(path, [base]) else None


def output_file(base, relative):
    if not isinstance(relative, str) or not relative or "\0" in relative:
        raise HTTPException(404, "文件不存在")
    path = (base / relative).resolve()
    if base not in path.parents:
        raise HTTPException(404, "文件不存在")
    parts = path.relative_to(base).parts
    if any(p.startswith(".") or p == "_中间文件" for p in parts) or path.suffix.lower() not in OUTPUT or not path.is_file():
        raise HTTPException(404, "文件不存在")
    return path


def result_files(base, root):
    files = []
    if not base or not base.is_dir():
        return files
    # Exported artifacts live at the output root or in immediate chapter directories.
    candidates = list(base.iterdir())
    for child in list(candidates):
        if child.is_dir() and re.match(r"^\d{2,}_", child.name) and not child.is_symlink():
            candidates.extend(child.iterdir())
    for p in candidates:
        if not p.is_file():
            continue
        try:
            rel = p.relative_to(base).as_posix()
            f = output_file(base, rel)
            files.append({"path": f.relative_to((root / "out").resolve()).as_posix(),
                          "name": f.name, "size": f.stat().st_size, "type": f.suffix.lower()})
        except (HTTPException, OSError, ValueError):
            continue
    return files


def probe(path):
    try:
        proc = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                               "-show_entries", "format=duration:stream=codec_type,width,height,codec_name",
                               "-of", "json", str(path)], capture_output=True, text=True, timeout=15)
        if proc.returncode == 0:
            data = json.loads(proc.stdout)
            return {"duration": float(data.get("format", {}).get("duration", 0)),
                    "streams": data.get("streams", [])}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return {}


def ranged_file(path, request, media_type, download=False):
    """Serve a single byte range on all supported Starlette versions."""
    size = path.stat().st_size
    header = request.headers.get("range")
    if not header:
        return FileResponse(path, media_type=media_type, filename=path.name if download else None,
                            headers={"Accept-Ranges": "bytes"})
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
    if not match or not any(match.groups()) or not size:
        raise HTTPException(416, "无效的字节范围", headers={"Content-Range": f"bytes */{size}"})
    left, right = match.groups()
    if not left:
        start, end = max(0, size - int(right)), size - 1
        if int(right) == 0:
            start = size
    else:
        start, end = int(left), min(int(right), size - 1) if right else size - 1
    if start >= size or end < start:
        raise HTTPException(416, "无效的字节范围", headers={"Content-Range": f"bytes */{size}"})

    def chunks():
        with path.open("rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining:
                data = f.read(min(1024 * 1024, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = {"Accept-Ranges": "bytes", "Content-Range": f"bytes {start}-{end}/{size}",
               "Content-Length": str(end - start + 1)}
    if download:
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(path.name)
    return StreamingResponse(chunks(), status_code=206, media_type=media_type, headers=headers)


def cache_summary(base):
    if not base:
        return {}
    path = base / "_中间文件" / "metrics.jsonl"
    counts = {"cache_hits": 0}
    try:
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    event = json.loads(line)
                    if str(event.get("kind", "")).endswith("cache_hit"):
                        counts["cache_hits"] += 1
                except ValueError:
                    continue
    except OSError:
        pass
    return counts


def install_gui(service):
    app = service.app
    sessions = Sessions()
    service.GUI_SESSION_AUTH = sessions.valid
    uploads = service.DATA / "gui-uploads"
    settings_path = service.DATA / "gui-settings.json"
    export_lock = threading.BoundedSemaphore(2)
    settings_lock = threading.Lock()
    metric_lock = threading.Lock()
    metric_cache = {}
    hash_lock = threading.Lock()
    hash_cache = {}

    def source_hash(path):
        def stamp(st):
            return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        before = stamp(path.stat())
        with hash_lock:
            cached = hash_cache.get(before)
        if cached is None:
            h = hashlib.sha256()
            with path.open("rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            cached = h.hexdigest()
        if stamp(path.stat()) != before:
            raise HTTPException(409, "素材在读取期间发生变化")
        with hash_lock:
            if len(hash_cache) >= 256:
                hash_cache.clear()
            hash_cache[before] = cached
        return cached

    def cached_metrics(base):
        if not base:
            return {}
        path = base / "_中间文件" / "metrics.jsonl"
        try:
            st = path.stat()
            key = (str(path), st.st_size, st.st_mtime_ns)
        except OSError:
            return {"cache_hits": 0}
        with metric_lock:
            if key in metric_cache:
                return metric_cache[key]
        value = cache_summary(base)
        with metric_lock:
            if len(metric_cache) >= 256:
                metric_cache.clear()
            metric_cache[key] = value
        return value

    @app.middleware("http")
    async def gui_headers(request, call_next):
        if (request.method not in ("GET", "HEAD", "OPTIONS") and
                request.headers.get("sec-fetch-site") == "cross-site" and
                (request.url.path.startswith("/v1/") or request.url.path.startswith("/ui/"))):
            return JSONResponse({"detail": "不允许跨站请求"}, status_code=403)
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/ui/"):
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "same-origin"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; "
                "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if request.url.path.startswith("/v1/gui/") or request.url.path == "/ui/session":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse("/ui/")

    @app.get("/ui/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html", media_type="text/html")

    @app.get("/ui/session", include_in_schema=False)
    def session_status(request: Request):
        return {"authenticated": sessions.valid(request) or not service._keys() and
                os.environ.get("SMARTSLICE_ALLOW_NO_AUTH") == "1",
                "key_required": bool(service._keys())}

    @app.post("/ui/session", include_in_schema=False)
    def session_login(request: Request, body: dict = Body(...)):
        token = sessions.login(request, body.get("key"), service._keys())
        response = JSONResponse({"authenticated": True})
        response.set_cookie(COOKIE, token, max_age=TTL, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", path="/")
        return response

    @app.delete("/ui/session", include_in_schema=False)
    def session_logout(request: Request):
        origin_guard(request)
        sessions.revoke(request)
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(COOKIE, path="/")
        return response

    @app.get("/v1/gui/bootstrap", dependencies=[Depends(service.auth)])
    def bootstrap():
        defaults = {"mode": "single", "chapter_mode": service.config._cfg["chapter_mode"],
                    "target": service.DEFAULT_TARGET, "timestamps_only": False,
                    "descriptions": False, "no_subtitles": False, "preset": ""}
        saved = read_json(settings_path, {})
        return {"settings": dict(defaults, **(saved if isinstance(saved, dict) else {})),
                "input_roots": [str(p) for p in service.ALLOWED_INPUT_DIRS],
                "max_upload_gb": service.MAX_UPLOAD_GB,
                "correction_mode": service.config._cfg["correction_mode"],
                "version": "4.2", "scheduler": "阶段内按模型和配置分组，串行切换"}

    @app.put("/v1/gui/settings", dependencies=[Depends(service.auth)])
    def save_settings(body: dict = Body(...)):
        allowed = {"mode", "chapter_mode", "target", "timestamps_only", "descriptions", "no_subtitles", "preset"}
        target = body.get("target")
        if (set(body) != allowed or body["mode"] not in ("single", "batch")
                or body["chapter_mode"] not in ("balanced", "strict", "semantic")
                or any(type(body[k]) is not bool for k in ("timestamps_only", "descriptions", "no_subtitles"))
                or not isinstance(body["preset"], str) or len(body["preset"]) > 64
                or target is not None and (not isinstance(target, list) or len(target) != 2
                    or any(type(v) not in (int, float) or not 0 < v < float("inf") for v in target)
                    or target[0] >= target[1])):
            raise HTTPException(422, "默认设置无效")
        if body["preset"]:
            from .model_registry import IDENTIFIER
            if not IDENTIFIER.fullmatch(body["preset"]):
                raise HTTPException(422, "预设名称无效")
        with settings_lock:
            atomic_json(settings_path, body)
        return {"settings": body}

    @app.get("/v1/gui/materials", dependencies=[Depends(service.auth)])
    def materials(path: str = ""):
        roots = service.ALLOWED_INPUT_DIRS
        if not path:
            return {"path": "", "parent": None, "entries": [
                {"name": str(p), "path": str(p), "directory": True} for p in roots if p.is_dir()]}
        folder = Path(path).expanduser().resolve()
        if not within(folder, roots) or not folder.is_dir():
            raise HTTPException(403, "目录不在允许的素材范围")
        entries = []
        try:
            for p in folder.iterdir():
                resolved = p.resolve()
                if p.name.startswith(".") or not within(resolved, roots):
                    continue
                if resolved.is_dir() or resolved.is_file() and p.suffix.lower() in MEDIA:
                    entries.append({"name": p.name, "path": str(resolved), "directory": resolved.is_dir(),
                                    "size": resolved.stat().st_size if resolved.is_file() else None})
        except OSError as exc:
            raise HTTPException(403, "无法读取素材目录") from exc
        entries.sort(key=lambda e: (not e["directory"], e["name"].casefold()))
        parent = str(folder.parent) if folder not in roots and within(folder.parent, roots) else ""
        return {"path": str(folder), "parent": parent, "entries": entries[:2000], "truncated": len(entries) > 2000}

    @app.post("/v1/gui/uploads", dependencies=[Depends(service.auth)])
    async def upload(request: Request, name: str):
        name = safe_filename(name)
        limit = int(service.MAX_UPLOAD_GB * 2 ** 30)
        try:
            length = int(request.headers.get("content-length", "0"))
        except ValueError as exc:
            raise HTTPException(400, "文件大小无效") from exc
        if length > limit:
            raise HTTPException(413, "文件超过上传限制")
        token = uuid.uuid4().hex
        folder = uploads / token
        folder.mkdir(parents=True, mode=0o700)
        path = folder / name
        size = 0
        digest = hashlib.sha256()
        try:
            with path.open("xb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, "文件超过上传限制")
                    digest.update(chunk)
                    f.write(chunk)
            if not size:
                raise HTTPException(422, "文件为空")
            atomic_json(folder / "upload.json", {"name": name, "size": size, "sha256": digest.hexdigest(), "created": time.time()})
        except BaseException:
            path.unlink(missing_ok=True)
            (folder / "upload.json").unlink(missing_ok=True)
            folder.rmdir()
            raise
        return {"upload_id": token, "name": name, "size": size, "sha256": digest.hexdigest()}

    def prepare(body):
        if not isinstance(body, dict) or not isinstance(body.get("items"), list) or not 1 <= len(body["items"]) <= 100:
            raise HTTPException(422, "请选择 1 至 100 个素材")
        transformed, trusted = [], set()
        for item in body["items"]:
            if not isinstance(item, dict) or set(item) - {"video_path", "upload_id", "model_config", "model_preset"}:
                raise HTTPException(422, "素材配置无效")
            if ("video_path" in item) == ("upload_id" in item):
                raise HTTPException(422, "每项必须指定一个素材")
            row = dict(item)
            if "upload_id" in row:
                path, _ = upload_path(uploads, row.pop("upload_id"))
                row["video_path"] = str(path)
                trusted.add(path)
            else:
                if not isinstance(row["video_path"], str):
                    raise HTTPException(422, "素材路径无效")
                path = Path(row["video_path"]).expanduser().resolve()
                if path.suffix.lower() not in MEDIA:
                    raise HTTPException(422, "不支持的素材类型")
            transformed.append(row)
        if len({row["video_path"] for row in transformed}) != len(transformed):
            raise HTTPException(422, "同一素材不能重复添加")
        return resolve_items(service, dict(body, items=transformed), trusted_uploads=trusted)

    def content_identity(mode, items, options):
        # Include runtime and source code identities before reusing a completed job.
        from .model_registry import digest
        sources = []
        for item in items:
            path = Path(item["video"])
            sources.append({"name": item["source_name"], "sha256": source_hash(path),
                            "snapshot": item["model_snapshot"]})
        if len({(s["name"], s["sha256"]) for s in sources}) != len(sources):
            raise HTTPException(422, "同一素材不能重复添加")
        cfg = service.config
        runtime = {"inference": cfg.inference_identity(), "terms": cfg.correction_terms(),
                   "correction": {k: cfg._cfg[k] for k in ("correction_mode", "correction_output",
                        "correction_domain", "correction_batch_size", "correction_batch_strategy",
                        "correction_batch_measure", "correction_batch_char_limit", "correction_batch_token_limit",
                        "correction_validation_policy", "correction_failure_policy",
                        "json_retries", "validation_retries")},
                   "chapter_mode": cfg._cfg["chapter_mode"]}
        code_root = Path(__file__).resolve().parents[1] / "code"
        implementation = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in sorted(code_root.glob("*.py"))}
        implementation["term_fixes.json"] = hashlib.sha256((code_root / "term_fixes.json").read_bytes()).hexdigest()
        return digest({"mode": mode, "sources": sources, "options": options, "runtime": runtime,
                       "implementation": implementation}), [s["sha256"] for s in sources]

    def reusable(content_hash, source_hashes):
        candidates = []
        with service._lock:
            for folder in service.JOBS.iterdir():
                job = read_json(folder / "job.json", {})
                if job.get("gui_content_hash") == content_hash and job.get("status") in ("queued", "running", "done"):
                    candidates.append(job)
        for job in candidates:
            if job["status"] == "done":
                # The scheduler verifies its own checkpoints and exported files.
                from .scheduler import completed_valid
                import run
                _, _, _, rows = task_rows(service, job["id"])
                if (len(rows) != len(source_hashes) or
                        sorted(r.get("video_sha256", "") for r in rows) != sorted(source_hashes) or
                        not all(completed_valid(r, run) for r in rows)):
                    continue
            return job
        return None

    @app.post("/v1/gui/plan", dependencies=[Depends(service.auth)])
    async def plan(body: dict = Body(...)):
        mode, items, options = await asyncio.to_thread(prepare, body)
        try:
            content_hash, hashes = await asyncio.to_thread(content_identity, mode, items, options)
            old = await asyncio.to_thread(reusable, content_hash, hashes)
            result = await asyncio.to_thread(preview, mode, items, options)
            if old:
                result["reuse_job_id"] = old["id"]
                result["reuse_status"] = old["status"]
                if old["status"] == "done":
                    result["model_load_order"] = []
                    for phase in result.get("phases", []):
                        phase.update(action="cached", model=None, role=None)
            return result
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(503, "无法生成执行计划") from exc

    def existing_request(key, fingerprint):
        for folder in service.JOBS.iterdir():
            job = read_json(folder / "job.json", {})
            saved_hash = (job.get("gui_request_hash") if job.get("gui_request_id") == key else
                          job.get("gui_request_aliases", {}).get(key))
            if saved_hash:
                if saved_hash != fingerprint:
                    raise HTTPException(409, "请求标识已用于其他配置")
                return service.public(job)
        return None

    def remember_alias(job, key, fingerprint):
        aliases = job.setdefault("gui_request_aliases", {})
        if len(aliases) >= 1024:
            aliases.pop(next(iter(aliases)))
        aliases[key] = fingerprint
        service.save(job)
        return dict(service.public(job), gui_reused=True)

    @app.post("/v1/gui/jobs", dependencies=[Depends(service.auth)])
    async def create(body: dict = Body(...), request: Request = None):
        key = request.headers.get("idempotency-key", "")
        if not ID.fullmatch(key):
            raise HTTPException(422, "缺少有效的请求标识")
        try:
            fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False,
                                                     allow_nan=False).encode()).hexdigest()
        except ValueError as exc:
            raise HTTPException(422, "配置包含无效数值") from exc
        with service._lock:
            previous = existing_request(key, fingerprint)
        if previous:
            return previous
        mode, items, options = await asyncio.to_thread(prepare, body)
        content_hash, hashes = await asyncio.to_thread(content_identity, mode, items, options)
        old = await asyncio.to_thread(reusable, content_hash, hashes)
        with service._lock:
            previous = existing_request(key, fingerprint)
            if previous:
                return previous
            # Another submission may have queued the same content while it was validated.
            for folder in service.JOBS.iterdir():
                other = read_json(folder / "job.json", {})
                if other.get("gui_content_hash") == content_hash and other.get("status") in ("queued", "running"):
                    return remember_alias(other, key, fingerprint)
            if old:
                current = service.load(old["id"])
                if current["status"] in ("queued", "running", "done"):
                    return remember_alias(current, key, fingerprint)
            name = (body.get("name") or (items[0]["source_name"] if mode == "single" else "批量任务")).strip()
            if not name or len(name) > 160:
                raise HTTPException(422, "任务名称无效")
            if mode == "single":
                job = service.new_job("slice", name, dict(options, **items[0]))
            else:
                job = service.new_job("batch", name, {"items": items, "options": options})
            job.update(gui_request_id=key, gui_request_hash=fingerprint, gui_content_hash=content_hash)
            service.save(job)
            service._q.put(job["id"])
            return service.public(job)

    @app.get("/v1/gui/jobs", dependencies=[Depends(service.auth)])
    def list_gui_jobs(scope: str = "queue", offset: int = 0, limit: int = 50):
        if scope not in ("queue", "history") or offset < 0 or not 1 <= limit <= 100:
            raise HTTPException(422, "分页参数无效")
        statuses = ("queued", "running") if scope == "queue" else ("done", "failed", "cancelled")
        rows = []
        for folder in service.JOBS.iterdir():
            job = read_json(folder / "job.json", {})
            if job.get("kind") in ("slice", "batch") and job.get("status") in statuses:
                rows.append({k: job.get(k) for k in ("id", "kind", "name", "status", "created", "updated", "step", "error")})
        rows.sort(key=lambda j: j["created"], reverse=True)
        return {"jobs": rows[offset:offset + limit], "total": len(rows)}

    @app.get("/v1/gui/models", dependencies=[Depends(service.auth)])
    def models():
        try:
            client = manager_client()
            return {"models": client.catalog(), "manager": client.request("/v1/status")}
        except (OSError, ValueError, RuntimeError) as exc:
            raise manager_error(exc) from exc

    @app.post("/v1/gui/models/validate", dependencies=[Depends(service.auth)])
    def validate_model(body: dict = Body(...)):
        if (set(body) != {"role", "id"} or body["role"] not in ("asr", "llm", "embedding")
                or not isinstance(body["id"], str)):
            raise HTTPException(422, "模型选择无效")
        try:
            snapshot = manager_client().validate(selection={body["role"]: {"id": body["id"]}})
            return {"valid": True, "model": snapshot["models"][body["role"]]}
        except (OSError, ValueError, RuntimeError) as exc:
            raise manager_error(exc) from exc

    @app.get("/v1/gui/jobs/{jid}/detail", dependencies=[Depends(service.auth)])
    def detail(jid: str):
        job, root, meta, rows = task_rows(service, jid)
        tasks = []
        for row in rows:
            entry = {k: row.get(k) for k in ("id", "source_name", "status", "current_phase", "current_model",
                     "phase_progress", "phase_runs", "model_stats", "retries", "error", "created_at", "completed_at")}
            entry.update(cached_metrics(output_root(root, row)))
            tasks.append(entry)
        inputs = ([job["params"]] if job["kind"] == "slice" else job["params"].get("items", []))
        return {"job": service.public(job), "tasks": tasks,
                "stopping": job["status"] == "cancelled" and jid in service._procs,
                "inputs": [{"index": i, "name": x.get("source_name") or Path(x.get("video", "")).name}
                           for i, x in enumerate(inputs)]}

    @app.get("/v1/gui/jobs/{jid}/sources/{index}", dependencies=[Depends(service.auth)])
    def source(jid: str, index: int):
        job = service.load(jid)
        inputs = [job["params"]] if job["kind"] == "slice" else job["params"].get("items", [])
        if index < 0 or index >= len(inputs):
            raise HTTPException(404, "素材不存在")
        path = Path(inputs[index]["video"]).resolve()
        if not within(path, [p.resolve() for p in service.ALLOWED_INPUT_DIRS] + [uploads.resolve()]) or not path.is_file():
            raise HTTPException(404, "素材不存在")
        return {"name": inputs[index].get("source_name", path.name), "size": path.stat().st_size, **probe(path)}

    @app.get("/v1/gui/jobs/{jid}/results", dependencies=[Depends(service.auth)])
    def results(jid: str):
        job, root, meta, rows = task_rows(service, jid)
        inputs = [job["params"]] if job["kind"] == "slice" else job["params"].get("items", [])
        indices = {str(Path(item["video"]).resolve()): i for i, item in enumerate(inputs) if item.get("video")}
        result = []
        for row in rows:
            base = output_root(root, row)
            files = result_files(base, root)
            chapters = []
            if base:
                info = read_json(base / "_中间文件" / "chapters.json", {})
                for c in info.get("chapters", []):
                    idx = c.get("idx")
                    folder = next((p for p in base.iterdir() if p.is_dir() and not p.is_symlink() and
                                   re.match(r"^" + re.escape(f"{idx:02d}") + r"_", p.name)), None) if type(idx) is int else None
                    video = subtitle = None
                    if folder:
                        prefix = folder.relative_to((root / "out").resolve()).as_posix() + "/"
                        video = next((f["path"] for f in files if f["path"].startswith(prefix) and f["type"] == ".mp4"), None)
                        subtitle = next((f["path"] for f in files if f["path"].startswith(prefix) and f["type"] == ".srt"), None)
                    title = c.get("title", "")
                    if folder:
                        txt = folder / (folder.name + "_标题.txt")
                        if txt.is_file():
                            title = txt.read_text(encoding="utf-8", errors="replace").strip()
                    chapters.append({"index": idx, "title": title, "start": c.get("start"), "end": c.get("end"),
                                     "video": video, "subtitle": subtitle})
            metrics = read_json(base / "task_metrics_v4.json", {}) if base else {}
            result.append({"id": row["id"], "name": row.get("source_name"), "status": row.get("status"),
                           "source_index": indices.get(row.get("source")), "chapters": chapters, "files": files,
                           "active_seconds": metrics.get("active_seconds")})
        return {"tasks": result}

    @app.get("/v1/gui/jobs/{jid}/file", dependencies=[Depends(service.auth)])
    def result_file(jid: str, path: str, request: Request, download: bool = False):
        root = (service.jdir(jid) / "out").resolve()
        f = output_file(root, path)
        return ranged_file(f, request, mimetypes.guess_type(f.name)[0] or "application/octet-stream", download)

    @app.get("/v1/gui/jobs/{jid}/subtitle", dependencies=[Depends(service.auth)])
    def subtitle(jid: str, path: str):
        root = (service.jdir(jid) / "out").resolve()
        f = output_file(root, path)
        if f.suffix.lower() != ".srt" or f.stat().st_size > 8 * 1024 * 1024:
            raise HTTPException(404, "字幕不存在")
        text = f.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        text = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
        from fastapi.responses import Response
        return Response("WEBVTT\n\n" + text, media_type="text/vtt")

    @app.get("/v1/gui/jobs/{jid}/logs", dependencies=[Depends(service.auth)])
    def logs(jid: str):
        _, root, meta, _ = task_rows(service, jid)
        names = ["service"] if (root / "log.txt").is_file() else []
        names += [p.stem for p in sorted((meta / "logs").glob("*.log")) if TASK_ID.fullmatch(p.stem)]
        return {"logs": names}

    @app.get("/v1/gui/jobs/{jid}/log", dependencies=[Depends(service.auth)])
    def log(jid: str, request: Request, name: str = "service"):
        _, root, meta, _ = task_rows(service, jid)
        if name == "service":
            path = root / "log.txt"
        elif TASK_ID.fullmatch(name):
            path = meta / "logs" / (name + ".log")
        else:
            raise HTTPException(404, "日志不存在")
        if not path.is_file():
            raise HTTPException(404, "日志不存在")
        return ranged_file(path, request, "text/plain; charset=utf-8")

    @app.get("/v1/gui/jobs/{jid}/export", dependencies=[Depends(service.auth)])
    def export(jid: str):
        job, root, _, rows = task_rows(service, jid)
        if job["status"] not in ("done", "failed", "cancelled"):
            raise HTTPException(409, "请等待任务停止后导出")
        if not export_lock.acquire(blocking=False):
            raise HTTPException(429, "导出请求过多")
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix="autoslice-export-", suffix=".zip")
            os.close(fd)
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
                for row in rows:
                    base = output_root(root, row)
                    for item in result_files(base, root):
                        f = output_file((root / "out").resolve(), item["path"])
                        z.write(f, item["path"])
            return FileResponse(tmp, media_type="application/zip", filename=f"auto-slice-{jid}.zip",
                                background=BackgroundTask(os.unlink, tmp))
        except BaseException:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)
            raise
        finally:
            export_lock.release()

    app.mount("/ui/assets", StaticFiles(directory=STATIC / "assets", check_dir=False), name="gui-assets")
