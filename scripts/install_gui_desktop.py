"""Install the optional per-user desktop entry."""
import os
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
directory = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "applications"
directory.mkdir(parents=True, exist_ok=True)
target = directory / "auto-slice-v4.desktop"
if target.exists():
    raise SystemExit(f"Desktop entry already exists: {target}")


def desktop_arg(value):
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"').replace(chr(96), "\\" + chr(96)).replace("$", "\\$").replace("%", "%%") + '"'


target.write_text(
    "[Desktop Entry]\nType=Application\nName=Auto-Slice 工作台\n"
    "Comment=启动 Auto-Slice 视频切片工作台\n"
    f"Exec=bash {desktop_arg(root / 'bin/launch_gui_linux.sh')}\n"
    f"Icon={root / 'web/assets/mark.svg'}\nTerminal=false\nCategories=AudioVideo;Video;\n",
    encoding="utf-8")
target.chmod(0o755)
print(target)
