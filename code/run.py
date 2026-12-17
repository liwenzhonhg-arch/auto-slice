"""一键运行：给一个视频，输出按话题切好的章节视频(+字幕+导读+复核报告)。
用法:
    python run.py <视频文件> [输出目录]
    python run.py <任务文件.json>        # 内容 {"video": "...", "out": "..."}，用来避开部分终端传中文路径乱码
输出目录默认为 视频所在目录下的“输出_<视频名>”；中间文件放在 输出目录\\_中间文件。
"""
import json, subprocess, sys, time, urllib.request
from pathlib import Path
import config, envcheck

HERE = Path(__file__).resolve().parent
OLLAMA, LLM_MODEL = config.OLLAMA_URL, config.LLM_MODEL


def die(msg):
    print("错误：" + msg, flush=True)
    sys.exit(1)


def preflight():
    rs = envcheck.check_all()
    for st, name, msg in rs:
        if st == "bad" and name != "分章模型":      # 分章模型等 Ollama 启动后再查
            die(f"{name}：{msg}")
        if st == "warn" and name in ("显存占用", "内存"):
            print(f"提示：{name}：{msg}", flush=True)
    print("正在准备分章模型服务(Ollama)……", flush=True)
    have = envcheck.ensure_ollama(lambda m: print(m, flush=True))
    if have is None:
        die("Ollama 启动失败。请手动打开 Ollama 后重试。")
    miss = [x for x in (config.LLM_MODEL, config.EMB_MODEL) if x not in have]
    if miss:
        die("Ollama 里缺少模型：" + "、".join(miss) + "。请执行：" + " ; ".join(f"ollama pull {m}" for m in miss))


def unload_llm():
    """转写要用约 7GB 显存，先让 Ollama 把模型从显存里卸下来(不是删除，下次用会自动重新加载)。"""
    if config._cfg["asr_device"] == "cpu" or envcheck.gpu_info() is None:
        return              # 识别不用显卡(CPU 模式)：不用腾显存，也省得来回重新加载模型
    for m in (LLM_MODEL, config.EMB_MODEL):
        try:
            req = urllib.request.Request(OLLAMA + "/api/generate", json.dumps({"model": m, "keep_alive": 0}).encode(),
                                         {"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=30).read()
        except Exception:
            pass


def step(name, cmd):
    print(f"\n=== {name} ===", flush=True)
    t = time.time()
    r = subprocess.run(cmd)
    if r.returncode != 0:
        die(f"“{name}”失败（退出码 {r.returncode}）。已完成的部分保留在输出目录的 _中间文件 里，重新运行会从断点继续。")
    print(f"（{name} 用时 {time.time() - t:.0f} 秒）", flush=True)


def main():
    a = sys.argv[1:]
    if not a:
        die(__doc__)
    if a[0].lower().endswith(".json"):
        j = json.loads(Path(a[0]).read_text(encoding="utf-8"))
        video, out = Path(j["video"]), Path(j["out"]) if j.get("out") else None
        target = j.get("target")
    else:
        video, out = Path(a[0]), (Path(a[1]) if len(a) > 1 else None)
        target = None
    if not video.exists():
        die(f"视频不存在：{video}")
    out = out or video.parent / f"输出_{video.stem}"
    work = out / "_中间文件"
    work.mkdir(parents=True, exist_ok=True)
    (work / "options.json").write_text(json.dumps({"target": target}), encoding="utf-8")   # 分章用：每段目标时长(秒)，None=按话题自然分
    preflight()
    py, asr_py, w = sys.executable, str(config.asr_python()), str(work)

    seg_f, sen_f = work / "segments.json", work / "sentences.jsonl"
    done = (seg_f.exists() and sen_f.exists() and
            len([l for l in sen_f.read_text(encoding="utf-8").splitlines() if l.strip()]) == len(json.loads(seg_f.read_text(encoding="utf-8"))))
    if done:
        print("\n=== 1/5 语音转写 ===\n语音转写已完成，跳过。", flush=True)
    else:
        print("\n=== 1/5 语音转写 ===", flush=True)
        unload_llm()
        for attempt in range(1, 4):      # 显存偶尔会爆；转写支持断点续跑，崩了就自动重来(最多3次)
            r = subprocess.run([asr_py, str(HERE / "step1_asr.py"), str(video), w])
            if r.returncode == 0:
                break
            print(f"转写异常退出（第{attempt}次），自动从断点重试……", flush=True)
            unload_llm(); time.sleep(5)
        else:
            die("语音转写连续失败3次，多半是显存不足。请关闭占用显卡的程序（浏览器、游戏、其他AI软件）后重试。")
    step("2/5 整理句子", [py, str(HERE / "step2_filter.py"), w])
    step("3/5 术语纠错", [py, str(HERE / "step3_correct.py"), w])
    step("4/5 分章 + 导读", [py, str(HERE / "step4_chapters.py"), w])
    step("5/5 文字稿 + 切视频", [py, str(HERE / "step5_export.py"), str(video), w, str(out)])
    print(f"\n全部完成。成品在：{out}\n请先看“复核报告.md”，有 ⚠ 的切点需要人工确认。", flush=True)


if __name__ == "__main__":
    main()
