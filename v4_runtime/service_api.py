"""V4 model and batch endpoints for the existing HTTP service."""
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from fastapi import Body, Depends, HTTPException

from .client import ManagerClient, ManagerClientError
from .plans import PresetStore, preview_template, resolve_document


def manager_client():
    return ManagerClient(os.environ.get("AUTOSLICE_MANAGER_URL", "http://127.0.0.1:8799"))


def manager_error(exc):
    return HTTPException(422 if isinstance(exc, (ValueError, ManagerClientError))
                         and getattr(exc, "status", 422) == 422 else 503, str(exc))


def resolve_request(model_config=None, model_preset=None, snapshot=None):
    if sum(v is not None for v in (model_config, model_preset, snapshot)) > 1:
        raise HTTPException(422, "Specify one model configuration or preset")
    try:
        if isinstance(model_config, str):
            if len(model_config) > 65536:
                raise ValueError("Model configuration is too large")
            model_config = json.loads(model_config)
            if model_config is None:
                raise ValueError("Model configuration must be a JSON object")
        if model_preset is not None:
            model_config = PresetStore().load(model_preset)
        if snapshot is not None:
            model_config = snapshot
        client = manager_client()
        return resolve_document(client, model_config) if model_config is not None else client.validate()
    except FileNotFoundError as exc:
        raise (HTTPException(404, "Preset not found") if model_preset is not None else manager_error(exc)) from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise manager_error(exc) from exc


def resolve_items(service, body, require_batch=False, trusted_uploads=()):
    allowed = {"mode", "items", "model_config", "model_preset", "timestamps_only", "descriptions",
               "no_subtitles", "chapter_mode", "target", "name"}
    if not isinstance(body, dict) or set(body) - allowed:
        raise HTTPException(422, "Invalid task request")
    if "name" in body and not isinstance(body["name"], str):
        raise HTTPException(422, "Invalid name")
    mode = body.get("mode", "batch" if require_batch else "single")
    items = body.get("items")
    if (mode not in ("single", "batch") or require_batch and mode != "batch"
            or not isinstance(items, list) or not items or mode == "single" and len(items) != 1):
        raise HTTPException(422, "Provide items for the selected mode")
    options = {}
    for key in ("timestamps_only", "descriptions", "no_subtitles"):
        if key in body:
            if type(body[key]) is not bool:
                raise HTTPException(422, "Invalid " + key)
            options[key] = body[key]
    if body.get("chapter_mode") not in (None, "balanced", "strict", "semantic"):
        raise HTTPException(422, "Invalid chapter_mode")
    if "chapter_mode" in body:
        options["chapter_mode"] = body["chapter_mode"]
    if "target" in body:
        target = body["target"]
        if isinstance(target, str):
            target = service._parse_target(target)
        elif target is not None and (not isinstance(target, list) or len(target) != 2
                or any(type(v) not in (int, float) or not 0 < v < float("inf") for v in target)
                or target[0] >= target[1]):
            raise HTTPException(422, "Invalid target")
        options["target"] = target
    default = resolve_request(body.get("model_config"), body.get("model_preset"))
    result = []
    for item in items:
        if not isinstance(item, dict) or set(item) - {"video_path", "model_config", "model_preset"}:
            raise HTTPException(422, "Invalid item")
        if not isinstance(item.get("video_path"), str):
            raise HTTPException(422, "video_path is required")
        src = Path(item["video_path"]).expanduser().resolve()
        if src not in trusted_uploads and not any(src == root or root in src.parents for root in service.ALLOWED_INPUT_DIRS):
            raise HTTPException(403, "Input path is outside allowed_input_dirs")
        if not src.is_file():
            raise HTTPException(400, "Input file does not exist")
        snapshot = (resolve_request(item.get("model_config"), item.get("model_preset"))
                    if "model_config" in item or "model_preset" in item else default)
        result.append({"video": str(src), "source_name": src.name, "model_snapshot": snapshot})
    return mode, result, options


