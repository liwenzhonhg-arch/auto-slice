"""Conservative terminology correction with resumable, validated batches."""
import difflib
import json
import os
import re
import sys
import uuid
from pathlib import Path

import config
from flashrt_client import RequestError, ResponseError
from llm import chat, fit_text, fits, estimated_input_tokens, ContextLimitError, JSON_INSTRUCTION
from metrics import record
from state import write_json, write_text, digest_file
from glossary_cache import identity as glossary_identity

DOMAINS = {
    "general": "通用视频、访谈、会议和知识分享",
    "technology": "技术教程、软件开发、人工智能和工程讨论",
    "medical": "医学会议、疾病、检查和研究",
}
ENTITY_TOKEN = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z][A-Za-z0-9]*(?:[-_.+/][A-Za-z0-9]+)*|[A-Z]{2,})(?![A-Za-z0-9])")
NUMBER_TOKEN = re.compile(r"\d+(?:[.,:/-]\d+)*")
CLAIM_MARKERS = ("阳性", "阴性", "良性", "恶性", "确诊", "疑似", "未见", "不支持", "支持", "升高", "降低", "增加", "减少")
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


def _record_edit(audit, batch_id, sentence_id, original, replacement, start, status, reason=None):
    row = {"batch_id": batch_id, "sentence_id": sentence_id, "original": original,
           "replacement": replacement, "position": start, "status": status, "reason": reason}
    audit.append(row)
    record("correction_edit_accepted" if status == "accepted" else "correction_edit_rejected",
           batch_id=batch_id, sentence_id=sentence_id, position=start,
           source_chars=len(original) if isinstance(original, str) else None,
           replacement_chars=len(replacement) if isinstance(replacement, str) else None, reason=reason)


def _edit_rejection_reason(original, replacement, approved_terms):
    if NUMBER_TOKEN.findall(original) != NUMBER_TOKEN.findall(replacement):
        return "numeric_content_changed"
    old_entities = ENTITY_TOKEN.findall(original)
    new_entities = ENTITY_TOKEN.findall(replacement)
    if old_entities != new_entities:
        folded = replacement.casefold()
        if not any(isinstance(term, str) and term.strip() and term.strip().casefold() in folded
                   for term in approved_terms):
            return "entity_change_not_in_reference_terms"
    if any(original.count(marker) != replacement.count(marker) for marker in CLAIM_MARKERS):
        return "sensitive_claim_marker_changed"
    if not safe_edit(original, replacement):
        return "edit_too_broad"
    return None


