"""Split mixed-language subtitles and use verified word timings when possible."""
import difflib
import re

LATIN = r"(?:\.)?[A-Za-z0-9]+(?:[._/+:#-][A-Za-z0-9]+)*(?:\+\+|#)?"
TOKEN = re.compile(r"[A-Z][A-Za-z0-9]*(?:[._/+:#-][A-Za-z0-9]+)*(?:\+\+|#)?"
                   r"(?:[ \t]+[A-Z][A-Za-z0-9]*(?:[._/+:#-][A-Za-z0-9]+)*(?:\+\+|#)?){1,3}"
                   + "|" + LATIN + r"|[^\S\n]+|[\s\S]")
BREAKS = "，。？！；、,.?!;：:"


def normalized(text):
    return "".join(ch for ch in text if ch.isalnum())


def sentence_words(segments, words):
    """Attach word spans only when their text covers the segment text exactly."""
    result = [[] for _ in segments]
    if not words or "".join(normalized(w["text"]) for w in words) != "".join(normalized(s["text"]) for s in segments):
        return result
    positions, pos = [], 0
    for word in words:
        size = len(normalized(word["text"]))
        if size:
            positions.append((pos, pos + size, word))
            pos += size
    pos, wi = 0, 0
    for n, seg in enumerate(segments):
        end = pos + len(normalized(seg["text"]))
        while wi < len(positions) and positions[wi][1] <= pos:
            wi += 1
        j, selected, cursor = wi, [], pos
        while j < len(positions) and positions[j][0] < end:
            a, b, word = positions[j]
            if a != cursor or b > end or word["start"] < seg["start"] - .25 or word["end"] > seg["end"] + .25:
                break
            selected.append(dict(word, start=max(seg["start"], word["start"]), end=min(seg["end"], word["end"])))
            cursor, j = b, j + 1
        if cursor == end and all(w["end"] > w["start"] for w in selected):
            result[n] = selected
        pos = end
    return result


def split_ranges(text, limit):
    """Return text ranges without splitting Latin words or identifiers."""
    tokens = list(TOKEN.finditer(text))
    ranges, first = [], 0
    while first < len(tokens):
        stop = first + 1
        while stop < len(tokens) and tokens[stop].end() - tokens[first].start() <= limit:
            stop += 1
        if stop < len(tokens):
            options = [i + 1 for i in range(first, stop)
                       if tokens[i].group()[-1] in BREAKS and
                       tokens[i].end() - tokens[first].start() >= limit * .55]
            if options:
                stop = options[-1]
        while stop < len(tokens) and tokens[stop].group() in BREAKS:
            stop += 1
        a, b = tokens[first].start(), tokens[stop - 1].end()
        while a < b and text[a].isspace():
            a += 1
        while b > a and text[b - 1].isspace():
            b -= 1
        if a < b:
            ranges.append((a, b))
        first = stop
    return ranges


def word_clock(sentence):
    """Return a boundary clock for reliable original or conservatively aligned text."""
    if sentence.get("timing_source") in ("segment", "split_segment", "chunk", "chunk_estimate"):
        return None
    words = sentence.get("words") or []
    if not words:
        return None
    original = normalized(sentence.get("raw", sentence["text"]))
    current = normalized(sentence["text"])
    if "".join(normalized(w["text"]) for w in words) != original:
        return None
    if original != current:
        matcher = difflib.SequenceMatcher(None, original, current, autojunk=False)
        if matcher.ratio() < .8 or any(tag not in ("equal", "replace") or i2-i1 != j2-j1
                                      for tag, i1, i2, j1, j2 in matcher.get_opcodes()):
            return None
    spans, pos, previous = [], 0, sentence["start"]
    for w in words:
        size = len(normalized(w["text"]))
        a, b = w["start"], w["end"]
        if not size or a < previous - .001 or b <= a or b > sentence["end"] + .001:
            return None
        spans.append((pos, pos + size, a, b))
        pos, previous = pos + size, b
    def clock(p, start):
        for a, b, x, y in spans:
            if (a <= p < b) if start else (a < p <= b):
                return x + (y - x) * (p - a) / (b - a)
        return sentence["start"] if p <= 0 else sentence["end"]
    return clock


def subtitle_cues(sentences, origin, end, limit):
    """Return millisecond cues within the chapter, with strictly positive durations."""
    cues, last, pending = [], 0, ""
    ceiling = max(0, round((end - origin) * 1000))
    for s in sentences:
        text = s["text"]
        ranges = split_ranges(text, limit)
        if not ranges:
            continue
        a = max(last, 0, round((s["start"] - origin) * 1000))
        b = min(ceiling, round((s["end"] - origin) * 1000))
        if b <= a:
            if cues:
                x, y, old = cues[-1]
                cues[-1] = (x, y, old + text)
            else:
                pending += text
            continue
        clock = word_clock(s)
        length = max(1, len(text))
        for l, r in ranges:
            if clock:
                x = round((clock(len(normalized(text[:l])), True) - origin) * 1000)
                y = round((clock(len(normalized(text[:r])), False) - origin) * 1000)
            else:
                x = a + round((b-a) * l / length)
                y = a + round((b-a) * r / length)
            x, y = max(a, last, x), min(b, y)
            if y <= x:
                if cues:
                    u, v, old = cues[-1]
                    cues[-1] = (u, v, old + text[l:r])
                else:
                    pending += text[l:r]
                continue
            cues.append((x, y, pending + text[l:r].strip()))
            pending = ""
            last = y
    if pending:
        if not cues:
            raise ValueError("Subtitle text cannot be represented at millisecond precision")
        a, b, text = cues[-1]
        cues[-1] = (a, b, text + pending)
    return cues
