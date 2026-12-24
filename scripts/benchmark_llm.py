"""Measure OpenAI-compatible LLM HTTP requests without saving prompts by default."""
import argparse
import csv
import hashlib
import io
import json
import os
import re
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
sys.path.insert(0, str(ROOT))
from flashrt_client import performance
from v4_runtime.client import ManagerClient


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read_text(path):
    return Path(path).read_text(encoding="utf-8")


def safe_url(value):
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ("", "/")):
        raise ValueError("服务 URL 必须是无凭据、无路径的 HTTP(S) origin")
    return value.rstrip("/")


def valid_usage(obj):
    usage = obj.get("usage") if isinstance(obj, dict) else None
    if not isinstance(usage, dict):
        return None, None
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    return (prompt if type(prompt) is int and prompt >= 0 else None,
            completion if type(completion) is int and completion >= 0 else None)


def stream_response(response, started):
    content, events = [], []
    ttft = usage = None
    while True:
        line = response.readline()
        if not line:
            break
        try:
            text = line.decode("utf-8").strip()
        except UnicodeError as exc:
            raise ValueError("stream 含无效 UTF-8") from exc
        if not text.startswith("data:"):
            continue
        data = text[5:].strip()
        if data == "[DONE]":
            break
        try:
            event = json.loads(data)
        except ValueError as exc:
            raise ValueError("stream event 不是有效 JSON") from exc
        if not isinstance(event, dict):
            continue
        events.append(event)
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        choices = event.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        first = choices[0] if isinstance(choices[0], dict) else {}
        delta = first.get("delta") if isinstance(first.get("delta"), dict) else {}
        chunk = delta.get("content")
        if isinstance(chunk, str) and chunk:
            if ttft is None:
                ttft = time.perf_counter() - started
            content.append(chunk)
    return {"choices": [{"message": {"content": "".join(content)}}], "usage": usage or {}}, ttft, events


def request_once(url, model, prompt, system, args, authorization=None):
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    body = {"model": model, "messages": messages, "stream": bool(args.stream),
            "max_tokens": args.max_tokens}
    if args.temperature is not None:
        body["temperature"] = args.temperature
    if args.json_response:
        body["response_format"] = {"type": "json_object"}
    if args.stream:
        body["stream_options"] = {"include_usage": True}
    payload = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
    headers = {"Accept": "text/event-stream" if args.stream else "application/json",
               "Content-Type": "application/json"}
    if authorization:
        headers["Authorization"] = authorization
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    started = time.perf_counter()
    status, raw_text, response_obj, ttft, server = None, None, None, None, {}
    error = None
    try:
        with opener.open(req, timeout=args.timeout) as response:
            status = response.status
            if args.stream:
                response_obj, ttft, raw_events = stream_response(response, started)
                raw_text = json.dumps(raw_events, ensure_ascii=False)
            else:
                data = response.read(128 * 1024 * 1024 + 1)
                if len(data) > 128 * 1024 * 1024:
                    raise ValueError("LLM 响应超过 128 MiB 限制")
                raw_text = data.decode("utf-8")
                response_obj = json.loads(raw_text)
                if not isinstance(response_obj, dict):
                    raise ValueError("LLM 响应不是 JSON object")
    except urllib.error.HTTPError as exc:
        status = exc.code
        error = f"HTTP {exc.code}"
        exc.close()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, UnicodeError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    elapsed = time.perf_counter() - started
    if response_obj is not None:
        server = performance(response_obj)
        if not args.stream:
            prompt_tokens, completion_tokens = valid_usage(response_obj)
        else:
            prompt_tokens, completion_tokens = valid_usage(response_obj)
    else:
        prompt_tokens = completion_tokens = None
    result = {"status": "ok" if error is None and status == 200 else "failed",
            "http_status": status, "http_e2e_seconds": elapsed,
            "ttft_seconds": ttft, "input_tokens": prompt_tokens, "output_tokens": completion_tokens,
            "server_ttft_seconds": server.get("ttft_seconds"),
            "prefill_tokens_per_second": server.get("prefill_tokens_per_second"),
            "decode_tokens_per_second": server.get("decode_tokens_per_second"),
            "native_call_count": server.get("native_call_count"),
            "server_e2e_seconds": server.get("server_e2e_seconds"),
            "server_metrics_raw": server.get("raw", {}), "error": error,
            "raw_response": raw_text if args.save_raw_response else None}
    result["metric_availability"] = {key: "available" if result.get(key) is not None else "unavailable"
                                     for key in ("input_tokens", "output_tokens", "ttft_seconds",
                                                 "server_ttft_seconds", "prefill_tokens_per_second",
                                                 "decode_tokens_per_second", "native_call_count",
                                                 "server_e2e_seconds")}
    return result


