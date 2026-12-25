"""Local HTTP fixtures for tests only. No model inference is performed."""
import email
import io
import json
import re
import threading
import time
import wave
from email import policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MODELS = {"asr": "mock-asr", "llm": "mock-llm", "embedding": "mock-embedding"}

class MockServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.offline = set()
        self.mode = ""
        self.stream_delay = 0
        self.calls = []
        self.lock = threading.Lock()

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, status, value, raw=False):
        data = value if raw else json.dumps(value, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass

    def route(self):
        path = urlsplit(self.path).path
        parts = path.strip("/").split("/", 1)
        if len(parts) != 2 or parts[0] not in MODELS:
            self.send(404, {})
            return None, None
        kind, path = parts[0], "/" + parts[1]
        with self.server.lock:
            self.server.calls.append((self.command, kind, path))
        if kind in self.server.offline:
            self.send(503, {})
            return None, None
        return kind, path

    def do_GET(self):
        kind, path = self.route()
        if not kind:
            return
        if path == "/video" and hasattr(self.server, "video_bytes"):
            return self.send(200, self.server.video_bytes, raw=True)
        if path == "/v1/models":
            if self.server.mode == "spec_only":
                return self.send(404, {})
            ids = ["wrong-model"] if self.server.mode == "mismatch" else [MODELS[kind]]
            return self.send(200, {"data": [{"id": i} for i in ids]})
        if path == "/v1/audio/spec":
            return self.send(200, {"models": [{"id": MODELS["asr"]}]})
        self.send(404, {})

    def do_POST(self):
        kind, path = self.route()
        if not kind:
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        mode = self.server.mode
        if mode == "timeout":
            time.sleep(0.3)
        if mode == "slow":
            time.sleep(3)
        if mode == "http_error":
            return self.send(400, {})
        if mode == "rate_limit_once":
            self.server.mode = ""
            return self.send(429, {})
        if mode == "bad_json":
            return self.send(200, b"{", raw=True)
        if mode == "empty":
            return self.send(200, {})
        if kind == "asr" and path == "/v1/audio/transcriptions":
            msg = email.message_from_bytes(
                ("Content-Type: " + self.headers.get("Content-Type", "") + "\r\n\r\n").encode() + body,
                policy=policy.default)
            fields = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                      for p in msg.iter_parts()}
            if fields.get("model", b"").decode() != MODELS[kind] or "file" not in fields:
                return self.send(400, {})
            try:
                with wave.open(io.BytesIO(fields["file"]), "rb") as audio:
                    duration = audio.getnframes() / audio.getframerate()
            except (wave.Error, EOFError):
                return self.send(415, {})
            return self.send(200, {
                "text": "这是第一句。这里是第二句。",
                "segments": [{"start": 0.05, "end": duration * 0.45, "text": "这是第一句。"},
                             {"start": duration * 0.5, "end": duration * 0.95, "text": "这里是第二句。"}],
                "words": [{"word": "这是第一句", "start": 0.05, "end": duration * 0.45},
                          {"word": "这里是第二句", "start": duration * 0.5, "end": duration * 0.95}],
                "x_gateway": {"model": MODELS[kind]}})
        try:
            data = json.loads(body)
        except ValueError:
            return self.send(400, {})
        if data.get("model") != MODELS[kind]:
            return self.send(400, {})
        if kind == "llm" and path == "/v1/chat/completions":
            prompt = data["messages"][-1]["content"]
            if data.get("stream") is True:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                events = [
                    {"choices": [{"delta": {"role": "assistant"}}]},
                    {"choices": [{"delta": {"content": ""}}]},
                    {"choices": [{"delta": {"content": "首个"}}]},
                    {"choices": [{"delta": {"content": "内容"}}]},
                    {"choices": [], "usage": {"prompt_tokens": 22, "completion_tokens": 2},
                     "timing": {"prefill_tps": 13.5, "decode_tps": 2.1, "native_call_count": 4}},
                ]
                for index, event in enumerate(events):
                    if index and self.server.stream_delay:
                        time.sleep(self.server.stream_delay)
                    try:
                        self.wfile.write(("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode())
                        self.wfile.flush()
                    except OSError:
                        return
                if self.server.stream_delay:
                    time.sleep(self.server.stream_delay)
                try:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except OSError:
                    pass
                return
            if mode == "invalid_chat_json_once":
                self.server.mode = ""
                content = "{"
            elif "判断主题并列出" in prompt:
                content = json.dumps({"topic": "测试主题", "terms": []}, ensure_ascii=False)
            elif '"sentence_id"' in prompt and "局部替换" in prompt:
                matches = re.findall(r"^(\d+)\t(.*)$", prompt, re.M)
                if mode == "bad_edits":
                    content = json.dumps({"edits": [{"sentence_id": 999, "original": "错字", "replacement": "正字"}]}, ensure_ascii=False)
                elif mode == "malformed_edits":
                    content = json.dumps({"edits": "invalid"}, ensure_ascii=False)
                else:
                    edits = []
                    for sid, text in matches:
                        source = "技术讨论"
                        if source in text:
                            edits.append({"sentence_id": int(sid), "original": source, "replacement": "工程讨论"})
                    content = json.dumps({"edits": edits}, ensure_ascii=False)
            elif "请纠正下面" in prompt:
                matches = re.findall(r"^(\d+)\t(.*)$", prompt, re.M)
                if mode == "batch_http_error" and len(matches) > 1:
                    return self.send(413, {})
                items = [{"id": int(i), "text": text} for i, text in matches]
                if mode == "string_ids":
                    for item in items:
                        item["id"] = str(item["id"])
                if mode == "bad_batch" and len(items) > 1:
                    items = items[:-1]
                content = json.dumps({"fixed": items}, ensure_ascii=False)
            elif "请为一条短视频" in prompt:
                content = json.dumps({"title": "" if mode == "bad_title" else "这是用于测试的短视频标题"}, ensure_ascii=False)
            else:
                content = json.dumps({"title": "测试章节", "summary": "这是用于验证章节输出的测试导读。"}, ensure_ascii=False)
            return self.send(200, {"model": MODELS[kind], "choices": [{"message": {
                "content": content, "reasoning_content": "ignored"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                "timing": {"ttft_ms": 250, "prefill_tps": 80, "decode_tps": 12, "e2e_seconds": 2}})
        if kind == "embedding" and path == "/v1/embeddings":
            texts = data.get("input")
            if isinstance(texts, str):
                texts = [texts]
            if not isinstance(texts, list) or (mode == "batch_limit" and len(texts) > 1):
                return self.send(400, {})
            vectors = [{"index": i, "embedding": [float(len(t)), 1.0, 0.5]} for i, t in enumerate(texts)]
            if mode == "nan":
                vectors[0]["embedding"][0] = float("nan")
            elif mode == "dimension" and len(vectors) > 1:
                vectors[-1]["embedding"].append(1)
            elif mode == "count":
                vectors.pop()
            elif mode == "duplicate" and len(vectors) > 1:
                vectors[-1]["index"] = 0
            return self.send(200, {"model": MODELS[kind], "data": list(reversed(vectors))})
        self.send(404, {})

def start():
    server = MockServer()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
