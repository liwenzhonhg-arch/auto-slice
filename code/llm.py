"""Keep the business chat interface while using FlashRT chat completions."""
import json
import math
import re
import threading
import time
import uuid

import config
from flashrt_client import (FlashRTClient, ResponseError, JSONResponseError, BusinessResponseError,
                            OutputLimitError)
from metrics import record

class ContextLimitError(ValueError):
    pass

JSON_INSTRUCTION = "\n仅输出一个有效 JSON 对象，不要输出思考过程或 Markdown。"
_CALIBRATION_LOCK = threading.Lock()
_CALIBRATION = {}


def _model_key():
    return (config._cfg.get("llm_model", ""), config._cfg.get("llm_bundle", ""),
            config._cfg.get("llm_launch_sha256", ""))


def reset_usage_calibration():
    with _CALIBRATION_LOCK:
        _CALIBRATION.clear()


def usage_calibration():
    with _CALIBRATION_LOCK:
        row = _CALIBRATION.get(_model_key(), {})
        return {"samples": len(row.get("ratios", [])),
                "bytes_per_token": (1 / max(row["ratios"]) if row.get("ratios") else None)}


def observe_usage(input_bytes, input_tokens, operation=None):
    if (type(input_bytes) is not int or input_bytes < 512 or
            type(input_tokens) is not int or input_tokens < 0):
        return
    ratio = min(1.0, input_tokens / input_bytes)
    key = _model_key()
    with _CALIBRATION_LOCK:
        row = _CALIBRATION.setdefault(key, {"ratios": []})
        row["ratios"].append(ratio)
        row["ratios"] = row["ratios"][-16:]
        samples = len(row["ratios"])
    record("llm_token_budget_calibrated", operation=operation, input_bytes=input_bytes,
           input_tokens=input_tokens, bytes_per_token=round(1 / max(ratio, 1e-9), 3), samples=samples)


def _text_bytes(prompt, system, json_mode, append_json_instruction):
    extra = (JSON_INSTRUCTION if json_mode and append_json_instruction
             and config._cfg["llm_response_format"] == "none" else "")
    return len(system.encode("utf-8")) + len((prompt + extra).encode("utf-8"))


def _input_budget(prompt, system, json_mode, append_json_instruction):
    size = _text_bytes(prompt, system, json_mode, append_json_instruction)
    if config._cfg["llm_token_budget_mode"] != "usage-calibrated":
        return size + config._cfg["llm_context_safety_tokens"]
    with _CALIBRATION_LOCK:
        row = _CALIBRATION.get(_model_key(), {})
        ratios = row.get("ratios", [])
        ratio = max(ratios) if ratios else None
    if ratio is None:
        return size + 128
    # The calibration is based on this model's returned prompt_tokens. Keep a
    # 25% density margin plus a fixed chat-template reserve; never truncate text.
    estimated = math.ceil(size * min(1.0, max(0.30, ratio * 1.25 + 0.02)))
    return estimated + config._cfg["llm_context_safety_tokens"]


def estimated_input_tokens(prompt, system="", json_mode=True, append_json_instruction=True):
    """Return a usage-calibrated input-token estimate, or None without evidence."""
    if config._cfg["llm_prompt_compaction"]:
        append_json_instruction = False
    if config._cfg["llm_token_budget_mode"] != "usage-calibrated":
        return None
    with _CALIBRATION_LOCK:
        ratios = _CALIBRATION.get(_model_key(), {}).get("ratios", [])
        ratio = max(ratios) if ratios else None
    if ratio is None:
        return None
    size = _text_bytes(prompt, system, json_mode, append_json_instruction)
    return math.ceil(size * min(1.0, max(0.30, ratio * 1.25 + 0.02)))

