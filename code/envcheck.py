"""Read-only application and model endpoint checks."""
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import config
from flashrt_client import FlashRTClient, FlashRTError
from multipart_support import multipart_module, upload_route

def _run(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None

def check_model(kind):
    try:
        cfg = dict(config._cfg, request_timeout=min(config._cfg["request_timeout"], 5), http_retries=0)
        result = FlashRTClient(cfg).check(kind)
        msg = config._cfg[kind + "_model"]
        if not result["model_verified"]:
            return "warn", kind, msg + " reachable; model ID not exposed by server"
        return "ok", kind, msg
    except FlashRTError as exc:
        return "bad", kind, str(exc) + "; check the host FlashCLI service"

def check_processing():
    """Check the dependencies used by the scheduled video pipeline."""
    results = [("ok" if sys.version_info >= (3, 11) else "bad", "Python", sys.version.split()[0])]
    for label, module in (("FastAPI", "fastapi"), ("Uvicorn", "uvicorn"), ("Pillow", "PIL")):
        available = importlib.util.find_spec(module) is not None
        results.append(("ok" if available else "bad", label,
                        "installed" if available else "missing from selected Python"))
    try:
        name = multipart_module()
        upload_route()
        results.append(("ok", "python-multipart", name + "; upload route verified"))
    except (ImportError, RuntimeError) as exc:
        results.append(("bad", "python-multipart", str(exc)))
    for tool in ("ffmpeg", "ffprobe"):
        ok = bool(shutil.which(tool))
        results.append(("ok" if ok else "bad", tool, "available" if ok else "not found"))
    if shutil.which("ffmpeg"):
        result = _run(["ffmpeg", "-hide_banner", "-encoders"])
        ok = bool(result and result.returncode == 0 and "libx264" in result.stdout)
        results.append(("ok" if ok else "bad", "libx264", "available" if ok else "not available"))
    return results

def check_all(models=("asr", "llm", "embedding")):
    results = [("ok" if sys.version_info >= (3, 11) else "bad", "Python", sys.version.split()[0])]
    for module in ("fastapi", "uvicorn", "PIL"):
        ok = importlib.util.find_spec(module) is not None
        results.append(("ok" if ok else "bad", module, "installed" if ok else "missing"))
    try:
        name = multipart_module()
        upload_route()
        results.append(("ok", "python-multipart", name + "; FastAPI upload route registered"))
    except (ImportError, RuntimeError) as exc:
        results.append(("bad", "python-multipart", str(exc)))
    for tool in ("ffmpeg", "ffprobe"):
        ok = bool(shutil.which(tool))
        results.append(("ok" if ok else "bad", tool, "available" if ok else "not found"))
    if shutil.which("ffmpeg"):
        for name, args, token in (("libx264", ["-encoders"], "libx264"),
                                 ("ASS", ["-filters"], " ass "),
                                 ("subtitles", ["-filters"], " subtitles ")):
            r = _run(["ffmpeg", "-hide_banner", *args])
            ok = bool(r and r.returncode == 0 and token in r.stdout)
            results.append(("ok" if ok else "bad", name, "available" if ok else "not available"))
    fonts = _run(["fc-list", ":lang=zh", "family"]) if shutil.which("fc-list") else None
    if fonts and fonts.returncode == 0 and fonts.stdout.strip():
        results.append(("ok", "Chinese fonts", fonts.stdout.splitlines()[0][:120]))
    else:
        results.append(("warn", "Chinese fonts", "verify a CJK font and libass font discovery"))
    for name in ("data_dir", "log_dir"):
        p = Path(config._cfg[name]).expanduser().resolve()
        parent = p
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        ok = parent.is_dir() and os.access(parent, os.W_OK)
        results.append(("ok" if ok else "bad", name, str(p)))
        if ok and name == "data_dir":
            free = shutil.disk_usage(parent).free / 2**30
            results.append(("ok" if free >= 10 else "warn", "disk", f"{free:.1f} GiB free"))
    results.extend(check_model(kind) for kind in models)
    return results

def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-only", action="store_true", help="Do not contact model services")
    args = parser.parse_args()
    results = check_all(models=() if args.local_only else ("asr", "llm", "embedding"))
    for status, name, message in results:
        print(f"[{status}] {name}: {message}")
    return int(any(status == "bad" for status, _, _ in results))

if __name__ == "__main__":
    sys.exit(main())
