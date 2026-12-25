"""Run glossary and correction directly from body.jsonl in isolated benchmark directories."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
sys.path.insert(0, str(ROOT))


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_body(path):
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    if any(not isinstance(row, dict) or "id" not in row or not isinstance(row.get("text"), str) for row in rows):
        raise ValueError("body.jsonl must contain objects with id and text")
    ids = [row["id"] for row in rows]
    if any(not (type(value) is int and value >= 0)
           and not (isinstance(value, str) and len(value) <= 20 and re.fullmatch(r"[0-9]+", value))
           for value in ids):
        raise ValueError("body.jsonl sentence IDs must be nonnegative numeric IDs")
    if len({int(value) for value in ids}) != len(ids):
        raise ValueError("body.jsonl sentence IDs must be unique")
    return rows


def digest_file(path):
    hasher = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def process_rss(pid):
    path = Path(f"/proc/{pid}/status")
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def cgroup_memory():
    for path in (Path("/sys/fs/cgroup/memory.current"),
                 Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        try:
            return int(path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            pass
    return None


def slug(value):
    value = re.sub(r"[^a-zA-Z0-9_.-]+", "-", str(value)).strip("-.")
    return value[:64] or "run"


def verify_output(body, path):
    try:
        output = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        return {"sentence_count": 0, "sentence_integrity": False, "timestamps_complete": False,
                "timestamp_status": "unavailable"}
    same_count = len(output) == len(body)
    same_ids = same_count and [row.get("id") for row in output] == [row.get("id") for row in body]
    non_text_equal = same_ids and all(
        all(actual.get(key) == value for key, value in source.items() if key != "text")
        for source, actual in zip(body, output))
    timestamp_keys = {key for row in body for key in row if key in ("start", "end", "timestamp", "timestamps")
                      or "time" in key.casefold()}
    timestamps = (same_ids and all(actual.get(key) == source.get(key)
                                   for source, actual in zip(body, output) for key in timestamp_keys))
    return {"sentence_count": len(output), "sentence_integrity": bool(same_ids and non_text_equal),
            "timestamps_complete": bool(timestamps) if timestamp_keys else None,
            "timestamp_status": "available" if timestamp_keys else "unavailable",
            "input_sentences": len(body),
            "output_sentences": len(output)}


def token_sum(events, key):
    values = [event[key] for event in events if type(event.get(key)) is int]
    return sum(values) if values else None


def mean_value(events, key):
    values = [event[key] for event in events if type(event.get(key)) in (int, float)]
    return sum(values) / len(values) if values else None


def resource_loop(process, manager):
    process_peak, cgroup_peak, host_model_peak = None, None, None
    next_host_sample = 0.0
    while process.poll() is None:
        rss = process_rss(process.pid)
        if rss is not None:
            process_peak = max(process_peak or 0, rss)
        memory = cgroup_memory()
        if memory is not None:
            cgroup_peak = max(cgroup_peak or 0, memory)
        now = time.monotonic()
        if manager is not None and now >= next_host_sample:
            try:
                resource = manager.request("/v1/resources", timeout=3).get("process_usage") or {}
                value = resource.get("rss_bytes")
                if type(value) is int:
                    host_model_peak = max(host_model_peak or 0, value)
            except Exception:
                pass
            next_host_sample = now + 1.0
        time.sleep(.2)
    rss = process_rss(process.pid)
    if rss is not None:
        process_peak = max(process_peak or 0, rss)
    memory = cgroup_memory()
    if memory is not None:
        cgroup_peak = max(cgroup_peak or 0, memory)
    return process_peak, cgroup_peak, host_model_peak


def run_process(work, phase, env, manager, log_path):
    started = time.monotonic()
    with Path(log_path).open("w", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, str(ROOT / "code" / "step3_correct.py"),
                                    str(work), phase], cwd=ROOT, env=env,
                                   stdout=log, stderr=subprocess.STDOUT)
        process_peak, cgroup_peak, host_model_peak = resource_loop(process, manager)
        code = process.wait()
    return {"phase": phase, "seconds": time.monotonic() - started, "exit_code": code,
            "container_process_rss_peak_bytes": process_peak,
            "container_cgroup_memory_peak_bytes": cgroup_peak,
            "host_model_rss_peak_bytes": host_model_peak}


def manager_config(args):
    from v4_runtime.client import ManagerClient
    from v4_runtime.plans import resolve_document
    from v4_runtime.cli_agent import read_config as read_cli_config

    if args.manager:
        cfg = read_cli_config()
        url, token_file = cfg["manager_url"], Path(cfg["token_file"])
    else:
        url, token_file = args.manager_url, args.token_file
    client = ManagerClient(url, token_file=token_file)
    selections = []
    for path in args.model_config:
        selections.append((slug(Path(path).stem), resolve_document(client, read_json(path))))
    if not selections:
        selections.append(("registry-default", client.validate()))
    return client, selections


def direct_config(args):
    if args.model_config:
        raise ValueError("--model-config requires a Model Manager")
    if not args.url or not args.model:
        raise ValueError("Direct mode requires --url and --model")
    return [(slug(args.model), None)]


def process_environment(args, mode, size, strategy, measure, phase, model_env=None):
    env = dict(os.environ)
    if model_env:
        env.update(model_env)
    if args.url:
        env["FLASHRT_LLM_BASE_URL"] = args.url.rstrip("/")
    if args.model:
        env["FLASHRT_LLM_MODEL"] = args.model
    if args.bundle:
        env["FLASHRT_LLM_BUNDLE"] = args.bundle
    if args.api_key_env:
        value = os.environ.get(args.api_key_env)
        if value is None:
            raise ValueError(f"API key environment variable is missing: {args.api_key_env}")
        env["FLASHRT_LLM_API_KEY"] = value
    env.update({
        "FLASHRT_CORRECTION_MODE": "standard" if mode == "legacy" else mode,
        "FLASHRT_CORRECTION_BATCH_SIZE": str(size),
        "FLASHRT_CORRECTION_BATCH_STRATEGY": strategy,
        "FLASHRT_CORRECTION_BATCH_MEASURE": measure,
        "FLASHRT_METRICS_PATH": args.metrics_path,
        "FLASHRT_REQUEST_TIMEOUT": str(args.timeout),
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
    })
    if args.domain:
        env["FLASHRT_CORRECTION_DOMAIN"] = args.domain
    return env


def summarize_run(body, work, events, stage_rows, activations, manager_stats):
    llm_http = [event for event in events if event.get("kind") == "http" and event.get("service") == "llm"]
    requests = [event for event in events if event.get("kind") == "llm_request"]
    calls = [event for event in events if event.get("kind") == "llm_call"]
    usage = [event for event in events if event.get("kind") == "llm_usage"]
    correction_requests = [event for event in requests if event.get("stage") in ("3-correction", "3")]
    batch_ids = {event.get("batch_id") for event in correction_requests if event.get("batch_id")}
    integrity = verify_output(body, work / "body_fixed.jsonl")
    return {
        "status": "ok" if all(row["exit_code"] == 0 for row in stage_rows) and integrity["sentence_integrity"] else "failed",
        "wall_seconds": sum(row["seconds"] for row in stage_rows) + sum(row["seconds"] for row in activations),
        "stage_seconds": stage_rows,
        "model_activation_seconds": activations if activations else None,
        "manager_model_load_seconds": manager_stats.get("load_seconds") if manager_stats else None,
        "llm_application_seconds": sum(event.get("elapsed_seconds", 0) for event in calls),
        "model_calls": len(requests),
        "http_attempts": len(llm_http),
        "http_retries": sum(event.get("attempt", 1) > 1 for event in llm_http),
        "http_failures": sum(event.get("status") != "ok" for event in llm_http),
        "failed_model_calls": sum(event.get("status") != "ok" for event in calls),
        "correction_logical_batch_ids": len(batch_ids),
        "correction_model_calls": len(correction_requests),
        "json_errors": sum(event.get("kind") == "json_error" for event in events),
        "validation_errors": sum(event.get("kind") == "validation_error" for event in events),
        "model_retry_attempts": sum(event.get("model_attempt", 1) > 1 for event in requests),
        "optimized_fallbacks": sum(event.get("kind") == "correction_optimized_fallback" for event in events),
        "batch_splits": sum(event.get("kind") == "correction_batch_split" for event in events),
        "batch_adaptations": sum(event.get("kind") == "correction_batch_adapted" for event in events),
        "edits_accepted": sum(event.get("kind") == "correction_edit_accepted" for event in events),
        "edits_rejected": sum(event.get("kind") == "correction_edit_rejected" for event in events),
        "deterministic_rules_applied": sum(event.get("kind") == "correction_rule_applied" for event in events),
        "input_tokens": token_sum(usage, "input_tokens"),
        "output_tokens": token_sum(usage, "output_tokens"),
        "token_usage_status": "reported" if token_sum(usage, "input_tokens") is not None
                              or token_sum(usage, "output_tokens") is not None else "unavailable",
        "ttft_seconds": mean_value(usage, "ttft_seconds"),
        "prefill_tokens_per_second": mean_value(usage, "prefill_tokens_per_second"),
        "decode_tokens_per_second": mean_value(usage, "decode_tokens_per_second"),
        "performance_status": "available" if any(event.get("decode_tokens_per_second") is not None
                                                  or event.get("prefill_tokens_per_second") is not None
                                                  or event.get("ttft_seconds") is not None for event in usage)
                             else "unavailable",
        **integrity,
        "memory": {
            "container_process_rss_peak_bytes": max((row["container_process_rss_peak_bytes"] or 0
                                                     for row in stage_rows), default=0) or None,
            "container_cgroup_memory_peak_bytes": max((row["container_cgroup_memory_peak_bytes"] or 0
                                                       for row in stage_rows), default=0) or None,
            "host_model_rss_peak_bytes": max((row["host_model_rss_peak_bytes"] or 0
                                              for row in stage_rows), default=0) or None,
            "host_model_memory_status": "manager_sampled" if any(
                row["host_model_rss_peak_bytes"] is not None for row in stage_rows) else "unavailable",
        },
    }


def run_variant(args, body_path, body, root, model_tag, snapshot, variant_index, mode, size, strategy, measure):
    import shutil
    from v4_runtime.client import ManagerClient
    from v4_runtime.plans import model_for_phase, phase_snapshot

    label = f"{variant_index:03d}-{model_tag}-{mode}-{measure}-{strategy}-{size}"
    work = root / label
    work.mkdir()
    shutil.copyfile(body_path, work / "body.jsonl")
    metrics_path = work / "metrics.jsonl"
    args.metrics_path = str(metrics_path)
    client = None
    manager_stats = None
    activations, stage_rows = [], []
    overall_started = time.monotonic()
    try:
        if snapshot is not None:
            client = ManagerClient(args.manager_url, token_file=args.token_file) if not args.manager else None
            if client is None:
                client, _ = manager_config(args)
            client.acquire(args.lease_wait)
        glossary_model = model_for_phase(snapshot, "glossary") if snapshot is not None else None
        for phase in ("glossary", "correction"):
            model_env = None
            if client:
                model = model_for_phase(snapshot, phase)
                task = uuid.uuid4().hex[:20]
                client.bind(task, phase_snapshot(snapshot, phase))
                activated = time.monotonic()
                client.activate("llm", task, args.activation_timeout)
                activations.append({"phase": phase, "model_id": model["model_id"],
                                    "revision": model["revision"],
                                    "launch_sha256": model.get("launch_sha256"),
                                    "adapter": model.get("adapter"),
                                    "seconds": time.monotonic() - activated})
                model_env = client.environment(snapshot["models"], task, args.timeout, model)
                if phase == "correction" and glossary_model:
                    model_env["AUTOSLICE_V4_GLOSSARY_MODEL"] = json.dumps(glossary_model, allow_nan=False)
            env = process_environment(args, mode, size, strategy, measure, phase, model_env)
            env["FLASHRT_STAGE"] = "3-" + phase
            stage_rows.append(run_process(work, phase, env, client, work / f"{phase}.log"))
            if stage_rows[-1]["exit_code"]:
                break
        events = [json.loads(line) for line in metrics_path.read_text(encoding="utf-8").splitlines()] if metrics_path.exists() else []
        if client and client.leased:
            manager_stats = client.release()
        summary = summarize_run(body, work, events, stage_rows, activations, manager_stats)
        summary.update({"run_id": label, "model_tag": model_tag, "mode": mode,
                        "batch_size": size, "batch_strategy": strategy, "batch_measure": measure,
                        "model_identity": ({
                            "glossary": {key: value for key, value in model_for_phase(snapshot, "glossary").items()
                                         if key in ("id", "model_id", "revision", "launch_sha256", "adapter")},
                            "correction": {key: value for key, value in model_for_phase(snapshot, "correction").items()
                                           if key in ("id", "model_id", "revision", "launch_sha256", "adapter")},
                        } if snapshot is not None else {
                            "glossary": {"model_id": args.model, "bundle": args.bundle},
                            "correction": {"model_id": args.model, "bundle": args.bundle},
                        }),
                        "input_sha256": digest_file(body_path), "output_dir": str(work)})
        (work / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2,
                                                        allow_nan=False) + "\n", encoding="utf-8")
        return summary
    except BaseException as exc:
        if client and client.leased:
            try:
                manager_stats = client.release()
            except Exception:
                pass
        return {"run_id": label, "model_tag": model_tag, "mode": mode, "batch_size": size,
                "batch_strategy": strategy, "batch_measure": measure, "input_sha256": digest_file(body_path),
                "output_dir": str(work), "status": "failed", "error": type(exc).__name__ + ": " + str(exc),
                "wall_seconds": time.monotonic() - overall_started, "manager_model_load_seconds":
                manager_stats.get("load_seconds") if manager_stats else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("body", type=Path, help="Verified body.jsonl; ASR is not run")
    parser.add_argument("output_root", type=Path, help="New empty directory for isolated runs")
    endpoint = parser.add_mutually_exclusive_group(required=True)
    endpoint.add_argument("--url", help="Direct OpenAI-compatible endpoint origin")
    endpoint.add_argument("--manager", action="store_true", help="Use the saved Auto-Slice Model Manager")
    endpoint.add_argument("--manager-url", help="Model Manager origin")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--model-config", type=Path, action="append", default=[],
                        help="Repeat for each Model Manager model-selection JSON")
    parser.add_argument("--model", help="Direct endpoint HTTP model ID")
    parser.add_argument("--bundle", help="Direct endpoint revision metadata")
    parser.add_argument("--api-key-env", help="Environment variable name for a direct endpoint API key")
    parser.add_argument("--expected-sha256")
    parser.add_argument("--modes", nargs="+", choices=("legacy", "optimized", "hybrid"),
                        default=("legacy", "optimized", "hybrid"))
    parser.add_argument("--sizes", nargs="+", type=int, default=(5,))
    parser.add_argument("--strategies", nargs="+", choices=("fixed", "adaptive"), default=("fixed",))
    parser.add_argument("--measures", nargs="+", choices=("sentences", "characters", "tokens"),
                        default=("sentences",))
    parser.add_argument("--domain", choices=("general", "technology", "medical"))
    parser.add_argument("--timeout", type=float, default=900)
    parser.add_argument("--lease-wait", type=int, default=300)
    parser.add_argument("--activation-timeout", type=int, default=900)
    args = parser.parse_args(argv)
    body_path = args.body.expanduser().resolve()
    if not body_path.is_file():
        parser.error("body.jsonl does not exist")
    body_hash = digest_file(body_path)
    if args.expected_sha256 and body_hash.casefold() != args.expected_sha256.casefold():
        parser.error("body.jsonl SHA-256 does not match --expected-sha256")
    body = read_body(body_path)
    if not body:
        parser.error("body.jsonl contains no sentences")
    if not args.sizes or any(type(size) is not int or not 1 <= size <= 50 for size in args.sizes):
        parser.error("--sizes values must be integers from 1 through 50")
    if args.timeout <= 0 or args.lease_wait < 0 or args.activation_timeout <= 0:
        parser.error("Timeout values are out of range")
    if args.manager or args.manager_url:
        try:
            _, selections = manager_config(args)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        if args.manager:
            from v4_runtime.cli_agent import read_config as read_cli_config
            saved = read_cli_config()
            args.manager_url, args.token_file = saved["manager_url"], Path(saved["token_file"])
        args.url = None
        args.model = None
    else:
        try:
            selections = direct_config(args)
        except ValueError as exc:
            parser.error(str(exc))
    root = args.output_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=False)
    results = []
    index = 0
    for model_tag, snapshot in selections:
        for mode in args.modes:
            for strategy in args.strategies:
                for measure in args.measures:
                    for size in args.sizes:
                        index += 1
                        results.append(run_variant(args, body_path, body, root, model_tag, snapshot,
                                                   index, mode, size, strategy, measure))
                        (root / "benchmark.json").write_text(
                            json.dumps({"input_sha256": body_hash, "input_sentences": len(body),
                                        "results": results}, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                            encoding="utf-8")
    return 1 if any(row.get("status") == "failed" for row in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
