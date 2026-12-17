"""Correct ASR terminology with the original prompts and conservative edit rules."""
import difflib
import json
import sys
from pathlib import Path

from flashrt_client import ResponseError
from llm import chat, fit_text, fits
from state import write_json, write_text

SYS = "你是医学会议字幕校对员，只纠正语音识别造成的错字，不改写、不润色、不增删内容。"
NL = "\n"

def safe_edit(old, new):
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
    body = [json.loads(l) for l in (work / "body.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    gpath = work / "glossary.json"
    if gpath.exists():
        g = json.loads(gpath.read_text(encoding="utf-8"))
    else:
        def glossary_prompt(sample):
            return f"""下面是一段医学学术演讲的语音识别结果，其中专业术语常被识别错。
请判断演讲主题，并列出演讲中可能出现的、写法正确的专业术语（疾病名、检查手段、研究对象、解剖结构、机构等），最多40个。
识别文本：{NL}{sample}{NL}
只输出JSON：{{"topic":"...","terms":["..."]}}"""
        sample = fit_text("".join(s["text"] for s in body)[:5000], glossary_prompt, SYS)
        g = chat(glossary_prompt(sample), SYS)
        validate_glossary(g)
        write_json(gpath, g)
    validate_glossary(g)
    terms, topic = g["terms"], g["topic"]
    print("主题:", topic, flush=True)
    fixes = json.loads((Path(__file__).parent / "term_fixes.json").read_text(encoding="utf-8"))
    prepared = []
    for original in body:
        s = dict(original, raw0=original["text"])
        for wrong, right in fixes.items():
            s["text"] = s["text"].replace(wrong, right)
        prepared.append(s)
    checkpoint = work / "correction_checkpoint.jsonl"
    out, log = [], []
    if checkpoint.exists():
        lines = checkpoint.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            try:
                s = json.loads(line)
            except ValueError:
                if i == len(lines) - 1:
                    break
                raise ValueError("Corrupt correction checkpoint")
            if i >= len(prepared) or s.get("id") != prepared[i]["id"] or s.get("raw") != prepared[i]["raw0"]:
                raise ValueError("Correction checkpoint does not match input")
            out.append(s)
        write_text(checkpoint, "".join(json.dumps(s, ensure_ascii=False) + NL for s in out))

    def fix_one(s, prev):
        def prompt(context, selected_terms):
            return f"""主题：{topic}
参考术语表（遇到发音相近的错字，改成这里的写法）：{'、'.join(selected_terms)}
上文（仅供参考，不要输出）：{context}

请纠正下面这句话里的语音识别错字。这是语音识别结果，常把专业词识别成发音相近但不通顺的词（例如把“帕金生病”识别错、把“核磁”类词识别错）。请逐词检查：凡是读音与术语表中某个词相近、而当前写法在医学上不成立或语义不通的，改成术语表里的写法；术语表没有的专业词，若明显写错也请纠正。
要求：1.没有明显错误就原样输出；2.不要改变句子意思、不要增删句子，不要润色，不要补全被截断的句子；3.标点可保持原样。
输入（编号<TAB>文本）：
{s['id']}\t{s['text']}

只输出JSON：{{"fixed":[{{"id":编号,"text":"纠正后的整句"}}]}}"""
        selected = list(terms)
        while selected and not fits(prompt("", selected), SYS):
            selected.pop()
        context = fit_text(prev, lambda p: prompt(p, selected), SYS)
        r = chat(prompt(context, selected), SYS)
        fixed = r.get("fixed")
        if (not isinstance(fixed, list) or len(fixed) != 1 or not isinstance(fixed[0], dict)
                or fixed[0].get("id") != s["id"] or not isinstance(fixed[0].get("text"), str)
                or not fixed[0]["text"].strip()):
            raise ResponseError("Invalid correction response")
        return fixed[0]["text"]

    with checkpoint.open("a", encoding="utf-8") as f:
        for s in prepared[len(out):]:
            prev = "".join(x["text"] for x in out[-2:])
            new = s["text"] if len(s["text"].strip("。，！？、 ")) <= 3 else fix_one(s, prev)
            ratio = difflib.SequenceMatcher(None, s["text"], new).ratio()
            ok = ratio >= 0.7 and abs(len(new) - len(s["text"])) <= max(6, 0.15 * len(s["text"])) and safe_edit(s["text"], new)
            row = dict(s, raw=s["raw0"], text=new if ok else s["text"])
            out.append(row)
            f.write(json.dumps(row, ensure_ascii=False) + NL)
            f.flush()
            print(f"纠错进度 {len(out)}/{len(prepared)}", flush=True)
    for s in out:
        if s["text"] != s["raw0"]:
            log.append(f"[{s['id']}] {s['raw0']}{NL}    -> {s['text']}")
    write_text(work / "body_fixed.jsonl", NL.join(json.dumps(x, ensure_ascii=False) for x in out))
    write_text(work / "corrections.txt", NL.join(log))
    print(f"改动 {len(log)} 处", flush=True)

def validate_glossary(g):
    if (not isinstance(g, dict) or not isinstance(g.get("topic"), str) or not isinstance(g.get("terms"), list)
            or any(not isinstance(t, str) for t in g["terms"])):
        raise ResponseError("Invalid glossary response")

if __name__ == "__main__":
    main(sys.argv[1])
