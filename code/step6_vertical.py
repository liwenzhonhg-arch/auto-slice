r"""竖屏成片：把一个文件夹里的切片视频做成手机竖屏(1080x1920)：底图 + 视频放中间 + 上方标题 + 下方实时字幕。
版式参照同事做的“广联达-切片1”。

文件夹里每个切片需要同名的文件（切片步骤会自动生成，人工改过的也直接用）：
    NN_xxx.mp4        切片视频
    NN_xxx_标题.txt   标题（可在文件里手动换行，不换行则自动换行）
    NN_xxx.srt        字幕（只改文字，不要动时间）
成品放在各切片自己的文件夹里（NN_xxx_竖屏.mp4）。
可以选“输出_视频名”文件夹（里面每章一个子文件夹，全部处理），也可以只选某一章的文件夹。

用法: python step6_vertical.py <切片文件夹> [--bg 底图] [--font 标题字体文件] [--subfont 字幕字体文件] [--tcolor #RRGGBB 标题描边色] [--scolor #RRGGBB 字幕描边色] [--tsize 标题字号] [--ssize 字幕字号] [--only 文件名1.mp4|文件名2.mp4] [--logo 片尾mp4]
"""
import os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path
import config
from util import tmp_base
from metrics import record

NL = "\n"
W, H = 1080, 1920
BOX_Y, BOX_H = 624, 608  # 视频放置区(底图中间镂空的位置)：宽 1080、高 608，正好放下 16:9
TITLE_CY = 310           # 标题块竖直中心
SUB_CY = 1370            # 字幕竖直中心
TITLE_CHARS = 10         # 标题每行字数
TITLE_SIZE = 92          # 标题字的实际像素大小（1080 宽画面；参照广联达那条，每行约 10 字）
SUB_SIZE = 72            # 字幕字的实际像素大小（参照广联达那条）
DEFAULT_FONT = "Microsoft YaHei" if os.name == "nt" else "Noto Sans CJK SC"
NOWIN = 0x08000000 if sys.platform == "win32" else 0


def make_bg(path):
    """没有给底图时，生成一张深蓝渐变底图。"""
    from PIL import Image
    img = Image.new("RGB", (W, H))
    px = img.load()
    top, mid, bot = (3, 10, 45), (6, 40, 120), (10, 70, 190)
    for y in range(H):
        t = y / (H - 1)
        a, b, u = (top, mid, t / 0.5) if t < 0.5 else (mid, bot, (t - 0.5) / 0.5)
        c = tuple(int(a[i] + (b[i] - a[i]) * u) for i in range(3))
        for x in range(W):
            px[x, y] = c
    img.save(path)


def ass_time(t):
    t = max(t, 0)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def parse_srt(text):
    cues = []
    for blk in re.split(r"\r?\n\s*\r?\n", text.strip()):
        ls = [l for l in blk.splitlines() if l.strip()]
        for i, l in enumerate(ls):
            m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)", l.strip())
            if m:
                g = list(map(int, m.groups()))
                cues.append((g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000, g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000,
                             " ".join(x.strip() for x in ls[i + 1:])))
                break
    return cues


