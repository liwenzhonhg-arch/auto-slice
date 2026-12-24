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
SYS_OPTIMIZED = "你是保守的语音识别字幕校对员，只纠正有依据的错字和专业术语。"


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


def validate_edits(result, batch):
    edits = result.get("edits")
    if not isinstance(edits, list):
        raise ResponseError("Incremental correction requires an edits array")
    by_id = {s["id"]: s["text"] for s in batch}
    locations = {sid: [] for sid in by_id}
    for item in edits:
        if not isinstance(item, dict):
            raise ResponseError("Invalid incremental edit")
        sid = normalize_id(item.get("sentence_id"))
        original, replacement = item.get("original"), item.get("replacement")
        if sid not in by_id or not isinstance(original, str) or not original or not isinstance(replacement, str) or not replacement:
            raise ResponseError("Incremental edit must identify existing text and a nonempty replacement")
        text = by_id[sid]
        first = text.find(original)
        if first < 0 or text.find(original, first + 1) >= 0:
            raise ResponseError("Incremental edit source must match exactly one location")
        if not safe_edit(original, replacement):
            raise ResponseError("Incremental edit is too broad")
        locations[sid].append((first, first + len(original), replacement))

    corrected = []
    for row in batch:
        value = by_id[row["id"]]
        rows = sorted(locations[row["id"]])
        if any(right[0] < left[1] for left, right in zip(rows, rows[1:])):
            raise ResponseError("Incremental edits overlap")
        for start, end, replacement in reversed(rows):
            value = value[:start] + replacement + value[end:]
        corrected.append(value)
    return corrected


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


def incremental_prompt(batch, context, terms, topic):
    rows = "\n".join(f"{s['id']}\t{s['text']}" for s in batch)
    hints = "、".join(terms)
    return f"""主题：{topic}
术语候选：{hints}
前文（仅供判断）：{context}
只修正明确的语音识别错字或术语。按原句编号返回局部替换，不输出整句；不要改写、删句、补充或调整顺序。
每个 original 必须是对应原句中唯一连续出现的原文，replacement 只替换该片段。没有可靠修改时 edits 为空。
输入（编号<TAB>原句）：
{rows}
输出 JSON：{{"edits":[{{"sentence_id":编号,"original":"原文片段","replacement":"修正片段"}}]}}"""


