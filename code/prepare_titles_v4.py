"""Generate V3 short titles before FFmpeg export while the LLM is available."""
import json
import sys
from pathlib import Path

import envcheck
from state import write_text
from step5_export import safe
from titles import make_title


def main(work, out):
    work, out = Path(work), Path(out)
    options = json.loads((work / "options.json").read_text(encoding="utf-8"))
    if options.get("timestamps_only"):
        return
    chapters = json.loads((work / "chapters.json").read_text(encoding="utf-8"))["chapters"]
    missing = []
    for chapter in chapters:
        stem = f"{chapter['idx']:02d}_{safe(chapter['title'])}"
        path = out / stem / (stem + "_标题.txt")
        if not path.exists():
            missing.append((chapter, path))
    if missing:
        status, _, message = envcheck.check_model("llm")
        if status == "bad":
            raise RuntimeError(message)
    for chapter, path in missing:
        write_text(path, make_title(chapter) + "\n")
        print("标题完成", chapter["idx"], flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:3])