def redact_launch_args(args):
    hidden = ("token", "api-key", "api_key", "apikey", "password", "secret", "credential")
    result, redact_next = [], False
    for item in args:
        if redact_next:
            result.append("<redacted>")
            redact_next = False
            continue
        if item.startswith("-") and any(part in item.lower() for part in hidden):
            if "=" in item:
                result.append(item.split("=", 1)[0] + "=<redacted>")
            else:
                result.append(item)
                redact_next = True
        else:
            result.append(item)
    return result


class ResourceSampler:
    def __init__(self, client):
        self.client = client
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.samples = []

    def start(self):
        self.sample()
        self.thread.start()

    def sample(self):
        try:
            item = self.client.request("/v1/resources", timeout=3)
            self.samples.append(item)
        except Exception:
            pass

    def run(self):
        while not self.stop_event.wait(1.0):
            self.sample()

    def close(self):
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=4)
        self.sample()
        usage = []
        resident_counts = []
        for item in self.samples:
            residents = item.get("resident_processes")
            if isinstance(residents, list):
                values = [row.get("usage", {}).get("rss_bytes") for row in residents
                          if isinstance(row, dict) and isinstance(row.get("usage"), dict)
                          and type(row["usage"].get("rss_bytes")) is int]
                resident_counts.append(len(values))
                if values:
                    usage.append(sum(values))
            else:
                value = item.get("process_usage", {}).get("rss_bytes")
                if type(value) is int:
                    usage.append(value)
                resident_counts.append(1 if type(value) is int else 0)
        available = [x.get("system_memory", {}).get("mem_available_bytes") for x in self.samples
                     if isinstance(x.get("system_memory"), dict)
                     and type(x["system_memory"].get("mem_available_bytes")) is int]
        peak = max(usage) if usage else None
        return {"samples": len(self.samples), "peak_process_group_rss_bytes": peak,
                "peak_resident_rss_bytes": peak,
                "peak_resident_model_count": max(resident_counts) if resident_counts else None,
                "minimum_mem_available_bytes": min(available) if available else None,
                "source": "Model Manager /v1/resources; summed process-group RSS and /proc/meminfo MemAvailable"}


def finite_mean(values):
    rows = [v for v in values if type(v) in (int, float)]
    return statistics.mean(rows) if rows else None


def summary(calls):
    return {"measured_requests": len(calls),
            "successful_requests": sum(x.get("status") == "ok" for x in calls),
            "mean_http_e2e_seconds": finite_mean([x.get("http_e2e_seconds") for x in calls]),
            "median_http_e2e_seconds": statistics.median([x["http_e2e_seconds"] for x in calls
                                                          if type(x.get("http_e2e_seconds")) in (int, float)])
            if any(type(x.get("http_e2e_seconds")) in (int, float) for x in calls) else None,
            "input_tokens": sum(x["input_tokens"] for x in calls if type(x.get("input_tokens")) is int)
            if any(type(x.get("input_tokens")) is int for x in calls) else None,
            "output_tokens": sum(x["output_tokens"] for x in calls if type(x.get("output_tokens")) is int)
            if any(type(x.get("output_tokens")) is int for x in calls) else None,
            "ttft_seconds": finite_mean([x.get("ttft_seconds") for x in calls]),
            "prefill_tokens_per_second": finite_mean([x.get("prefill_tokens_per_second") for x in calls]),
            "decode_tokens_per_second": finite_mean([x.get("decode_tokens_per_second") for x in calls]),
            "native_call_count": sum(x["native_call_count"] for x in calls
                                      if type(x.get("native_call_count")) is int)
            if any(type(x.get("native_call_count")) is int for x in calls) else None}


