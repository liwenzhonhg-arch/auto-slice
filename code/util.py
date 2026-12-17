import os, shutil
from pathlib import Path


def ascii_link(p, tmpdir):
    """部分 ffmpeg 版本打不开带中文的路径：给源文件建一个纯英文名的硬链接(不复制、不占空间)。"""
    p = Path(p)
    if str(p).isascii():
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
