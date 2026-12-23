"""步骤：按章节切视频，输出 视频 + SRT字幕 + 导读txt + 复核报告。
用法: python step5_export.py <视频> <工作目录> <输出目录>
切视频用重新编码(精确到帧)，不用流拷贝(流拷贝只能切在关键帧，会不准)。
"""
import json, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path
from metrics import record
from subtitles import split_ranges, subtitle_cues

NL = "\n"
SRT_CHARS = 12   # 字幕每行字数（竖屏成片直接用这份字幕，手机屏上一行放得下）
TAIL = 0.2   # 章末多留一点，避免吞掉最后一个字的尾音(不会越过下一章起点)


def tm(s):
    return f"{int(s // 60):02d}:{int(s % 60):02d}"


def srt_time(t):
    ms = round(max(t, 0) * 1000)
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def split_text(text, limit=18):
    return [text[a:b] for a, b in split_ranges(text, limit)]


def make_srt(sents, t0, end=None):
    end = end if end is not None else max((s["end"] for s in sents), default=t0)
    cues = subtitle_cues(sents, t0, end, SRT_CHARS)
    return NL.join(f"{i}{NL}{srt_time(a/1000)} --> {srt_time(b/1000)}{NL}{text}{NL}"
                   for i, (a, b, text) in enumerate(cues, 1))


def safe(name):
    return re.sub(r'[\\/:*?"<>|\s]+', "_", name).strip("_")[:30]


def encode(src, start, dur, out):
    """用 CPU(libx264) 编码：实测显卡编码不更快，文件还大 2.6 倍。"""
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{dur:.3f}",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)]
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def chapter_bounds(chapters, n):
    c = chapters[n]
    end = c["end"] + TAIL
    if n + 1 < len(chapters):
        end = min(end, chapters[n + 1]["start"])
    return end - c["start"]


def main(video, work, outdir):
    """先把所有章节的 字幕 / 标题 / 导读 / 复核报告 写出来(很快)，再去切视频(慢)。
    这样人工可以在视频还在切的时候，先去改字幕和标题。"""
    work, outdir = Path(work), Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    ch = json.loads((work / "chapters.json").read_text(encoding="utf-8"))
    options_path = work / "options.json"
    options = json.loads(options_path.read_text(encoding="utf-8")) if options_path.exists() else {}
    chapters, notes = ch["chapters"], ch["refine_notes"]
    S = [json.loads(l) for l in (work / "body_fixed.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    rep = ["# 切片复核报告", "", f"源视频：{Path(video).name}", f"章节数：{len(chapters)}", ""]
    stems = []
    text_started = time.monotonic()
    # ---- 第一阶段：文字稿 ----
    for n, c in enumerate(chapters):
        dur = chapter_bounds(chapters, n)
        stem = f"{c['idx']:02d}_{safe(c['title'])}"
        stems.append(stem)
        cdir = outdir / stem          # 每章一个文件夹，方便整个拿去做竖屏成片或交给别人
        cdir.mkdir(exist_ok=True)
        if ch.get("cuts") is not None:
            from strict_chapters import chapter_sentences
            seg = chapter_sentences(S, ch["cuts"], c["start"], c["end"])
        else:
            seg = [s for s in S if c["start_id"] <= s["id"] <= c["end_id"]]
        # 字幕和标题是给人工复核修改的：已存在(可能被人改过)就不覆盖
        if options.get("subtitles", True) and not (cdir / f"{stem}.srt").exists():
            (cdir / f"{stem}.srt").write_text(make_srt(seg, c["start"], c["end"]), encoding="utf-8")
        if not options.get("no_titles") and not (cdir / f"{stem}_标题.txt").exists():
            from titles import make_title
            source = dict(c, summary=c.get("title_source") or c["summary"])
            (cdir / f"{stem}_标题.txt").write_text(make_title(source) + NL, encoding="utf-8")
        summary_file = cdir / f"{stem}_导读.txt"
        if not options.get("no_descriptions") and not summary_file.exists():
            summary_file.write_text(f"{c['title']}{NL}{NL}{c['summary']}{NL}{NL}原视频时间：{tm(c['start'])} - {tm(c['end'])}{NL}", encoding="utf-8")
        rep += [f"## 第{c['idx']}章 {c['title']}", f"- 原视频时间：{tm(c['start'])} – {tm(c['end'])}（{dur / 60:.1f} 分钟）",
                f"- 文件夹：{stem}"]
        if not options.get("no_descriptions"):
            rep.append(f"- 导读：{c['summary']}")
        rep.append("")
    rep += ["## 切点复核（切点依据：模型判断话题切换 + 真实停顿时长校验）", ""]
    # 只列实际成为章节起点的切点（被合并掉的候选切点不列）
    for c in chapters[1:]:
        nt = next((x for x in notes if x.get("time") == c["start"]), None) if ch.get("cuts") is not None else next((x for x in notes if x["refined"] == c["start_id"]), None)
        if nt is None:
            rep.append(f"- 切点 {tm(c['start'])}（句{c['start_id']}）[无切点记录，请人工确认]")
            continue
        flag = "⚠ 低置信度，请人工确认" if "低置信度" in nt["reason"] else "OK"
        rep.append(f"- 切点 {tm(c['start'])}（句{c['start_id']}，前停顿 {nt.get('pause')} 秒）[{flag}]")
    rep += ["", "## 字幕说明", "字幕来自语音识别，经程序自动纠错（改动见 work/corrections.txt）。专业术语仍可能有错字，上线前请抽查。", ""]
    (outdir / "复核报告.md").write_text(NL.join(rep), encoding="utf-8")
    record("subtitle_export", chapters=len(chapters), elapsed_seconds=time.monotonic()-text_started)
    print(f"文字文件已完成：{len(chapters)} 章，视频导出中。", flush=True)

    # ---- 第二阶段：切视频(慢) ----
    src = Path(video)
    for n, c in enumerate(chapters):
        stem, dur = stems[n], chapter_bounds(chapters, n)
        mp4 = outdir / stem / f"{stem}.mp4"
        if mp4.exists() and mp4.stat().st_size > 0:        # 已经切好的(比如上次中断前)不再重切
            print(f"视频进度 {n + 1}/{len(chapters)}：{mp4.name} 已存在，跳过", flush=True)
            continue
        fd, tmp_name = tempfile.mkstemp(prefix=".encode-", suffix=".mp4", dir=mp4.parent)
        os.close(fd)
        tmp_out = Path(tmp_name)
        started = time.monotonic()
        try:
            r = encode(src, c["start"], dur, tmp_out)
            if r.returncode != 0:
                record("video_encode", chapter=c["idx"], status="failed", elapsed_seconds=time.monotonic()-started)
                raise RuntimeError("FFmpeg failed: " + r.stderr[-300:])
            os.replace(tmp_out, mp4)
            record("video_encode", chapter=c["idx"], status="ok", elapsed_seconds=time.monotonic()-started,
                   duration_seconds=dur, bytes=mp4.stat().st_size)
        finally:
            tmp_out.unlink(missing_ok=True)
        print(f"视频进度 {n + 1}/{len(chapters)}：完成 {mp4.name} ({dur / 60:.1f} 分钟)", flush=True)
    print("全部完成 ->", outdir)


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1].endswith(".json"):   # 任务文件(UTF-8)，避开终端传中文路径的乱码问题
        j = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        main(j["video"], j["work"], j["out"])
    else:
        main(*sys.argv[1:4])