def validate_edits(result, batch, batch_id=None, approved_terms=(), audit=None):
    edits = result.get("edits")
    if not isinstance(edits, list):
        raise ResponseError("Incremental correction requires an edits array")
    by_id = {normalize_id(s["id"]): s["text"] for s in batch}
    if len(by_id) != len(batch):
        raise ResponseError("Input sentence IDs are duplicate")
    audit = audit if audit is not None else []
    locations = {sid: [] for sid in by_id}
    for item in edits:
        if not isinstance(item, dict) or set(item) != {"sentence_id", "original", "replacement"}:
            _record_edit(audit, batch_id, None, "", "", None, "rejected", "invalid_edit_shape")
            continue
        try:
            sid = normalize_id(item.get("sentence_id"))
        except ResponseError:
            _record_edit(audit, batch_id, None, item.get("original"), item.get("replacement"), None,
                         "rejected", "invalid_sentence_id")
            continue
        original, replacement = item.get("original"), item.get("replacement")
        if sid not in by_id:
            _record_edit(audit, batch_id, sid, original, replacement, None, "rejected", "unknown_sentence_id")
            continue
        if not isinstance(original, str) or not original or not isinstance(replacement, str) or not replacement:
            _record_edit(audit, batch_id, sid, original, replacement, None, "rejected", "empty_or_invalid_text")
            continue
        if original == replacement:
            _record_edit(audit, batch_id, sid, original, replacement, None, "rejected", "no_change")
            continue
        text = by_id[sid]
        first = text.find(original)
        if first < 0 or text.find(original, first + 1) >= 0:
            _record_edit(audit, batch_id, sid, original, replacement, None, "rejected",
                         "source_not_unique_or_missing")
            continue
        reason = _edit_rejection_reason(original, replacement, approved_terms)
        if reason:
            _record_edit(audit, batch_id, sid, original, replacement, first, "rejected", reason)
            continue
        locations[sid].append((first, first + len(original), replacement, original))

    corrected = []
    for row in batch:
        sentence_id = normalize_id(row["id"])
        value = by_id[sentence_id]
        rows = sorted(locations[sentence_id], key=lambda edit: (edit[0], edit[1]))
        conflicts = set()
        for index, (left, right) in enumerate(zip(rows, rows[1:])):
            if right[0] < left[1]:
                conflicts.update((index, index + 1))
        for index in conflicts:
            start, _, replacement, original = rows[index]
            _record_edit(audit, batch_id, row["id"], original, replacement, start,
                         "rejected", "overlapping_edit")
        safe_rows = [edit for index, edit in enumerate(rows) if index not in conflicts]
        for start, end, replacement, original in safe_rows:
            _record_edit(audit, batch_id, row["id"], original, replacement, start, "accepted")
        for start, end, replacement, _ in reversed(safe_rows):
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
    if config._cfg["llm_prompt_template"] == "compact-v1":
        return f"""主题：{topic}
术语：{'、'.join(terms)}
上下文（只供判断）：{context}
只纠正明确的语音识别错字或术语，不润色、不改写、不增删事实。{instruction}
输入（编号<TAB>原句）：
{rows}
只输出JSON：{{"fixed":[{{"id":编号,"text":"纠正后的整句"}}]}}"""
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
    if config._cfg["llm_prompt_template"] == "compact-v1":
        return f"""术语候选：{hints}
上下文：{context}
仅纠正有依据的 ASR 错字或术语。每项必须把 original 中唯一出现的连续原文替换为 replacement；禁止改数字、结论或无关实体。
没有可靠改动时 edits 为空。
输入（编号<TAB>原句）：
{rows}
只输出JSON：{{"edits":[{{"sentence_id":编号,"original":"原文片段","replacement":"修正片段"}}]}}"""
    return f"""主题：{topic}
术语候选：{hints}
前文（仅供判断）：{context}
只修正明确的语音识别错字或术语。按原句编号返回局部替换，不输出整句；不要改写、删句、补充或调整顺序。
每个 original 必须是对应原句中唯一连续出现的原文，replacement 只替换该片段。没有可靠修改时 edits 为空。
输入（编号<TAB>原句）：
{rows}
输出 JSON：{{"edits":[{{"sentence_id":编号,"original":"原文片段","replacement":"修正片段"}}]}}"""


def term_matches(text, term):
    folded, value = text.casefold(), term.casefold()
    if value and value in folded:
        return True
    hint = re.fullmatch(r"ASR候选：(.+?) 可能是 (.+)", term)
    values = list(hint.groups()) if hint else [term]
    for candidate in values:
        pieces = re.findall(r"[a-z0-9][a-z0-9_.+/-]*|[\u3400-\u9fff]{2,}", candidate.casefold())
        if any(len(piece) >= 2 and piece in folded for piece in pieces):
            return True
        if len(candidate) >= 4:
            for token in re.findall(r"[a-z0-9][a-z0-9_.+/-]*|[\u3400-\u9fff]{3,}", folded):
                if difflib.SequenceMatcher(None, candidate.casefold(), token).ratio() >= 0.82:
                    return True
    return False


def select_batch_terms(batch, context, terms):
    text = context + "\n" + "\n".join(row["text"] for row in batch)
    return [term for term in terms if term_matches(text, term)]


