"""步骤4：分章 + 标题导读。输入 body_fixed.jsonl，输出 chapters.json
切点由 segmenter.py 决定（语义向量 + 真实停顿 + 转折词 + 句子完整性，确定性算法，可复现）；
大模型只负责给每一章写标题和导读，不参与决定切点。
"""
import json, sys
from pathlib import Path
from llm import chat, ContextLimitError
from flashrt_client import ResponseError
from state import digest_data, write_json
import config
import segmenter
from metrics import record

SYS = "你是直播内容编辑，擅长给长直播的章节写标题和导读。只输出JSON。"
SYS_FRAGMENT = "只根据文字稿提炼内容，不补充推断。"
LOW_PAUSE, LOW_SCORE = 0.6, 1.8      # 低于这两个值的切点，在报告里标“低置信度”


def tm(s):
    return f"{int(s // 60):02d}:{int(s % 60):02d}"


def pauses(S, wav, sil=None):
    """每句句首之前的真实停顿时长(秒)，来自音频静音检测。"""
    import step1_asr as a1
    sil = a1.silences(wav) if sil is None else sil
    out = {}
    for s in S:
        best = 0.0
        for x, y in sil:
            if x - 0.3 <= s["start"] <= y + 0.3:
                best = max(best, y - x)
        out[s["id"]] = best
    return out


