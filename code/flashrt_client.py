"""HTTP clients for FlashCLI's OpenAI-compatible serving endpoints."""
import json
import math
import socket
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import config
from metrics import record

class FlashRTError(RuntimeError):
    pass

class ServiceUnavailable(FlashRTError):
    pass

class RequestError(FlashRTError):
    pass

class ResponseError(FlashRTError):
    pass

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

_OPENER = urllib.request.build_opener(NoRedirect)

def _json_object(raw):
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise ResponseError("Invalid JSON response") from exc
    if not isinstance(obj, dict):
        raise ResponseError("Expected a JSON object")
    return obj

def validate_vectors(vectors, count, dimension=None):
    if not isinstance(vectors, list) or len(vectors) != count:
        raise ResponseError("Embedding count does not match input")
    dim = dimension
    for v in vectors:
        if not isinstance(v, list) or not v:
            raise ResponseError("Empty or invalid embedding")
        dim = dim or len(v)
        if len(v) != dim or any(isinstance(x, bool) or not isinstance(x, (int, float))
                                or not math.isfinite(x) for x in v):
            raise ResponseError("Inconsistent dimension or non-finite embedding")
        if not any(v):
            raise ResponseError("Zero embedding cannot be used for cosine similarity")
    return dim

def _multipart(fields, audio):
    boundary = "flashrt-" + uuid.uuid4().hex
    parts = []
    for name, value in fields:
        parts.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
                      f"{value}\r\n").encode("utf-8"))
    parts.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\n"
                  "Content-Type: audio/wav\r\n\r\n").encode("ascii"))
    parts.append(Path(audio).read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode("ascii"))
    return b"".join(parts), "multipart/form-data; boundary=" + boundary

