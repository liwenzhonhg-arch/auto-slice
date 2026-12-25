"""Interactive K3 workbench for structured V4 tasks."""
import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections import deque
from dataclasses import replace
from pathlib import Path

from . import cli_tasks
from .client import ManagerClient, ManagerClientError
from .model_registry import STAGE_ROLES, validate_value
from .plans import PHASES, PresetStore, verify_task_weights
from .version import VERSION
from state import write_json, write_text

MEDIA_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".mpeg", ".mpg",
                    ".ts", ".m2ts", ".mts", ".wmv", ".flv", ".mxf", ".3gp", ".vob",
                    ".mp3", ".wav", ".flac", ".m4a", ".mka", ".aac", ".ogg", ".opus",
                    ".wma", ".aif", ".aiff", ".ac3", ".caf", ".amr"}
STAGE_LABELS = {"asr": "ASR", "glossary": "术语提取", "correction": "文本纠错", "plan": "Embedding",
                "describe": "内容导读", "titles": "标题生成"}
STATUS = {"queued": "排队中", "pending": "等待", "running": "运行中", "completed": "已完成",
          "failed": "失败", "cancelled": "已取消", "interrupted": "已中断"}


class Back(Exception):
    pass


def config_path():
    default = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "auto-slice-v4/cli.json"
    return Path(os.environ.get("AUTOSLICE_CLI_CONFIG", str(default))).expanduser().resolve()


def read_config():
    path = config_path()
    if not path.is_file():
        raise ValueError("尚未配置 CLI，请运行 bash bin/setup_cli.sh")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("format") != 1:
        raise ValueError("CLI 配置版本无效")
    for key in ("manager_url", "token_file", "materials", "output"):
        if not isinstance(cfg.get(key), str) or not cfg[key]:
            raise ValueError("CLI 配置缺少 " + key)
    return cfg


def save_config(cfg):
    write_json(config_path(), cfg)


def manager_info(cfg):
    return {"url": cfg["manager_url"], "token_file": cfg["token_file"]}


def client_for(cfg):
    return ManagerClient(cfg["manager_url"], token_file=cfg["token_file"])


def wait_for_manager(cfg=None, wait_seconds=10, client=None):
    client = client or client_for(cfg)
    deadline = time.monotonic() + wait_seconds
    last_error = None
    announced = False
    while True:
        try:
            return client.request("/v1/status", timeout=min(2, max(.2, deadline - time.monotonic())))
        except ManagerClientError as exc:
            last_error = exc
            if exc.status is not None and exc.status < 500:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise last_error
            if not announced:
                print("等待宿主机 Model Manager 就绪…", flush=True)
                announced = True
            time.sleep(min(1, remaining))

def error_text(exc):
    if isinstance(exc, ManagerClientError):
        if exc.status in (401, 403):
            return "Model Manager 认证失败，请检查令牌和允许的客户端地址"
        if str(exc).startswith("Cannot reach Model Manager"):
            return "无法连接 Model Manager，请检查宿主机管理器和容器网络"
    return str(exc)


def path_input(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("路径不能为空")
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return Path(value).expanduser().resolve()


def ask(prompt, default=None, back=True):
    suffix = " [" + str(default) + "]" if default is not None else ""
    value = input(prompt + suffix + ("（b 返回）" if back else "") + "：").strip()
    if back and value.lower() == "b":
        raise Back
    return value if value else default


def pick(labels, default=None, back=True):
    for n, label in enumerate(labels, 1):
        print(f"{n}. {label}")
    if back:
        print("0. 返回")
    while True:
        value = ask("请选择", default, back=False)
        if value == "0" and back:
            raise Back
        try:
            n = int(value)
            if 1 <= n <= len(labels):
                return n - 1
        except (TypeError, ValueError):
            pass
        print("请输入列表中的编号。")


def yes(prompt, default=True):
    while True:
        value = input(prompt + (" [Y/n]：" if default else " [y/N]")).strip().lower()
        if value == "":
            return default
        if value in ("y", "yes", "是"):
            return True
        if value in ("n", "no", "否"):
            return False
        print("请输入 y 或 n。")


def writable_directory(path):
    parent = Path(path)
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)


def local_checks(cfg=None):
    import envcheck
    rows = envcheck.check_processing()
    rows.append(("ok" if sys.prefix != sys.base_prefix else "warn", "Python 虚拟环境",
                 sys.executable if sys.prefix != sys.base_prefix else "使用系统 Python " + sys.executable))
    if hasattr(os, "geteuid"):
        rows.append(("ok" if os.geteuid() != 0 else "bad", "运行用户",
                     str(os.geteuid()) + ("，普通用户" if os.geteuid() else "，请使用容器启动脚本降权")))
    if cfg:
        materials = Path(cfg["materials"])
        ok = materials.is_dir() and os.access(materials, os.R_OK | os.X_OK)
        rows.append(("ok" if ok else "warn", "素材目录", str(materials)))
        rows.append(("ok" if writable_directory(cfg["output"]) else "bad", "输出目录", cfg["output"]))
    for path in (os.environ.get("FLASHRT_CONFIG", ""), os.environ.get("FLASHRT_CUSTOM_TERMS_FILE", "")):
        if path and any(part.lower().startswith(("auto-slice-v1", "auto-slice-v2", "auto-slice-v3"))
                        for part in Path(path).parts):
            rows.append(("bad", "旧版配置", path))
    for parent in Path(sys.executable).parents:
        if (parent.name.lower() in ("auto-slice-v1", "auto-slice-v2", "auto-slice-v3")
                and (parent / "code/step1_asr.py").is_file()):
            rows.append(("bad", "旧版工作区", str(parent)))
    return rows


