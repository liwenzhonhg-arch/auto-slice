"""智能切片 后台服务（HTTP 接口）。没有窗口，别的系统填“接口地址 + API Key”就能调用。

启动：  python service.py            （默认监听 0.0.0.0:8000，可用 config.json 的 host / port 改）
文档：  启动后浏览器打开  http://服务器地址:8000/docs   能看到全部接口并在线试用

鉴权：  所有 /v1/* 接口都要带请求头  Authorization: Bearer <API Key>
        Key 在 config.json 的 "api_keys": ["xxx", ...]，或环境变量 SMARTSLICE_API_KEYS=xxx,yyy 里配置。
        没配 Key 服务拒绝启动（本地调试可设 SMARTSLICE_ALLOW_NO_AUTH=1 跳过）。

设计：  一次只处理一个任务，其余排队。每个任务是一个独立文件夹，
        服务重启后会自动把没做完的任务接着做（切片流程本身支持断点续跑）。
"""
import asyncio, hmac, json, logging, os, queue, re, shutil, signal, subprocess, sys, threading, time, urllib.error, urllib.request, uuid
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from multipart_support import ensure_multipart_compat
ensure_multipart_compat()

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import config, envcheck

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("SMARTSLICE_DATA") or config._cfg.get("data_dir") or (config.ROOT / "data"))
JOBS = DATA / "jobs"
JOBS.mkdir(parents=True, exist_ok=True)
ALLOWED_INPUT_DIRS = [Path(p).resolve() for p in config._cfg.get("allowed_input_dirs", [])]
DEFAULT_TARGET = config._cfg.get("default_target", [120, 210])          # 每段目标时长(秒)，null = 按话题自然分
MAX_UPLOAD_GB = float(config._cfg.get("max_upload_gb", 20))

def _valid_video_url(url):
    try:
        p = urlsplit(url)
        return p.scheme in ("http", "https") and bool(p.hostname) and not p.username and not p.password
    except ValueError:
        return False

class _VideoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _valid_video_url(newurl):
            raise HTTPException(400, "视频重定向地址无效")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def _download_video(url, dst):
    if not _valid_video_url(url):
        raise HTTPException(400, "video_url 只支持无内嵌凭据的 http / https 地址")
    try:
        with urllib.request.build_opener(_VideoRedirect).open(url, timeout=30) as response, dst.open("wb") as f:
            size = 0
            while chunk := response.read(1 << 20):
                size += len(chunk)
                if size > MAX_UPLOAD_GB * 2**30:
                    raise HTTPException(413, f"文件超过 {MAX_UPLOAD_GB:g}GB")
                f.write(chunk)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        raise HTTPException(502, "视频下载失败，请检查地址和网络") from None

STEP_NAMES = {1: "语音转写", 2: "整理句子", 3: "术语纠错", 4: "分章+导读", 5: "文字稿+切视频"}
STEP_PCT = {1: 0, 2: 40, 3: 42, 4: 72, 5: 78}          # 每步开始时的大致进度(%)

app = FastAPI(title="智能切片服务", version="1.0",
              description="把长视频按话题全自动切成章节短视频，并输出字幕、标题、导读；可再合成 9:16 竖屏成片。全部在本机运行。")


# ---------------------------------------------------------------- 鉴权
def _keys():
    ks = list(config._cfg.get("api_keys", []))
    ks += [k.strip() for k in os.environ.get("SMARTSLICE_API_KEYS", "").split(",") if k.strip()]
    return ks


GUI_SESSION_AUTH = None


def auth(request: Request, authorization: Optional[str] = Header(None)):
    ks = _keys()
    if not ks:
        if os.environ.get("SMARTSLICE_ALLOW_NO_AUTH") == "1":
            return
        raise HTTPException(503, "服务没有配置 API Key")
    if GUI_SESSION_AUTH and GUI_SESSION_AUTH(request):
        return
    tok = (authorization or "")[7:].strip() if (authorization or "").lower().startswith("bearer ") else ""
    if not any(hmac.compare_digest(tok, k) for k in ks):
        raise HTTPException(401, "API Key 不对或没有提供（请求头 Authorization: Bearer <Key>）")