def wrap_title(t, n=TITLE_CHARS):
    """标题自动换行；人工在标题文件里自己换了行的，按人工的换行。"""
    rows = [l.strip() for l in t.strip().splitlines() if l.strip()]
    if len(rows) > 1:
        return r"\N".join(rows)
    t = rows[0] if rows else ""
    k = max(1, -(-len(t) // n))
    per = -(-len(t) // k)
    return r"\N".join(t[i:i + per] for i in range(0, len(t), per))


def esc(t):
    return t.replace("{", "(").replace("}", ")").replace("\\", "")


def parse_hex(t):
    """'#RRGGBB' -> (r,g,b)；格式不对返回 None。"""
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", (t or "").strip())
    return tuple(int(m.group(1)[i:i + 2], 16) for i in (0, 2, 4)) if m else None


def ass_color(rgb, alpha=0):
    r, g, b = rgb
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}"          # ASS 的颜色顺序是 蓝绿红


def auto_colors(bg_png):
    """根据底图自动配色：标题描边取底图上部(标题所在位置)的色相，字幕描边取下部的色相。
    底图偏暗 → 标题描边用较亮的同色系；底图偏亮 → 用深色，保证白字看得清。"""
    import colorsys
    from PIL import Image
    im = Image.open(bg_png).convert("RGB")

    def mean_hsv(box):
        px = list(im.crop(box).resize((24, 8)).getdata())
        r, g, b = (sum(p[i] for p in px) / len(px) / 255 for i in range(3))
        return colorsys.rgb_to_hsv(r, g, b)

    h, sat, val = mean_hsv((0, 150, W, 470))
    if sat < 0.12:                                   # 底图接近灰/黑/白：用中性灰蓝，不硬套色相
        h, sat = 0.6, 0.0
    ts = min(1.0, max(0.55, sat + 0.3)) if sat > 0 else 0.0
    tv = 0.85 if val < 0.6 else 0.3
    title = tuple(round(c * 255) for c in colorsys.hsv_to_rgb(h, ts, tv))
    h2, sat2, _ = mean_hsv((0, 1260, W, 1800))
    if sat2 < 0.12:
        h2, sat2 = h, 0.0
    sub = tuple(round(c * 255) for c in colorsys.hsv_to_rgb(h2, min(1.0, max(0.5, sat2)) if sat2 > 0 else 0.0, 0.2))
    return title, sub


def darker(rgb, k=0.55):
    return tuple(round(c * k) for c in rgb)


def glyph_ratio(path):
    """字号换算：ASS 的“字号”指一行的高度(上伸+下伸)，不同字体里字本身的大小差很多。
    返回 字的像素大小 / ASS字号。用它把“想要的字大小”换成各字体都对得上的 ASS 字号。"""
    try:
        from PIL import ImageFont
        a, d = ImageFont.truetype(str(path), 200).getmetrics()
        return 200 / (a + d)
    except Exception:
        return 0.8


def sys_font(name):
    """找系统字体。Windows 在 C:\\Windows\\Fonts；Linux 在常见字体目录里找同名文件，找不到就返回 None。"""
    if os.name == "nt":
        p = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / name
        return p if p.exists() else None
    for d in LINUX_FONT_DIRS:
        for p in Path(d).rglob(name) if Path(d).exists() else []:
            return p
    return None


LINUX_FONT_DIRS = ["/usr/share/fonts", "/usr/local/share/fonts", str(Path.home() / ".fonts")]
LINUX_CJK_FONTS = ["NotoSansCJK-Bold.ttc", "NotoSansCJK-Regular.ttc", "NotoSansSC-Bold.otf", "NotoSansSC-Regular.otf",
                   "SourceHanSansSC-Bold.otf", "SourceHanSansSC-Regular.otf", "wqy-microhei.ttc", "wqy-zenhei.ttc",
                   "DroidSansFallbackFull.ttf"]


def make_ass(title, cues, total, title_font=None, sub_font=None, title_rgb=(30, 80, 200), sub_rgb=(16, 32, 64),
             title_size=TITLE_SIZE, sub_size=SUB_SIZE, title_ratio=0.8, sub_ratio=0.8):
    # 默认字体用粗体；用户自己选的字体按字体本身的粗细显示，不再额外加粗
    tf, tbold = (title_font, 0) if title_font else (DEFAULT_FONT, -1)
    sf, sbold = (sub_font, 0) if sub_font else (DEFAULT_FONT, -1)
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0", "",
        "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
        f"Style: Title,{tf},{round(title_size / title_ratio)},&H00FFFFFF,&H00FFFFFF,{ass_color(title_rgb)},{ass_color(darker(title_rgb))},{tbold},0,0,0,100,100,2,0,1,6,5,5,40,40,0,1",
        f"Style: Sub,{sf},{round(sub_size / sub_ratio)},&H00FFFFFF,&H00FFFFFF,{ass_color(sub_rgb)},{ass_color(darker(sub_rgb), 0x60)},{sbold},0,0,0,100,100,1,0,1,4,1,5,40,40,0,1",
        "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
        f"Dialogue: 0,{ass_time(0)},{ass_time(total)},Title,,0,0,0,,{{\\pos({W // 2},{TITLE_CY})}}{wrap_title(esc(title), max(4, int(1000 // (title_size + 2))))}",
    ]
    for a, b, p in cues:
        if p.strip() and b > a:
            lines.append(f"Dialogue: 0,{ass_time(a)},{ass_time(min(b, total))},Sub,,0,0,0,,{{\\pos({W // 2},{SUB_CY})}}{wrap_title(esc(p.strip()), max(4, int(1000 // (sub_size + 1))))}")
    return NL.join(lines) + NL


def default_bg():
    """没手动选底图时：config.json 的 background，或 素材 文件夹里的 背景图.*；都没有则用内置渐变。"""
    c = config._cfg.get("background")
    for p in ([c] if c else []) + sorted((config.ROOT / "素材").glob("背景图.*")):
        if p and Path(p).exists():
            return Path(p)
    return None


def default_title_font():
    """没手动选标题字体时：config.json 的 title_font_file，或 素材 文件夹里的 标题字体.ttf/.otf；都没有就用微软雅黑粗体。"""
    c = config._cfg.get("title_font_file")
    for p in ([c] if c else []) + sorted((config.ROOT / "素材").glob("标题字体.*")):
        if p and Path(p).suffix.lower() in (".ttf", ".otf", ".ttc") and Path(p).exists():
            return Path(p)
    return None


def default_sub_font():
    """没手动选字幕字体时：config.json 的 sub_font_file，或 素材\\字幕字体.*，否则用 Windows 自带的黑体(simhei.ttf)。"""
    c = config._cfg.get("sub_font_file")
    if os.name == "nt":
        sysf = [sys_font("simhei.ttf")]
    else:     # Linux：先找仓库自带的 素材\NotoSansSC*，再找系统里装的中文字体
        sysf = sorted((config.ROOT / "素材").glob("NotoSansSC*")) + [sys_font(n) for n in LINUX_CJK_FONTS]
    for p in ([c] if c else []) + sorted((config.ROOT / "素材").glob("字幕字体.*")) + sysf:
        if p and Path(p).suffix.lower() in (".ttf", ".otf", ".ttc") and Path(p).exists():
            return Path(p)
    return None


def font_family(path):
    """字体的“家族名”。字幕渲染按字体表里的 nameID 1(基础家族名)匹配，不是 PIL 给的名字
    （像“阿里巴巴普惠体 115 Black”这种，两者不一样，用错了会悄悄退回默认字体）。读不出来再退回 PIL 的名字。"""
    import struct
    try:
        d = Path(path).read_bytes()
        n = struct.unpack(">H", d[4:6])[0]
        for i in range(n):
            tag, _, off, ln = struct.unpack(">4sIII", d[12 + 16 * i:28 + 16 * i])
            if tag == b"name":
                t = d[off:off + ln]
                cnt, so = struct.unpack(">HH", t[2:6])
                for j in range(cnt):
                    pid, eid, lid, nid, l, o = struct.unpack(">6H", t[6 + 12 * j:18 + 12 * j])
                    if pid == 3 and nid == 1 and l:
                        return t[so + o:so + o + l].decode("utf-16-be")
    except Exception:
        pass
    from PIL import ImageFont
    return ImageFont.truetype(str(path), 20).getname()[0]


def probe(path, entry):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", *entry.split(), "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NOWIN)
    return r.stdout.strip()


