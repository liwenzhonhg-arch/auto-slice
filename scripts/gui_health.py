"""Check that the launcher's own process has opened its expected listener."""
import json
import os
import socket
import sys
import urllib.request
from pathlib import Path

kind, pid = sys.argv[1:]
root = Path(__file__).resolve().parents[1]
if kind == "manager":
    config = Path(os.environ.get("AUTOSLICE_MANAGER_CONFIG", "~/.config/auto-slice-v4/manager.json")).expanduser()
    data = json.loads(config.read_text(encoding="utf-8"))
    host, port = data.get("listen_host", "127.0.0.1"), int(data.get("listen_port", 8799))
else:
    config = Path(os.environ.get("FLASHRT_CONFIG", root / "code/config.json"))
    data = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
    host = os.environ.get("FLASHRT_HOST", data.get("host", "127.0.0.1"))
    port = int(os.environ.get("FLASHRT_PORT", data.get("port", 8000)))
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)

inodes = set()
for fd in Path(f"/proc/{int(pid)}/fd").iterdir():
    try:
        target = os.readlink(fd)
        if target.startswith("socket:["):
            inodes.add(target[8:-1])
    except OSError:
        continue
listening = False
for table in ("tcp", "tcp6"):
    try:
        lines = Path(f"/proc/{int(pid)}/net/{table}").read_text().splitlines()[1:]
    except OSError:
        continue
    for line in lines:
        fields = line.split()
        if fields[3] == "0A" and fields[9] in inodes and int(fields[1].split(":")[1], 16) == port:
            listening = True
            break
if not listening:
    raise SystemExit(1)
if kind == "manager":
    with socket.create_connection((host, port), timeout=1):
        pass
else:
    address = f"[{host}]" if ":" in host else host
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://{address}:{port}/healthz", timeout=1) as response:
        if response.status != 200:
            raise SystemExit(1)
