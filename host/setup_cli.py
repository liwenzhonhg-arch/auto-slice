"""Configure or check the host Model Manager as the current ordinary user."""
import argparse
import hashlib
import json
import os
import secrets
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from v4_runtime.manager import read_config
from v4_runtime.model_registry import ModelRegistry
from v4_runtime.plans import verify_task_weights
from scripts.container_runtime import in_container

ROLES = ("asr", "llm", "embedding")


def prompt(label, default=None):
    value = input(label + (f" [{default}]" if default is not None else "") + "：").strip()
    return value or default


def hash_file(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def exclusive_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)


def check(path):
    cfg = read_config(path)
    registry = ModelRegistry(cfg, cfg["config_dir"], cfg["runtime_env"])
    snapshot = registry.snapshot({})
    verify_task_weights(snapshot, {"timestamps_only": False, "descriptions": False}, "standard")
    for model in registry.catalog():
        print(model["role"], model["model_id"], model["revision"], model["weights_status"])
    print("默认模型权重与配置校验通过。")


def initialize(path):
    print("创建宿主机私有配置。请按本机实际服务参数填写。")
    executable = prompt("FlashCLI 可执行文件", shutil.which("flashcli") or "flashcli")
    models = {}
    for index, role in enumerate(ROLES):
        print("\n" + role)
        value = prompt("模型文件或目录")
        if not value:
            raise ValueError("模型路径不能为空")
        location = Path(value).expanduser().resolve()
        if not location.exists():
            raise ValueError("模型路径不存在：" + str(location))
        files = []
        if location.is_file():
            files.append(location)
        else:
            print("逐个输入需要校验的权重文件，支持相对模型目录的路径。")
            while True:
                value = prompt("权重文件，留空结束")
                if not value:
                    break
                item = Path(value).expanduser()
                files.append((location / item).resolve() if not item.is_absolute() else item.resolve())
        if not files or any(not p.is_file() for p in files):
            raise ValueError("必须提供可读取的权重文件")
        pins = [{"path": str(p), "sha256": hash_file(p)} for p in files]
        revision = hashlib.sha256(json.dumps(pins, sort_keys=True).encode()).hexdigest()
        model_id = prompt("HTTP 服务返回的模型 ID")
        if not model_id:
            raise ValueError("模型 ID 不能为空")
        revision = prompt("版本标识", revision)
        port = 8790 + index
        argv = [executable, "serve", str(location), "--host", "127.0.0.1", "--port", str(port)]
        print("请核对本机 serve 帮助。可输入 JSON 参数数组修改启动方式。")
        value = prompt("启动参数", json.dumps(argv, ensure_ascii=False))
        argv = json.loads(value)
        if (not isinstance(argv, list) or not argv or any(not isinstance(a, str) or not a for a in argv)
                or not (shutil.which(argv[0]) or Path(argv[0]).is_file())):
            raise ValueError("启动参数必须是有效的 JSON 字符串数组")
        parameters = json.loads(prompt("模型参数声明 JSON", "{}"))
        models[role] = {"base_url": f"http://127.0.0.1:{port}", "model_id": model_id,
                        "revision": revision, "argv": argv, "weights": pins, "parameters": parameters}
    cfg = {"listen_host": "127.0.0.1", "listen_port": 8799,
           "allowed_clients": ["127.0.0.0/8", "::1/128"], "token_file": "manager.token",
           "state_dir": "~/.local/state/auto-slice-v4", "external_process_names": ["flashcli"],
           "models": models}
    ModelRegistry(cfg, path.parent, {})
    token = path.parent / "manager.token"
    if token.exists():
        st = token.stat()
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("已有令牌文件的权限不符合要求")
        if prompt("复用已有令牌文件？输入 yes 确认") != "yes":
            raise ValueError("已取消")
    print("配置文件", path)
    for role, model in models.items():
        print(role, json.dumps(model["argv"], ensure_ascii=False))
    if prompt("确认写入？输入 yes") != "yes":
        print("已取消。")
        return
    if not token.exists():
        exclusive_write(token, secrets.token_urlsafe(48) + "\n")
    exclusive_write(path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    check(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("~/.config/auto-slice-v4/manager.json"))
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if in_container() or os.geteuid() == 0:
        parser.error("请在宿主机以普通用户运行")
    path = args.config.expanduser().resolve()
    if args.check or path.exists():
        check(path)
    else:
        initialize(path)
    if path.is_file():
        print("启动命令", "bash", ROOT / "bin/start_manager.sh", path)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, EOFError, KeyboardInterrupt) as exc:
        print("宿主机配置", exc, file=sys.stderr)
        raise SystemExit(1)
