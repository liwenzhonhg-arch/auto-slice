"""步骤1-3：抽音频 -> 按停顿切句 -> Qwen3-ASR 转写，输出句子表 sentences.jsonl
用法: python step1_asr.py <视频> <工作目录>
"""
import json, os, re, subprocess, sys, time
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")   # 减少显存碎片
from pathlib import Path
from util import ascii_link, tmp_base

import config
MODEL = config.asr_model_dir()
NOISE_DB, MIN_SIL = "-35dB", 0.35      # 静音判定
MIN_SEG, MAX_SEG = 4.0, 28.0           # 句段目标时长范围(秒)

def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")

def extract_audio(video, wav):
    if not wav.exists():
        src = ascii_link(video, tmp_base(video))
        r = run(["ffmpeg", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", str(wav)])
        assert wav.exists(), r.stderr[-500:]

def duration(wav):
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(wav)])
    return float(r.stdout.strip())

def silences(wav):
    r = run(["ffmpeg", "-i", str(wav), "-af", f"silencedetect=noise={NOISE_DB}:d=0.15", "-f", "null", "-"])
    s = [float(x) for x in re.findall(r"silence_start: ([\d.\-]+)", r.stderr)]
    e = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    return list(zip(s, e))   # 末尾若无 end 会被 zip 丢弃，无妨

def build_segments(sil, total):
    """以静音中点为切点：>=MIN_SIL 的静音为句边界；过短的合并；过长的在内部最长静音处再切。"""
    pad = 0.15
    cuts = [(a, b) for a, b in sil if b - a >= MIN_SIL]
    pieces, cur = [], 0.0
    for a, b in cuts:
        pieces.append((cur, min(a + pad, total)))
        cur = max(b - pad, 0.0)
    pieces.append((cur, total))
    pieces = [(a, b) for a, b in pieces if b - a > 0.3]
    # 合并过短
    merged = []
    for a, b in pieces:
        if merged and (merged[-1][1] - merged[-1][0] < MIN_SEG) and (b - merged[-1][0] <= MAX_SEG):
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    # 切分过长
    inner = sorted((a, b) for a, b in sil if b - a >= 0.15)
    out = []
    for a, b in merged:
        stack = [(a, b)]
        while stack:
            x, y = stack.pop()
            if y - x <= MAX_SEG + 1e-3:
                out.append((x, y)); continue
            cand = [(p, q) for p, q in inner if x + 3 < (p + q) / 2 < y - 3]
            if cand:
                p, q = max(cand, key=lambda t: min(t[1] - t[0], 1e9) - abs((t[0] + t[1]) / 2 - (x + y) / 2) / 100)
                m = (p + q) / 2
            else:
                m = x + MAX_SEG - 0.01
            stack += [(m, y), (x, m)]
    return sorted(out)

def main():
    video, work = Path(sys.argv[1]), Path(sys.argv[2])
    work.mkdir(parents=True, exist_ok=True)
    wav, out = work / "audio.wav", work / "sentences.jsonl"
    extract_audio(video, wav)
    total = duration(wav)
    segs = build_segments(silences(wav), total)
    (work / "segments.json").write_text(json.dumps(segs), encoding="utf-8")
    print(f"音频 {total/60:.1f} 分钟，切成 {len(segs)} 句段", flush=True)

    import soundfile as sf, torch
    from qwen_asr import Qwen3ASRModel
    audio, sr = sf.read(str(wav), dtype="float32")
    done = 0
    if out.exists():
        done = sum(1 for l in out.read_text(encoding="utf-8").splitlines() if l.strip())
    dev, dtn, B = config.asr_settings()
    print(f"识别设备：{dev}，精度：{dtn}，批大小：{B}", flush=True)
    model = Qwen3ASRModel.from_pretrained(str(MODEL), dtype=getattr(torch, dtn), device_map=dev,
                                          max_inference_batch_size=B, max_new_tokens=256)
    t0 = time.time()
    with out.open("a", encoding="utf-8") as f:
        for i in range(done, len(segs), B):
            grp = segs[i:i + B]
            items = [(audio[int(a*sr):int(b*sr)], sr) for a, b in grp]
            try:
                res = model.transcribe(audio=items, language="Chinese", context="")
            except Exception as e:      # 显存不足：清缓存后一句一句重试
                if "out of memory" not in str(e).lower():
                    raise
                print("  显存不足，清缓存后逐句重试", flush=True)
                if torch.cuda.is_available(): torch.cuda.empty_cache()
                res = []
                for it in items:
                    res += model.transcribe(audio=[it], language="Chinese", context="")
            for k, ((a, b), r) in enumerate(zip(grp, res)):
                f.write(json.dumps({"id": i + k, "start": round(a, 2), "end": round(b, 2), "text": r.text},
                                   ensure_ascii=False) + "\n")
            f.flush()
            if (i // B) % 20 == 0:
                n = i + len(grp); el = time.time() - t0
                print(f"进度 {n}/{len(segs)} 已用 {el/60:.1f} 分钟", flush=True)
    print("DONE", flush=True)

if __name__ == "__main__":
    main()
