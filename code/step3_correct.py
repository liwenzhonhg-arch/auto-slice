"""步骤：术语纠错。先让模型从正文推断主题和标准术语表，再逐批纠正语音识别错字。
输出 body_fixed.jsonl（text 为纠正后，raw 为原始）和 corrections.txt（所有改动，供复核）。
"""
import difflib, json, sys
from pathlib import Path
from llm import chat

SYS = "你是医学会议字幕校对员，只纠正语音识别造成的错字，不改写、不润色、不增删内容。"
NL = "\n"


def safe_edit(old, new):
    """只允许“小而像”的改动：替换段与原文至少共享2个字(或两边都不超过2字)；插入不超过2字；删除不超过3字。
    用来挡住模型把别的词改成术语表里无关词的情况(如 磁刺激 -> 磁共振影像)。"""
    sm = difflib.SequenceMatcher(None, old, new)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        a, b = old[i1:i2], new[j1:j2]
        if tag == "insert" and len(b) > 2: return False
        if tag == "delete" and len(a) > 3: return False
        if tag == "replace":
            if max(len(a), len(b)) <= 2: continue
            if len(set(a) & set(b)) < 2: return False
    return True


def main(work):
    work = Path(work)
    B = [json.loads(l) for l in (work / "body.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    gpath = work / "glossary.json"
    if gpath.exists():
        g = json.loads(gpath.read_text(encoding="utf-8"))
    else:
        sample = "".join(s["text"] for s in B)[:5000]
        g = chat(f"""下面是一段医学学术演讲的语音识别结果，其中专业术语常被识别错。
请判断演讲主题，并列出演讲中可能出现的、写法正确的专业术语（疾病名、检查手段、研究对象、解剖结构、机构等），最多40个。
识别文本：{NL}{sample}{NL}
只输出JSON：{{"topic":"...","terms":["..."]}}""", SYS)
        gpath.write_text(json.dumps(g, ensure_ascii=False, indent=1), encoding="utf-8")
    terms, topic = g.get("terms", []), g.get("topic", "")
    print("主题:", topic, flush=True)

    def fix_batch(batch, prev):
        """返回 {id: 新文本}；服务端出错时重试，仍失败则拆小批，最后保留原文。"""
        items = NL.join(f"{s['id']}\t{s['text']}" for s in batch)
        prompt = f"""主题：{topic}
参考术语表（遇到发音相近的错字，改成这里的写法）：{'、'.join(terms)}
上文（仅供参考，不要输出）：{prev}

请纠正下面这句话里的语音识别错字。这是语音识别结果，常把专业词识别成发音相近但不通顺的词（例如把“帕金生病”识别错、把“核磁”类词识别错）。请逐词检查：凡是读音与术语表中某个词相近、而当前写法在医学上不成立或语义不通的，改成术语表里的写法；术语表没有的专业词，若明显写错也请纠正。
要求：1.没有明显错误就原样输出；2.不要改变句子意思、不要增删句子、不要润色、不要补全被截断的句子；3.标点可保持原样。
输入（编号<TAB>文本）：
{items}

只输出JSON：{{"fixed":[{{"id":编号,"text":"纠正后的整句"}}]}}"""
        for _ in range(2):
            try:
                r = chat(prompt, SYS)
                return {int(x["id"]): x["text"] for x in r.get("fixed", []) if "id" in x and "text" in x}
            except Exception as e:
                print("  调用失败，重试:", type(e).__name__, flush=True)
        if len(batch) > 1:
            h = len(batch) // 2
            return {**fix_batch(batch[:h], prev), **fix_batch(batch[h:], prev)}
        print(f"  句{batch[0]['id']} 纠错失败，保留原文", flush=True)
        return {}

    fixes = json.loads((Path(__file__).parent / "term_fixes.json").read_text(encoding="utf-8"))
    for s0 in B:
        s0["raw0"] = s0["text"]
        for wrong, right in fixes.items():
            s0["text"] = s0["text"].replace(wrong, right)
    out, log, BS = [], [], 1
    for i in range(0, len(B), BS):
        batch = B[i:i + BS]
        prev = "".join(s["text"] for s in out[-2:])
        # “啊/嗯”这类3字以内的语气词不需要纠错，也省时间
        fx = {} if all(len(s["text"].strip("。，！？、 ")) <= 3 for s in batch) else fix_batch(batch, prev)
        for s in batch:
            new = fx.get(s["id"], s["text"])
            ratio = difflib.SequenceMatcher(None, s["text"], new).ratio()
            ok = ratio >= 0.7 and abs(len(new) - len(s["text"])) <= max(6, 0.15 * len(s["text"])) and safe_edit(s["text"], new)
            t = new if ok else s["text"]
            if t != s["text"]:
                log.append(f"[{s['id']}] {s['text']}{NL}    -> {t}")
            elif new != s["text"]:
                log.append(f"[{s['id']}] (拒绝过度改动) {s['text']}{NL}    x {new}")
            out.append(dict(s, raw=s["raw0"], text=t))
        print(f"纠错进度 {min(i + BS, len(B))}/{len(B)}", flush=True)
    (work / "body_fixed.jsonl").write_text(NL.join(json.dumps(x, ensure_ascii=False) for x in out), encoding="utf-8")
    (work / "corrections.txt").write_text(NL.join(log), encoding="utf-8")
    print("改动 ", sum(1 for l in log if "->" in l), "处")


if __name__ == "__main__":
    main(sys.argv[1])