def find_items(folder):
    """文件夹本身和它的下一级子文件夹里，凡是有 mp4 的都算切片。返回 [(mp4, 标题文件, 字幕文件)] 以及缺文件的提示。"""
    folder = Path(folder)
    dirs = [folder] + sorted(d for d in folder.iterdir() if d.is_dir() and not d.name.startswith("_"))
    items, missing = [], []
    for d in dirs:
        for mp4 in sorted(d.glob("*.mp4")):
            if mp4.stem.endswith("_竖屏"):
                continue
            tf, sf = mp4.with_name(mp4.stem + "_标题.txt"), mp4.with_suffix(".srt")
            if not tf.exists() and mp4.with_name(mp4.stem + "_导读.txt").exists():
                tf = mp4.with_name(mp4.stem + "_导读.txt")       # 老版本输出没有标题文件：用导读第一行(章节名)当标题
            if tf.exists() and sf.exists():
                items.append((mp4, tf, sf))
            else:
                missing.append(f"{mp4.name}：缺少" + ("标题文件 " if not tf.exists() else "") + ("字幕文件" if not sf.exists() else ""))
    return items, missing


def render(folder, bg=None, font=None, logo=None, only=None, log=print, sub_font=None, title_color=None, sub_color=None, title_size=None, sub_size=None):
    folder = Path(folder)
    items, missing = find_items(folder)
    for m in missing:
        log("跳过 " + m)
    if only:
        items = [it for it in items if it[0].name in only]
    if not items:
        log("错误：这个文件夹里没有可用的切片（需要 .mp4 + 同名 _标题.txt + 同名 .srt）。")
        return 1
    tmpdir = tempfile.TemporaryDirectory(prefix="vertical-", dir=tmp_base(folder))
    tmp = Path(tmpdir.name)
    # 底图
    bg = Path(bg) if bg else default_bg()
    if bg and bg.exists():
        from PIL import Image
        im = Image.open(bg).convert("RGBA").resize((W, H))
        base = Image.new("RGBA", (W, H), (0, 0, 0, 255))
        base.alpha_composite(im)
        base.convert("RGB").save(tmp / "bg.png")
    else:
        make_bg(tmp / "bg.png")
    font = font or default_title_font()
    sub_font = sub_font or default_sub_font()
    tsz, ssz = title_size or TITLE_SIZE, sub_size or SUB_SIZE
    tratio = glyph_ratio(font or (sys_font("msyhbd.ttc") or default_sub_font()))
    sratio = glyph_ratio(sub_font or (sys_font("msyhbd.ttc") or default_sub_font()))
    # 描边颜色：手动指定优先，否则按底图自动配色
    auto_t, auto_s = auto_colors(tmp / "bg.png")
    title_rgb = parse_hex(title_color) or auto_t
    sub_rgb = parse_hex(sub_color) or auto_s
    for flag, val in (("标题描边颜色", title_color), ("字幕描边颜色", sub_color)):
        if val and not parse_hex(val):
            log(f"{flag}“{val}”格式不对（应为 #RRGGBB），改用自动配色。")
    log("描边颜色：标题 #%02X%02X%02X，字幕 #%02X%02X%02X" % (title_rgb + sub_rgb))
    # 标题字体、字幕字体（都是可选；读不出来就用默认字体）
    fam = sfam = None
    for kind, path in (("title", font), ("sub", sub_font)):
        if not path:
            continue
        (tmp / "fonts").mkdir(exist_ok=True)
        shutil.copy2(path, tmp / "fonts" / (kind + Path(path).suffix.lower()))
        try:
            name = font_family(path)
            if kind == "title": fam = name
            else: sfam = name
        except Exception as e:
            log(f"{'标题' if kind == 'title' else '字幕'}字体文件读不出来（{e}），改用默认字体。")
    # 片尾
    use_logo = bool(logo and Path(logo).exists())
    if use_logo:
        shutil.copy2(logo, tmp / "logo.mp4")
        logo_audio = bool(probe(tmp / "logo.mp4", "stream=codec_type -select_streams a"))
        logo_dur = float(probe(tmp / "logo.mp4", "format=duration") or 0)
    else:
        logo_dur = 0.0
    fails = 0
    for n, (mp4, tf, sf) in enumerate(items, 1):
        started = time.monotonic()
        dur = float(probe(mp4, "format=duration") or 0)
        shutil.copy2(mp4, tmp / "in.mp4")
        title = tf.read_text(encoding="utf-8-sig").strip()
        if tf.name.endswith("_导读.txt"):
            title = title.splitlines()[0].strip()
            log(f"{mp4.name}：没有标题文件，暂用章节名作标题。")
        (tmp / "v.ass").write_text(make_ass(title, parse_srt(sf.read_text(encoding="utf-8-sig")), dur, fam, sfam, title_rgb, sub_rgb,
                                                           tsz, ssz, tratio, sratio), encoding="utf-8")
        fd = ":fontsdir=fonts" if (fam or sfam) else ""
        chain = (f"[1:v]fps=30,scale={W}:{BOX_H}:force_original_aspect_ratio=decrease,setsar=1[v];"
                 f"[0:v][v]overlay=(main_w-overlay_w)/2:{BOX_Y}+({BOX_H}-overlay_h)/2:shortest=1[b];[b]ass=v.ass{fd}[main]")
        if use_logo:
            la = "[2:a]" if logo_audio else "[3:a]"
            fg = (chain + ";[1:a]aformat=sample_rates=44100:channel_layouts=stereo[a0];"
                  f"[2:v]fps=30,scale={W}:{H},setsar=1[lv];{la}aformat=sample_rates=44100:channel_layouts=stereo[a1];"
                  "[main][a0][lv][a1]concat=n=2:v=1:a=1[o][oa]")
            extra, amap = ["-i", "logo.mp4"] + ([] if logo_audio else ["-f", "lavfi", "-t", "10", "-i", "anullsrc=r=44100:cl=stereo"]), "[oa]"
        else:
            fg, extra, amap = chain.replace("[main]", "[o]"), [], "1:a:0"
        cmd = (["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", "30", "-i", "bg.png", "-i", "in.mp4"] + extra +
               ["-filter_complex", fg, "-map", "[o]", "-map", amap, "-t", f"{dur + logo_dur:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "res.mp4"])
        r = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NOWIN)
        if r.returncode != 0:
            fails += 1
            record("vertical", status="failed", elapsed_seconds=time.monotonic()-started)
            log(f"失败：{mp4.name}：{r.stderr[-300:]}")
            continue
        dst = mp4.with_name(f"{mp4.stem}_竖屏.mp4")
        dst.unlink(missing_ok=True)
        shutil.move(str(tmp / "res.mp4"), str(dst))
        record("vertical", status="ok", elapsed_seconds=time.monotonic()-started,
               duration_seconds=dur+logo_dur, bytes=dst.stat().st_size)
        log(f"竖屏完成 ({n}/{len(items)}) {dst.name}")
    tmpdir.cleanup()
    log("全部完成，竖屏成片在各切片自己的文件夹里。" if not fails else f"完成，但有 {fails} 个失败。")
    return 1 if fails else 0


if __name__ == "__main__":
    a = sys.argv[1:]
    opt = {k: a[i + 1] for i, k in enumerate(a) if k in ("--bg", "--font", "--subfont", "--logo", "--tcolor", "--scolor", "--tsize", "--ssize", "--only") and i + 1 < len(a)}
    sys.exit(render(a[0], opt.get("--bg"), opt.get("--font"), opt.get("--logo"), only=(opt["--only"].split("|") if opt.get("--only") else None), log=lambda m: print(m, flush=True), sub_font=opt.get("--subfont"), title_color=opt.get("--tcolor"), sub_color=opt.get("--scolor"),
                    title_size=int(opt["--tsize"]) if opt.get("--tsize", "").isdigit() else None,
                    sub_size=int(opt["--ssize"]) if opt.get("--ssize", "").isdigit() else None))