def append_edit_audit(path, rows):
    if not rows:
        return
    with Path(path).open("a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def fix_batch(batch, previous, terms, topic, strategy=None, batch_id=None, edit_log=None):
    strategy = strategy or config._cfg["correction_mode"]
    incremental = strategy in ("optimized", "hybrid")
    batch_id = batch_id or uuid.uuid4().hex
    make_prompt = incremental_prompt if incremental else correction_prompt
    selected = select_batch_terms(batch, previous, terms) if incremental else list(terms)
    if incremental:
        record("correction_terms_selected", batch_size=len(batch), candidates=len(terms), selected=len(selected))
    system = SYS_OPTIMIZED if incremental else SYS
    fits_prompt = lambda context: make_prompt(batch, context, selected, topic)
    while selected and not fits(fits_prompt(""), system, append_json_instruction=not incremental):
        selected.pop()
    context = fit_text(previous[::-1], lambda p: fits_prompt(p[::-1]), system,
                       append_json_instruction=not incremental)[::-1]
    edit_audit = []
    validate = (lambda result: validate_edits(result, batch, batch_id, selected, edit_audit) if incremental else
                validate_fixed(result, batch, config._cfg["correction_output"] == "sparse"))
    fixed = chat(fits_prompt(context), system, validate=validate, operation="correction",
                 append_json_instruction=not incremental,
                 metrics_context={"batch_id": batch_id, "sentence_ids": [s["id"] for s in batch],
                                  "correction_strategy": strategy})
    if incremental:
        append_edit_audit(edit_log, edit_audit) if edit_log else None
    if incremental:
        record("correction_incremental_batch", batch_id=batch_id, sentences=len(batch),
               edited_sentences=sum(a["text"] != b for a, b in zip(batch, fixed)))
    return fixed


def glossary_sample(body, max_bytes, max_chars=5000):
    if max_bytes <= 0 or not body:
        return [], 0
    total = sum(len(row["text"].encode("utf-8")) for row in body)
    if total <= max_bytes and sum(len(row["text"]) for row in body) <= max_chars:
        return list(body), total
    avg_bytes = max(1, total // len(body))
    total_chars = sum(len(row["text"]) for row in body)
    avg_chars = max(1, total_chars // len(body))
    count = min(len(body), max(1, max_bytes // avg_bytes), max(1, max_chars // avg_chars))
    if count == 1:
        indexes = [len(body) // 2]
    else:
        indexes = sorted({round(i * (len(body) - 1) / (count - 1)) for i in range(count)})
    selected, used_bytes, used_chars = [], 0, 0
    for index in indexes:
        row = body[index]
        size, chars = len(row["text"].encode("utf-8")), len(row["text"])
        if used_bytes + size <= max_bytes and used_chars + chars <= max_chars:
            selected.append(row)
            used_bytes += size
            used_chars += chars
    return selected, used_bytes


def ensure_glossary(work, body):
    gpath = work / "glossary.json"
    ipath = work / "glossary_identity.json"
    model = json.loads(os.environ["AUTOSLICE_V4_GLOSSARY_MODEL"]) if os.environ.get("AUTOSLICE_V4_GLOSSARY_MODEL") else None
    expected_identity = glossary_identity(work, model)
    if gpath.exists() and ipath.exists():
        try:
            if json.loads(ipath.read_text(encoding="utf-8")) == expected_identity:
                return validate_glossary(json.loads(gpath.read_text(encoding="utf-8")))
        except (ValueError, OSError):
            pass
    def glossary_prompt(sample):
        return f"""以下是{DOMAINS[config._cfg['correction_domain']]}的语音识别文本。
判断主题并列出可能出现的专业术语和专有名称，保留中英文的正确写法，最多40个。
识别文本：
{sample}
只输出JSON：{{"topic":"...","terms":["..."]}}"""
    # Use a cheap first bound, then check the fully rendered request with the
    # same budget function as llm.chat (including JSON mode and chat overhead).
    available = max(1, config._cfg["llm_context_limit"] - config._cfg["llm_max_tokens"]
                    - config._cfg["llm_context_safety_tokens"])
    char_budget = 5000
    sample_rows = []
    while char_budget:
        candidate, _ = glossary_sample(body, available, char_budget)
        sample = "\n".join(row["text"] for row in candidate)
        if candidate and fits(glossary_prompt(sample), SYS):
            sample_rows = candidate
            break
        if char_budget == 1:
            break
        char_budget = max(1, char_budget // 2)
    if not sample_rows:
        fitting = [row for row in body if fits(glossary_prompt(row["text"]), SYS)]
        if fitting:
            sample_rows = [min(fitting, key=lambda row: len(row["text"]))]
    if not sample_rows:
        raise ContextLimitError("No complete sentence fits the glossary input budget")
    sample = "\n".join(row["text"] for row in sample_rows)
    record("glossary_sampling", total_sentences=len(body), sampled_sentences=len(sample_rows),
           sample_characters=len(sample), sample_bytes=len(sample.encode("utf-8")),
           input_budget_mode=config._cfg["llm_token_budget_mode"])
    glossary = chat(glossary_prompt(sample), SYS, validate=validate_glossary, operation="glossary")
    write_json(gpath, glossary)
    write_json(ipath, expected_identity)
    return glossary


def apply_hybrid_rules(text, fixes):
    """Apply only exact aliases and reversible formatting cleanup."""
    original = text
    applied = []
    for wrong, right in sorted(fixes.items(), key=lambda item: len(item[0]), reverse=True):
        if wrong and wrong in text:
            count = text.count(wrong)
            text = text.replace(wrong, right)
            applied.append({"original": wrong, "replacement": right, "count": count,
                            "rule": "approved_term_alias"})
    compact = re.sub(r"[ \t]{2,}", " ", text)
    compact = re.sub(r"[ \t]+([，。！？；：,.!?;:])", r"\1", compact)
    compact = re.sub(r"([，。！？；：,.!?;:])\1+", r"\1", compact)
    compact = re.sub(r"\b(?:([A-Z])\s+){1,4}([A-Z])\b",
                     lambda match: match.group(0).replace(" ", ""), compact)
    if compact != text:
        applied.append({"original": text, "replacement": compact, "count": 1,
                        "rule": "spacing_or_punctuation_normalization"})
    text = compact
    if len(text) >= 8 and len(text) % 2 == 0 and text[:len(text)//2] == text[len(text)//2:]:
        repeated = text
        text = text[:len(text)//2]
        applied.append({"original": repeated, "replacement": text, "count": 1,
                        "rule": "exact_repeated_half"})
    if not applied and text != original:
        applied.append({"original": original, "replacement": text, "count": 1,
                        "rule": "deterministic_cleanup"})
    return text, applied


def hybrid_suspect(text, terms):
    """Select only explicit surface anomalies or a near match to a glossary term."""
    reasons = []
    if re.search(r"[ \t]{2,}|[ \t]+[，。！？；：,.!?;:]|([，。！？；：,.!?;:])\1+", text):
        reasons.append("format_anomaly")
    if re.search(r"\b(?:[A-Z])\s+(?:[A-Z]\s+){0,3}[A-Z]\b", text):
        reasons.append("spaced_acronym")
    for term in terms:
        if not isinstance(term, str) or len(term) < 4 or term.casefold() in text.casefold():
            continue
        candidates = re.findall(r"[a-z0-9][a-z0-9_.+/-]*|[\u3400-\u9fff]{3,}", text.casefold())
        if any(difflib.SequenceMatcher(None, term.casefold(), token).ratio() >= 0.82
               for token in candidates):
            reasons.append("near_glossary_term")
            break
    return list(dict.fromkeys(reasons))


def checkpoint_identity(work):
    keys = ("llm_model", "llm_bundle", "llm_launch_sha256", "llm_max_tokens", "llm_context_limit",
            "llm_token_budget_mode", "llm_context_safety_tokens", "llm_prompt_compaction",
            "llm_response_format", "llm_temperature", "correction_mode", "correction_output",
            "correction_domain", "correction_batch_size", "correction_batch_strategy",
            "correction_batch_measure", "correction_batch_char_limit", "correction_batch_token_limit",
            "correction_validation_policy", "correction_failure_policy", "llm_prompt_template")
    return {"body_sha256": digest_file(Path(work) / "body.jsonl"),
            "source_sha256": digest_file(Path(__file__)),
            "settings": {key: config._cfg.get(key) for key in keys},
            "terms_sha256": glossary_identity(work).get("terms_sha256")}


def record_sentence_diff(sentence_id, old, new, batch_id, edit_log):
    matcher = difflib.SequenceMatcher(None, old, new)
    rows = []
    for tag, a1, a2, b1, b2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        original, replacement = old[a1:a2], new[b1:b2]
        row = {"batch_id": batch_id, "sentence_id": sentence_id, "original": original,
               "replacement": replacement, "position": a1, "status": "accepted",
               "reason": "legacy_full_sentence_model_edit"}
        rows.append(row)
        record("correction_edit_accepted", batch_id=batch_id, sentence_id=sentence_id,
               position=a1, source_chars=len(original), replacement_chars=len(replacement),
               reason="legacy_full_sentence_model_edit")
    append_edit_audit(edit_log, rows)


def main(work, phase="all"):
    if phase not in ("all", "glossary", "correction"):
        raise ValueError("Unknown correction phase")
    work = Path(work)
    body = [json.loads(l) for l in (work / "body.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    try:
        normalized_ids = [normalize_id(row.get("id")) for row in body]
    except (AttributeError, ResponseError) as exc:
        raise ValueError("body.jsonl contains an invalid sentence ID") from exc
    if len(set(normalized_ids)) != len(normalized_ids):
        raise ValueError("body.jsonl contains duplicate sentence IDs")
    if phase == "glossary":
        if not body or config._cfg["correction_mode"] == "off":
            write_json(work / "glossary.json", {"topic": "correction disabled", "terms": []})
            record("correction_skipped", reason="no speech" if not body else "mode off", sentences=len(body))
            return
        ensure_glossary(work, body)
        return
    if not body or config._cfg["correction_mode"] == "off":
        rows = [dict(s, raw=s["text"], raw0=s["text"]) for s in body]
        write_text(work / "body_fixed.jsonl", "\n".join(json.dumps(s, ensure_ascii=False) for s in rows))
        write_text(work / "corrections.txt", "")
        if not (work / "glossary.json").exists():
            write_json(work / "glossary.json", {"topic": "correction disabled", "terms": []})
        record("correction_skipped", reason="no speech" if not body else "mode off", sentences=len(rows))
        return
    g = ensure_glossary(work, body)
    mode = config._cfg["correction_mode"]
    optimized, hybrid = mode == "optimized", mode == "hybrid"
    incremental = optimized or hybrid
    terms = list(dict.fromkeys(config.correction_terms() + g["terms"][:40]))
    fixes = {}
    if config._cfg["correction_domain"] == "medical":
        fixes = json.loads((Path(__file__).parent / "term_fixes.json").read_text(encoding="utf-8"))
    if optimized:
        terms.extend(f"ASR候选：{wrong} 可能是 {right}" for wrong, right in fixes.items())
        terms = list(dict.fromkeys(terms))

    edit_log = work / "correction_edits.jsonl"
    prepared, suspect_reasons = [], []
    for original in body:
        s = dict(original, raw0=original["text"])
        if hybrid:
            s["text"], rules = apply_hybrid_rules(s["text"], fixes)
            for rule in rules:
                row = {"batch_id": "rule-" + uuid.uuid4().hex, "sentence_id": s["id"],
                       "original": rule["original"], "replacement": rule["replacement"],
                       "position": s["raw0"].find(rule["original"]), "status": "accepted",
                       "reason": rule["rule"], "count": rule["count"]}
                append_edit_audit(edit_log, [row])
                record("correction_rule_applied", sentence_id=s["id"], rule=rule["rule"], count=rule["count"])
            reasons = hybrid_suspect(s["text"], terms)
            suspect_reasons.append(reasons)
            record("correction_hybrid_filter", sentence_id=s["id"], selected=bool(reasons), reasons=reasons)
        else:
            suspect_reasons.append(["full_text_mode"])
            if not optimized:
                before = s["text"]
                for wrong, right in fixes.items():
                    s["text"] = s["text"].replace(wrong, right)
                if before != s["text"]:
                    record_sentence_diff(s["id"], before, s["text"], "legacy-rule-" + uuid.uuid4().hex, edit_log)
        prepared.append(s)

    identity_path = work / "correction_checkpoint_identity.json"
    expected_checkpoint_identity = checkpoint_identity(work)
    if identity_path.exists():
        if json.loads(identity_path.read_text(encoding="utf-8")) != expected_checkpoint_identity:
            raise ValueError("Correction checkpoint identity does not match model, settings, source or input")
    else:
        if (work / "correction_checkpoint.jsonl").exists():
            record("correction_checkpoint_identity_unavailable", reason="legacy checkpoint has no identity")
        write_json(identity_path, expected_checkpoint_identity)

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
    measure = config._cfg["correction_batch_measure"]

    def prompt_for(batch, previous):
        selected = select_batch_terms(batch, previous, terms) if incremental else terms
        make_prompt = incremental_prompt if incremental else correction_prompt
        system = SYS_OPTIMIZED if incremental else SYS
        return make_prompt(batch, previous, selected, g["topic"]), system

    def split_batch(batch, previous, batch_id, reason):
        midpoint = len(batch) // 2
        left_id, right_id = batch_id + ".L", batch_id + ".R"
        record("correction_batch_split", batch_id=batch_id, child_batch_ids=[left_id, right_id],
               ids=[row["id"] for row in batch], reason=reason)
        left = corrected(batch[:midpoint], previous, left_id)
        right = corrected(batch[midpoint:], "".join(left[-2:]), right_id)
        return left + right

    def corrected(batch, previous, batch_id):
        nonlocal effective_size, batch_degraded
        if len(batch) == 1 and len(batch[0]["text"].strip("。，！？、 ")) <= 3:
            record("correction_short_sentence_skipped", batch_id=batch_id, sentence_id=batch[0]["id"])
            return [batch[0]["text"]]
        strategy = "hybrid" if hybrid else "optimized" if optimized else None
        try:
            return fix_batch(batch, previous, terms, g["topic"], strategy,
                             batch_id=batch_id, edit_log=edit_log)
        except (ResponseError, ContextLimitError, RequestError) as exc:
            recoverable = (isinstance(exc, (ResponseError, ContextLimitError))
                           or isinstance(exc, RequestError) and exc.status in (413, 422))
            if not recoverable:
                record("correction_failure", batch_id=batch_id,
                       ids=[s["id"] for s in batch], reason=str(exc))
                raise
            capacity_failure = (isinstance(exc, ContextLimitError)
                                or isinstance(exc, RequestError) and exc.status in (413, 422))
            batch_degraded = True
            if incremental and not capacity_failure and len(batch) > 1:
                record("correction_optimized_fallback", batch_id=batch_id,
                       ids=[s["id"] for s in batch], reason=str(exc),
                       next_strategy="smaller_delta_batches")
                return split_batch(batch, previous, batch_id, "delta response invalid")
            if incremental and not capacity_failure:
                record("correction_optimized_fallback", batch_id=batch_id,
                       ids=[s["id"] for s in batch], reason=str(exc), next_strategy="standard_single_sentence")
                try:
                    return fix_batch(batch, previous, terms, g["topic"], "standard",
                                     batch_id=batch_id + ".standard", edit_log=edit_log)
                except (ResponseError, ContextLimitError, RequestError) as fallback_exc:
                    if isinstance(fallback_exc, RequestError) and fallback_exc.status not in (413, 422):
                        raise
                    exc = fallback_exc
            if isinstance(exc, RequestError) and exc.status not in (413, 422):
                record("correction_failure", batch_id=batch_id,
                       ids=[s["id"] for s in batch], reason=str(exc))
                raise exc
            if adaptive:
                next_size = max(1, len(batch) // 2)
                if next_size < effective_size:
                    record("correction_batch_adapted", batch_id=batch_id,
                           previous_size=effective_size, next_size=next_size, reason=type(exc).__name__)
                    effective_size = next_size
            if len(batch) == 1:
                sentence = batch[0]
                reason = "context_or_response_invalid: " + str(exc)
                record("correction_unresolved", batch_id=batch_id, sentence_id=sentence["id"], reason=reason)
                if config._cfg["correction_failure_policy"] == "fail-fast":
                    raise exc
                with (work / "correction_review.jsonl").open("a", encoding="utf-8") as review_file:
                    review_file.write(json.dumps({"id": sentence["id"], "raw": sentence["raw0"],
                                                  "candidate": sentence["text"], "reason": reason},
                                                 ensure_ascii=False) + "\n")
                return [sentence["text"]]
            record("correction_fallback", batch_id=batch_id, ids=[s["id"] for s in batch],
                   reason=str(exc), batch_size=len(batch), next_batch_size=max(1, len(batch) // 2))
            return split_batch(batch, previous, batch_id, type(exc).__name__)

    def commit(batch, texts, batch_id):
        for sentence, candidate in zip(batch, texts):
            old = sentence["text"]
            reason = _edit_rejection_reason(old, candidate, terms) if incremental and candidate != old else None
            ratio = difflib.SequenceMatcher(None, old, candidate).ratio()
            ok = (reason is None and ratio >= 0.7 and safe_edit(old, candidate)
                  and abs(len(candidate) - len(old)) <= max(6, 0.15 * len(old)))
            if not ok:
                reject_reason = reason or "conservative edit check"
                record("correction_rejected", id=sentence["id"], batch_id=batch_id, reason=reject_reason)
                with (work / "correction_review.jsonl").open("a", encoding="utf-8") as review_file:
                    review_file.write(json.dumps({"id": sentence["id"], "raw": sentence["raw0"],
                                                  "candidate": candidate, "reason": reject_reason},
                                                 ensure_ascii=False) + "\n")
            final_text = candidate if ok else old
            if not incremental and final_text != old:
                record_sentence_diff(sentence["id"], old, final_text, batch_id, edit_log)
            row = dict(sentence, raw=sentence["raw0"], text=final_text)
            out.append(row)
            checkpoint_file.write(json.dumps(row, ensure_ascii=False) + "\n")
            checkpoint_file.flush()

    with checkpoint.open("a", encoding="utf-8") as checkpoint_file:
        while len(out) < len(prepared):
            start = len(out)
            previous = "".join(row["text"] for row in out[-2:])
            if hybrid and not suspect_reasons[start]:
                record("correction_hybrid_skipped", sentence_id=prepared[start]["id"],
                       reason="no_surface_suspect", text_preserved=prepared[start]["text"] == prepared[start]["raw0"])
                commit([prepared[start]], [prepared[start]["text"]], "hybrid-skip-" + uuid.uuid4().hex)
                continue

            batch = []
            token_estimate_available = True
            for sentence_index in range(start, min(len(prepared), start + effective_size)):
                if hybrid and not suspect_reasons[sentence_index]:
                    break
                candidate = batch + [prepared[sentence_index]]
                prompt, system = prompt_for(candidate, previous)
                if not fits(prompt, system, append_json_instruction=not incremental):
                    if batch:
                        break
                    record("correction_skipped_context", sentence_id=prepared[sentence_index]["id"])
                    batch = [prepared[sentence_index]]
                    break
                prompt_characters = len(prompt) + len(system)
                if (not incremental and not config._cfg["llm_prompt_compaction"]
                        and config._cfg["llm_response_format"] == "none"):
                    prompt_characters += len(JSON_INSTRUCTION)
                if (measure == "characters" and prompt_characters > config._cfg["correction_batch_char_limit"]
                        and batch):
                    break
                if measure == "tokens":
                    estimated = estimated_input_tokens(prompt, system, append_json_instruction=not incremental)
                    if estimated is None:
                        token_estimate_available = False
                    elif estimated > config._cfg["correction_batch_token_limit"] and batch:
                        break
                batch = candidate
            if not batch:
                raise RuntimeError("Correction batch selection produced no sentence")
            if len(batch) == 1:
                prompt, system = prompt_for(batch, previous)
                if not fits(prompt, system, append_json_instruction=not incremental):
                    commit(batch, [batch[0]["text"]], "context-skip-" + uuid.uuid4().hex)
                    continue
            prompt, system = prompt_for(batch, previous)
            if measure == "characters":
                measure_value = len(prompt) + len(system)
                if (not incremental and not config._cfg["llm_prompt_compaction"]
                        and config._cfg["llm_response_format"] == "none"):
                    measure_value += len(JSON_INSTRUCTION)
                measure_limit = config._cfg["correction_batch_char_limit"]
            elif measure == "tokens":
                measure_value = (estimated_input_tokens(prompt, system, append_json_instruction=not incremental)
                                 if token_estimate_available else None)
                measure_limit = config._cfg["correction_batch_token_limit"]
                if measure_value is None:
                    record("correction_batch_token_budget_unavailable", sentence_ids=[s["id"] for s in batch],
                           reason="no usage-derived tokenizer estimate")
            else:
                measure_value, measure_limit = len(batch), effective_size
            batch_id = uuid.uuid4().hex
            if len(batch) < min(effective_size, len(prepared) - start):
                record("correction_batch_budget", batch_id=batch_id, batch_size=len(batch),
                       measure=measure, measure_value=measure_value, limit=measure_limit,
                       reason="configured measure or context budget")
                batch_degraded = True
                if adaptive and len(batch) < effective_size:
                    previous_size = effective_size
                    effective_size = max(1, len(batch))
                    record("correction_batch_adapted", batch_id=batch_id, previous_size=previous_size,
                           next_size=effective_size, reason="configured measure or context budget")
            if measure_value is not None and measure_value > measure_limit:
                record("correction_batch_measure_exceeded", batch_id=batch_id, batch_size=len(batch),
                       measure=measure, measure_value=measure_value, limit=measure_limit,
                       reason="one sentence cannot be split safely")
            texts = corrected(batch, previous, batch_id)
            if config._cfg["correction_output"] == "sparse" and all(s["text"] == t for s, t in zip(batch, texts)):
                record("correction_empty", batch_id=batch_id, ids=[s["id"] for s in batch],
                       reason="review for missed corrections")
            commit(batch, texts, batch_id)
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

    if len(out) != len(body) or [row["id"] for row in out] != [row["id"] for row in body]:
        raise ValueError("Correction output changed sentence count, IDs or order")
    for original, fixed in zip(body, out):
        if any(fixed.get(key) != value for key, value in original.items() if key != "text"):
            raise ValueError("Correction output changed non-text sentence fields")
    record("correction_integrity", input_sentences=len(body), output_sentences=len(out),
           ids_order_preserved=True, non_text_fields_preserved=True)
    log = [f"[{s['id']}] {s['raw0']}\n    -> {s['text']}" for s in out if s["text"] != s["raw0"]]
    write_text(work / "body_fixed.jsonl", "\n".join(json.dumps(x, ensure_ascii=False) for x in out))
    write_text(work / "corrections.txt", "\n".join(log))
    print(f"改动 {len(log)} 处", flush=True)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "all")
