"""智能切片 —— 双击打开的小窗口。选视频 -> 开始 -> 等待 -> 自动打开成品文件夹。"""
import json, os, queue, re, subprocess, sys, threading, time
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

HERE = Path(__file__).resolve().parent
NOWIN = 0x08000000 if os.name == "nt" else 0


def console_python():
    """窗口是用 pythonw(无控制台)启动的；子进程要用 python.exe 并隐藏控制台，
    这样它启动的 ffmpeg/Python 等孙进程共用这个隐藏的控制台，不会各自弹出黑色终端窗口。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and (exe.parent / "python.exe").exists():
        return str(exe.parent / "python.exe")
    return str(exe)
VIDEO_EXT = [("视频文件", "*.mp4 *.mov *.mkv *.avi *.flv *.wmv *.m4v"), ("所有文件", "*.*")]


LEN_CHOICES = [("2～3 分钟左右（短视频用）", [120, 210]), ("按话题自然分（1.5～10 分钟）", None)]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("智能切片")
        self.geometry("820x640")
        self.minsize(700, 520)
        self.q = queue.Queue()
        self.proc = None
        self.worker = None
        self.stop_flag = False
        self.jobs = []            # [{"video": Path, "status": str}]
        self.out_root = None      # None = 输出到视频所在文件夹
        self._build()
        self.after(100, self._pump)

    # ---------- 界面 ----------
    def _build(self):
        pad = {"padx": 10, "pady": 4}
        top = ttk.Frame(self); top.pack(fill="x", **pad)
        ttk.Button(top, text="添加视频…", command=self.add).pack(side="left")
        ttk.Button(top, text="移除选中", command=self.remove).pack(side="left", padx=6)
        ttk.Button(top, text="环境检查", command=self.check_env).pack(side="right")
        ttk.Button(top, text="竖屏成片…", command=lambda: VerticalWin(self)).pack(side="right", padx=6)

        self.lb = tk.Listbox(self, height=7, activestyle="none", selectmode="extended")
        self.lb.pack(fill="x", **pad)

        o = ttk.Frame(self); o.pack(fill="x", **pad)
        ttk.Label(o, text="成品保存到：").pack(side="left")
        self.out_var = tk.StringVar(value="每个视频所在的文件夹（自动新建“输出_视频名”）")
        ttk.Label(o, textvariable=self.out_var, foreground="#555").pack(side="left", padx=4)
        ttk.Button(o, text="更改…", command=self.pick_out).pack(side="right")

        lf = ttk.Frame(self); lf.pack(fill="x", **pad)
        ttk.Label(lf, text="每段视频长度：").pack(side="left")
        self.len_var = tk.StringVar(value=LEN_CHOICES[0][0])
        ttk.Combobox(lf, textvariable=self.len_var, values=[c[0] for c in LEN_CHOICES], state="readonly", width=34).pack(side="left", padx=4)

        b = ttk.Frame(self); b.pack(fill="x", **pad)
        self.btn_start = ttk.Button(b, text="开始切片", command=self.start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(b, text="停止", command=self.stop, state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        ttk.Button(b, text="打开成品文件夹", command=self.open_out).pack(side="right")

        self.status = tk.StringVar(value="请先添加视频。一小时的视频大约需要 10~15 分钟，处理期间请不要关闭窗口。")
        ttk.Label(self, textvariable=self.status, wraplength=780).pack(fill="x", **pad)
        self.bar = ttk.Progressbar(self, maximum=100)
        self.bar.pack(fill="x", **pad)

        f = ttk.Frame(self); f.pack(fill="both", expand=True, **pad)
        self.log = tk.Text(f, height=12, wrap="word", state="disabled", font=("Microsoft YaHei UI", 9))
        sb = ttk.Scrollbar(f, command=self.log.yview); self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True); sb.pack(side="right", fill="y")

    def say(self, text):
        self.log.configure(state="normal"); self.log.insert("end", text.rstrip() + "\n")
        self.log.see("end"); self.log.configure(state="disabled")

    def refresh_list(self):
        self.lb.delete(0, "end")
        for j in self.jobs:
            self.lb.insert("end", f"[{j['status']}]  {j['video']}")

    # ---------- 操作 ----------
    def add(self):
        for p in filedialog.askopenfilenames(title="选择视频（可多选）", filetypes=VIDEO_EXT):
            p = Path(p)
            if all(j["video"] != p for j in self.jobs):
                self.jobs.append({"video": p, "status": "等待"})
        self.refresh_list()

    def remove(self):
        if self.worker and self.worker.is_alive():
            return messagebox.showinfo("提示", "正在处理中，请先点“停止”。")
        for i in sorted(self.lb.curselection(), reverse=True):
            del self.jobs[i]
        self.refresh_list()

    def pick_out(self):
        d = filedialog.askdirectory(title="选择成品保存位置")
        if d:
            self.out_root = Path(d); self.out_var.set(str(self.out_root))

    def out_dir(self, video):
        return (self.out_root or video.parent) / f"输出_{video.stem}"

    def open_out(self):
        sel = self.lb.curselection()
        j = self.jobs[sel[0]] if sel else (self.jobs[0] if self.jobs else None)
        if not j:
            return
        d = self.out_dir(j["video"])
        os.startfile(d if d.exists() else d.parent)

    def check_env(self):
        self.status.set("正在检查环境……")
        self.update_idletasks()
        import envcheck
        rs = envcheck.check_all()
        mark = {"ok": "通过", "warn": "注意", "bad": "失败"}
        self.say("—— 环境检查 ——")
        for st, name, msg in rs:
            self.say(f"[{mark[st]}] {name}：{msg}")
        bad = [r for r in rs if r[0] == "bad"]
        self.status.set("环境检查：有 %d 项没通过，详见下方日志。" % len(bad) if bad else "环境检查：全部通过。")
        if bad:
            messagebox.showwarning("环境检查", "有项目没通过：\n\n" + "\n".join(f"· {n}：{m}" for s, n, m in bad))

    def start(self):
        todo = [j for j in self.jobs if j["status"] in ("等待", "失败", "已停止")]
        if not todo:
            return messagebox.showinfo("提示", "请先添加视频。")
        self.stop_flag = False
        self.btn_start.configure(state="disabled"); self.btn_stop.configure(state="normal")
        self.worker = threading.Thread(target=self.run_all, args=(todo,), daemon=True)
        self.worker.start()

    def stop(self):
        self.stop_flag = True
        if self.proc and self.proc.poll() is None:
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True, creationflags=NOWIN)
        self.q.put(("status", "已请求停止。已完成的部分保留，下次点“开始”会从断点继续。"))

    # ---------- 后台线程 ----------
    def run_all(self, todo):
        for n, j in enumerate(todo, 1):
            if self.stop_flag:
                break
            self.q.put(("job", j, "处理中"))
            self.q.put(("progress", 0))
            self.q.put(("status", f"({n}/{len(todo)}) 正在处理：{j['video'].name}"))
            job = Path(os.environ.get("TEMP", ".")) / "smartslice_job.json"
            job.write_text(json.dumps({"video": str(j["video"]), "out": str(self.out_dir(j["video"])),
                                        "target": dict(LEN_CHOICES).get(self.len_var.get())}, ensure_ascii=False), encoding="utf-8")
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            ok = False
            try:
                self.proc = subprocess.Popen([console_python(), str(HERE / "run.py"), str(job)], stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                             env=env, creationflags=NOWIN)
                step = 1
                for line in self.proc.stdout:
                    self.q.put(("log", line))
                    m = re.match(r"=== (\d)/5", line)
                    if m:
                        step = int(m.group(1)); self.q.put(("progress", (step - 1) * 20))
                    m = re.match(r"进度 (\d+)/(\d+)", line)
                    if m and step == 1:
                        self.q.put(("progress", 20 * int(m.group(1)) / max(int(m.group(2)), 1)))
                    m = re.match(r"视频进度 (\d+)/(\d+)", line)
                    if m:
                        self.q.put(("progress", 80 + 20 * int(m.group(1)) / max(int(m.group(2)), 1)))
                        self.q.put(("status", f"文字稿已完成，可以先改字幕和标题。视频还在切：{m.group(1)}/{m.group(2)}（切完才能做竖屏成片）"))
                    if line.startswith("文字稿已完成"):
                        self.q.put(("status", "文字稿已完成，可以先去改字幕和标题（视频还在后台切，切完才能做竖屏成片）。"))
                        self.q.put(("progress", 80))
                        self.q.put(("open", self.out_dir(j["video"])))
                    if line.startswith("全部完成"):
                        ok = True
                self.proc.wait()
            except Exception as e:
                self.q.put(("log", f"程序出错：{e}\n"))
            if self.stop_flag:
                self.q.put(("job", j, "已停止")); break
            self.q.put(("job", j, "完成" if ok else "失败"))
            if ok:
                self.q.put(("progress", 100))
                self.q.put(("open", self.out_dir(j["video"])))
        self.q.put(("done", None))

    def _pump(self):
        try:
            while True:
                k, *a = self.q.get_nowait()
                if k == "log":
                    line = a[0]
                    if not line.startswith(("进度", "Setting `pad_token_id`", "Loading checkpoint")):
                        self.say(line)
                elif k == "status": self.status.set(a[0])
                elif k == "progress": self.bar["value"] = a[0]
                elif k == "job": a[0]["status"] = a[1]; self.refresh_list()
                elif k == "open": os.startfile(a[0])
                elif k == "done":
                    self.btn_start.configure(state="normal"); self.btn_stop.configure(state="disabled")
                    bad = [j for j in self.jobs if j["status"] == "失败"]
                    self.status.set("全部处理完成。请看“复核报告.md”，并按需修改每章文件夹里的“…_标题.txt”和“….srt”字幕，然后点右上角“竖屏成片…”。" if not bad
                                    else f"有 {len(bad)} 个视频处理失败，原因见下方日志（最后一行“错误：…”）。")
        except queue.Empty:
            pass
        self.after(150, self._pump)


class VerticalWin(tk.Toplevel):
    """第二步：选一个切片文件夹(里面有 mp4 + 标题.txt + srt)，可选字体/底图/片尾，生成手机竖屏成片。"""

    def __init__(self, master):
        super().__init__(master)
        self.title("竖屏成片")
        self.geometry("800x800")
        self.q = queue.Queue()
        self.proc = None
        self.vars = {k: tk.StringVar() for k in ("folder", "font", "subfont", "bg", "logo", "tcolor", "scolor", "tsize", "ssize")}
        pad = {"padx": 10, "pady": 4}
        rows = [("folder", "切片文件夹（必选）", "可选“输出_视频名”（处理里面所有章节）或某一章的文件夹", self.pick_folder),
                ("font", "标题字体（可选）", "不选就用默认字体；可选 .ttf / .otf / .ttc 字体文件", self.pick_font),
                ("subfont", "字幕字体（可选）", "不选就用默认字体（黑体）；字幕是屏幕下方一行行的字", self.pick_subfont),
                ("bg", "底图（可选）", "不选就用默认底图（素材文件夹里的背景图）", self.pick_bg),
                ("logo", "片尾视频（可选）", "不选就不加片尾；选了会接在每条成片的最后", self.pick_logo),
                ("tcolor", "标题描边颜色（可选）", "不选就根据底图自动配色；也可点“选择…”挑一个，或直接填 #RRGGBB", lambda: self.pick_color("tcolor")),
                ("scolor", "字幕描边颜色（可选）", "不选就根据底图自动配色（深色描边，保证白字清楚）", lambda: self.pick_color("scolor"))]
        for key, name, tip, cmd in rows:
            f = ttk.Frame(self); f.pack(fill="x", **pad)
            ttk.Label(f, text=name, width=18).pack(side="left")
            ttk.Entry(f, textvariable=self.vars[key]).pack(side="left", fill="x", expand=True, padx=4)
            ttk.Button(f, text="选择…", command=cmd).pack(side="left")
            if key != "folder":
                ttk.Button(f, text="清除", command=lambda k=key: self.vars[k].set("")).pack(side="left", padx=(4, 0))
            ttk.Label(self, text="    " + tip, foreground="#777").pack(anchor="w", padx=10)
        z = ttk.Frame(self); z.pack(fill="x", **pad)
        self.vars["tsize"].set("92"); self.vars["ssize"].set("72")
        ttk.Label(z, text="标题字号").pack(side="left")
        ttk.Entry(z, textvariable=self.vars["tsize"], width=6).pack(side="left", padx=(4, 16))
        ttk.Label(z, text="字幕字号").pack(side="left")
        ttk.Entry(z, textvariable=self.vars["ssize"], width=6).pack(side="left", padx=4)
        ttk.Label(z, text="（数字越大字越大；标题每行约 10 字，字幕每行约 12 字，调太大会超出屏幕）", foreground="#777").pack(side="left", padx=8)
        b = ttk.Frame(self); b.pack(fill="x", **pad)
        self.btn = ttk.Button(b, text="开始生成竖屏成片", command=self.start); self.btn.pack(side="left")
        ttk.Button(b, text="打开成品文件夹", command=self.open_out).pack(side="right")
        self.status = tk.StringVar(value="提示：先确认标题和字幕都改好了再生成。生成速度大约是视频时长的 1/6。")
        ttk.Label(self, textvariable=self.status, wraplength=720).pack(fill="x", **pad)
        f = ttk.Frame(self); f.pack(fill="both", expand=True, **pad)
        self.log = tk.Text(f, height=10, wrap="word", state="disabled", font=("Microsoft YaHei UI", 9))
        self.log.pack(fill="both", expand=True)
        self.after(150, self._pump)

    def _pick(self, key, title, types):
        p = filedialog.askopenfilename(title=title, filetypes=types)
        if p:
            self.vars[key].set(p)

    def pick_folder(self):
        d = filedialog.askdirectory(title="选择“输出_视频名”文件夹，或某一章的文件夹")
        if d:
            self.vars["folder"].set(d)

    def pick_font(self): self._pick("font", "选择标题字体文件", [("字体文件", "*.ttf *.otf *.ttc"), ("所有文件", "*.*")])
    def pick_color(self, key):
        from tkinter import colorchooser
        c = colorchooser.askcolor(title="选择描边颜色")[1]
        if c:
            self.vars[key].set(c.upper())

    def pick_subfont(self): self._pick("subfont", "选择字幕字体文件", [("字体文件", "*.ttf *.otf *.ttc"), ("所有文件", "*.*")])
    def pick_bg(self): self._pick("bg", "选择底图（1080×1920 的图片，中间留空放视频）", [("图片", "*.png *.jpg *.jpeg"), ("所有文件", "*.*")])
    def pick_logo(self): self._pick("logo", "选择片尾视频", [("视频文件", "*.mp4 *.mov"), ("所有文件", "*.*")])

    def say(self, t):
        self.log.configure(state="normal"); self.log.insert("end", t.rstrip() + "\n")
        self.log.see("end"); self.log.configure(state="disabled")

    def open_out(self):
        f = Path(self.vars["folder"].get() or ".")
        os.startfile(f)

    def start(self):
        folder = self.vars["folder"].get().strip()
        if not folder or not Path(folder).is_dir():
            return messagebox.showinfo("提示", "请先选择切片文件夹。")
        cmd = [console_python(), str(HERE / "step6_vertical.py"), folder]
        for flag, key in (("--font", "font"), ("--subfont", "subfont"), ("--bg", "bg"), ("--logo", "logo"), ("--tcolor", "tcolor"), ("--scolor", "scolor"), ("--tsize", "tsize"), ("--ssize", "ssize")):
            if self.vars[key].get().strip():
                cmd += [flag, self.vars[key].get().strip()]
        self.btn.configure(state="disabled")
        self.status.set("正在生成……请不要关闭窗口。")
        threading.Thread(target=self.run, args=(cmd,), daemon=True).start()

    def run(self, cmd):
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        ok = False
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                         errors="replace", env=env, creationflags=NOWIN)
            for line in self.proc.stdout:
                self.q.put(("log", line))
            ok = self.proc.wait() == 0
        except Exception as e:
            self.q.put(("log", f"程序出错：{e}\n"))
        self.q.put(("done", ok))

    def _pump(self):
        try:
            while True:
                k, a = self.q.get_nowait()
                if k == "log": self.say(a)
                else:
                    self.btn.configure(state="normal")
                    self.status.set("全部完成，竖屏成片在每个切片自己的文件夹里（文件名带“_竖屏”）。" if a else "有失败，原因见下方日志。")
                    if a: self.open_out()
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(150, self._pump)


if __name__ == "__main__":
    App().mainloop()
