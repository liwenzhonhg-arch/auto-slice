import os, shutil, sys, tempfile
from pathlib import Path

IS_WIN = os.name == "nt"


def tmp_base(ref=None):
    """放临时文件(中文路径硬链接、竖屏合成的工作目录)的根目录。
    Windows：当前盘根目录下的 _ascii_tmp(纯英文路径，ffmpeg 对中文路径不稳)；Linux：系统临时目录下的 smartslice。"""
    if IS_WIN:
        return Path((Path(ref).anchor if ref else "") or "C:\\") / "_ascii_tmp"     # 与源文件同一个盘，硬链接才有效
    d = Path(os.environ.get("SMARTSLICE_TMP") or tempfile.gettempdir()) / "smartslice"
    d.mkdir(parents=True, exist_ok=True)
    return d


def ascii_link(p, tmpdir):
    """部分 ffmpeg 版本打不开带中文的路径：给源文件建一个纯英文名的硬链接(不复制、不占空间)。"""
    p = Path(p)
    if not IS_WIN or str(p).isascii():          # Linux 的 ffmpeg 能直接读中文路径
        return p
    tmpdir = Path(tmpdir)
    tmpdir.mkdir(parents=True, exist_ok=True)
    dst = tmpdir / ("src" + p.suffix)
    if dst.exists():
        dst.unlink()
    try:
        os.link(p, dst)
    except OSError:          # 跨盘等情况，退回复制
        shutil.copy2(p, dst)
    return dst