def summarize_fragment(text, depth=0, split_allowed=True):
    prompt = f"""请用中文简要概括这段章节文字稿的具体内容，保留关键主题和事实，不写标题，不加入推断，最多100字。

文字稿：
{text}

只输出JSON：{{"summary":"..."}}"""
    def validate(r):
        summary = r.get("summary")
        if not isinstance(summary, str) or not summary.strip() or len(summary.strip()) > 200:
            raise ResponseError("Chapter fragment summary is invalid")
        return summary.strip()
    try:
        return chat(prompt, SYS_FRAGMENT, validate=validate, operation="chapter_fragment_summary")
    except ContextLimitError:
        record("chapter_context_overflow", operation="fragment_summary", depth=depth,
               source_chars=len(text))
        if not split_allowed or depth >= 12 or len(text) < 2:
            raise
        mid = len(text) // 2
        boundaries = [i + 1 for i, ch in enumerate(text) if ch in "。！？!?；;" and len(text)//4 <= i < 3*len(text)//4]
        cut = min(boundaries, key=lambda i: abs(i-mid)) if boundaries else mid
        record("chapter_fragment_split", depth=depth, source_chars=len(text), split_at=cut)
        left = summarize_fragment(text[:cut], depth + 1)
        right = summarize_fragment(text[cut:], depth + 1)
        if config._cfg["llm_chapter_join_summaries"]:
            joined = left + "\n" + right
            record("chapter_fragment_summaries_joined", depth=depth,
                   left_chars=len(left), right_chars=len(right), joined_chars=len(joined))
            return joined
        record("chapter_fragment_summaries_merge_requested", depth=depth,
               left_chars=len(left), right_chars=len(right))
        return summarize_fragment(left + "\n" + right, depth + 1, split_allowed=False)


def describe(text, depth=0):
    prompt = f"""下面是一场直播/会议中的一个章节的文字稿（语音识别结果，个别专业词可能有错字）。
这一章可能是主持人开场、嘉宾介绍、串场、专家演讲、提问问答或宣传片，请如实概括它是什么内容；如果文字稿几乎没有实质语言内容（如只有“啊”），就如实写“片头/背景音乐/等待画面”之类。
请用中文给出：
- title：章节标题，不超过20个字，概括这一章讲了什么；
- summary：导读，60到100字，说明这一章的核心内容，不要编造文字稿里没有的信息。

文字稿：
{text}

只输出JSON：{{"title":"...","summary":"..."}}"""
    try:
        def validate(r):
            title, summary = r.get("title"), r.get("summary")
            if (not isinstance(title, str) or not title.strip() or len(title.strip()) > 80
                    or not isinstance(summary, str) or not summary.strip()):
                raise ResponseError("Chapter response requires a valid title and summary")
            return title.strip(), summary.strip()
        return chat(prompt, SYS, validate=validate, operation="chapter_description")
    except ContextLimitError:
        record("chapter_context_overflow", operation="chapter_description", depth=depth,
               source_chars=len(text))
        if depth >= 12 or len(text) < 2:
            raise
        # Compress each source fragment without generating throwaway titles;
        # the final business prompt still creates the chapter's title/summary.
        compact = summarize_fragment(text)
        if len(compact) >= len(text):
            raise ContextLimitError("Chapter fragment summaries did not reduce input")
        record("chapter_summary_compressed", source_chars=len(text), summary_chars=len(compact))
        return describe(compact, depth + 1)


def explain(parts, score):
    bits = []
    if parts.get("forced"): bits.append("为凑时长而切，话题未必变化")
    if parts["marker"]: bits.append("句首有转折词")
    if parts["pause"] >= LOW_PAUSE: bits.append(f"前有{parts['pause']}秒停顿")
    if parts["depth_z"] >= 1: bits.append("前后内容语义明显变化")
    return "；".join(bits) or "综合得分较高"


def make_plan(work):
    work = Path(work)
    S = [json.loads(l) for l in (work / "body_fixed.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    import step1_asr as a1
    total = a1.duration(work / "audio.wav")
    opt = work / "options.json"
    options = json.loads(opt.read_text(encoding="utf-8")) if opt.exists() else {}
    target = options.get("target")
    mode = options.get("chapter_mode", "semantic" if target is None else config._cfg["chapter_mode"])
    if mode == "semantic":
        target = None
    if not S:
        write_json(work / "embeddings.json", {"identity": None, "emb": [], "reason": "no speech"})
        cuts = None
        if mode == "strict" and target:
            from strict_chapters import strict_cuts
            cuts = strict_cuts([], {}, [], a1.silences(work / "audio.wav"), total, target)
        notes = [{"time": c["time"], "kind": c["kind"], "refined": None, "score": None,
                  "pause": c["pause"], "reason": "低置信度：在检测到的静音中切分，需复核"} for c in (cuts or [])]
        write_json(work / "chapter_plan.json", {"starts": [], "cuts": cuts, "notes": notes, "total": total, "target": target,
                   "mode": mode, "target_warnings": [{"start": 0, "end": total, "reason": "无语音，无法评估语义边界"}]})
        return
    sil = a1.silences(work / "audio.wav")
    P = pauses(S, work / "audio.wav", sil)
    E = segmenter.embed([s["text"] for s in S], work / "embeddings.json")
    if target:
        print(f"按目标时长分章：每段 {target[0] // 60}～{target[1] / 60:g} 分钟", flush=True)
    cuts = None
    if mode == "strict" and target:
        from strict_chapters import strict_cuts
        cuts = strict_cuts(S, P, E, sil, total, target)
    estimated = any(s.get("timing_source") in ("chunk", "chunk_estimate") for s in S)
    chosen = (segmenter.choose(S, P, E, total, target=target, mode=mode)
              if cuts is None and not (mode == "strict" and estimated) else [])
    warnings = []
    if target:
        edges = [0.0] + ([c["time"] for c in cuts] if cuts is not None else [S[k]["start"] for k, _, _ in chosen]) + [total]
        for a, b in zip(edges, edges[1:]):
            if b - a < target[0] - 0.01 or b - a > target[1] + 0.01:
                warning = {"start": a, "end": b, "reason": "可用句子边界无法满足目标时长或切点置信度限制"}
                warnings.append(warning)
                print(f"时长目标未满足 {a:.1f}-{b:.1f}秒：{warning['reason']}", flush=True)
    notes = []
    for k, sc, parts in chosen:
        why = f"得分{sc:.2f}（{explain(parts, sc)}）"
        weak = []
        if parts.get("forced"): weak.append("按时长切的，话题可能没变")
        if S[k].get("timing_source") in ("chunk", "chunk_estimate"):
            weak.append("时间戳为分块估算")
        if parts["pause"] < LOW_PAUSE: weak.append(f"此处停顿只有{parts['pause']}秒")
        if sc < LOW_SCORE: weak.append(f"综合得分偏低({sc:.2f})")
        if weak:
            why += "；低置信度：" + "，".join(weak) + "，建议人工确认"
        notes.append({"refined": S[k]["id"], "pause": round(parts["pause"], 2), "score": round(sc, 2),
                      "semantic_depth_z": parts.get("depth_z"), "timing_precision": S[k].get("timing_precision", S[k].get("timing_source", "unknown")),
                      "reason": why})
        print(f"切点 {tm(S[k]['start'])} 句{S[k]['id']}  {why}", flush=True)
    starts = [0] + [k for k, _, _ in chosen]
    if cuts is not None:
        notes = []
        for cut in cuts:
            kind = cut["kind"]
            precision = (S[cut["index"]].get("timing_precision", S[cut["index"]].get("timing_source", "unknown"))
                         if "index" in cut else "detected_silence")
            weak = (kind != "sentence" or cut.get("score", 0) < LOW_SCORE
                    or precision in ("unknown", "unknown_legacy", "chunk", "chunk_estimate"))
            detail = ("句子边界" if kind == "sentence" else
                      "按词级时间戳拆分句子" if kind == "word" else "在检测到的静音中切分")
            reason = ("低置信度：" + detail + "，需复核") if weak else detail
            notes.append({"time": cut["time"], "kind": kind, "refined": S[cut["index"]]["id"] if "index" in cut else None,
                          "score": cut.get("score"), "pause": cut.get("pause"), "timing_precision": precision,
                          "semantic_depth_z": cut.get("parts", {}).get("depth_z"), "reason": reason})
    write_json(work / "chapter_plan.json", {"starts": starts, "cuts": cuts, "notes": notes, "total": total,
                                           "target": target, "mode": mode, "target_warnings": warnings})
    print("分章切点已保存。", flush=True)

def describe_plan(work, generate=True):
    work = Path(work)
    options_path = work / "options.json"
    options = json.loads(options_path.read_text(encoding="utf-8")) if options_path.exists() else {}
    title_only = options.get("no_descriptions") and not options.get("no_titles")
    S = [json.loads(l) for l in (work / "body_fixed.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    plan = json.loads((work / "chapter_plan.json").read_text(encoding="utf-8"))
    starts, notes, total = plan["starts"], plan["notes"], plan["total"]
    if not S and not starts and plan.get("cuts") is None:
        write_json(work / "chapters.json", {"chapters": [{"idx": 1, "title": "无语音", "summary": "未检测到语音",
                   "start_id": 0, "end_id": -1, "start": 0.0, "end": total}], "refine_notes": notes})
        return
    cuts = plan.get("cuts")
    if cuts is not None:
        from strict_chapters import chapter_sentences
        edges = [0.0] + [c["time"] for c in cuts] + [total]
        if any(a >= b for a, b in zip(edges, edges[1:])):
            raise ValueError("Invalid chapter cut times")
        chapters = []
        for n, (a, b) in enumerate(zip(edges, edges[1:])):
            seg = chapter_sentences(S, cuts, a, b)
            text = "".join(s["text"] for s in seg)
            if not text:
                title, summary = "静音", "该时间范围没有识别到语音。"
            elif not generate:
                title, summary = f"章节{n+1:02d}", "未生成导读"
            else:
                key = digest_data({"text": text, "model": config.inference_identity()})
                cache = work / "chapter_descriptions" / (key + ".json")
                if cache.exists():
                    desc = json.loads(cache.read_text(encoding="utf-8"))
                    title, summary = desc["title"], desc["summary"]
                    if not isinstance(title, str) or not title or not isinstance(summary, str) or not summary:
                        raise ValueError("Invalid chapter description cache")
                    record("chapter_description_cache_hit", chapter=n+1)
                else:
                    title, summary = describe(text)
                    write_json(cache, {"title": title, "summary": summary})
            chapters.append({"idx": n+1, "title": title, "summary": summary,
                             "start_id": seg[0]["id"] if seg else 0, "end_id": seg[-1]["id"] if seg else -1,
                             "start": a, "end": b,
                             **({"title_source": text[:300]} if title_only else {})})
            print(f"章节进度 {n + 1}/{len(edges) - 1}", flush=True)
        write_json(work / "chapters.json", {"chapters": chapters, "refine_notes": notes, "cuts": cuts})
        return
    if not starts or starts[0] != 0 or any(a >= b for a, b in zip(starts, starts[1:])) or starts[-1] >= len(S):
        raise ValueError("Invalid chapter plan")
    chapters = []
    for n, a in enumerate(starts):
        z = starts[n + 1] - 1 if n + 1 < len(starts) else len(S) - 1
        seg = S[a:z + 1]
        text = "".join(s["text"] for s in seg)
        key = digest_data({"text": text, "model": config.inference_identity()})
        cache = work / "chapter_descriptions" / (key + ".json")
        if not generate:
            title, summary = f"章节{n + 1:02d}", "未生成导读"
        elif cache.exists():
            desc = json.loads(cache.read_text(encoding="utf-8"))
            title, summary = desc["title"], desc["summary"]
            if not isinstance(title, str) or not title or not isinstance(summary, str) or not summary:
                raise ValueError("Invalid chapter description cache")
            record("chapter_description_cache_hit", chapter=n+1)
        else:
            title, summary = describe(text)
            write_json(cache, {"title": title, "summary": summary})
        chapters.append({"idx": n + 1, "title": title, "summary": summary,
                         "start_id": seg[0]["id"], "end_id": seg[-1]["id"],
                         "start": seg[0]["start"], "end": seg[-1]["end"],
                         **({"title_source": text[:300]} if title_only else {})})
        print(f"章节进度 {n + 1}/{len(starts)}", flush=True)
        print(f"第{n + 1}章 {tm(seg[0]['start'])}-{tm(seg[-1]['end'])} {title}", flush=True)
    # 整场视频都要覆盖：第一章从 0 秒开始，最后一章到视频结束
    chapters[0]["start"] = 0.0
    for a, b in zip(chapters, chapters[1:]):
        a["end"] = b["start"]
    chapters[-1]["end"] = total
    write_json(work / "chapters.json", {"chapters": chapters, "refine_notes": notes})
    print("DONE")


if __name__ == "__main__":
    work, phase = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "all"
    if phase not in ("all", "plan", "describe", "plain"):
        raise ValueError("Unknown chapter phase")
    if phase not in ("describe", "plain"):
        make_plan(work)
    if phase != "plan":
        describe_plan(work, generate=phase != "plain")
