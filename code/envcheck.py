"""环境检查 + 自动启动 Ollama。命令行直接运行：python envcheck.py
"""
import json, os, shutil, subprocess, sys, time, urllib.request
from pathlib import Path
import config
from util import IS_WIN

NOWIN = 0x08000000 if os.name == "nt" else 0     # 不弹黑窗口


def _run(cmd, timeout=15):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, creationflags=NOWIN)
    except Exception as e:
        return None


def ollama_tags():
    try:
        return json.loads(urllib.request.urlopen(config.OLLAMA_URL + "/api/tags", timeout=3).read()).get("models", [])
    except Exception:
        return None


def ensure_ollama(log=print):
    """Ollama 没开就自动启动，并自动找到放模型的目录。返回已有模型名列表，失败返回 None。"""
    have = ollama_tags()
    need = {config.LLM_MODEL, config.EMB_MODEL}
    if have is not None and need <= {m["name"] for m in have}:
        return [m["name"] for m in have]
    exe = config.ollama_exe()
    if exe is None:
        log("找不到 Ollama 程序（请先安装 Ollama）。")
        return None
    cands = config.ollama_models_candidates() or [None]
    for md in cands:
        if have is not None:        # 已在运行但模型不全：只能换目录重启，先关掉我们能关的
            if os.name == "nt":
                _run(["taskkill", "/IM", "ollama.exe", "/F"]); _run(["taskkill", "/IM", "ollama app.exe", "/F"])
            else:
                _run(["pkill", "-x", "ollama"])
            time.sleep(2)
        env = dict(os.environ)
        if md:
            env["OLLAMA_MODELS"] = md
        log(f"正在启动 Ollama（模型目录：{md or '默认'}）……")
        subprocess.Popen([str(exe), "serve"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=NOWIN)
        for _ in range(30):
            time.sleep(1)
            have = ollama_tags()
            if have is not None:
                break
        if have is not None and need <= {m["name"] for m in have}:
            return [m["name"] for m in have]
    return [m["name"] for m in have] if have is not None else None


def gpu_info():
    r = _run(["nvidia-smi", "--query-gpu=name,memory.total,memory.used", "--format=csv,noheader,nounits"])
    if not r or r.returncode != 0 or not r.stdout.strip():
        return None
    name, total, used = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
    return name, int(total), int(used)


def ram_mb():
    if os.name != "nt":
        info = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, v = line.partition(":")
            info[k] = int(v.split()[0]) // 1024 if v.split() else 0
        return info.get("MemTotal", 0), info.get("MemAvailable", info.get("MemFree", 0))
    import ctypes

    class MS(ctypes.Structure):
        _fields_ = [("l", ctypes.c_ulong), ("load", ctypes.c_ulong), ("tp", ctypes.c_ulonglong), ("ap", ctypes.c_ulonglong),
                    ("tpf", ctypes.c_ulonglong), ("apf", ctypes.c_ulonglong), ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong), ("ae", ctypes.c_ulonglong)]
    m = MS(); m.l = ctypes.sizeof(MS)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return int(m.tp / 1048576), int(m.ap / 1048576)


def check_all(try_start_ollama=False):
    """返回 [(状态, 项目, 说明)]，状态：ok / warn / bad。"""
    res = []
    g = gpu_info()
    cpu_asr = config._cfg["asr_device"] == "cpu"
    if g is None and (cpu_asr or not IS_WIN):
        res.append(("warn", "显卡", "没检测到 NVIDIA 显卡，语音转写会用 CPU（比显卡慢很多，一小时视频的耗时请以实测为准）。"))
    elif g is None:
        res.append(("bad", "显卡", "没检测到 NVIDIA 显卡。语音转写需要 NVIDIA 显卡（显存约 7GB 以上），这台电脑跑不了。"))
    elif g[1] < 7500:
        res.append(("bad", "显卡", f"{g[0]}，显存 {g[1] // 1024:.0f}GB，不够（至少需要约 8GB）。"))
    else:
        res.append(("ok", "显卡", f"{g[0]}，显存 {g[1] / 1024:.0f}GB"))
        if g[2] > 1500:
            res.append(("warn", "显存占用", f"现在已被占用 {g[2] / 1024:.1f}GB，建议先关闭浏览器、游戏、其他 AI 软件。"))
    tot, avail = ram_mb()
    res.append(("ok" if avail >= 3000 else "warn", "内存", f"总共 {tot / 1024:.0f}GB，当前空闲 {avail / 1024:.1f}GB" +
                ("" if avail >= 3000 else "（偏少，建议关闭不用的程序）")))
    ap, am = config.asr_python(), config.asr_model_dir()
    res.append(("ok" if ap else "bad", "转写运行环境", str(ap) if ap else "找不到装有 Qwen3-ASR 的 Python 环境（runtime 目录缺失）"))
    res.append(("ok" if am else "bad", "转写模型", str(am) if am else "找不到 Qwen3-ASR-1.7B 模型文件"))
    ok_ff = all(shutil.which(x) for x in ("ffmpeg", "ffprobe"))
    res.append(("ok" if ok_ff else "bad", "ffmpeg", "已安装" if ok_ff else "没找到 ffmpeg / ffprobe，需要安装并加入 PATH"))
    exe = config.ollama_exe()
    if exe is None:
        res.append(("bad", "Ollama", "没安装 Ollama"))
    else:
        tags = ollama_tags()
        if tags is None and try_start_ollama:
            tags = [{"name": n} for n in (ensure_ollama(lambda *_: None) or [])] or None
        if tags is None:
            res.append(("warn", "Ollama", f"已安装（{exe}），但没在运行；开始处理时会自动启动。"))
        else:
            names = {m["name"] for m in tags}
            miss = [x for x in (config.LLM_MODEL, config.EMB_MODEL) if x not in names]
            res.append(("ok" if not miss else "bad", "分章模型", "齐全" if not miss else "缺少：" + "、".join(miss)))
    try:
        free = shutil.disk_usage(Path.home().anchor or "C:\\").free / 1e9
        res.append(("ok" if free > 30 else "warn", "磁盘空间", f"当前盘空闲 {free:.0f}GB（一小时视频约需 10GB 以上输出空间）"))
    except Exception:
        pass
    return res


def main():
    mark = {"ok": "[通过]", "warn": "[注意]", "bad": "[失败]"}
    rs = check_all(try_start_ollama=True)
    for st, name, msg in rs:
        print(f"{mark[st]} {name}：{msg}")
    bad = [r for r in rs if r[0] == "bad"]
    print("\n" + ("环境正常，可以使用。" if not bad else f"有 {len(bad)} 项没通过，需要先解决。"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