# ---------------------------------------------------------------- 任务存取
_lock = threading.RLock()
_q = queue.Queue()
_procs = {}            # job_id -> 正在跑的子进程
_cancel = set()
_stopping = threading.Event()
_worker_thread = None

def _stop_process(p):
    if p.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, timeout=15)
        else:
            os.killpg(p.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def jdir(jid):
    if not re.fullmatch(r"[0-9a-f]{12}", jid):
        raise HTTPException(404, "任务不存在")
    d = JOBS / jid
    if not d.exists():
        raise HTTPException(404, "任务不存在")
    return d


def load(jid):
    with _lock:
        return json.loads((jdir(jid) / "job.json").read_text(encoding="utf-8"))


def save(job):
    with _lock:
        p = JOBS / job["id"] / "job.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)


def update(jid, **kw):
    with _lock:
        job = load(jid)
        job.update(kw)
        job["updated"] = time.time()
        save(job)
        return job


def new_job(kind, name, params, parent=None):
    jid = uuid.uuid4().hex[:12]
    (JOBS / jid).mkdir(parents=True)
    job = {"id": jid, "kind": kind, "name": name, "status": "queued", "step": "", "progress": 0, "message": "排队中",
           "text_ready": False, "created": time.time(), "updated": time.time(), "params": params, "parent": parent, "error": ""}
    save(job)
    return job


def public(job):
    d = {k: v for k, v in job.items() if k not in ("params",)}
    d["params"] = {k: v for k, v in job["params"].items() if k not in ("video",)}
    if job["kind"] == "batch":
        d["params"]["items"] = [{"source_name": item["source_name"], "model_snapshot": item["model_snapshot"]}
                                for item in job["params"]["items"]]
    return d


# ---------------------------------------------------------------- 后台执行
def _run_cmd(jid, cmd, on_line):
    log = (JOBS / jid / "log.txt").open("a", encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1",
               FLASHRT_METRICS_PATH=str(JOBS / jid / "metrics.jsonl"), FLASHRT_STAGE="vertical")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                         errors="replace", env=env, cwd=str(HERE), start_new_session=os.name != "nt")
    with _lock:
        _procs[jid] = p
        if jid in _cancel or _stopping.is_set():
            _stop_process(p)
    try:
        for line in p.stdout:
            line = line.rstrip()
            log.write(line + "\n"); log.flush()
            on_line(line)
        return p.wait()
    finally:
        log.close()


def _v4_progress(jid, line, progress, total_tasks):
    if not line.startswith("V4_PROGRESS "):
        return False
    try:
        event = json.loads(line.removeprefix("V4_PROGRESS "))
        progress[event["task_id"]] = event["completed"]
        percent = min(99, int(100 * sum(progress.values()) / max(1, total_tasks * event["total"])))
        update(jid, step=event["phase"], progress=percent, current_task=event["task_id"],
               current_model=event["model"], stage_progress={"completed": event["completed"], "total": event["total"]},
               message=f"{event['phase']} {event['completed']}/{event['total']}")
    except (KeyError, ValueError, TypeError):
        pass
    return True