def show_checks(rows):
    names = {"ok": "正常", "warn": "注意", "bad": "失败"}
    for status, name, detail in rows:
        print(f"[{names[status]}] {name}：{detail}")


def doctor(cfg=None):
    if cfg is None:
        try:
            cfg = read_config()
        except (OSError, ValueError) as exc:
            show_checks(local_checks())
            print("[失败]", exc)
            return 1
    rows = local_checks(cfg)
    try:
        client = client_for(cfg)
        status = client.request("/v1/status", timeout=5)
        rows.append(("ok", "Model Manager", cfg["manager_url"]))
        if status.get("external_processes") or status.get("external_listeners"):
            rows.append(("warn", "外部模型服务", "管理器不会关闭外部进程，启动模型前请核对占用"))
        catalog = client.catalog()
        for model in catalog:
            state = model.get("weights_status", "unknown")
            rows.append(("ok" if state == "available" else "warn",
                         "模型 " + model["model_id"],
                         f'{model["role"]} / {model["revision"]} / 权重 {state} / '
                         f'{len(model.get("parameters", {}))} 个参数'))
            stage = {"asr": "asr", "llm": "correction", "embedding": "plan"}[model["role"]]
            try:
                client.validate(stages={stage: {"id": model["id"]}})
                rows.append(("ok", "权重 " + model["model_id"], "SHA-256 校验通过"))
            except (OSError, ValueError, ManagerClientError) as exc:
                rows.append(("bad", "权重 " + model["model_id"], error_text(exc)))
        snapshot = client.validate()
        verify_task_weights(snapshot, {"timestamps_only": False, "descriptions": False}, "standard")
        rows.append(("ok", "默认模型权重", "版本、配置和 SHA-256 校验通过"))
        if cfg.get("default_preset"):
            client.validate(snapshot=PresetStore().load(cfg["default_preset"]))
            rows.append(("ok", "默认预设", cfg["default_preset"]))
    except (OSError, ValueError, ManagerClientError) as exc:
        rows.append(("bad", "Model Manager / 模型校验", error_text(exc)))
    show_checks(rows)
    return int(any(row[0] == "bad" for row in rows))


def setup(args):
    path = config_path()
    old = {}
    if path.exists():
        if not args.force and (args.non_interactive or not yes("已有配置，重新配置？", False)):
            print("保留现有配置。")
            return 0
        try:
            old = read_config()
        except (OSError, ValueError) as exc:
            if not args.force:
                raise ValueError("CLI 配置无法读取；如需重新创建，请运行 autoslice setup --force") from exc
            old = {}
    interactive = not args.non_interactive
    url = args.manager_url or old.get("manager_url") or os.environ.get(
        "AUTOSLICE_MANAGER_URL", "http://127.0.0.1:8799")
    materials = args.materials or old.get("materials") or "/workspace/materials/auto-slice"
    output = args.output or old.get("output") or str(cli_tasks.state_root().parent / "results")
    if interactive:
        print("首次配置在容器内保存。宿主机管理器须先以普通用户启动。")
        url = ask("Model Manager 地址", url)
        materials = ask("素材目录", materials)
        output = ask("输出根目录", output)
    if args.token_stdin:
        token = sys.stdin.readline().strip()
    elif args.token_file:
        token = path_input(args.token_file).read_text(encoding="utf-8").strip()
    elif os.environ.get("AUTOSLICE_MANAGER_TOKEN_FILE"):
        token = Path(os.environ["AUTOSLICE_MANAGER_TOKEN_FILE"]).expanduser().read_text(encoding="utf-8").strip()
    elif os.environ.get("AUTOSLICE_MANAGER_TOKEN"):
        token = os.environ["AUTOSLICE_MANAGER_TOKEN"].strip()
    elif interactive:
        if old.get("token_file") and yes("复用已保存的令牌？", True):
            token = Path(old["token_file"]).read_text(encoding="utf-8").strip()
        else:
            token = getpass.getpass("Model Manager 令牌（不回显）：").strip()
    else:
        raise ValueError("非交互配置需要 --token-file 或 --token-stdin")
    if not token:
        raise ValueError("令牌不能为空")
    client = ManagerClient(url, token=token)
    wait_for_manager(client=client)
    client.catalog()
    snapshot = client.validate()
    verify_task_weights(snapshot, {"timestamps_only": False, "descriptions": False}, "standard")
    materials, output = path_input(materials), path_input(output)
    if not writable_directory(output):
        raise ValueError("输出目录不可写：" + str(output))
    output.mkdir(parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    token_path = path.with_suffix(".token")
    if token_path.exists() and not old and not args.force:
        raise ValueError("令牌文件已存在，请检查配置或使用 --force")
    write_text(token_path, token + "\n")
    cfg = {"format": 1, "manager_url": client.url, "token_file": str(token_path),
           "materials": str(materials), "output": str(output), "default_preset": old.get("default_preset")}
    save_config(cfg)
    print("配置已保存", path)
    return doctor(cfg)


def startup_config():
    path = config_path()
    if path.is_file():
        try:
            cfg = read_config()
        except (OSError, ValueError) as exc:
            print("CLI 配置无法读取：" + str(exc))
            print("检查配置文件，或运行 autoslice setup --force 重新配置。")
            return None
    elif path.exists():
        print("CLI 配置路径不是文件：", path)
        return None
    else:
        if not sys.stdin.isatty():
            raise ValueError("首次运行需要交互配置；请在容器终端运行 autoslice")
        result = setup(argparse.Namespace(force=False, non_interactive=False, manager_url=None, materials=None,
                                          output=None, token_stdin=False, token_file=None))
        if result:
            return None
        cfg = read_config()

    rows = local_checks(cfg)
    if any(status == "bad" for status, _, _ in rows):
        print("启动检查未通过：")
        show_checks(rows)
        print("修复所列环境问题后重新运行 autoslice；需要详情时运行 autoslice doctor。")
        return None
    try:
        wait_for_manager(cfg)
    except (OSError, ValueError, ManagerClientError) as exc:
        print("Model Manager 未连接：" + error_text(exc))
        print("宿主机用户服务会按部署配置自动恢复；检查宿主机服务状态后再运行 autoslice。")
        return None
    return cfg


def probe_media(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError("不是支持的媒体文件：" + str(path))
    with path.open("rb"):
        pass
    result = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                             "format=duration:stream=codec_type:stream_disposition=attached_pic",
                             "-of", "json", str(path)], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=30)
    if result.returncode:
        raise ValueError("无法读取媒体：" + str(path))
    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise ValueError("媒体没有音轨：" + str(path))
    video = any(s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic", 0)
                for s in streams)
    try:
        duration = float(data["format"]["duration"])
        if not 0 < duration < float("inf"):
            duration = None
    except (KeyError, ValueError, TypeError):
        duration = None
    return {"path": str(path.resolve()), "size": path.stat().st_size, "duration": duration,
            "type": "视频" if video else "音频"}