def markdown(report):
    meta, total = report["metadata"], report["summary"]
    resources = report.get("resource_samples") or {}
    def show(value):
        return "unavailable" if value is None else str(value)
    lines = ["# LLM HTTP 性能诊断", "", f"- 模型：`{meta['model_id']}`",
             f"- 版本：`{meta.get('model_version') or 'unavailable'}`",
             f"- 请求模式：`{'stream' if meta['stream'] else 'non-stream'}`",
             f"- 管理路径：`{meta['endpoint_mode']}`",
             f"- 管理器驻留：`{show(meta.get('manager_resident_mode'))}`；最大模型数：`{show(meta.get('manager_max_resident_models'))}`",
             f"- Prompt SHA-256：`{meta['prompt_sha256']}`（{meta['prompt_characters']} 字符；未保存全文）",
             f"- 启动参数记录：`{json.dumps(meta['runtime_configuration'], ensure_ascii=False)}`", "",
             "| 序号 | 状态 | HTTP 秒 | TTFT 秒 | Input tokens | Output tokens | Prefill tok/s | Decode tok/s | Native calls |",
             "|---:|:---:|---:|---:|---:|---:|---:|---:|---:|"]
    for call in report["calls"]:
        values = [call.get("http_e2e_seconds"), call.get("ttft_seconds"), call.get("input_tokens"),
                  call.get("output_tokens"), call.get("prefill_tokens_per_second"),
                  call.get("decode_tokens_per_second"), call.get("native_call_count")]
        lines.append("| " + str(call["index"]) + " | " + call["status"] + " | " +
                     " | ".join("unavailable" if x is None else f"{x:.3f}" if isinstance(x, float) else str(x)
                               for x in values) + " |")
    lines += ["", "资源采样：", "",
              f"- 采样数：{show(resources.get('samples'))}",
              f"- 驻留模型峰值：{show(resources.get('peak_resident_model_count'))}",
              f"- 汇总 RSS 峰值 bytes：{show(resources.get('peak_resident_rss_bytes'))}",
              f"- 最低 MemAvailable bytes：{show(resources.get('minimum_mem_available_bytes'))}",
              "", "聚合：", "", "```json", json.dumps(total, ensure_ascii=False, indent=2), "```", "",
              "TTFT 的非 stream 项记为 unavailable。Prefill、Decode、native call 和 Token 仅在服务端响应提供时记录；未据应用端耗时推算 FlashRT 原生速度。"]
    return "\n".join(lines) + "\n"