def _do_slice(job):
    jid, pr = job["id"], job["params"]
    out = JOBS / jid / "out"
    jf = JOBS / jid / "run_job.json"
    jf.write_text(json.dumps({"video": pr["video"], "out": str(out), "target": pr.get("target"),
                              "source_name": pr.get("source_name"), "source_id": pr.get("source_id"),
                              "timestamps_only": pr.get("timestamps_only", False),
                              "descriptions": pr.get("descriptions", False),
                              "no_subtitles": pr.get("no_subtitles", False),
                              "chapter_mode": pr.get("chapter_mode"),
                              **({"model_snapshot": pr["model_snapshot"]} if "model_snapshot" in pr else {})},
                             ensure_ascii=False), encoding="utf-8")
    progress = {}
    v4 = os.environ.get("AUTOSLICE_V4_SERVICE") == "1"

    def on_line(line):
        if v4:
            _v4_progress(jid, line, progress, 1)
            return
        m = re.match(r"=== (\d)/5 ", line)
        if m:
            n = int(m.group(1))
            update(jid, step=STEP_NAMES[n], progress=STEP_PCT[n], message=f"{n}/5 {STEP_NAMES[n]}")
        m = re.match(r"视频进度 (\d+)/(\d+)", line)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            update(jid, progress=80 + int(20 * a / b), message=f"文字稿已完成，正在切视频 {a}/{b}")
        if line.startswith("文字稿已完成"):
            update(jid, text_ready=True, progress=80, message="文字稿已完成，视频还在切")
        m = re.match(r"进度 (\d+)/(\d+)", line)
        if m:
            update(jid, progress=int(40 * int(m.group(1)) / max(int(m.group(2)), 1)))

    command = ([sys.executable, str(HERE / "run_v4.py"), "single", str(jf), "--retry-failed", "--retry-cancelled"]
               if v4
               else [sys.executable, str(HERE / "run.py"), str(jf)])
    rc = _run_cmd(jid, command, on_line)
    if rc == 0 and (out / "timestamps.json").is_file():
        update(jid, text_ready=True)
    return rc


def _do_batch(job):
    from v4_runtime.service_api import write_manifest
    jid, pr = job["id"], job["params"]
    root = JOBS / jid
    _, manifest = write_manifest(root / "inputs", pr["items"], pr["options"])
    progress = {}
    def on_line(line):
        _v4_progress(jid, line, progress, len(pr["items"]))
    command = [sys.executable, str(HERE / "run_v4.py"), "batch", "--manifest", str(manifest),
               "--out-root", str(root / "out")]
    if pr.get("retry_task_ids"):
        for tid in pr["retry_task_ids"]:
            command += ["--retry", tid]
    else:
        command += ["--retry-failed", "--retry-cancelled"]
    return _run_cmd(jid, command, on_line)


def _do_vertical(job):
    jid, pr = job["id"], job["params"]
    parent = pr["parent_out"]
    cmd = [sys.executable, str(HERE / "step6_vertical.py"), parent]
    flags = {"font": "--font", "sub_font": "--subfont", "background": "--bg", "logo": "--logo", "title_color": "--tcolor",
             "sub_color": "--scolor", "title_size": "--tsize", "sub_size": "--ssize"}
    for k, f in flags.items():
        if pr.get(k):
            cmd += [f, str(pr[k])]
    if pr.get("only"):
        cmd += ["--only", "|".join(pr["only"])]
    total = {"n": 0}

    def on_line(line):
        m = re.match(r"竖屏完成 \((\d+)/(\d+)\)", line)
        if m:
            update(jid, progress=int(100 * int(m.group(1)) / int(m.group(2))), message=line)
        elif line.strip():
            update(jid, message=line[:200])

    return _run_cmd(jid, cmd, on_line)


def worker():
    while True:
        jid = _q.get()
        try:
            if jid is None:
                return
            with _lock:
                if _stopping.is_set():
                    continue
                job = load(jid)
                if jid in _cancel or job["status"] != "queued":
                    continue
                _procs[jid] = None
                update(jid, status="running", message="开始处理", error="")
            rc = (_do_slice(job) if job["kind"] == "slice" else
                  _do_batch(job) if job["kind"] == "batch" else _do_vertical(job))
            with _lock:
                if jid in _cancel:
                    update(jid, status="cancelled", message="已取消")
                elif _stopping.is_set():
                    update(jid, status="queued", message="服务停止，等待恢复")
                elif rc == 0:
                    update(jid, status="done", progress=100, message="完成")
                else:
                    tail = (JOBS / jid / "log.txt").read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
                    update(jid, status="failed", message="失败", error=" / ".join(tail))
        except Exception as e:
            try:
                if jid in _cancel:
                    update(jid, status="cancelled", message="已取消")
                elif _stopping.is_set():
                    update(jid, status="queued", message="服务停止，等待恢复")
                else:
                    update(jid, status="failed", message="失败", error=repr(e))
            except Exception:
                pass
        finally:
            with _lock:
                _procs.pop(jid, None)
            _q.task_done()