def write_manifest(folder, items, options, single_out=None):
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for index, item in enumerate(items):
        job = dict(options, **item)
        if single_out is not None:
            job["out"] = str(single_out)
        path = folder / f"{index:06d}.json"
        path.write_text(json.dumps(job, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        paths.append(str(path))
    manifest = folder / "manifest.json"
    manifest.write_text(json.dumps(paths, ensure_ascii=False), encoding="utf-8")
    return paths, manifest


def preview(mode, items, options):
    with tempfile.TemporaryDirectory(prefix="autoslice-plan-") as temp:
        root = Path(temp)
        paths, manifest = write_manifest(root / "inputs", items, options,
                                         root / "out" if mode == "single" else None)
        script = Path(__file__).resolve().parents[1] / "code" / "run_v4.py"
        cmd = [sys.executable, str(script), mode]
        cmd += [paths[0]] if mode == "single" else ["--manifest", str(manifest), "--out-root", str(root / "out")]
        cmd.append("--plan")
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=900)
        if proc.returncode:
            raise HTTPException(422, (proc.stderr or proc.stdout)[-2000:])
        try:
            return json.loads(proc.stdout)
        except ValueError as exc:
            raise HTTPException(503, "Cannot read scheduler preview") from exc


def install(service):
    app, auth = service.app, service.auth

    @app.get("/v1/models", dependencies=[Depends(auth)])
    def list_models():
        try:
            return {"models": manager_client().catalog()}
        except (OSError, ValueError, RuntimeError) as exc:
            raise manager_error(exc) from exc

    @app.get("/v1/manager/status", dependencies=[Depends(auth)])
    def manager_status():
        try:
            return manager_client().request("/v1/status")
        except (OSError, ValueError, RuntimeError) as exc:
            raise manager_error(exc) from exc

    @app.get("/v1/model-presets", dependencies=[Depends(auth)])
    def list_presets():
        return {"presets": PresetStore().list()}

    @app.get("/v1/model-presets/{name}", dependencies=[Depends(auth)])
    def get_preset(name: str):
        try:
            return {"name": name, "snapshot": PresetStore().load(name)}
        except FileNotFoundError as exc:
            raise HTTPException(404, "Preset not found") from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.put("/v1/model-presets/{name}", dependencies=[Depends(auth)])
    def save_preset(name: str, body: dict = Body(...)):
        try:
            return PresetStore().save(name, resolve_request(model_config=body))
        except (OSError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/v1/model-presets/{name}", dependencies=[Depends(auth)])
    def delete_preset(name: str):
        try:
            PresetStore().delete(name)
            return {"deleted": name}
        except FileNotFoundError as exc:
            raise HTTPException(404, "Preset not found") from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/v1/plans/preview", dependencies=[Depends(auth)])
    async def preview_plan(body: dict = Body(...)):
        if "items" not in body:
            if set(body) - {"mode", "model_config", "model_preset", "timestamps_only", "descriptions"}:
                raise HTTPException(422, "Invalid template request")
            mode = body.get("mode", "single")
            options = {key: body.get(key, False) for key in ("timestamps_only", "descriptions")}
            if mode not in ("single", "batch") or any(type(v) is not bool for v in options.values()):
                raise HTTPException(422, "Invalid template options")
            snapshot = await asyncio.to_thread(resolve_request, body.get("model_config"), body.get("model_preset"))
            try:
                return preview_template(snapshot, mode, options, service.config._cfg["correction_mode"])
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        mode, items, options = await asyncio.to_thread(resolve_items, service, body)
        try:
            return await asyncio.to_thread(preview, mode, items, options)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(503, "Cannot generate execution plan") from exc

    @app.post("/v1/batches", dependencies=[Depends(auth)])
    async def create_batch(body: dict = Body(...)):
        _, items, options = await asyncio.to_thread(resolve_items, service, body, True)
        job = service.new_job("batch", body.get("name") or "Batch", {"items": items, "options": options})
        service._q.put(job["id"])
        return service.public(job)

    @app.get("/v1/jobs/{jid}/batch", dependencies=[Depends(auth)])
    def batch_report(jid: str):
        if service.load(jid)["kind"] != "batch":
            raise HTTPException(400, "Not a batch job")
        folder = service.jdir(jid) / "out" / ".auto-slice-v4" / "batches"
        reports = sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime_ns)
        if not reports:
            return {"ready": False}
        return {"ready": True, "report": json.loads(reports[-1].read_text(encoding="utf-8"))}

    @app.post("/v1/jobs/{jid}/batch/retry", dependencies=[Depends(auth)])
    def retry_batch(jid: str, body: dict = Body(...)):
        ids = body.get("task_ids")
        if (set(body) != {"task_ids"} or not isinstance(ids, list) or not ids
                or any(not isinstance(t, str) or not re.fullmatch(r"[0-9a-f]{20}", t) for t in ids)
                or len(set(ids)) != len(ids)):
            raise HTTPException(422, "Provide unique task IDs")
        with service._lock:
            job = service.load(jid)
            if job["kind"] != "batch" or job["status"] not in ("failed", "cancelled") or jid in service._procs:
                raise HTTPException(409, "Only stopped failed or cancelled batches can be retried")
            folder = service.jdir(jid) / "out" / ".auto-slice-v4" / "tasks"
            for tid in ids:
                path = folder / (tid + ".json")
                if not path.is_file() or json.loads(path.read_text(encoding="utf-8"))["status"] not in ("failed", "cancelled"):
                    raise HTTPException(422, "Task is not failed or cancelled")
            job["params"]["retry_task_ids"] = ids
            service.save(job)
            service._cancel.discard(jid)
            job = service.update(jid, status="queued", message="等待重试", error="")
            service._q.put(jid)
            return service.public(job)
