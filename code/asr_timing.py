"""Validate ASR timing without inventing word boundaries or losing transcript text."""
import math
import re
from collections import Counter

from flashrt_client import ResponseError
from subtitles import normalized

TOLERANCE = .25
TERMINATORS = "。！？!?；;…"
SPECIAL = re.compile(r"<\|[^|]{1,64}\|>\Z")
WORD_SOURCES = ("word", "split_word")
REAL_SOURCES = WORD_SOURCES + ("segment", "split_segment")
ESTIMATED = ("chunk", "chunk_estimate")


def numeric(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def safe_number(value):
    if numeric(value):
        return value
    if type(value) is float:
        return "nonfinite"
    return None if value is None else "invalid_type"


class TimingReport:
    def __init__(self):
        self.counts = Counter()
        self.samples = []

    def add(self, kind, group, index=None, raw=None, clipped=None, unit=None):
        self.counts[group + "." + kind] += 1
        if len(self.samples) < 12:
            row = {"type": kind, "group": group, "index": index}
            if raw is not None:
                row["raw"] = [safe_number(v) for v in raw]
            if clipped is not None:
                row["clipped"] = [safe_number(v) for v in clipped]
            if unit:
                row["raw_unit"] = unit
            self.samples.append(row)

    def document(self):
        return {"counts": dict(self.counts), "samples": self.samples}


class AlignmentError(ResponseError):
    def __init__(self, reason, report):
        super().__init__(reason)
        self.report = report.document()


def span(item, length, report, group, index):
    if not isinstance(item, dict):
        report.add("invalid_item", group, index)
        return None
    text = next((item[k] for k in ("text", "word", "token") if isinstance(item.get(k), str)), None)
    if text is None:
        report.add("missing_text", group, index)
        return None
    if not text.strip():
        report.add("blank_token", group, index)
        return {"text": text, "ignored": True}
    a = b = None
    unit = "s"
    for left, right in (("start", "end"), ("start_time", "end_time"), ("startTime", "endTime"),
                        ("begin", "end"), ("start_ms", "end_ms")):
        if left in item or right in item:
            a, b = item.get(left), item.get(right)
            if left == "start_ms":
                unit = "ms"
                raw = (a, b)
                a = a / 1000 if numeric(a) else a
                b = b / 1000 if numeric(b) else b
            break
    else:
        pair = item.get("timestamp", item.get("timestamps"))
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            a, b = pair
    if unit == "s":
        raw = (a, b)
    if not numeric(a) or not numeric(b):
        report.add("missing_or_invalid_timestamp", group, index, raw, unit=unit)
        return None
    clipped = (max(0.0, a), min(length, b))
    if b < a:
        report.add("reversed", group, index, raw, clipped, unit)
        return None
    if a < 0:
        report.add("negative", group, index, raw, clipped, unit)
    if a < -TOLERANCE or b > length + TOLERANCE or b < 0 or a > length:
        report.add("outside_audio", group, index, raw, clipped, unit)
        return None
    if clipped[1] <= clipped[0]:
        report.add("clipped_zero" if (a, b) != clipped else "zero_duration", group, index, raw, clipped, unit)
        return None
    if (a, b) != clipped:
        report.add("boundary_clipped", group, index, raw, clipped, unit)
    return {"text": text, "start": clipped[0], "end": clipped[1]}


def field_list(obj, names, nested_name, report, group):
    for name in names:
        if name not in obj or obj[name] is None:
            continue
        value = obj[name]
        nested = isinstance(value, dict)
        if nested:
            value = value.get(nested_name, [])
        if isinstance(value, list):
            if group == "words" and not nested and name in ("time_stamps", "timestamps") and value and not all(
                    isinstance(v, dict) and "word" in v for v in value):
                continue
            if value:
                return value
        else:
            report.add("invalid_field_format", group)
    return []


def validated_list(raw, length, report, group, transcript):
    result, valid = [], True
    for index, item in enumerate(raw):
        token = (item.get("text", item.get("word", item.get("token"))) if isinstance(item, dict) else None)
        if isinstance(token, str) and SPECIAL.fullmatch(token.strip()) and token not in transcript:
            report.add("special_token", group, index)
            continue
        # Punctuation is preserved in the transcript. It does not supply a word clock.
        if isinstance(token, str) and not normalized(token):
            report.add("punctuation_or_blank", group, index)
            if token.strip():
                span(item, length, report, group, index)
            continue
        row = span(item, length, report, group, index)
        if row is None:
            valid = False
            continue
        if row.get("ignored") or not normalized(row["text"]):
            continue
        if result:
            previous = result[-1]
            if row["start"] < previous["start"]:
                report.add("out_of_order", group, index, (row["start"], row["end"]))
                valid = False
            elif row["start"] < previous["end"] - 1e-6:
                report.add("overlap", group, index, (row["start"], row["end"]))
                valid = False
        result.append(row)
    if raw and "".join(normalized(r["text"]) for r in result) != normalized(transcript):
        report.add("text_coverage_mismatch", group)
        valid = False
    return result if valid and result else None


def text_positions(text):
    return [i for i, ch in enumerate(text) if ch.isalnum()]


def segment_slices(text, rows, split_sentences=False):
    positions = text_positions(text)
    result, consumed, cursor, first = [], 0, 0, None
    for row in rows:
        if first is None:
            first = row
        consumed += len(normalized(row["text"]))
        stop = positions[consumed] if consumed < len(positions) else len(text)
        trailing = text[positions[consumed - 1] + 1:stop] if consumed else ""
        if not split_sentences or any(ch in TERMINATORS for ch in trailing) or consumed == len(positions):
            result.append({"start": first["start"], "end": row["end"], "text": text[cursor:stop].strip()})
            cursor, first = stop, None
    return result


def parse(obj, length, policy="compatible"):
    if policy not in ("strict", "compatible", "estimate"):
        raise ValueError("Invalid ASR timing policy")
    report = TimingReport()
    text = obj.get("text") if isinstance(obj, dict) else None
    if not isinstance(text, str) or not normalized(text):
        report.add("no_transcript", "response")
        raise AlignmentError("ASR returned no usable transcript", report)
    raw_words = field_list(obj, ("words", "word_timestamps", "time_stamps", "timestamps"), "words", report, "words")
    raw_segments = field_list(obj, ("segments", "sentences", "segment_timestamps", "time_stamps", "timestamps"),
                              "segments", report, "segments")
    words = validated_list(raw_words, length, report, "words", text) if raw_words else None
    segments = validated_list(raw_segments, length, report, "segments", text) if raw_segments else None
    if words:
        return {"text": text, "segments": segment_slices(text, words, True), "words": words,
                "timing_source": "word", "diagnostics": report.document()}
    if segments and policy != "strict":
        report.add("word_unavailable_using_segments", "response")
        return {"text": text, "segments": segment_slices(text, segments), "words": [],
                "timing_source": "segment", "diagnostics": report.document()}
    report.add("word_required" if policy == "strict" else "no_reliable_alignment", "response")
    raise AlignmentError("ASR has no reliable " + ("word" if policy == "strict" else "word or segment") + " timing", report)


def validate_result(result, length, policy):
    """Validate a checkpoint before reuse. Its hash alone is insufficient."""
    if not isinstance(result, dict) or not isinstance(result.get("segments"), list) or not isinstance(result.get("words"), list):
        raise ValueError("Invalid ASR checkpoint shape")
    source = result.get("timing_source")
    segments, words = result["segments"], result["words"]
    if source == "silence":
        if segments or words or result.get("text") != "":
            raise ValueError("Invalid silence checkpoint")
        return result
    if source not in REAL_SOURCES + ESTIMATED + ("split",) or not segments:
        raise ValueError("Invalid ASR checkpoint timing source")
    previous = 0.0
    for segment in segments:
        a, b = segment.get("start"), segment.get("end")
        quality = segment.get("timing_source", source)
        if (not numeric(a) or not numeric(b) or not 0 <= a < b <= length + 1e-6 or a < previous - 1e-6
                or not isinstance(segment.get("text"), str) or not normalized(segment["text"])):
            raise ValueError("Invalid ASR checkpoint segment")
        if quality in ESTIMATED and policy != "estimate" or policy == "strict" and quality not in WORD_SOURCES:
            raise ValueError("ASR checkpoint quality is below selected policy")
        if quality not in REAL_SOURCES + ESTIMATED:
            raise ValueError("Invalid ASR checkpoint segment source")
        attached = segment.get("words", [])
        if source == "split" and quality in WORD_SOURCES and not attached:
            raise ValueError("Split word segment lacks verified word timing")
        if attached:
            if quality not in WORD_SOURCES:
                raise ValueError("Non-word segment contains word timing")
            cursor = a
            for word in attached:
                x, y = word.get("start"), word.get("end")
                if (not numeric(x) or not numeric(y) or not cursor - 1e-6 <= x < y <= b + 1e-6
                        or not isinstance(word.get("text"), str) or not normalized(word["text"])):
                    raise ValueError("Invalid ASR checkpoint attached word")
                cursor = y
            if "".join(normalized(w["text"]) for w in attached) != normalized(segment["text"]):
                raise ValueError("ASR checkpoint attached word coverage mismatch")
        previous = b
    text = result.get("text")
    if not isinstance(text, str) or normalized(text) != "".join(normalized(s["text"]) for s in segments):
        raise ValueError("ASR checkpoint text coverage mismatch")
    previous = 0.0
    for word in words:
        a, b = word.get("start"), word.get("end")
        if (not numeric(a) or not numeric(b) or not 0 <= a < b <= length + 1e-6 or a < previous - 1e-6
                or not isinstance(word.get("text"), str) or not normalized(word["text"])):
            raise ValueError("Invalid ASR checkpoint word")
        previous = b
    if source in WORD_SOURCES and "".join(normalized(w["text"]) for w in words) != normalized(text):
        raise ValueError("ASR checkpoint word coverage mismatch")
    if source in ESTIMATED and words:
        raise ValueError("Estimated ASR must not contain word timing")
    return result
