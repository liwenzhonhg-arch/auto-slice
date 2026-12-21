"""Conservative terminology correction with resumable, validated batches."""
import difflib
import json
import re
import sys
from pathlib import Path

import config
from flashrt_client import RequestError, ResponseError
from llm import chat, fit_text, fits, ContextLimitError
from metrics import record
from state import write_json, write_text

DOMAINS = {
    "general": "通用视频、访谈、会议和知识分享",
    "technology": "技术教程、软件开发、人工智能和工程讨论",
    "medical": "医学会议、疾病、检查和研究",
}
SYS = "你是语音识别字幕校对员，只纠正识别错字和专业术语，不改写、不润色、不增删内容。"


def safe_edit(old, new):
    sm = difflib.SequenceMatcher(None, old, new)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        a, b = old[i1:i2], new[j1:j2]
        if tag == "insert" and len(b) > 2:
            return False
        if tag == "delete" and len(a) > 3:
            return False
        if tag == "replace" and max(len(a), len(b)) > 2 and len(set(a) & set(b)) < 2:
            return False
    return True


def normalize_id(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and len(value) <= 20 and re.fullmatch(r"[0-9]+", value):
        return int(value)
    raise ResponseError("Invalid correction ID")


def validate_fixed(result, batch, sparse=False):
    fixed = result.get("fixed")
    if not isinstance(fixed, list) or (not sparse and len(fixed) != len(batch)) or len(fixed) > len(batch):
        raise ResponseError("Correction count does not match input")
    ids, texts = [], []
    for item in fixed:
        if not isinstance(item, dict):
            raise ResponseError("Invalid correction item")
        ids.append(normalize_id(item.get("id")))
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ResponseError("Invalid correction text")
        texts.append(text)
    expected = [s["id"] for s in batch]
    if len(set(ids)) != len(ids) or any(i not in expected for i in ids):
        raise ResponseError("Correction IDs are duplicate or unknown")
    if not sparse and ids != expected:
        raise ResponseError("Correction IDs do not match input order")
    if sparse:
        updates = dict(zip(ids, texts))
        return [updates.get(s["id"], s["text"]) for s in batch]
    return texts


def validate_glossary(g):
    if (not isinstance(g.get("topic"), str) or not g["topic"].strip()
            or not isinstance(g.get("terms"), list)
            or any(not isinstance(t, str) or not t.strip() for t in g["terms"])):
        raise ResponseError("Invalid glossary response")
    return g


def correction_prompt(batch, context, terms, topic):
    rows = "\n".join(f"{s['id']}\t{s['text']}" for s in batch)
    sparse = config._cfg["correction_output"] == "sparse"
    instruction = ("只输出有错误并已修改的句子；没有修改时输出空数组。" if sparse else
                   "没有明显错误就原样输出，保留每个编号及输入顺序，每个编号只输出一次。")
    if config._cfg["correction_mode"] == "fast":
        return f"""领域：{DOMAINS[config._cfg['correction_domain']]}; 主题：{topic}
术语：{'、'.join(terms)}
上文（仅参考）：{context}
请纠正下面语音识别错误。{instruction}不改写、不补全。
输入（编号<TAB>文本）：
{rows}
只输出JSON：{{"fixed":[{{"id":编号,"text":"纠正后的整句"}}]}}"""
    return f"""领域：{DOMAINS[config._cfg['correction_domain']]}
主题：{topic}
参考术语表：{'、'.join(terms)}
上文（仅供参考，不要输出）：{context}

请纠正下面每句话里的语音识别错字。结合上下文和术语表判断发音相近的词。
{instruction}
不改变意思，不润色，不补全截断的句子。
输入（编号<TAB>文本）：
{rows}

只输出JSON：{{"fixed":[{{"id":编号,"text":"纠正后的整句"}}]}}"""


def fix_batch(batch, previous, terms, topic):
    selected = list(terms)
    while selected and not fits(correction_prompt(batch, "", selected, topic), SYS):
        selected.pop()
    make = lambda context: correction_prompt(batch, context, selected, topic)
    context = fit_text(previous[::-1], lambda p: make(p[::-1]), SYS)[::-1]
    return chat(make(context), SYS, validate=lambda r: validate_fixed(r, batch, config._cfg["correction_output"] == "sparse"), operation="correction")


def main(work):
    work = Path(work)
    body = [json.loads(l) for l in (work / "body.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    if not body or config._cfg["correction_mode"] == "off":
        rows = [dict(s, raw=s["text"], raw0=s["text"]) for s in body]
        write_text(work / "body_fixed.jsonl", "\n".join(json.dumps(s, ensure_ascii=False) for s in rows))
        write_text(work / "corrections.txt", "")
        write_json(work / "glossary.json", {"topic": "correction disabled", "terms": []})
        record("correction_skipped", reason="no speech" if not body else "mode off", sentences=len(rows))
        return
    gpath = work / "glossary.json"
    if gpath.exists():
        g = validate_glossary(json.loads(gpath.read_text(encoding="utf-8")))
    else:
        def glossary_prompt(sample):
            return f"""以下是{DOMAINS[config._cfg['correction_domain']]}的语音识别文本。
判断主题并列出可能出现的专业术语和专有名称，保留中英文的正确写法，最多40个。
识别文本：
{sample}
只输出JSON：{{"topic":"...","terms":["..."]}}"""
        sample = fit_text("".join(s["text"] for s in body)[:5000], glossary_prompt, SYS)
        g = chat(glossary_prompt(sample), SYS, validate=validate_glossary, operation="glossary")
        write_json(gpath, g)
    terms = list(dict.fromkeys(config.correction_terms() + g["terms"][:40]))
    fixes = {}
    if config._cfg["correction_domain"] == "medical":
        fixes = json.loads((Path(__file__).parent / "term_fixes.json").read_text(encoding="utf-8"))
    prepared = []
    for original in body:
        s = dict(original, raw0=original["text"])
        for wrong, right in fixes.items():
            s["text"] = s["text"].replace(wrong, right)
        prepared.append(s)

    checkpoint = work / "correction_checkpoint.jsonl"
    out = []
    if checkpoint.exists():
        lines = checkpoint.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            try:
                row = json.loads(line)
            except ValueError:
                if i == len(lines) - 1:
                    break
                raise ValueError("Corrupt correction checkpoint")
            if (i >= len(prepared) or row.get("id") != prepared[i]["id"]
                    or row.get("raw") != prepared[i]["raw0"] or not isinstance(row.get("text"), str)):
                raise ValueError("Correction checkpoint does not match input")
            out.append(row)
        write_text(checkpoint, "".join(json.dumps(s, ensure_ascii=False) + "\n" for s in out))

    def corrected(batch, previous):
        if len(batch) == 1 and len(batch[0]["text"].strip("。，！？、 ")) <= 3:
            return [batch[0]["text"]]
        try:
            return fix_batch(batch, previous, terms, g["topic"])
        except (ResponseError, ContextLimitError, RequestError) as exc:
            if isinstance(exc, RequestError) and exc.status not in (413, 422):
                record("correction_failure", ids=[s["id"] for s in batch], reason=str(exc))
                raise
            if len(batch) == 1:
                record("correction_failure", ids=[batch[0]["id"]], reason=str(exc))
                raise
            record("correction_fallback", ids=[s["id"] for s in batch], reason=str(exc),
                   batch_size=len(batch), next_batch_size=max(1, len(batch) // 2))
            mid = len(batch) // 2
            left = corrected(batch[:mid], previous)
            right = corrected(batch[mid:], "".join(left[-2:]))
            return left + right

    size = config._cfg["correction_batch_size"]
    with checkpoint.open("a", encoding="utf-8") as f:
        while len(out) < len(prepared):
            batch = prepared[len(out):len(out) + size]
            while len(batch) > 1 and not fits(correction_prompt(batch, "", terms, g["topic"]), SYS):
                batch = batch[:max(1, len(batch) // 2)]
            if len(batch) < min(size, len(prepared) - len(out)):
                record("correction_budget", batch_size=len(batch), reason="context budget")
            previous = "".join(x["text"] for x in out[-2:])
            texts = corrected(batch, previous)
            if config._cfg["correction_output"] == "sparse" and all(s["text"] == t for s, t in zip(batch, texts)):
                record("correction_empty", ids=[s["id"] for s in batch], reason="review for missed corrections")
            for s, new in zip(batch, texts):
                old = s["text"]
                ratio = difflib.SequenceMatcher(None, old, new).ratio()
                ok = ratio >= 0.7 and abs(len(new) - len(old)) <= max(6, 0.15 * len(old)) and safe_edit(old, new)
                if not ok:
                    record("correction_rejected", id=s["id"], reason="conservative edit check")
                row = dict(s, raw=s["raw0"], text=new if ok else old)
                out.append(row)
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
                f.flush()
            print(f"纠错进度 {len(out)}/{len(prepared)}", flush=True)
    log = [f"[{s['id']}] {s['raw0']}\n    -> {s['text']}" for s in out if s["text"] != s["raw0"]]
    write_text(work / "body_fixed.jsonl", "\n".join(json.dumps(x, ensure_ascii=False) for x in out))
    write_text(work / "corrections.txt", "\n".join(log))
    print(f"改动 {len(log)} 处", flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
