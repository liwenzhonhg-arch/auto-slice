"""Start the existing host manager/container and enter the Auto-Slice CLI."""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from v4_runtime.manager import read_config
from v4_runtime.client import ManagerClient
from manager_service import DEFAULT_CONFIG, UNIT_NAME, systemd_available, systemd_call, unit_path


def run(command, label):
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"{label}失败：{detail or '命令退出码 ' + str(result.returncode)}")
    return result.stdout.strip()


def manager_ready(cfg):
    host = cfg["listen_host"]
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    client = ManagerClient(f"http://{host}:{cfg['listen_port']}", token=cfg["token"])
    client.request("/v1/status", timeout=3)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--container", default=os.environ.get("AUTOSLICE_CONTAINER", "k3-ai-host"))
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        parser.error("请以宿主机普通用户运行，不需要 sudo")
    config = args.config.expanduser().resolve()
    if not config.is_file():
        raise FileNotFoundError("宿主机管理器尚未配置，请先运行 autoslice manager install")
    cfg = read_config(config)
    try:
        manager_ready(cfg)
        print("Model Manager 已就绪。")
    except Exception:
        if systemd_available() and unit_path().is_file():
            systemd_call("start", UNIT_NAME)
        else:
            service = subprocess.run([sys.executable, "-B", str(ROOT / "host/manager_service.py"),
                                      "--config", str(config), "start"])
            if service.returncode:
                raise RuntimeError("无法启动 Model Manager；请先运行 autoslice manager doctor")
        manager_ready(cfg)
        print("Model Manager 已启动。")

    inspect = run(["docker", "inspect", "--format", "{{.State.Running}}", args.container],
                  "检查现有 Docker 容器")
    if inspect.lower() != "true":
        print("现有容器已停止，正在启动：", args.container)
        run(["docker", "start", args.container], "启动现有 Docker 容器")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("交互式 Agent 需要终端；请在交互式宿主机 shell 中运行此命令")
    return subprocess.call(["docker", "exec", "-it", args.container, "autoslice"])


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        print("Auto-Slice 宿主机启动：", exc, file=sys.stderr)
        raise SystemExit(1)
