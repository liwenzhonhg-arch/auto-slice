"""Install and manage the host Model Manager as the current ordinary user."""
import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNIT_NAME = "auto-slice-v4-manager.service"
DEFAULT_CONFIG = Path("~/.config/auto-slice-v4/manager.json")
sys.path.insert(0, str(ROOT))
from v4_runtime.manager import read_config
from v4_runtime.processes import fingerprint, same_process
from scripts.container_runtime import in_container


def config_path(value):
    return value.expanduser().resolve()


def systemd_available():
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    result = subprocess.run([systemctl, "--user", "show-environment"],
                            capture_output=True, text=True, timeout=5)
    return result.returncode == 0


def linger_state():
    loginctl = shutil.which("loginctl")
    if not loginctl:
        return None
    try:
        result = subprocess.run([loginctl, "show-user", str(os.getuid()), "-p", "Linger", "--value"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    return result.stdout.strip().lower() == "yes"


def systemd_call(*args, check=True):
    result = subprocess.run(["systemctl", "--user", *args], capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=30)
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(detail or "systemctl --user 执行失败")
    return result


def systemd_quote(value):
    value = str(value)
    if any(ch in value for ch in "\r\n\0"):
        raise ValueError("服务路径包含无效字符")
    return '"' + value.replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"') + '"'


def unit_document(path):
    command = " ".join(systemd_quote(x) for x in (
        sys.executable, "-B", ROOT / "host" / "model_manager.py", "--config", path))
    return f"""[Unit]
Description=Auto-Slice FlashRT Model Manager (user service)
After=default.target

[Service]
Type=simple
WorkingDirectory={systemd_quote(ROOT)}
ExecStart={command}
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=5s
TimeoutStopSec=60s
KillMode=control-group
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes

[Install]
WantedBy=default.target
"""


def unit_path():
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user" / UNIT_NAME


def manager_status(cfg):
    from v4_runtime.client import ManagerClient
    host = cfg["listen_host"]
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    client = ManagerClient(f"http://{host}:{cfg['listen_port']}", token=cfg["token"])
    return client.request("/v1/status", timeout=3)


def fallback_paths(cfg):
    state = cfg["state_dir"]
    return state / "manager-service.json", state / "manager-service.log"


def fallback_record(cfg):
    record, _ = fallback_paths(cfg)
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        identity = data.get("identity")
        if (not isinstance(identity, dict) or identity.get("uid") != os.getuid()
                or identity.get("group") != identity.get("pid")
                or identity.get("session") != identity.get("pid") or not same_process(identity)):
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def atomic_write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False)
        stream.write("\n")
    os.replace(tmp, path)


def fallback_start(path, cfg):
    record_path, log_path = fallback_paths(cfg)
    existing = fallback_record(cfg)
    if existing:
        print(f"Model Manager 已運行（PID {existing['identity']['pid']}）。")
        return
    try:
        status = manager_status(cfg)
    except Exception:
        status = None
    if status is not None:
        print("Model Manager 已由其他啟動方式運行；未接管或停止該進程。")
        return

    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with log_path.open("ab", buffering=0) as log:
        proc = subprocess.Popen([sys.executable, "-B", str(ROOT / "host/model_manager.py"),
                                 "--config", str(path)], stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                close_fds=True, env=dict(os.environ, PYTHONUNBUFFERED="1"))
    try:
        identity = fingerprint(proc.pid)
        if identity["uid"] != os.getuid() or identity["group"] != proc.pid or identity["session"] != proc.pid:
            raise RuntimeError("无法核验新管理器进程身份")
        atomic_write(record_path, {"identity": identity})
    except Exception:
        if proc.poll() is None:
            proc.terminate()
        raise

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Model Manager 啟動失敗，退出碼 {proc.returncode}；日志：{log_path}")
        try:
            manager_status(cfg)
            print(f"Model Manager 已啟動（PID {proc.pid}）。")
            return
        except Exception:
            time.sleep(.25)
    raise RuntimeError(f"Model Manager 尚未就緒；日志：{log_path}")


def fallback_stop(cfg):
    record_path, _ = fallback_paths(cfg)
    record = fallback_record(cfg)
    if not record:
        print("沒有由兼容服務入口啟動且可核驗的管理器進程。")
        return
    identity = record["identity"]
    os.killpg(identity["group"], signal.SIGTERM)
    deadline = time.monotonic() + 60
    while same_process(identity) and time.monotonic() < deadline:
        time.sleep(.1)
    if same_process(identity):
        raise RuntimeError("管理器仍在排空請求；未強制終止，請查看日志")
    record_path.unlink(missing_ok=True)
    print("Model Manager 已停止。")


def fallback_status(cfg):
    record, log = fallback_paths(cfg)
    owned = fallback_record(cfg)
    try:
        status = manager_status(cfg)
    except Exception as exc:
        print("Model Manager 未就緒：" + str(exc))
    else:
        pid = owned["identity"]["pid"] if owned else "由其他方式管理"
        print(f"Model Manager 正常，PID {pid}，地址 {cfg['listen_host']}:{cfg['listen_port']}")
        print("当前模型：", status.get("role") or "无")
    print("日志：", log)


def fallback_logs(cfg, lines):
    _, path = fallback_paths(cfg)
    if not path.is_file():
        print("尚无管理器日志：", path)
        return
    with path.open("r", encoding="utf-8", errors="replace") as stream:
        for line in stream.readlines()[-lines:]:
            print(line, end="")


def run_setup(path, check=False):
    command = [sys.executable, "-B", str(ROOT / "host/setup_cli.py"), "--config", str(path)]
    if check:
        command.append("--check")
    result = subprocess.run(command)
    if result.returncode:
        raise RuntimeError("宿主机模型配置校验失败或首次配置未完成")


def install(path, enable, start):
    if not path.is_file():
        run_setup(path)
    else:
        run_setup(path, check=True)
    cfg = read_config(path)
    service_available = systemd_available()
    if service_available:
        target = unit_path()
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(unit_document(path), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        systemd_call("daemon-reload")
        try:
            manager_status(cfg)
        except Exception:
            unmanaged_active = False
        else:
            service_active = systemd_call("is-active", "--quiet", UNIT_NAME, check=False).returncode == 0
            unmanaged_active = not service_active
        if start and not unmanaged_active:
            systemd_call("start", UNIT_NAME)
            print("Model Manager 用户服务已启动。")
        elif unmanaged_active:
            print("检测到用户服务以外的管理器已在运行；服务单元已写入但本次未启动，避免重复占用模型端口。")
            print("停止原管理器后运行 autoslice manager start，可切换到用户服务管理。")
        autostart_enabled = enable and not unmanaged_active
        if autostart_enabled:
            systemd_call("enable", UNIT_NAME)
            print("已设置在该用户的 systemd 会话启动时自动启动。")
        elif not unmanaged_active and sys.stdin.isatty():
            answer = input("是否启用用户会话自动启动？输入 yes 确认：").strip().lower()
            if answer == "yes":
                systemd_call("enable", UNIT_NAME)
                autostart_enabled = True
                print("已启用用户会话自动启动。")
        if autostart_enabled and linger_state() is not True:
            user = os.environ.get("USER") or str(os.getuid())
            print("无人登录时也要在主机开机后启动，请由主机管理员一次性启用用户驻留：")
            print("loginctl enable-linger " + user)
        print("服务单元：", target)
    else:
        if enable:
            print("当前环境不支持 systemd 用户服务；未配置自动启动。")
        if start:
            fallback_start(path, cfg)
        print("当前使用兼容后台入口，不提供登录前自动启动。")


def uninstall(path):
    if systemd_available() and unit_path().is_file():
        systemd_call("disable", "--now", UNIT_NAME, check=False)
        unit_path().unlink(missing_ok=True)
        systemd_call("daemon-reload")
        systemd_call("reset-failed", UNIT_NAME, check=False)
        print("已移除用户服务单元；模型、配置、虚拟环境、素材和历史结果均保留。")
        return
    cfg = read_config(path)
    fallback_stop(cfg)
    print("兼容服务入口已停止；配置和数据均保留。")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("install", help="配置并安装用户服务")
    p.add_argument("--enable", action="store_true", help="明确启用用户会话自动启动")
    p.add_argument("--no-start", action="store_true")
    sub.add_parser("uninstall", help="停止并移除服务单元，不删除模型或配置")
    sub.add_parser("start")
    sub.add_parser("stop")
    sub.add_parser("restart")
    sub.add_parser("status")
    sub.add_parser("doctor")
    p = sub.add_parser("logs")
    p.add_argument("--lines", type=int, default=80)
    args = parser.parse_args(argv)

    if sys.platform != "linux" or not hasattr(os, "geteuid"):
        parser.error("Model Manager 服务只支持 Linux 宿主机")
    if in_container():
        parser.error("Model Manager 由宿主机普通用户运行；容器只连接其 API")
    if os.geteuid() == 0:
        parser.error("请以宿主机普通用户运行；模型管理器不能以 root 启动")
    path = config_path(args.config)
    if args.command == "install":
        install(path, args.enable, not args.no_start)
        return 0
    if args.command == "doctor":
        print("运行用户 UID：", os.getuid())
        print("配置文件：", path, "存在" if path.is_file() else "缺失")
        print("systemd 用户会话：", "可用" if systemd_available() else "不可用，将使用兼容入口")
        if path.is_file():
            cfg = read_config(path)
            print("监听地址：", f"{cfg['listen_host']}:{cfg['listen_port']}")
            try:
                manager_status(cfg)
                print("管理器 HTTP 状态：正常")
            except Exception as exc:
                print("管理器 HTTP 状态：未就绪（" + str(exc) + "）")
        return 0
    if args.command == "uninstall":
        uninstall(path)
        return 0
    if not path.is_file():
        raise FileNotFoundError("找不到宿主机配置，请先运行 autoslice manager install")
    cfg = read_config(path)
    if systemd_available() and unit_path().is_file():
        if args.command == "start":
            systemd_call("start", UNIT_NAME)
        elif args.command == "stop":
            systemd_call("stop", UNIT_NAME)
        elif args.command == "restart":
            systemd_call("restart", UNIT_NAME)
        elif args.command == "status":
            result = systemd_call("status", "--no-pager", UNIT_NAME, check=False)
            print(result.stdout or result.stderr, end="")
            try:
                manager_status(cfg)
                print("HTTP API：正常")
            except Exception as exc:
                print("HTTP API：未就绪（" + str(exc) + "）")
        elif args.command == "logs":
            if args.lines < 1 or args.lines > 10000:
                parser.error("--lines 范围为 1–10000")
            result = subprocess.run(["journalctl", "--user-unit", UNIT_NAME, "-n", str(args.lines), "--no-pager"],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace")
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or "无法读取用户服务日志")
            print(result.stdout, end="")
        return 0
    if args.command == "start":
        fallback_start(path, cfg)
    elif args.command == "stop":
        fallback_stop(cfg)
    elif args.command == "restart":
        fallback_stop(cfg)
        fallback_start(path, cfg)
    elif args.command == "status":
        fallback_status(cfg)
    elif args.command == "logs":
        if args.lines < 1 or args.lines > 10000:
            parser.error("--lines 范围为 1–10000")
        fallback_logs(cfg, args.lines)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        print("Auto-Slice Model Manager 服务：", exc, file=sys.stderr)
        raise SystemExit(1)
