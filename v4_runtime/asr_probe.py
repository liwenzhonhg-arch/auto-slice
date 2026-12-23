"""Run short ASR-only probes against registered Model Manager variants."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from .cli_tasks import ROOT, state_root
from .client import ManagerClient, ManagerClientError
from state import digest_file, write_json
from asr_diagnostics import redact


def add_arguments(parser):
    parser.add_argument("--audio", type=Path)
    parser.add_argument("--start", type=float, default=0)
    parser.add_argument("--duration", type=float, default=20)
    parser.add_argument("--segment-from", type=Path, help="Previous output directory containing segment bounds")
    parser.add_argument("--segment", type=int, help="Zero-based segment index from --segment-from")
    parser.add_argument("--variant", action="append", default=[], metavar="ID[=JSON]",
                        help='Registered ID and optional declared parameters, e.g. asr={"accuracy":0.9}')
    parser.add_argument("--policy", choices=("strict", "compatible", "estimate"), default="compatible")
    parser.add_argument("--list-models", action="store_true")
    parser.add_argument("--raw-response", action="store_true", help="Save private raw responses including transcript")
    parser.add_argument("--output", type=Path, help="New diagnostic directory")


def variant_selection(value):
    key, sep, params = value.partition("=")
    if not key:
        raise ValueError("模型编号不能为空")
    params = json.loads(params) if sep else {}
    if not isinstance(params, dict):
        raise ValueError("模型参数须为 JSON 对象")
    return {"id": key, "parameters": params}


def bounds(args, audio):
    if args.segment_from is not None or args.segment is not None:
        if args.segment_from is None or args.segment is None or args.segment < 0:
            raise ValueError("请同时提供 --segment-from 和非负 --segment")
        work = args.segment_from.expanduser().resolve() / "_中间文件"
        identity = json.loads((work / "job_state.json").read_text(encoding="utf-8"))["identity"]
        if digest_file(audio) != identity["video_sha256"]:
            raise ValueError("素材哈希与旧任务不同")
        segments = json.loads((work / "segments.json").read_text(encoding="utf-8"))
        if args.segment >= len(segments):
            raise ValueError("分段编号超出范围")
        start, end = segments[args.segment]
        duration = end-start
    else:
        start, duration = args.start, args.duration
    if not 0 <= start < float("inf") or not 0 < duration <= 120:
        raise ValueError("起点须非负，诊断时长须在 0 到 120 秒之间")
    return start, duration


def run(args, cfg):
    client = ManagerClient(cfg["manager_url"], token_file=cfg["token_file"])
    catalog = [m for m in client.catalog() if m["role"] == "asr"]
    if args.list_models:
        for model in catalog:
            print(json.dumps({k: model.get(k) for k in ("id", "model_id", "revision", "parameters", "weights_status")},
                             ensure_ascii=False))
        return 0
    if not args.audio:
        raise ValueError("请提供 --audio 音频路径")
    audio = args.audio.expanduser().resolve()
    if not audio.is_file():
        raise ValueError("音频文件不存在：" + str(audio))
    with audio.open("rb"):
        pass
    start, duration = bounds(args, audio)
    choices = [variant_selection(v) for v in args.variant] or [{"id": "asr", "parameters": {}}]
    registered = {m["id"] for m in catalog}
    if any(v["id"] not in registered for v in choices):
        raise ValueError("ASR 模型未注册，请先使用 --list-models")
    snapshots = [client.validate(stages={"asr": v}) for v in choices]
    output = (args.output.expanduser().resolve() if args.output else
              state_root().parent / "asr-diagnostics" / (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]))
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    results, released, acquired = [], None, False
    print("诊断目录", output, flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix="audio-", dir=output) as temp:
            wav = Path(temp) / "clip.wav"
            proc = subprocess.run(["ffmpeg", "-v", "error", "-n", "-ss", str(start), "-i", str(audio),
                                   "-t", str(duration), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
                                   "-c:a", "pcm_s16le", str(wav)], capture_output=True, text=True)
            if proc.returncode:
                raise ValueError("无法提取指定音频区间")
            info = client.request("/v1/status")
            timeout = sum(info["timeouts"][k] for k in ("request_timeout", "drain_seconds", "stop_timeout", "kill_timeout", "startup_timeout")) + 30
            client.release_timeout = timeout
            client.acquire()
            acquired = True
            try:
                for index, (choice, snapshot) in enumerate(zip(choices, snapshots, strict=True), 1):
                    directory = output / f"variant-{index:02d}"
                    directory.mkdir(mode=0o700)
                    scope = uuid.uuid4().hex[:20]
                    model = snapshot["stages"]["asr"]
                    row = {"variant": choice, "model_id": model["model_id"], "revision": model["revision"]}
                    try:
                        client.bind(scope, snapshot)
                        client.activate("asr", scope, timeout)
                        env = client.environment(snapshot["models"], scope, timeout, model)
                        env.pop("AUTOSLICE_MANAGER_TOKEN", None)
                        env.update(FLASHRT_ASR_TIMING_POLICY=args.policy, FLASHRT_ASR_ALLOW_CHUNK_FALLBACK="false",
                                   FLASHRT_ASR_SAVE_RAW="false", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
                        command = [sys.executable, "-B", str(ROOT / "code/asr_probe_worker.py"), str(wav), str(directory), str(start)]
                        if args.raw_response:
                            command.append("--raw")
                        proc = subprocess.run(command, env=env, cwd=ROOT, capture_output=True, text=True,
                                              encoding="utf-8", errors="replace")
                        result_path = directory / "result.json"
                        row.update(json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else
                                   {"status": "failed", "error": f"诊断进程退出 {proc.returncode}"})
                    except (OSError, ValueError, ManagerClientError) as exc:
                        row.update(status="failed", error=redact(str(exc).replace(client.token, "[redacted]")))
                    results.append(redact(row))
                    print(f"{index}. {model['model_id']} {model['revision']}  {row['status']}", flush=True)
            finally:
                try:
                    client.release()
                    released = True
                except ManagerClientError as exc:
                    released = False
                    print("模型租约释放未确认", redact(str(exc).replace(client.token, "[redacted]")), file=sys.stderr)
    finally:
        write_json(output / "summary.json", {"audio": str(audio), "start": start, "duration": duration,
                   "policy": args.policy, "raw_saved": args.raw_response, "lease_acquired": acquired,
                   "lease_released": released, "results": results})
    return int(not results or not released or any(r["status"] != "completed" for r in results))


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    add_arguments(p)
    return p