def fits(prompt, system="", json_mode=True, num_ctx=None, append_json_instruction=True):
    if config._cfg["llm_prompt_compaction"]:
        append_json_instruction = False
    limit = min(num_ctx or config._cfg["llm_context_limit"], config._cfg["llm_context_limit"])
    return (_input_budget(prompt, system, json_mode, append_json_instruction)
            + config._cfg["llm_max_tokens"] <= limit)

def fit_text(text, make_prompt, system="", append_json_instruction=True):
    """Find the longest prefix that fits the configured conservative budget."""
    lo, hi = 0, len(text)
    if not fits(make_prompt(""), system, append_json_instruction=append_json_instruction):
        raise ContextLimitError("Fixed prompt exceeds configured context")
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(make_prompt(text[:mid]), system, append_json_instruction=append_json_instruction):
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]

def parse_json(content):
    text = content.strip()
    # Some servers put reasoning in content instead of reasoning_content.
    text = re.sub(r"^<think>.*?</think>\s*", "", text, count=1, flags=re.S | re.I)
    match = re.fullmatch(r"\x60\x60\x60(?:json)?\s*\n?(.*?)\n?\x60\x60\x60", text, flags=re.S | re.I)
    if match:
        text = match.group(1).strip()
    try:
        result = json.loads(text)
    except ValueError as exc:
        raise JSONResponseError("Chat returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise BusinessResponseError("Chat JSON must be an object")
    return result

def chat(prompt, system="", json_mode=True, num_ctx=None, timeout=None, validate=None, operation="chat",
         append_json_instruction=True, metrics_context=None):
    if config._cfg["llm_prompt_compaction"]:
        append_json_instruction = False
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    if json_mode and append_json_instruction and config._cfg["llm_response_format"] == "none":
        messages[-1]["content"] += JSON_INSTRUCTION
    # UTF-8 bytes give a conservative upper bound for tokenized text. Reserve
    # space for the chat template and requested output. This is not a tokenizer.
    if not fits(prompt, system, json_mode, num_ctx, append_json_instruction):
        raise ContextLimitError("Input exceeds configured LLM context budget")
    client = FlashRTClient()
    if timeout is not None:
        client = FlashRTClient(dict(config._cfg, request_timeout=timeout))
    metrics_context = dict(metrics_context or {})
    logical_call_id = metrics_context.pop("logical_call_id", uuid.uuid4().hex)
    json_failures = validation_failures = 0
    model_attempt = 0
    while True:
        model_attempt += 1
        request_context = {**metrics_context, "logical_call_id": logical_call_id,
                           "model_attempt": model_attempt}
        try:
            started = time.monotonic()
            call_status = "failed"
            client.last_usage = None
            client.last_prompt_bytes = 0
            try:
                content = client.chat(messages, json_mode, operation=operation,
                                      metrics_context=request_context)
                call_status = "ok"
            finally:
                usage = client.last_usage or {}
                observe_usage(client.last_prompt_bytes, usage.get("input_tokens"), operation)
                record("llm_call", operation=operation, status=call_status,
                       elapsed_seconds=time.monotonic()-started, **request_context)
            if not json_mode:
                return content
            result = parse_json(content)
        except JSONResponseError as exc:
            json_failures += 1
            record("json_error", operation=operation, attempt=json_failures, reason=str(exc), layer="chat",
                   **request_context)
            if json_failures > config._cfg["json_retries"]:
                raise
            continue
        except OutputLimitError as exc:
            record("llm_output_truncated", operation=operation, reason=str(exc),
                   requested_max_tokens=config._cfg["llm_max_tokens"], **request_context)
            raise ContextLimitError("Chat output reached the token limit") from exc
        except BusinessResponseError as exc:
            error = exc
        else:
            if validate is None:
                return result
            try:
                return validate(result)
            except ResponseError as exc:
                error = exc
        validation_failures += 1
        record("validation_error", operation=operation, attempt=validation_failures,
               reason=str(error), **request_context)
        if validation_failures > config._cfg["validation_retries"]:
            raise error
