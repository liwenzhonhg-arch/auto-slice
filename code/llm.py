"""Keep the business chat interface while using FlashRT chat completions."""
import json
import re
import time

import config
from flashrt_client import FlashRTClient, ResponseError, JSONResponseError, BusinessResponseError
from metrics import record

class ContextLimitError(ValueError):
    pass

JSON_INSTRUCTION = "\n仅输出一个有效 JSON 对象，不要输出思考过程或 Markdown。"

def fits(prompt, system="", json_mode=True, num_ctx=None, append_json_instruction=True):
    extra = (JSON_INSTRUCTION if json_mode and append_json_instruction
             and config._cfg["llm_response_format"] == "none" else "")
    limit = min(num_ctx or config._cfg["llm_context_limit"], config._cfg["llm_context_limit"])
    return (len(system.encode("utf-8")) + len((prompt + extra).encode("utf-8")) + 128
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
         append_json_instruction=True):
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
    json_failures = validation_failures = 0
    while True:
        try:
            started = time.monotonic()
            call_status = "failed"
            try:
                content = client.chat(messages, json_mode, operation=operation)
                call_status = "ok"
            finally:
                record("llm_call", operation=operation, status=call_status, elapsed_seconds=time.monotonic()-started)
            if not json_mode:
                return content
            result = parse_json(content)
        except JSONResponseError as exc:
            json_failures += 1
            record("json_error", operation=operation, attempt=json_failures, reason=str(exc), layer="chat")
            if json_failures > config._cfg["json_retries"]:
                raise
            continue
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
        record("validation_error", operation=operation, attempt=validation_failures, reason=str(error))
        if validation_failures > config._cfg["validation_retries"]:
            raise error