@app.on_event("startup")
def _startup():
    global _worker_thread
    _stopping.clear()
    for d in sorted(JOBS.iterdir()):          # 重启后：没做完的任务接着做
        try:
            job = json.loads((d / "job.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        if job["status"] in ("queued", "running"):
            update(job["id"], status="queued", message="服务重启，重新排队（会从断点继续）")
            _q.put(job["id"])
    _worker_thread = threading.Thread(target=worker, daemon=True)
    _worker_thread.start()

@app.on_event("shutdown")
def _shutdown():
    # Stop only child processes started by this application. Running jobs
    # remain recoverable when the service starts again.
    with _lock:
        _stopping.set()
        for p in list(_procs.values()):
            if p is not None:
                _stop_process(p)
        _q.put(None)
    if _worker_thread is not None:
        _worker_thread.join(timeout=35)
        if _worker_thread.is_alive():
            with _lock:
                for p in list(_procs.values()):
                    if p is not None and p.poll() is None:
                        try:
                            p.kill()
                        except ProcessLookupError:
                            pass
            _worker_thread.join(timeout=5)
            if _worker_thread.is_alive():
                logging.error("Auto-Slice worker did not stop before service shutdown")


# ---------------------------------------------------------------- 接口：任务
def _parse_target(t):
    if t is None or t == "":
        return DEFAULT_TARGET
    if t.lower() in ("none", "null", "topic"):
        return None
    m = re.fullmatch(r"(\d+)\s*[-,~]\s*(\d+)", t)
    if not m or int(m.group(1)) >= int(m.group(2)):
        raise HTTPException(400, 'target 格式应为 "120-210"（每段最短-最长秒数）或 "none"（按话题自然分）')
    return [int(m.group(1)), int(m.group(2))]


@app.post("/v1/jobs", dependencies=[Depends(auth)], summary="提交切片任务")
async def create_job(file: Optional[UploadFile] = File(None, description="视频文件（上传）"),
                     video_path: Optional[str] = Form(None, description="服务器上已有的视频路径（需在 allowed_input_dirs 里）"),
                     video_url: Optional[str] = Form(None, description="http/https 视频链接，服务器自己下载"),
                     target: Optional[str] = Form(None, description='每段目标时长，如 "120-210"（秒，默认 2~3.5 分钟）；"none" 按话题自然分'),
                     name: Optional[str] = Form(None, description="任务名（可选）"),
                     timestamps_only: bool = Form(False), descriptions: bool = Form(False),
                     no_subtitles: bool = Form(False), chapter_mode: Optional[str] = Form(None),
                     model_config_json: Optional[str] = Form(None, alias="model_config"), model_preset: Optional[str] = Form(None)):
    if chapter_mode not in (None, "balanced", "strict", "semantic"):
        raise HTTPException(400, "invalid chapter_mode")
    if sum(x is not None for x in (file, video_path, video_url)) != 1:
        raise HTTPException(400, "file / video_path / video_url 三选一")
    if video_url is not None and not _valid_video_url(video_url):
        raise HTTPException(400, "video_url 只支持无内嵌凭据的 http / https 地址")
    snapshot = None
    if os.environ.get("AUTOSLICE_V4_SERVICE") == "1":
        from v4_runtime.service_api import resolve_request
        snapshot = await asyncio.to_thread(resolve_request, model_config_json, model_preset)
    elif model_config_json is not None or model_preset is not None:
        raise HTTPException(400, "Model selection requires V4")
    tgt = _parse_target(target)
    source_name = (file.filename if file else Path(video_path).name if video_path is not None
                   else Path(urlsplit(video_url).path).name or "video")
    job = new_job("slice", name or source_name, {"target": tgt, "source_name": source_name,
                  "timestamps_only": timestamps_only, "descriptions": descriptions,
                  "no_subtitles": no_subtitles, "chapter_mode": chapter_mode,
                  **({"model_snapshot": snapshot} if snapshot is not None else {})})
    job["status"] = "uploading"
    save(job)
    jid, d = job["id"], JOBS / job["id"]
    try:
        if file is not None:
            ext = Path(file.filename or "").suffix.lower()[:8] or ".mp4"
            dst, n = d / f"input{ext}", 0
            with dst.open("wb") as f:
                while chunk := await file.read(1 << 20):
                    n += len(chunk)
                    if n > MAX_UPLOAD_GB * 2 ** 30:
                        raise HTTPException(413, f"文件超过 {MAX_UPLOAD_GB:g}GB")
                    f.write(chunk)
        elif video_path is not None:
            src = Path(video_path).resolve()
            if not any(src == a or a in src.parents for a in ALLOWED_INPUT_DIRS):
                raise HTTPException(403, "这个路径不在允许读取的目录里（config.json 的 allowed_input_dirs）")
            if not src.is_file():
                raise HTTPException(400, "文件不存在")
            dst = src                                   # 直接读原文件，不复制
        else:
            if not _valid_video_url(video_url):
                raise HTTPException(400, "video_url 只支持无内嵌凭据的 http / https 地址")
            dst = d / ("input" + (Path(urlsplit(video_url).path).suffix.lower()[:8] or ".mp4"))
            await asyncio.to_thread(_download_video, video_url, dst)
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise
    job["params"]["video"] = str(dst)
    job["status"] = "queued"
    save(job)
    _q.put(jid)
    return public(job)


@app.get("/v1/jobs", dependencies=[Depends(auth)], summary="任务列表")
def list_jobs(limit: int = 50):
    js = []
    for d in JOBS.iterdir():
        try:
            js.append(json.loads((d / "job.json").read_text(encoding="utf-8")))
        except Exception:
            pass
    js.sort(key=lambda j: -j["created"])
    return [public(j) for j in js[:limit]]


@app.get("/v1/jobs/{jid}", dependencies=[Depends(auth)], summary="查询任务进度")
def get_job(jid: str):
    return public(load(jid))


@app.post("/v1/jobs/{jid}/cancel", dependencies=[Depends(auth)], summary="取消任务")
def cancel(jid: str):
    with _lock:
        job = load(jid)
        if job["status"] in ("done", "failed", "cancelled"):
            return public(job)
        _cancel.add(jid)
        p = _procs.get(jid)
        if p:
            _stop_process(p)
        return public(update(jid, status="cancelled", message="已取消"))

@app.post("/v1/jobs/{jid}/resume", dependencies=[Depends(auth)], summary="恢复失败或取消的任务")
def resume(jid: str):
    with _lock:
        job = load(jid)
        if job["status"] not in ("failed", "cancelled") or jid in _procs:
            raise HTTPException(409, "仅可恢复已停止的失败或取消任务")
        _cancel.discard(jid)
        if job["kind"] == "batch":
            job["params"].pop("retry_task_ids", None)
            save(job)
        job = update(jid, status="queued", message="等待恢复", error="")
        _q.put(jid)
        return public(job)


@app.delete("/v1/jobs/{jid}", dependencies=[Depends(auth)], summary="删除任务及其全部文件")
def delete(jid: str):
    job = load(jid)
    if job["status"] == "running" or jid in _procs:
        raise HTTPException(409, "任务正在运行，请先取消")
    shutil.rmtree(JOBS / jid, ignore_errors=True)
    return {"deleted": jid}


@app.get("/v1/jobs/{jid}/log", dependencies=[Depends(auth)], summary="任务日志(最后 200 行)")
def get_log(jid: str):
    p = jdir(jid) / "log.txt"
    return {"lines": p.read_text(encoding="utf-8", errors="replace").splitlines()[-200:] if p.exists() else []}


# ---------------------------------------------------------------- 接口：章节
def _out(jid):
    job = load(jid)
    if job["kind"] != "slice":
        raise HTTPException(400, "这是竖屏任务，章节在它的 parent 任务里")
    return JOBS / jid / "out"


def _chapter_dirs(out):
    return {int(d.name.split("_", 1)[0]): d for d in out.iterdir()
            if d.is_dir() and re.match(r"\d{2,}_", d.name)} if out.exists() else {}


def _read(p, default=""):
    return p.read_text(encoding="utf-8") if p.exists() else default


@app.get("/v1/jobs/{jid}/chapters", dependencies=[Depends(auth)], summary="章节列表（标题、导读、起止时间、字幕、是否需要人工复核）")
def chapters(jid: str, with_srt: bool = True):
    out = _out(jid)
    cj = out / "_中间文件" / "chapters.json"
    if not cj.exists():
        return {"ready": False, "chapters": []}
    data = json.loads(cj.read_text(encoding="utf-8"))
    notes = data.get("refine_notes", [])
    timestamps = out / "timestamps.json"
    if timestamps.is_file():
        exported = json.loads(timestamps.read_text(encoding="utf-8"))
        by_index = {r["index"]: r for r in exported["chapters"]}
        return {"ready": True, "text_ready": True, "timestamps_only": True,
                "files": [name for name in ("timestamps.csv", "timestamps.json", "transcript.txt", "subtitles.srt", "review_report.md", "task_metrics.json") if (out / name).is_file()],
                "chapters": [{"idx": c["idx"], "start": c["start"], "end": c["end"], "title": c["title"],
                              "summary": c["summary"], "needs_review": bool(by_index[c["idx"]]["warnings"]),
                              "warnings": by_index[c["idx"]]["warnings"], "video": None}
                             for c in data["chapters"]]}
    dirs = _chapter_dirs(out)
    res = []
    for c in data["chapters"]:
        d = dirs.get(c["idx"])
        if d is None:
            continue
        stem = d.name
        note = notes[c["idx"] - 2] if c["idx"] >= 2 and c["idx"] - 2 < len(notes) else None
        item = {"idx": c["idx"], "folder": stem, "start": c["start"], "end": c["end"],
                "title": _read(d / f"{stem}_标题.txt").strip() or c["title"],
                "summary": _read(d / f"{stem}_导读.txt").strip(),
                "needs_review": bool(note and "低置信度" in note["reason"]),
                "cut_reason": note["reason"] if note else "视频开头",
                "video": f"{stem}/{stem}.mp4" if (d / f"{stem}.mp4").exists() and (d / f"{stem}.mp4").stat().st_size > 0 else None,
                "vertical": f"{stem}/{stem}_竖屏.mp4" if (d / f"{stem}_竖屏.mp4").exists() else None}
        if with_srt:
            item["srt"] = _read(d / f"{stem}.srt")
        res.append(item)
    return {"ready": True, "text_ready": load(jid)["text_ready"], "chapters": res}


class ChapterEdit(BaseModel):
    title: Optional[str] = None
    summary: Optional[str] = None
    srt: Optional[str] = None


@app.put("/v1/jobs/{jid}/chapters/{idx}", dependencies=[Depends(auth)], summary="修改某一章的标题 / 导读 / 字幕（竖屏成片会用修改后的内容）")
def edit_chapter(jid: str, idx: int, body: ChapterEdit):
    d = _chapter_dirs(_out(jid)).get(idx)
    if d is None:
        raise HTTPException(404, "没有这一章")
    for val, suffix in ((body.title, "_标题.txt"), (body.summary, "_导读.txt"), (body.srt, ".srt")):
        if val is not None:
            (d / f"{d.name}{suffix}").write_text(val, encoding="utf-8")
    return {"ok": True}


@app.get("/v1/jobs/{jid}/files/{path:path}", dependencies=[Depends(auth)], summary="下载文件（章节视频、字幕、竖屏成片、复核报告）")
def download(jid: str, path: str):
    base = ((jdir(jid) / "out") if load(jid)["kind"] == "batch" else _out(jid)).resolve()
    f = (base / path).resolve()
    if base not in f.parents or not f.is_file() or "_中间文件" in f.parts or any(p.startswith(".") for p in f.relative_to(base).parts):
        raise HTTPException(404, "文件不存在")
    return FileResponse(f, filename=f.name)


# ---------------------------------------------------------------- 接口：竖屏成片
@app.post("/v1/jobs/{jid}/vertical", dependencies=[Depends(auth)], summary="把切片做成 9:16 竖屏成片")
async def vertical(jid: str,
                   chapters: Optional[str] = Form(None, description="只做这些章，逗号分隔，如 1,3,5；不填=全部"),
                   title_color: Optional[str] = Form(None, description="标题描边色 #RRGGBB，不填按底图自动配色"),
                   sub_color: Optional[str] = Form(None, description="字幕描边色 #RRGGBB"),
                   title_size: Optional[int] = Form(None), sub_size: Optional[int] = Form(None),
                   title_font: Optional[UploadFile] = File(None), sub_font: Optional[UploadFile] = File(None),
                   background: Optional[UploadFile] = File(None), logo: Optional[UploadFile] = File(None)):
    parent = load(jid)
    if parent["kind"] != "slice" or parent["status"] != "done":
        raise HTTPException(409, "切片任务还没完成（视频全部切完后才能做竖屏成片）")
    out = JOBS / jid / "out"
    only = None
    if chapters:
        dirs = _chapter_dirs(out)
        only = []
        for x in chapters.split(","):
            if x.strip().isdigit() and int(x) in dirs:
                only.append(f"{dirs[int(x)].name}.mp4")
    job = new_job("vertical", f"竖屏成片 {parent['name']}", {}, parent=jid)
    assets = JOBS / job["id"] / "assets"
    assets.mkdir()
    pr = {"parent_out": str(out), "only": only, "title_color": title_color, "sub_color": sub_color,
          "title_size": title_size, "sub_size": sub_size}
    for key, up in (("font", title_font), ("sub_font", sub_font), ("background", background), ("logo", logo)):
        if up is not None and up.filename:
            p = assets / (key + Path(up.filename).suffix.lower())
            p.write_bytes(await up.read())
            pr[key] = str(p)
    job["params"] = pr
    save(job)
    _q.put(job["id"])
    return public(job)


# ---------------------------------------------------------------- 其他
@app.get("/healthz", summary="服务是否在线(不需要 Key)")
def healthz():
    return {"ok": True}


@app.get("/v1/health", dependencies=[Depends(auth)], summary="检查应用和 FlashRT 服务")
def health():
    if os.environ.get("AUTOSLICE_V4_SERVICE") == "1":
        from v4_runtime.client import ManagerClient, ManagerClientError
        rs = envcheck.check_all(models=())
        try:
            manager = ManagerClient(os.environ.get("AUTOSLICE_MANAGER_URL", "http://127.0.0.1:8799"),
                                    token_file=os.environ.get("AUTOSLICE_MANAGER_TOKEN_FILE"))
            manager.request("/v1/status")
            rs.append(("ok", "Model Manager", "reachable"))
        except (ValueError, OSError, ManagerClientError) as exc:
            rs.append(("bad", "Model Manager", str(exc)))
    else:
        rs = envcheck.check_all()
    return {"ok": not any(r[0] == "bad" for r in rs), "checks": [{"status": s, "item": n, "message": m} for s, n, m in rs],
            "queue_length": _q.qsize()}


if __name__ == "__main__":
    import uvicorn
    if not _keys() and os.environ.get("SMARTSLICE_ALLOW_NO_AUTH") != "1":
        sys.exit("没有配置 API Key：在 config.json 里写 \"api_keys\": [\"你的Key\"]，或设置环境变量 SMARTSLICE_API_KEYS。")
    if not _keys() and config._cfg["host"] not in ("127.0.0.1", "localhost", "::1"):
        sys.exit("无鉴权模式仅允许监听本机地址。")
    log_dir = Path(config._cfg["log_dir"])
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=log_dir / "service.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.info("Starting Auto-Slice on %s:%s", config._cfg["host"], config._cfg["port"])
    uvicorn.run(app, host=config._cfg["host"], port=int(config._cfg["port"]))
