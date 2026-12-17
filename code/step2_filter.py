"""步骤2：整理句子表。
规则：整场视频都要按章节切开，不剔除任何内容（开场白、串场、提问、宣传片、等待画面都是正常内容）。
本步骤不做任何“噪声/重复”剔除，只是把转写出的全部句子原样交给后面的分章。
"""
import json, sys
from pathlib import Path
from state import write_text


def main(work):
    work = Path(work)
    S = [json.loads(l) for l in (work / "sentences.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    body = [dict(s, noise="", gap_before=False) for s in S]
    write_text(work / "body.jsonl", "\n".join(json.dumps(x, ensure_ascii=False) for x in body))
    print(f"共 {len(body)} 句，全部保留，不做任何剔除。")


if __name__ == "__main__":
    main(sys.argv[1])
