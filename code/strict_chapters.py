"""Strict chapter boundaries from observed sentence, word and silence timing."""
import bisect
import math

from subtitles import normalized
import segmenter


def active_counter(sentences):
    starts = sorted(s["start"] for s in sentences)
    ends = sorted(s["end"] for s in sentences)
    return lambda t: bisect.bisect_left(starts, t) - bisect.bisect_right(ends, t)


def word_boundaries(sentences, total):
    result = []
    active = active_counter(sentences)
    for index, sentence in enumerate(sentences):
        if (sentence.get("timing_precision") == "unknown_legacy"
                or sentence.get("timing_source") in ("segment", "split_segment", "chunk", "chunk_estimate")):
            continue
        words = sentence.get("words") or []
        text = sentence["text"]
        norm = normalized(text)
        if not words or norm != normalized(sentence.get("raw", text)) or norm != "".join(normalized(w.get("text", "")) for w in words):
            continue
        previous = sentence["start"]
        valid = True
        for w in words:
            a, b = w.get("start"), w.get("end")
            if (type(a) not in (int, float) or type(b) not in (int, float) or not math.isfinite(a) or not math.isfinite(b)
                    or not normalized(w.get("text", "")) or a < previous or b <= a or b > sentence["end"]):
                valid = False
                break
            previous = b
        if not valid:
            continue
        count = 0
        for i, word in enumerate(words[:-1]):
            count += len(normalized(word["text"]))
            t = words[i+1]["start"]
            if not 0 < t < total or active(t) > 1:
                continue
            n = 0
            char = 0
            for char, ch in enumerate(text, 1):
                n += len(normalized(ch))
                if n == count:
                    break
            while char < len(text) and not normalized(text[char]):
                char += 1
            if 0 < char < len(text):
                result.append({"time": t, "kind": "word", "index": index, "char": char,
                               "score": None, "pause": max(0, words[i+1]["start"] - word["end"])})
    return result


def _feasible(candidates, lo, hi, total):
    # Duplicate times keep the higher-priority real boundary.
    unique = {}
    priority = {"sentence": 0, "word": 1, "silence": 2}
    for c in candidates:
        t = c["time"]
        if 0 < t < total and (t not in unique or priority[c["kind"]] < priority[unique[t]["kind"]]):
            unique[t] = c
    points = sorted(unique.values(), key=lambda c: c["time"])
    times = [0.0] + [c["time"] for c in points] + [total]
    # Minimize fallback count before considering scores, so semantics never outrank source quality.
    best, parent = [None] * len(times), [None] * len(times)
    best[0] = (0, 0, 0.0)
    for j in range(1, len(times)):
        left = bisect.bisect_left(times, times[j]-hi-1e-7, 0, j)
        right = bisect.bisect_right(times, times[j]-lo+1e-7, left, j)
        for i in range(left, right):
            if best[i] is None:
                continue
            c = None if j == len(times)-1 else points[j-1]
            cost = (best[i][0] + (c is not None and c["kind"] == "silence"),
                    best[i][1] + (c is not None and c["kind"] == "word"),
                    best[i][2] - (c.get("score") or 0 if c else 0))
            if best[j] is None or cost < best[j]:
                best[j], parent[j] = cost, i
    if parent[-1] is None:
        return None
    result, j = [], parent[-1]
    while j:
        result.append(points[j-1])
        j = parent[j]
    return list(reversed(result))


def strict_cuts(sentences, pauses, vectors, silences, total, target):
    lo, hi = target
    scored = segmenter.score_gaps(sentences, pauses, vectors) if len(sentences) > 1 else []
    sentence = [{"time": sentences[k]["start"], "kind": "sentence", "index": k,
                 "score": score, "pause": parts["pause"], "parts": parts}
                for k, score, parts in scored if sentences[k]["start"] >= sentences[k-1]["end"]
                and sentences[k].get("timing_source") not in ("chunk", "chunk_estimate")
                and sentences[k-1].get("timing_source") not in ("chunk", "chunk_estimate")]
    result = _feasible(sentence, lo, hi, total)
    if result is not None:
        return result
    words = word_boundaries(sentences, total)
    result = _feasible(sentence + words, lo, hi, total)
    if result is not None:
        return result
    # Sample only intervals independently observed by FFmpeg and outside every sentence.
    # Include existing boundary offsets so arbitrary non-integral constraints can connect.
    observed = []
    active = active_counter(sentences)
    anchors = [0.0, total] + [c["time"] for c in sentence + words]
    for a, b in silences:
        a, b = max(0.0, a), min(total, b)
        if not math.isfinite(a) or not math.isfinite(b) or b <= a:
            continue
        points = {a, b, (a+b)/2}
        points.update(float(t) for t in range(math.ceil(a), math.floor(b)+1))
        for t in anchors:
            for point in (t-lo, t-hi, t+lo, t+hi):
                if a <= point <= b:
                    points.add(point)
        for t in points:
            if 0 < t < total and active(t) == 0:
                observed.append({"time": t, "kind": "silence", "score": None, "pause": b-a})
    return _feasible(sentence + words + observed, lo, hi, total)


def chapter_sentences(sentences, cuts, start, end):
    result = []
    for index, s in enumerate(sentences):
        if s["end"] <= start or s["start"] >= end:
            continue
        left, right = 0, len(s["text"])
        for cut in cuts:
            if cut.get("kind") == "word" and cut.get("index") == index:
                if cut["time"] <= start:
                    left = max(left, cut["char"])
                if cut["time"] >= end:
                    right = min(right, cut["char"])
        if left >= right:
            continue
        row = dict(s, text=s["text"][left:right], start=max(start, s["start"]), end=min(end, s["end"]))
        if left or right != len(s["text"]):
            row["raw"] = row["text"]
            row["words"] = [w for w in s.get("words", []) if w["start"] >= start and w["end"] <= end]
        result.append(row)
    return result