def scan_media(directory):
    directory = Path(directory)
    if not directory.is_dir():
        return []
    rows = []
    def onerror(exc):
        print("无法读取目录", exc.filename, exc.strerror)
    for base, dirs, files in os.walk(directory, followlinks=False, onerror=onerror):
        dirs[:] = sorted((d for d in dirs if not (Path(base) / d).is_symlink()), key=str.casefold)
        for name in sorted(files, key=str.casefold):
            path = Path(base) / name
            if path.is_symlink() or path.suffix.lower() not in MEDIA_EXTENSIONS:
                continue
            try:
                row = probe_media(path)
                row["display"] = str(path.relative_to(directory))
                rows.append(row)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                print("无法读取媒体", path, str(exc))
    return rows


def show_media(rows):
    for n, row in enumerate(rows, 1):
        duration = f'{row["duration"]:.1f} 秒' if row["duration"] is not None else "时长未知"
        print(f'{n}. {row.get("display", Path(row["path"]).name)}  {row["type"]}  {row["size"]/2**20:.1f} MiB  {duration}')


def numbers(value, count):
    selected = []
    for part in str(value).replace("，", ",").split(","):
        part = part.strip()
        if "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
            if a > b:
                raise ValueError()
            values = range(a, b + 1)
        else:
            values = [int(part)]
        for n in values:
            if not 1 <= n <= count:
                raise ValueError()
            if n - 1 not in selected:
                selected.append(n - 1)
    if not selected:
        raise ValueError()
    return selected


def select_media(cfg, mode):
    rows = scan_media(cfg["materials"])
    print("素材目录", cfg["materials"])
    show_media(rows)
    while True:
        value = ask("输入编号" + ("，可用逗号或范围；a 选全部" if mode == "batch" else "") +
                    "，m 输入路径，0 返回", back=False)
        if value == "0":
            raise Back
        if value == "m":
            path = ask("媒体文件" + ("或目录" if mode == "batch" else "路径"))
            try:
                path = path_input(path)
                chosen = scan_media(path) if path.is_dir() and mode == "batch" else [probe_media(path)]
                if not chosen:
                    raise ValueError("目录中没有可用媒体")
                show_media(chosen)
                if yes("使用这些素材？", True):
                    return chosen
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                print(exc)
            continue
        if value == "a" and mode == "batch" and rows:
            return rows
        try:
            indexes = numbers(value, len(rows))
            if mode == "single" and len(indexes) != 1:
                raise ValueError()
            return [rows[n] for n in indexes]
        except (TypeError, ValueError):
            print("素材编号无效。")


def asr_policy(default="compatible"):
    choices = ("strict", "compatible", "estimate")
    return choices[pick(["严格模式，要求有效词级对齐", "兼容模式，允许有效句级对齐",
                         "允许分块时间戳估算，需人工复核"], choices.index(default) + 1)]