def csv_text(report):
    fields = ["model_id", "model_version", "model_launch_sha256", "stream", "prompt_sha256",
              "manager_resident_mode", "manager_max_resident_models", "peak_resident_rss_bytes",
              "peak_resident_model_count", "minimum_mem_available_bytes",
              "runtime_configuration_json", "index", "run_mode", "status", "http_status", "activation_seconds", "http_e2e_seconds",
              "ttft_seconds", "server_ttft_seconds", "input_tokens", "output_tokens",
              "prefill_tokens_per_second", "decode_tokens_per_second", "native_call_count",
              "server_e2e_seconds", "input_tokens_status", "output_tokens_status", "ttft_status",
              "prefill_status", "decode_status", "native_call_count_status", "server_e2e_status", "error"]
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in report["calls"]:
        meta = report["metadata"]
        available = row.get("metric_availability", {})
        resources = report.get("resource_samples") or {}
        flat = dict(row, model_id=meta["model_id"], model_version=meta.get("model_version"),
                    model_launch_sha256=meta.get("model_launch_sha256"), stream=meta["stream"],
                    manager_resident_mode=meta.get("manager_resident_mode"),
                    manager_max_resident_models=meta.get("manager_max_resident_models"),
                    peak_resident_rss_bytes=resources.get("peak_resident_rss_bytes"),
                    peak_resident_model_count=resources.get("peak_resident_model_count"),
                    minimum_mem_available_bytes=resources.get("minimum_mem_available_bytes"),
                    prompt_sha256=meta["prompt_sha256"],
                    runtime_configuration_json=json.dumps(meta["runtime_configuration"], ensure_ascii=False))
        for column, key in (("input_tokens_status", "input_tokens"), ("output_tokens_status", "output_tokens"),
                            ("ttft_status", "ttft_seconds"), ("prefill_status", "prefill_tokens_per_second"),
                            ("decode_status", "decode_tokens_per_second"),
                            ("native_call_count_status", "native_call_count"),
                            ("server_e2e_status", "server_e2e_seconds")):
            flat[column] = available.get(key, "unavailable")
        writer.writerow(flat)
    return stream.getvalue()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    endpoint = parser.add_mutually_exclusive_group(required=True)
    endpoint.add_argument("--url", help="直接的 LLM service origin，例如 http://127.0.0.1:8791")
    endpoint.add_argument("--manager-url", help="Model Manager origin；用于受管模型冷启动测试")
    endpoint.add_argument("--manager", action="store_true", help="使用已保存的 Auto-Slice CLI 管理器配置")
    prompt_input = parser.add_mutually_exclusive_group(required=True)
    prompt_input.add_argument("--prompt")
    prompt_input.add_argument("--prompt-file", type=Path)
    parser.add_argument("--system", default="")
    parser.add_argument("--system-file", type=Path)
    parser.add_argument("--model", help="HTTP model ID；管理器模式默认使用已配置 LLM")
    parser.add_argument("--model-version")
    parser.add_argument("--token-file", type=Path, help="manager token 文件；仅 --manager-url 使用")
    parser.add_argument("--api-key-env", help="直连模式的 API key 环境变量名称，不记录其值")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=0)
    parser.add_argument("--max-tokens", type=int, default=256)
    parser.add_argument("--temperature", type=float)
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--json-response", action="store_true")
    parser.add_argument("--cold-each", action="store_true", help="管理器模式下每个样本卸载后重新激活模型")
    parser.add_argument("--lease-wait", type=int, default=300)
    parser.add_argument("--activation-timeout", type=int, default=900)
    parser.add_argument("--accuracy-level", type=float)
    parser.add_argument("--max-seq", type=int)
    parser.add_argument("--prefill-cap", type=int)
    parser.add_argument("--stream-chunk", type=int)
    parser.add_argument("--draft-strategy", choices=("unknown", "disabled", "default", "explicit"), default="unknown")
    parser.add_argument("--thinking-mode", choices=("unknown", "off", "on"), default="unknown")
    parser.add_argument("--launch-args-json", help="实际 FlashCLI 启动参数 JSON 数组；仅作报告记录，不会修改服务")
    parser.add_argument("--format", choices=("json", "csv", "markdown"), default="json")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--save-raw-response", action="store_true",
                        help="把原始响应正文写入报告；响应可能含业务内容")
    args = parser.parse_args(argv)
    if args.manager:
        from v4_runtime.cli_agent import read_config
        cli_cfg = read_config()
        args.manager_url = safe_url(cli_cfg["manager_url"])
        if args.token_file is None:
            args.token_file = Path(cli_cfg["token_file"])
    manager_mode = bool(args.manager_url)
    if not 1 <= args.repeat <= 1000 or not 0 <= args.warmup <= 100:
        parser.error("repeat 范围为 1–1000，warmup 范围为 0–100")
    if args.max_tokens < 1 or args.timeout <= 0 or args.lease_wait < 0 or args.activation_timeout <= 0:
        parser.error("Token、timeout 和 activation 参数必须为正数")
    if args.accuracy_level is not None and not 0 <= args.accuracy_level <= 1:
        parser.error("accuracy-level 范围为 0–1")
    if args.cold_each and not manager_mode:
        parser.error("--cold-each 需要 --manager-url")
    prompt = args.prompt if args.prompt is not None else read_text(args.prompt_file)
    system = args.system
    if args.system_file:
        if system:
            parser.error("--system 和 --system-file 不能同时使用")
        system = read_text(args.system_file)
    launch_args = None
    if args.launch_args_json:
        launch_args = json.loads(args.launch_args_json)
        if not isinstance(launch_args, list) or any(not isinstance(x, str) for x in launch_args):
            parser.error("launch-args-json 必须是字符串数组")
        launch_args = redact_launch_args(launch_args)

    manager, task, snapshot, sampler = None, None, None, None
    manager_sessions = []
    initial_activation = None
    endpoint_mode = "direct"
    if manager_mode:
        manager = ManagerClient(safe_url(args.manager_url), token_file=args.token_file)
        info = manager.request("/v1/status", timeout=5)
        snapshot = manager.validate()
        model_cfg = snapshot["models"]["llm"]
        model = model_cfg["model_id"]
        if args.model and args.model != model:
            raise ValueError("--model 与 Model Manager 默认 LLM HTTP model ID 不一致")
        version = args.model_version or model_cfg["revision"]
        task = uuid.uuid4().hex[:20]
        manager.acquire(args.lease_wait)
        endpoint_url = manager.url + "/llm/v1/chat/completions"
        authorization = "Bearer " + manager.credential(task)
        endpoint_mode = "model-manager"
        runtime_parameters = model_cfg.get("parameters", {})

        def activate_manager_model():
            manager.bind(task, snapshot)
            activation_start = time.perf_counter()
            manager.activate("llm", task, args.activation_timeout)
            return time.perf_counter() - activation_start

        if not args.cold_each or args.warmup:
            try:
                initial_activation = activate_manager_model()
            except BaseException:
                if manager.leased:
                    manager.release()
                raise
        sampler = ResourceSampler(manager)
        sampler.start()
    else:
        endpoint_url = safe_url(args.url) + "/v1/chat/completions"
        model = args.model
        if not model:
            parser.error("直连模式必须指定 --model")
        version = args.model_version
        key = os.environ.get(args.api_key_env) if args.api_key_env else None
        if args.api_key_env and key is None:
            parser.error("指定的 API key 环境变量未设置")
        authorization = "Bearer " + key if key else None
        runtime_parameters = {}

    runtime = {"accuracy_level": args.accuracy_level,
               "max_seq": args.max_seq, "prefill_cap": args.prefill_cap,
               "stream_chunk": args.stream_chunk, "draft_strategy": args.draft_strategy,
               "thinking_mode": args.thinking_mode,
               "launch_args": launch_args if launch_args is not None else "unavailable",
               "manager_registry_parameters": runtime_parameters,
               "startup_parameters_are_metadata_only": True}
    report = {"metadata": {"created_at": time.time(), "model_id": model, "model_version": version,
              "model_launch_sha256": (snapshot["models"]["llm"].get("launch_sha256") if snapshot else None),
              "endpoint_mode": endpoint_mode, "request_url": endpoint_url,
              "manager_resident_mode": info.get("resident_mode") if manager_mode else None,
              "manager_max_resident_models": (info.get("max_resident_models") if manager_mode else None),
              "stream": bool(args.stream), "max_tokens": args.max_tokens,
              "temperature": args.temperature, "json_response": bool(args.json_response),
              "repeat": args.repeat, "warmup": args.warmup, "cold_each": args.cold_each,
              "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
              "prompt_characters": len(prompt),
              "system_sha256": hashlib.sha256(system.encode("utf-8")).hexdigest() if system else None,
              "system_characters": len(system), "runtime_configuration": runtime},
              "activation_seconds": initial_activation, "warmups": [], "calls": [],
              "summary": {}, "resource_samples": None, "manager_sessions": []}
    if args.save_raw_response:
        print("注意：报告会包含模型原始输出，可能含业务内容。", file=sys.stderr)
    try:
        for i in range(args.warmup):
            result = request_once(endpoint_url, model, prompt, system, args, authorization)
            report["warmups"].append({k: v for k, v in result.items() if k != "raw_response"})
        for index in range(1, args.repeat + 1):
            activation = None
            if manager and args.cold_each:
                ended = manager.release()
                if ended is not None:
                    manager_sessions.append(ended)
                manager.acquire(args.lease_wait)
                activation = activate_manager_model()
            result = request_once(endpoint_url, model, prompt, system, args, authorization)
            report["calls"].append(dict(result, index=index, run_mode="cold" if activation is not None else "hot",
                                        activation_seconds=activation))
    finally:
        try:
            if sampler:
                report["resource_samples"] = sampler.close()
        finally:
            if manager and manager.leased:
                ended = manager.release()
                if ended is not None:
                    manager_sessions.append(ended)
    report["manager_sessions"] = manager_sessions
    report["summary"] = summary(report["calls"])
    for key in ("input_tokens", "output_tokens", "prefill_tokens_per_second", "decode_tokens_per_second",
                "native_call_count"):
        if report["summary"].get(key) is None:
            report["summary"][key + "_status"] = "unavailable from server"
    output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n" if args.format == "json" else (
        csv_text(report) if args.format == "csv" else markdown(report))
    if args.output:
        path = args.output.expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(output)
        print("Report:", path)
    else:
        print(output, end="")
    return 0 if report["summary"]["successful_requests"] == args.repeat else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print("LLM benchmark:", exc, file=sys.stderr)
        raise SystemExit(1)