def fix_batch(batch, previous, terms, topic, strategy=None):
    strategy = strategy or config._cfg["correction_mode"]
    incremental = strategy == "optimized"
    make_prompt = incremental_prompt if incremental else correction_prompt
    selected = list(terms)
    system = SYS_OPTIMIZED if incremental else SYS
    fits_prompt = lambda context: make_prompt(batch, context, selected, topic)
    while selected and not fits(fits_prompt(""), system, append_json_instruction=not incremental):
        selected.pop()
    context = fit_text(previous[::-1], lambda p: fits_prompt(p[::-1]), system,
                       append_json_instruction=not incremental)[::-1]
    validate = (lambda result: validate_edits(result, batch) if incremental else
                validate_fixed(result, batch, config._cfg["correction_output"] == "sparse"))
    fixed = chat(fits_prompt(context), system, validate=validate, operation="correction",
                 append_json_instruction=not incremental)
    if incremental:
        record("correction_incremental_batch", sentences=len(batch),
               edited_sentences=sum(a["text"] != b for a, b in zip(batch, fixed)))
    return fixed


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
    optimized = config._cfg["correction_mode"] == "optimized"
    if optimized:
        terms.extend(f"ASR候选：{wrong} 可能是 {right}" for wrong, right in fixes.items())
        terms = list(dict.fromkeys(terms))
    prepared = []
    for original in body:
        s = dict(original, raw0=original["text"])
        if not optimized:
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

    effective_size = config._cfg["correction_batch_size"]
    clean_batches = 0
    batch_degraded = False
    adaptive = config._cfg["correction_batch_strategy"] == "adaptive"

    def recoverable(exc):
        return (isinstance(exc, (ResponseError, ContextLimitError))
                or isinstance(exc, RequestError) and exc.status in (413, 422))

    def corrected(batch, previous):
        nonlocal effective_size, batch_degraded
        if len(batch) == 1 and len(batch[0]["text"].strip("。，！？、 ")) <= 3:
            return [batch[0]["text"]]
        failure = None
        try:
            return fix_batch(batch, previous, terms, g["topic"], "optimized" if optimized else None)
        except (ResponseError, ContextLimitError, RequestError) as exc:
            if not recoverable(exc):
                record("correction_failure", ids=[s["id"] for s in batch], reason=str(exc))
                raise
            failure = exc
            if optimized:
                batch_degraded = True
                record("correction_optimized_fallback", ids=[s["id"] for s in batch], reason=str(exc),
                       next_strategy="standard")
                try:
                    return fix_batch(batch, previous, terms, g["topic"], "standard")
                except (ResponseError, ContextLimitError, RequestError) as fallback_exc:
                    if not recoverable(fallback_exc):
                        record("correction_failure", ids=[s["id"] for s in batch], reason=str(fallback_exc))
                        raise
                    failure = fallback_exc
        exc = failure
        if isinstance(exc, RequestError) and exc.status not in (413, 422):
            record("correction_failure", ids=[s["id"] for s in batch], reason=str(exc))
            raise exc
        if adaptive:
            next_size = max(1, len(batch) // 2)
            if next_size < effective_size:
                record("correction_batch_adapted", previous_size=effective_size, next_size=next_size,
                       reason=type(exc).__name__)
                effective_size = next_size
            batch_degraded = True
        if len(batch) == 1:
            record("correction_failure", ids=[batch[0]["id"]], reason=str(exc))
            raise exc
        record("correction_fallback", ids=[s["id"] for s in batch], reason=str(exc),
                   batch_size=len(batch), next_batch_size=max(1, len(batch) // 2))
        mid = len(batch) // 2
        left = corrected(batch[:mid], previous)
        right = corrected(batch[mid:], "".join(left[-2:]))
        return left + right

    size = effective_size
    with checkpoint.open("a", encoding="utf-8") as f:
        while len(out) < len(prepared):
            if adaptive:
                size = effective_size
            batch = prepared[len(out):len(out) + size]
            prompt = incremental_prompt if optimized else correction_prompt
            system = SYS_OPTIMIZED if optimized else SYS
            while len(batch) > 1 and not fits(
                    prompt(batch, "", terms, g["topic"]), system,
                    append_json_instruction=not optimized):
                batch = batch[:max(1, len(batch) // 2)]
            if len(batch) < min(size, len(prepared) - len(out)):
                record("correction_budget", batch_size=len(batch), reason="context budget")
                batch_degraded = True
                if adaptive and len(batch) < effective_size:
                    record("correction_batch_adapted", previous_size=effective_size, next_size=len(batch),
                           reason="context budget")
                    effective_size = len(batch)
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
            if adaptive:
                if batch_degraded:
                    clean_batches = 0
                else:
                    clean_batches += 1
                    if clean_batches >= 3 and effective_size < config._cfg["correction_batch_size"]:
                        previous_size = effective_size
                        effective_size += 1
                        clean_batches = 0
                        record("correction_batch_adapted", previous_size=previous_size,
                               next_size=effective_size, reason="three successful batches")
                batch_degraded = False
            print(f"纠错进度 {len(out)}/{len(prepared)}", flush=True)
    log = [f"[{s['id']}] {s['raw0']}\n    -> {s['text']}" for s in out if s["text"] != s["raw0"]]
    write_text(work / "body_fixed.jsonl", "\n".join(json.dumps(x, ensure_ascii=False) for x in out))
    write_text(work / "corrections.txt", "\n".join(log))
    print(f"改动 {len(log)} 处", flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
