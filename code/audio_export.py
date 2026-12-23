"""Export a full-coverage chapter plan on the source audio timeline."""
import csv
import io
import json
import sys
from collections import Counter
from pathlib import Path
from state import digest_file, write_json, write_text
from step5_export import make_srt


def main(media, work, output):
    media, work, output = Path(media), Path(work), Path(output)
    options = json.loads((work / "options.json").read_text(encoding="utf-8"))
    info = json.loads((work / "chapters.json").read_text(encoding="utf-8"))
    plan = json.loads((work / "chapter_plan.json").read_text(encoding="utf-8"))
    sentences = [json.loads(line) for line in (work / "body_fixed.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    sha = digest_file(media)
    source_name = options.get("source_name") or media.name
    source_id = options.get("source_id") or sha
    notes = {n["refined"]: n for n in info["refine_notes"]}
    rows = []
    for c in info["chapters"]:
        note = (next((n for n in info["refine_notes"] if n.get("time") == c["start"]), {})
                if info.get("cuts") is not None and c["idx"] > 1 else
                notes.get(c["start_id"], {}) if c["idx"] > 1 else {})
        warnings = [w["reason"] for w in plan.get("target_warnings", [])
                    if w["start"] < c["end"] and w["end"] > c["start"]]
        if note and ("低置信度" in note.get("reason", "") or note.get("timing_precision") in ("unknown", "unknown_legacy", "chunk", "chunk_estimate")):
            warnings.append(note.get("reason", "时间戳精度未知"))
        rows.append({"index": c["idx"], "start_seconds": c["start"], "end_seconds": c["end"],
                     "duration_seconds": c["end"]-c["start"], "source_id": source_id,
                     "source_name": source_name, "cut_score": note.get("score"), "warnings": warnings})
    output.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO(newline="")
    fields = ["index", "start_seconds", "end_seconds", "duration_seconds", "source_id", "source_name", "cut_score", "warnings"]
    writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(dict(row, warnings="; ".join(row["warnings"])))
    write_text(output / "timestamps.csv", buf.getvalue())
    write_json(output / "timestamps.json", {"source": {"name": source_name, "id": source_id, "sha256": sha},
                 "timeline": "decoded audio from first selected audio stream; verify source offset against original video",
                 "chapter_mode": plan.get("mode"), "target": plan.get("target"), "chapters": rows,
                 "timing_sources": dict(Counter(s.get("timing_source", "unknown") for s in sentences))})
    write_text(output / "transcript.txt", "\n".join(s["text"] for s in sentences) + "\n")
    if options.get("subtitles", True):
        write_text(output / "subtitles.srt", make_srt(sentences, 0, plan["total"]))
    if options.get("descriptions") and not options.get("no_descriptions"):
        guides = ["# 章节导读", ""]
        for chapter in info["chapters"]:
            guides += [f'## {chapter["idx"]}. {chapter["title"]}',
                       f'{chapter["start"]:.3f}–{chapter["end"]:.3f} 秒', "",
                       chapter["summary"], ""]
        write_text(output / "chapter_descriptions.md", "\n".join(guides))
    report = ["# 时间戳人工复核", "", f"素材：{source_name}", f"素材 ID：{source_id}",
              "时间轴为所选音轨解码后的起点；原视频存在音轨偏移、剪辑或变速时需先校准。", ""]
    for row in rows:
        if row["warnings"]:
            report.append(f"- {row['start_seconds']:.3f}–{row['end_seconds']:.3f} 秒：{'；'.join(row['warnings'])}")
    low = sum(s.get("timing_precision") == "unknown_legacy" or s.get("timing_source") in ("chunk", "chunk_estimate") for s in sentences)
    report += ["", f"低精度或历史精度未知句子：{low}；请结合原素材抽查。", "时长达标不代表语义或剪辑质量达标。"]
    report.append("时间来源统计：" + json.dumps(dict(Counter(s.get("timing_source", "unknown") for s in sentences)), ensure_ascii=False))
    write_text(output / "review_report.md", "\n".join(report) + "\n")

if __name__ == "__main__":
    main(*sys.argv[1:4])