def offer_trial(cfg, media):
    long = [row for row in media if row["type"] == "音频" and (row["duration"] or 0) >= 600]
    for row in long:
        print(f'长音频 {row["path"]}  {row["duration"]:.1f} 秒')
    if not long or not yes("本次仅选择其中一个长音频区间试运行？", False):
        return media
    row = long[pick([Path(r["path"]).name for r in long], 1)] if len(long) > 1 else long[0]
    while True:
        try:
            start = float(ask("原音频起始秒数", 0))
            duration = float(ask("试运行时长秒数", min(30, row["duration"] - start)))
            if 0 <= start < row["duration"] and 0 < duration <= row["duration"] - start:
                break
        except (TypeError, ValueError):
            pass
        print("请输入音频范围内的有效秒数。")
    if not yes("生成独立试运行音频？", True):
        return media
    folder = Path(cfg["output"]) / ".auto-slice-v4/cli-trials" / uuid.uuid4().hex
    folder.mkdir(parents=True, mode=0o700)
    target = folder / (Path(row["path"]).stem + "-试运行.wav")
    try:
        result = subprocess.run(["ffmpeg", "-v", "error", "-n", "-ss", str(start), "-i", row["path"],
                                 "-t", str(duration), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
                                 "-c:a", "pcm_s16le", str(target)], capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError("试运行音频生成失败")
        write_json(folder / "trial.json", {"source": row["path"], "start": start, "duration": duration})
        print("试运行音频", target)
        return [probe_media(target)]
    except BaseException:
        target.unlink(missing_ok=True)
        (folder / "trial.json").unlink(missing_ok=True)
        folder.rmdir()
        raise


def parameter_value(name, spec):
    details = []
    if "choices" in spec:
        details.append(" / ".join(map(str, spec["choices"])))
    if "min" in spec or "max" in spec:
        details.append(f'{spec.get("min", "不限")}～{spec.get("max", "不限")}')
    while True:
        value = ask(name + ("（" + "，".join(details) + "）" if details else ""), spec["default"])
        try:
            kind = spec["type"]
            if kind == "bool":
                if type(value) is bool:
                    parsed = value
                elif str(value).lower() in ("true", "false"):
                    parsed = str(value).lower() == "true"
                else:
                    raise ValueError()
            else:
                parsed = {"int": int, "float": float, "string": str}[kind](value)
            return validate_value(name, parsed, spec)
        except (TypeError, ValueError) as exc:
            print("参数无效。", str(exc))


def custom_models(client):
    catalog = client.catalog()
    stages = {}
    for stage, role in STAGE_ROLES.items():
        choices = [m for m in catalog if m["role"] == role]
        if not choices:
            raise ValueError("管理器没有注册 " + role + " 模型")
        print("\n" + STAGE_LABELS[stage])
        default = next((n for n, m in enumerate(choices, 1) if m.get("default")), 1)
        index = pick([f'{m["model_id"]}  {m["revision"]}' +
                      ("（默认）" if m.get("default") else "") +
                      ("（权重不可用）" if m.get("weights_status") != "available" else "")
                      for m in choices], default)
        model = choices[index]
        params = {}
        if model.get("parameters") and not yes("使用该模型声明的默认参数？", True):
            params = {name: parameter_value(name, definition)
                      for name, definition in model["parameters"].items()}
        if not model.get("default") or params:
            stages[stage] = {"id": model["id"], "parameters": params}
    return client.validate(stages=stages)


def save_preset(snapshot):
    store = PresetStore()
    while True:
        name = ask("预设名称")
        if not name:
            return
        try:
            path = store.path(name)
            if path.exists() and not yes("覆盖同名预设？", False):
                continue
            store.save(name, snapshot)
            print("预设已保存", name)
            return
        except ValueError as exc:
            print(exc)


def choose_models(cfg):
    client, store = client_for(cfg), PresetStore()
    while True:
        try:
            choice = pick(["使用默认模型配置", "使用已有模型预设", "自定义各阶段模型"], 1)
            if choice == 0:
                name = cfg.get("default_preset")
                return client.validate(snapshot=store.load(name)) if name else client.validate()
            if choice == 1:
                names = store.list()
                if not names:
                    print("尚无预设。")
                    continue
                name = names[pick(names, 1)]
                return client.validate(snapshot=store.load(name))
            snapshot = custom_models(client)
            if yes("将当前模型配置保存为预设？", False):
                save_preset(snapshot)
            return snapshot
        except Back:
            raise
        except (OSError, ValueError, ManagerClientError) as exc:
            print("模型配置失败", error_text(exc))


def model_menu(cfg):
    client, store = client_for(cfg), PresetStore()
    while True:
        try:
            choice = pick(["查看已注册模型", "自定义并保存预设", "设置默认预设", "查看预设"], back=True)
            if choice == 0:
                for model in client.catalog():
                    print(model["role"], model["model_id"], model["revision"], model.get("weights_status"))
                    for name, spec in model.get("parameters", {}).items():
                        print(" ", name, spec)
            elif choice == 1:
                save_preset(custom_models(client))
            elif choice == 2:
                names = [None, *store.list()]
                name = names[pick(["管理器默认配置", *names[1:]], 1)]
                if name:
                    client.validate(snapshot=store.load(name))
                cfg["default_preset"] = name
                save_config(cfg)
                print("默认配置已更新。")
            else:
                names = store.list()
                if not names:
                    print("尚无预设。")
                else:
                    print(json.dumps(store.load(names[pick(names, 1)]), ensure_ascii=False, indent=2))
        except Back:
            return
        except (OSError, ValueError, ManagerClientError) as exc:
            print("模型操作失败", error_text(exc))


def positive_number(label, default):
    while True:
        value = ask(label, default)
        try:
            result = float(value)
            if 0 < result < float("inf"):
                return result
        except (TypeError, ValueError):
            pass
        print("请输入大于 0 的有限数字。")


def slice_options(cfg):
    import config as app_config
    defaults = app_config._cfg
    print("\n切片配置")
    mode = ("balanced", "strict", "semantic")[pick(
        ["均衡分章", "严格时长与边界检查", "仅语义分章"], 1)]
    target = None
    if mode != "semantic":
        low, high = defaults["default_target"] or [120, 210]
        while True:
            minimum = positive_number("最短切片秒数", low)
            maximum = positive_number("最长切片秒数", high)
            if minimum < maximum:
                target = [minimum, maximum]
                break
            print("最长时长须大于最短时长。")
    timestamps = yes("仅导出时间戳和文字稿，不编码视频？", False)
    subtitles = yes("输出字幕？", True)
    descriptions = yes("生成内容导读？", not timestamps)
    titles = False if timestamps else yes("生成短视频标题？", True)
    output = path_input(ask("输出根目录", cfg["output"]))
    if not writable_directory(output):
        raise ValueError("输出目录不可写：" + str(output))
    options = {"chapter_mode": mode, "target": target, "timestamps_only": timestamps,
               "descriptions": descriptions, "no_subtitles": not subtitles}
    if not descriptions:
        options["no_descriptions"] = True
    if not titles:
        options["no_titles"] = True
    processing = {key: defaults[key] for key in
                  ("correction_mode", "correction_output", "correction_domain", "correction_batch_size",
                   "correction_batch_strategy", "correction_batch_measure")}
    processing["asr_timing_policy"] = asr_policy(defaults["asr_timing_policy"])
    processing["asr_allow_chunk_fallback"] = False
    processing["asr_save_raw"] = yes("在本地保存原始 ASR 响应？内容可能包含隐私", False)
    if yes("调整文本纠错参数？", False):
        modes = ("standard", "optimized", "fast", "hybrid", "off")
        processing["correction_mode"] = modes[pick(list(modes), modes.index(processing["correction_mode"]) + 1)]
        processing["correction_output"] = ("full", "sparse")[pick(
            ["full", "sparse"], ("full", "sparse").index(processing["correction_output"]) + 1)]
        processing["correction_domain"] = ("general", "technology", "medical")[pick(
            ["general", "technology", "medical"],
            ("general", "technology", "medical").index(processing["correction_domain"]) + 1)]
        strategies = ("fixed", "adaptive")
        processing["correction_batch_strategy"] = strategies[pick(
            list(strategies), strategies.index(processing["correction_batch_strategy"]) + 1)]
        measures = ("sentences", "characters", "tokens")
        processing["correction_batch_measure"] = measures[pick(
            ["按句数", "按字符数", "按 usage 校准 Token"], measures.index(processing["correction_batch_measure"]) + 1)]
        while True:
            value = ask("纠错批大小，1～50", processing["correction_batch_size"])
            try:
                value = int(value)
                if 1 <= value <= 50:
                    processing["correction_batch_size"] = value
                    break
            except (TypeError, ValueError):
                pass
            print("请输入 1～50 的整数。")
    return options, processing, str(output)


def show_plan(spec, media, plan, outputs):
    print("\n执行计划")
    print("任务类型", "单视频" if spec.mode == "single" else f"批量，共 {len(media)} 个素材")
    for row, output in zip(media, outputs, strict=True):
        duration = f'{row["duration"]:.1f} 秒' if row["duration"] is not None else "未知"
        print(f'  {Path(row["path"]).name}  {duration}  →  {output}')
    print("执行顺序")
    phases = dict.fromkeys(row["phase"] for row in plan["phases"])
    for n, phase in enumerate(phases, 1):
        rows = [r for r in plan["phases"] if r["phase"] == phase]
        counts = {key: sum(r["action"] == key for r in rows) for key in ("cached", "local", "model")}
        detail = "，".join(f"{label} {counts[key]}" for key, label in
                          (("cached", "缓存"), ("local", "本地"), ("model", "模型")) if counts[key])
        print(f"  {n}. {cli_tasks.PHASE_NAMES.get(phase, phase)}  {detail}")
    models = {m["id"]: m["model_id"] for m in spec.snapshot["models"].values()}
    models.update({m["id"]: m["model_id"] for m in spec.snapshot.get("stages", {}).values()})
    loads = plan["model_load_order"]
    print("预计模型加载次数", len(loads))
    print("预计模型加载顺序", " → ".join(models.get(x["id"], x["id"]) for x in loads) or "无需加载")
    print("权重及配置校验 通过")
    print("缓存与语音相关步骤会在执行时再次核对。")


def prepare_and_launch(spec, media, cfg, outputs=None, retry=False):
    manager = manager_info(cfg)
    outputs = outputs or spec.outputs()
    print("正在校验素材、权重和执行计划，请稍候。")
    plan = cli_tasks.preview(spec, manager, outputs)
    show_plan(spec, media, plan, outputs)
    if not yes("是否开始执行？", True):
        print("已取消本次创建。")
        return
    run_id = cli_tasks.launch(spec, manager, plan, outputs, retry=retry)
    print("任务已加入后台队列", run_id)
    monitor(run_id, cfg)


def create_task(cfg, mode):
    media = snapshot = options = processing = output = None
    step = 0
    while step < 3:
        try:
            if step == 0:
                media = offer_trial(cfg, select_media(cfg, mode))
            elif step == 1:
                snapshot = choose_models(cfg)
            else:
                options, processing, output = slice_options(cfg)
            step += 1
        except Back:
            if step == 0:
                return
            step -= 1
    spec = cli_tasks.TaskSpec(mode, [r["path"] for r in media], output, snapshot, options, processing)
    prepare_and_launch(spec, media, cfg)


def summary(record):
    rows = cli_tasks.task_states(record)
    spec = record["spec"]
    ids = [r["id"] for r in rows]
    from state import digest_data
    batch = digest_data({"mode": spec["mode"], "tasks": ids})[:20]
    report_path = Path(spec["output_root"]) / ".auto-slice-v4/batches" / (batch + ".json")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        report = {}
    sessions = report.get("manager_sessions", [])
    print("模型切换次数", sum(s.get("switches", 0) for s in sessions) if report else "未知")
    if report.get("wall_seconds") is not None:
        print(f'总耗时 {report["wall_seconds"]:.1f} 秒')
    for row in rows:
        print("\n", Path(row["source"]).name, STATUS.get(row.get("status"), "未开始"), row["out"])
        if row.get("error"):
            print("失败原因", row["error"])
        if row.get("status") in ("failed", "cancelled", "running") or record["status"] == "interrupted":
            log = Path(spec["output_root"]) / ".auto-slice-v4/logs" / (row["id"] + ".log")
            diagnostic = Path(row["out"]) / "_中间文件/asr_diagnostics.jsonl"
            print("任务日志", log.resolve())
            print("后台日志", (cli_tasks.run_directory(record["id"]) / "worker.log").resolve())
            if diagnostic.exists():
                print("ASR 诊断", diagnostic.resolve())
            print("菜单 4/5 可查看日志，菜单 6 可恢复，菜单 8 可独立诊断。")
        model_stats = row.get("model_stats") or {}
        if "load_seconds" in model_stats:
            print(f'模型加载 {model_stats["load_seconds"]:.1f} 秒，加载 {model_stats.get("loads", 0)} 次')
        try:
            metrics = json.loads((Path(row["out"]) / "task_metrics_v4.json").read_text(encoding="utf-8"))
            hits = metrics.get("v3_metrics", {}).get("cache_hits")
            if hits is not None:
                print("缓存命中", hits)
        except (OSError, ValueError):
            pass
        durations = {}
        for phase in row.get("phase_runs", []):
            seconds = phase.get("wall_seconds", phase.get("seconds"))
            if seconds is not None:
                name = cli_tasks.PHASE_NAMES.get(phase["phase"], phase["phase"])
                durations[name] = durations.get(name, 0) + seconds
        if durations:
            print("阶段耗时", "，".join(f"{name} {seconds:.1f} 秒" for name, seconds in durations.items()))
        if row.get("status") == "completed":
            output = Path(row["out"])
            for base, dirs, files in os.walk(output):
                dirs[:] = sorted(d for d in dirs if d != "_中间文件" and not d.startswith("."))
                for name in sorted(files):
                    if name != "task_metrics_v4.json" and not name.startswith("."):
                        print("  ", Path(base) / name)


def monitor(run_id, cfg):
    client = client_for(cfg)
    print("实时查看任务。Ctrl+C 返回菜单，后台任务继续运行。")
    last = None
    try:
        while True:
            record = cli_tasks.load_run(run_id)
            lines = [f'任务组 {run_id}  {STATUS.get(record["status"], record["status"])}']
            if record["status"] == "queued":
                lines.append("等待前一个任务组完成。")
            else:
                for row in cli_tasks.task_states(record):
                    phase = row.get("current_phase")
                    model = row.get("current_model") or {}
                    progress = row.get("phase_progress") or {}
                    runs = row.get("phase_runs", [])
                    elapsed = sum((r.get("wall_seconds") or r.get("seconds") or 0) for r in runs)
                    elapsed += sum(max(0, time.time() - r["started_at"])
                                   for r in runs if r.get("status") == "running")
                    loading = sum(r.get("activation_seconds") or 0 for r in runs)
                    lines.append(f'{Path(row["source"]).name}  {STATUS.get(row.get("status"), "等待")}')
                    lines.append(f'  阶段 {cli_tasks.PHASE_NAMES.get(phase, "—")}  '
                                 f'{progress.get("completed", 0)}/{progress.get("total", len(PHASES))}  '
                                 f'模型 {model.get("model_id", "—")}')
                    detail = cli_tasks.task_detail(record, row["id"])
                    if detail.get("phase") == phase:
                        event = detail.get("event")
                        if event == "progress":
                            lines.append(f'  阶段进度 {detail["completed"]}/{detail["total"]}')
                        elif event == "cache":
                            lines.append("  已命中阶段缓存")
                        elif event == "waiting_model":
                            lines.append("  等待模型就绪")
                    lines.append(f"  已运行 {elapsed:.1f} 秒  模型就绪检查及加载 {loading:.1f} 秒")
                    if row.get("error"):
                        lines.append("  失败原因 " + row["error"])
                if record.get("error"):
                    lines.append("失败原因 " + record["error"])
                if record["status"] == "running":
                    try:
                        operation = client.request("/v1/status", timeout=1).get("operation") or {}
                        if operation.get("state"):
                            state = {"switching": "切换中", "loading": "加载中", "checking": "检查中",
                                     "unloading": "卸载中"}.get(operation["state"], operation["state"])
                            seconds = max(0, time.time() - operation.get("started_at", time.time()))
                            lines.append(f"管理器状态 {state}  {seconds:.1f} 秒")
                    except ManagerClientError:
                        lines.append("管理器暂时不可达")
            display = "\n".join(lines)
            if display != last:
                if sys.stdout.isatty() and os.environ.get("TERM") != "dumb":
                    print("\033[2J\033[H", end="")
                print(display, flush=True)
                last = display
            if record["status"] not in ("queued", "running"):
                summary(record)
                return
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n已返回菜单，后台任务继续运行。")


def tail(path, count=80):
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as f:
            print("".join(deque(f, maxlen=count)), end="")
    except OSError as exc:
        print("无法读取日志", exc)

def view_log(path):
    print("日志路径", path)
    tail(path)
    if not Path(path).is_file() or not yes("从头分页查看完整日志？", False):
        return
    with Path(path).open(encoding="utf-8", errors="replace") as stream:
        page = 0
        for line in stream:
            print(line, end="")
            page += 1
            if page == 80:
                if ask("Enter 下一页，q 返回", back=False) == "q":
                    return
                page = 0


def select_run(active_only=False, retry_only=False):
    rows = cli_tasks.list_runs()
    if active_only:
        rows = [r for r in rows if r["status"] in ("queued", "running")]
    if retry_only:
        rows = [r for r in rows if r["status"] in ("failed", "cancelled", "interrupted")]
    if not rows:
        print("没有符合条件的任务。")
        raise Back
    labels = [f'{r["id"]}  {STATUS.get(r["status"], r["status"])}  '
              f'{len(r["spec"]["sources"])} 个素材  {time.strftime("%m-%d %H:%M", time.localtime(r["created_at"]))}'
              for r in rows]
    return rows[pick(labels)]


def run_menu(cfg, history=False):
    while True:
        try:
            record = select_run(active_only=not history)
            while True:
                action = pick(["查看进度与结果", "查看详细日志", "取消任务"], back=True)
                if action == 0:
                    monitor(record["id"], cfg)
                elif action == 1:
                    rows = cli_tasks.task_states(record)
                    labels = ["后台调度日志"] + [Path(r["source"]).name for r in rows]
                    which = pick(labels)
                    if which == 0:
                        view_log(cli_tasks.run_directory(record["id"]) / "worker.log")
                    else:
                        meta = Path(record["spec"]["output_root"]) / ".auto-slice-v4"
                        view_log(meta / "logs" / (rows[which - 1]["id"] + ".log"))
                else:
                    current = cli_tasks.load_run(record["id"])
                    if current["status"] not in ("queued", "running"):
                        print("任务已结束。")
                        continue
                    rows = cli_tasks.task_states(current)
                    choices = ["取消整个任务组"] + [Path(r["source"]).name for r in rows]
                    which = pick(choices)
                    if yes("确认取消？", False):
                        if which == 0:
                            cli_tasks.cancel(record["id"])
                        else:
                            from types import SimpleNamespace
                            from .scheduler import cancel_command
                            row = rows[which - 1]
                            if row.get("status") not in ("pending", "running"):
                                print("该素材尚未注册或已经结束。")
                                continue
                            cancel_command(SimpleNamespace(out_root=record["spec"]["output_root"],
                                           batch=None, task=[row["id"]]))
                        print("已请求取消。")
        except Back:
            return
        except (OSError, ValueError, RuntimeError) as exc:
            print("任务操作失败", exc)


def recovery_output(old_output, timing, snapshot):
    from state import digest_data
    old = Path(old_output)
    suffix = digest_data({"timing": timing, "snapshot": snapshot})[:8]
    return str(old.with_name(old.name + "-v431-" + suffix))


def recover_from_output(cfg):
    from asr_recovery import is_baseline_output
    old_output = path_input(ask("旧任务输出目录"))
    if not is_baseline_output(old_output):
        raise ValueError("该目录不是可识别的 V4.3 失败输出")
    work = old_output / "_中间文件"
    state = json.loads((work / "job_state.json").read_text(encoding="utf-8"))["identity"]
    opts = json.loads((work / "options.json").read_text(encoding="utf-8"))
    media = probe_media(path_input(ask("原始素材绝对路径")))
    snapshot = choose_models(cfg)
    timing = asr_policy()
    options = {k: opts[k] for k in ("chapter_mode", "target", "timestamps_only", "descriptions",
                                    "no_descriptions", "no_titles") if k in opts}
    options["no_subtitles"] = not opts.get("subtitles", True)
    import config as app_config
    processing = {k: app_config._cfg[k] for k in
                  ("correction_mode", "correction_output", "correction_domain", "correction_batch_size",
                   "correction_batch_strategy", "correction_batch_measure")}
    stage = state.get("stages", {}).get("3", {})
    for key, field in (("mode", "correction_mode"), ("output", "correction_output"),
                       ("domain", "correction_domain"), ("batch_size", "correction_batch_size"),
                       ("batch_strategy", "correction_batch_strategy"),
                       ("batch_measure", "correction_batch_measure")):
        if key in stage:
            processing[field] = stage[key]
    processing.update(asr_timing_policy=timing, asr_allow_chunk_fallback=False, asr_save_raw=False)
    source = media["path"]
    spec = cli_tasks.TaskSpec("single", [source], str(old_output.parent), snapshot, options, processing,
                              {source: str(old_output)})
    output = recovery_output(old_output, timing, snapshot)
    print("新输出目录", output, "，旧目录保持不变。")
    prepare_and_launch(spec, [media], cfg, [output], retry=True)


def resume_history(cfg, run_id=None):
    try:
        if run_id:
            record = cli_tasks.load_run(run_id)
            if record["status"] not in ("failed", "cancelled", "interrupted"):
                raise ValueError("该任务当前不能恢复：" + STATUS.get(record["status"], record["status"]))
        else:
            record = select_run(retry_only=True)
        rows = cli_tasks.task_states(record)
        eligible = [i for i, r in enumerate(rows)
                    if r.get("status") in ("failed", "cancelled", "running", "pending", None)]
        if not eligible:
            print("没有需要恢复的素材。")
            return
        print("可恢复素材")
        for n, i in enumerate(eligible, 1):
            print(n, Path(rows[i]["source"]).name, STATUS.get(rows[i].get("status"), "等待"))
        while True:
            value = ask("输入编号，a 恢复全部，0 返回", "a", back=False)
            if value == "0":
                return
            try:
                chosen = eligible if value == "a" else [eligible[n] for n in numbers(value, len(eligible))]
                break
            except (ValueError, TypeError):
                print("编号无效。")
        old = cli_tasks.TaskSpec.from_document(record["spec"])
        snapshot = client_for(cfg).validate(snapshot=old.snapshot)
        sources = [rows[i]["source"] for i in chosen]
        timing = old.processing.get("asr_timing_policy", "compatible")
        if timing not in ("strict", "compatible", "estimate"):
            raise ValueError("任务记录中的 ASR 时间戳策略无效")
        processing = dict(old.processing, asr_timing_policy=timing, asr_allow_chunk_fallback=False)
        from asr_recovery import is_baseline_output
        reuse, outputs = {}, []
        for i in chosen:
            prior = record["outputs"][i]
            if is_baseline_output(prior) or timing != old.processing.get("asr_timing_policy", "compatible"):
                reuse[rows[i]["source"]] = prior
                outputs.append(recovery_output(prior, timing, snapshot))
            else:
                outputs.append(prior)
        if reuse:
            print("将校验旧分段并写入新的输出目录，保留原结果。")
        spec = replace(old, mode="single" if len(sources) == 1 else "batch", sources=sources,
                       snapshot=snapshot, processing=processing, reuse_sources=reuse)
        media = [probe_media(p) for p in sources]
        prepare_and_launch(spec, media, cfg, outputs, retry=True)
    except Back:
        return 0
    return 0


def retry_menu(cfg):
    try:
        if pick(["从任务历史恢复", "从 V4.3 旧输出目录恢复"], 1) == 1:
            recover_from_output(cfg)
            return
        resume_history(cfg)
    except Back:
        return


def interactive_probe(cfg):
    from . import asr_probe
    client = client_for(cfg)
    models = [m for m in client.catalog() if m["role"] == "asr"]
    if not models:
        raise ValueError("管理器没有注册 ASR 模型")
    audio = path_input(ask("音频绝对路径"))
    start = ask("起始秒数", 0)
    duration = ask("测试时长秒数，最多 120", 20)
    variants = []
    while True:
        model = models[pick([f'{m["model_id"]}  {m["revision"]}  ({m["id"]})' for m in models], 1)]
        params = {}
        if model.get("parameters") and not yes("使用该模型的默认参数？", True):
            params = {k: parameter_value(k, v) for k, v in model["parameters"].items()}
        variants += ["--variant", model["id"] + "=" + json.dumps(params, ensure_ascii=False)]
        if not yes("继续添加对比模型或精度？", False):
            break
    args = ["--audio", str(audio), "--start", str(start), "--duration", str(duration), *variants]
    if yes("保存原始响应？内容可能包含隐私", False):
        args.append("--raw-response")
    return asr_probe.run(asr_probe.parser().parse_args(args), cfg)


def interactive():
    cfg = startup_config()
    if cfg is None:
        return 1
    runtime_ready = all(status != "bad" for status, _, _ in local_checks(cfg))
    while True:
        try:
            try:
                client_for(cfg).request("/v1/status", timeout=3)
                manager = "在线"
            except (OSError, ValueError, ManagerClientError):
                manager = "离线"
            active = [r for r in cli_tasks.list_runs() if r["status"] in ("queued", "running")]
            print(f"\nAuto-Slice {VERSION}")
            print("工作目录：", Path.cwd())
            print("Python：", sys.executable)
            print("Model Manager：" + manager + "  " + cfg["manager_url"])
            print("运行环境：" + ("正常" if runtime_ready else "需要检查"))
            count = 0
            for record in active:
                if record["status"] == "queued":
                    count += len(record["spec"]["sources"])
                else:
                    count += sum(r.get("status") not in ("completed", "failed", "cancelled")
                                 for r in cli_tasks.task_states(record))
            print("当前任务：", count)
            print("模型在任务阶段按需加载，不会因启动 CLI 而加载。")
            print("\n1. 新建单视频任务\n2. 新建批量任务\n3. 模型管理与配置预设")
            print("4. 查看任务队列及进度\n5. 查看历史任务和输出结果")
            print("6. 恢复失败或取消的任务（autoslice resume）\n7. 系统环境检查\n8. ASR 独立诊断\n0. 退出")
            choice = input("请选择操作：").strip()
            if choice == "0":
                print("退出 CLI。" + ("后台任务继续运行。" if active else ""))
                return 0
            if choice in ("1", "2"):
                create_task(cfg, "single" if choice == "1" else "batch")
            elif choice == "3":
                model_menu(cfg)
                cfg = read_config()
            elif choice in ("4", "5"):
                run_menu(cfg, history=choice == "5")
            elif choice == "6":
                retry_menu(cfg)
            elif choice == "7":
                doctor(cfg)
            elif choice == "8":
                interactive_probe(cfg)
            else:
                print("请输入菜单中的编号。")
        except Back:
            continue
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print("操作失败", error_text(exc))
        except KeyboardInterrupt:
            print("\n退出 CLI。已启动的后台任务继续运行。")
            return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version="Auto-Slice " + VERSION)
    sub = parser.add_subparsers(dest="action")
    sub.add_parser("start", help="启动交互式工作台")
    resume = sub.add_parser("resume", help="选择并恢复失败、中断或取消的任务")
    resume.add_argument("run_id", nargs="?")
    sub.add_parser("doctor")
    from . import asr_probe
    asr_probe.add_arguments(sub.add_parser("diagnose-asr"))
    p = sub.add_parser("setup")
    p.add_argument("--non-interactive", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--manager-url")
    tokens = p.add_mutually_exclusive_group()
    tokens.add_argument("--token-file")
    tokens.add_argument("--token-stdin", action="store_true")
    p.add_argument("--materials")
    p.add_argument("--output")
    args = parser.parse_args(argv)
    if args.action in (None, "start"):
        return interactive()
    if args.action == "setup":
        return setup(args)
    if args.action == "doctor":
        return doctor()
    if args.action == "diagnose-asr":
        return asr_probe.run(args, read_config())
    if args.action == "resume":
        cfg = startup_config()
        if cfg is None:
            return 1
        return resume_history(cfg, args.run_id)
    parser.error("未知操作")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (EOFError, KeyboardInterrupt):
        print("\n已退出，后台任务继续运行。")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print("Auto-Slice CLI", error_text(exc), file=sys.stderr)
        raise SystemExit(1)
