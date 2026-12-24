"""A test-only FlashCLI stand-in with an exclusive resource lock."""
import argparse
import fcntl
import json
import os
import signal
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from mock_flashrt import Handler, MODELS

p = argparse.ArgumentParser()
p.add_argument("--role", required=True)
p.add_argument("--port", type=int, required=True)
p.add_argument("--events", required=True)
p.add_argument("--lock", required=True)
p.add_argument("--delay", type=float, default=0)
p.add_argument("--stream-delay", type=float, default=0)
p.add_argument("--fail-start", action="store_true")
p.add_argument("--fail-start-file", type=Path)
p.add_argument("--fail-probe", action="store_true")
p.add_argument("--ignore-term", action="store_true")
p.add_argument("--model-id")
p.add_argument("--weights")
p.add_argument("--quality", type=int, default=1)
p.add_argument("--allow-resident", action="store_true")
args = p.parse_args()
if args.model_id:
    MODELS[args.role] = args.model_id


def event(kind):
    row = json.dumps({"kind": kind, "role": args.role, "model_id": MODELS[args.role],
                      "quality": args.quality, "pid": os.getpid(), "time": time.monotonic()}) + "\n"
    fd = os.open(args.events, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, row.encode())
    finally:
        os.close(fd)


if args.fail_start or (args.fail_start_file and args.fail_start_file.exists()):
    event("failed_start")
    raise SystemExit(2)
lock = None
if not args.allow_resident:
    lock = open(args.lock, "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        event("overlap")
        raise SystemExit(3)


class FakeHandler(Handler):
    def route(self):
        self.path = "/" + args.role + self.path
        return super().route()

    def do_POST(self):
        if self.headers.get("X-Auto-Slice-Readiness") == "1":
            if args.fail_probe:
                return self.send(503, {})
            return super().do_POST()
        event("request_start")
        time.sleep(args.delay)
        try:
            super().do_POST()
        finally:
            event("request_end")


server = ThreadingHTTPServer(("127.0.0.1", args.port), FakeHandler)
server.daemon_threads = True
server.offline = set()
server.mode = ""
server.stream_delay = args.stream_delay
server.calls = []
server.lock = threading.Lock()
if args.ignore_term:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
else:
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
event("start")
try:
    server.serve_forever(poll_interval=.05)
finally:
    server.server_close()
    event("stop")
    if lock:
        lock.close()