class FlashRTClient:
    def __init__(self, cfg=None):
        self.cfg = cfg or config._cfg

    def _request(self, kind, path, data=None, content_type=None):
        base = self.cfg[kind + "_base_url"]
        key = self.cfg[kind + "_api_key"]
        headers = {"Accept": "application/json"}
        if content_type:
            headers["Content-Type"] = content_type
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(base + path, data=data, headers=headers)
        limit = int(self.cfg["http_retries"])
        for attempt in range(limit + 1):
            started = time.monotonic()
            retry = False
            try:
                with _OPENER.open(req, timeout=self.cfg["request_timeout"]) as response:
                    raw = response.read(128 * 1024 * 1024 + 1)
                if len(raw) > 128 * 1024 * 1024:
                    raise ResponseError("Response exceeds size limit")
                obj = _json_object(raw)
                record("http", service=kind, endpoint=path, attempt=attempt + 1,
                       elapsed_seconds=time.monotonic() - started, status="ok")
                return obj
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
                retry = code == 429 or (data is None and code in (502, 503, 504))
                error = (ServiceUnavailable if code in (502, 503, 504) else RequestError)(
                    f"{kind} {path}: HTTP {code}; check endpoint and model configuration")
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                # A timed-out POST may already be running. Only retry failures
                # known to occur before the connection was established.
                retry = data is None or isinstance(reason, (ConnectionRefusedError, socket.gaierror))
                error = ServiceUnavailable(f"{kind} {path}: connection failed ({type(reason).__name__})")
            except ResponseError:
                record("http", service=kind, endpoint=path, attempt=attempt + 1,
                       elapsed_seconds=time.monotonic() - started, status="invalid_response")
                raise
            record("http", service=kind, endpoint=path, attempt=attempt + 1,
                   elapsed_seconds=time.monotonic() - started, status=type(error).__name__)
            if not retry or attempt == limit:
                raise error
            time.sleep(min(2 ** attempt, 4))
        raise AssertionError("unreachable")

    def _post(self, kind, path, body):
        return self._request(kind, path, json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                             "application/json")

    def models(self, kind):
        obj = self._request(kind, "/v1/models")
        data = obj.get("data")
        if not isinstance(data, list) or any(not isinstance(x, dict) or not isinstance(x.get("id"), str) for x in data):
            raise ResponseError("Invalid model list")
        return [x["id"] for x in data]

    def check(self, kind):
        model = self.cfg[kind + "_model"]
        if not model:
            raise RequestError(f"{kind}: configure the HTTP model ID")
        if not self.cfg[kind + "_bundle"]:
            raise RequestError(f"{kind}: configure a model revision or local cache identity")
        try:
            ids = self.models(kind)
        except RequestError as exc:
            if kind != "asr" or ("HTTP 404" not in str(exc) and "HTTP 405" not in str(exc)):
                raise
            spec = self._request("asr", "/v1/audio/spec")
            models = spec.get("models")
            ids = [m["id"] for m in models if isinstance(m, dict) and isinstance(m.get("id"), str)] if isinstance(models, list) else []
            if ids and model not in ids:
                raise RequestError("ASR model ID does not match the audio spec")
            return {"reachable": True, "model_verified": bool(ids)}
        if model not in ids:
            raise RequestError(f"{kind}: configured model ID is absent from /v1/models")
        return {"reachable": True, "model_verified": True}

    def transcribe(self, audio):
        fields = [("model", self.cfg["asr_model"]), ("response_format", "verbose_json"),
                  ("timestamp_granularities[]", "word"), ("timestamp_granularities[]", "segment")]
        if self.cfg["asr_language"]:
            fields.append(("language", self.cfg["asr_language"]))
        data, ctype = _multipart(fields, audio)
        obj = self._request("asr", "/v1/audio/transcriptions", data, ctype)
        gateway = obj.get("x_gateway")
        if isinstance(gateway, dict):
            actual = gateway.get("model")
            if actual and actual != self.cfg["asr_model"]:
                raise ResponseError("ASR response model does not match the configured ID")
        return obj

    def chat(self, messages, json_mode):
        body = {"model": self.cfg["llm_model"], "messages": messages, "stream": False,
                "max_tokens": self.cfg["llm_max_tokens"]}
        if self.cfg["llm_temperature"] is not None:
            body["temperature"] = self.cfg["llm_temperature"]
        if json_mode and self.cfg["llm_response_format"] == "json_object":
            body["response_format"] = {"type": "json_object"}
        obj = self._post("llm", "/v1/chat/completions", body)
        if obj.get("model") and obj["model"] != self.cfg["llm_model"]:
            raise ResponseError("Chat response model does not match the configured ID")
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ResponseError("Chat response has no choices")
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise ResponseError("Chat response has no text content")
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
        record("llm_usage", input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
               ttft_seconds=None, tokens_per_second=None, finish_reason=choices[0].get("finish_reason"))
        if choices[0].get("finish_reason") == "length":
            raise ResponseError("Chat output reached the token limit")
        return content

    def embeddings(self, texts, single=False):
        if single and len(texts) != 1:
            raise ValueError("Single input requires one text")
        obj = self._post("embedding", "/v1/embeddings", {"model": self.cfg["embedding_model"],
                                                        "input": texts[0] if single else texts})
        if obj.get("model") and obj["model"] != self.cfg["embedding_model"]:
            raise ResponseError("Embedding response model does not match the configured ID")
        data = obj.get("data")
        if not isinstance(data, list) or len(data) != len(texts):
            raise ResponseError("Embedding count does not match input")
        ordered = [None] * len(texts)
        for item in data:
            if not isinstance(item, dict) or type(item.get("index")) is not int:
                raise ResponseError("Embedding response lacks a valid index")
            i = item["index"]
            if not 0 <= i < len(texts) or ordered[i] is not None:
                raise ResponseError("Duplicate or out-of-range embedding index")
            ordered[i] = item.get("embedding")
        dim = validate_vectors(ordered, len(texts))
        record("embedding_usage", texts=len(texts), dimension=dim)
        return ordered
