"""Keep the business chat interface while using FlashRT chat completions."""
import json
import re

import config
from flashrt_client import FlashRTClient, ResponseError
from metrics import record

class ContextLimitError(ValueError):
    pass

JSON_INSTRUCTION = "\n仅输出一个有效 JSON 对象，不要输出思考过程或 Markdown。"

def fits(prompt, system="", json_mode=True, num_ctx=None):
    extra = JSON_INSTRUCTION if json_mode and config._cfg["llm_response_format"] == "none" else ""
    limit = min(num_ctx or config._cfg["llm_context_limit"], config._cfg["llm_context_limit"])
    return (len(system.encode("utf-8")) + len((prompt + extra).encode("utf-8")) + 128
            + config._cfg["llm_max_tokens"] <= limit)

def fit_text(text, make_prompt, system=""):
    """Find the longest prefix that fits the configured conservative budget."""
    lo, hi = 0, len(text)
    if not fits(make_prompt(""), system):
        raise ContextLimitError("Fixed prompt exceeds configured context")
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(make_prompt(text[:mid]), system):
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
        raise ResponseError("Chat returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise ResponseError("Chat JSON must be an object")
    return result

def chat(prompt, system="", json_mode=True, num_ctx=None, timeout=None):
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    if json_mode and config._cfg["llm_response_format"] == "none":
        messages[-1]["content"] += JSON_INSTRUCTION
    # UTF-8 bytes give a conservative upper bound for tokenized text. Reserve
    # space for the chat template and requested output. This is not a tokenizer.
    if not fits(prompt, system, json_mode, num_ctx):
        raise ContextLimitError("Input exceeds configured LLM context budget")
    client = FlashRTClient()
    if timeout is not None:
        client = FlashRTClient(dict(config._cfg, request_timeout=timeout))
    for attempt in range(int(config._cfg["json_retries"]) + 1):
        content = client.chat(messages, json_mode)
        if not json_mode:
            return content
        try:
            return parse_json(content)
        except ResponseError:
            record("json_error", attempt=attempt + 1)
            if attempt == config._cfg["json_retries"]:
                raise
    raise AssertionError("unreachable")
