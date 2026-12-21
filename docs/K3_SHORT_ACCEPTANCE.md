# K3 短样本验收操作单

本文件是待现场执行的步骤，不是实测报告。先跑 392 秒短样本，再做历史长音频专项；短样本和专项通过前不运行全部 5 小时素材。不将 CPU／模拟服务、缓存命中或估算时间写成 K3 冷启动结果。所有操作使用新结果目录，禁止修改 V2 原素材、旧任务和 `main`。

## 0. 明确输入和运行身份

以下在 `k3-ai-host` 容器中执行；先将 `MEDIA`、`OLD_OUT` 和 `FLASHRT_CONFIG` 改为现场真实路径。`MEDIA` 必须是生成旧缓存时的**同一个字节文件**，对应音频重新提取成 FLAC 后不能使用视频的文件哈希作为同一素材。配置与模型版本应和 V2 基线一致。只按阶段加载需要的模型；命令不负责启动或停止 FlashRT 模型。

```bash
set -eu
cd /workspace/apps/auto-slice-v3
PY=/workspace/apps/auto-slice/runtime/venv/bin/python
MEDIA=/workspace/materials/auto-slice/audio/test01.flac
OLD_OUT=/workspace/results/auto-slice/verified-v2-test01
export FLASHRT_CONFIG=/workspace/apps/auto-slice-v2/code/config.json
export FLASHRT_CORRECTION_MODE=standard FLASHRT_CORRECTION_OUTPUT=full FLASHRT_CORRECTION_BATCH_SIZE=5
export MEDIA OLD_OUT
RUN_DIR=/workspace/results/auto-slice/v3-short-$(date +%Y%m%d-%H%M%S)
export RUN_DIR
mkdir "$RUN_DIR"
test -f "$MEDIA"
test -f "$OLD_OUT/_中间文件/job_state.json"
test -f "$FLASHRT_CONFIG"
"$PY" --version
uname -a
ffmpeg -version | head -n 1
ffprobe -version | head -n 1
git rev-parse HEAD
"$PY" code/envcheck.py --local-only
sha256sum "$MEDIA"
```

记录 CPU/内存、模型实际版本、模型加载状态、其他任务和容器版本；不要输出 API Key 或完整私有配置。缺少 FFmpeg、依赖、存储或模型配置时先修复环境。可在 V3 中运行 `"$PY" -m unittest discover -s tests -v`；其模拟服务结果不代表 K3 推理性能。

## 1. 只导入并验证旧缓存，不触发推理

```bash
OUT="$RUN_DIR/job"
export OUT
"$PY" code/run.py "$MEDIA" "$OUT" --reuse-from "$OLD_OUT" --import-only --chapter-mode strict
cat "$OUT/_中间文件/cache_import.json"
```

核对 `results.asr` 是否明确显示“已校验并复用”，并检查历史时间精度未知的记录。如果未复用，**停止本缓存对比**，核对文件 SHA-256、来源版本、模型配置及阶段哈希；不要改写检查点或仅按文件名强行复用。`--import-only` 不调用模型。模型检查和后续任务命令使用相同的 `--chapter-mode strict` 和相同配置；首次导入后恢复不能再次指定 `--reuse-from`。

## 2. 严格分章与恢复的短样本流程

下面假定分阶段切换服务并保持其他条件不变。阶段 2 不调用模型；阶段 3 需要 LLM；阶段 4 的 `plan` 需要 Embedding；短样本纯音频且不请求导读时，`describe` 不调用 LLM。每一步执行前切换对应模型，确认上一步成功。`--stop-after` 是正常暂停，不应冒充进程故障。

```bash
"$PY" code/run.py "$MEDIA" "$OUT" --chapter-mode strict --from-stage 2 --stop-after 2
# 此时启动并确认 LLM 模型，再运行：
"$PY" code/run.py "$MEDIA" "$OUT" --chapter-mode strict --from-stage 3 --stop-after 3
# 此时切换并确认 Embedding 模型，再运行：
"$PY" code/run.py "$MEDIA" "$OUT" --chapter-mode strict --from-stage 4 --stop-after 4 --chapter-phase plan
"$PY" code/run.py "$MEDIA" "$OUT" --chapter-mode strict --from-stage 4 --stop-after 4 --chapter-phase describe
"$PY" code/run.py "$MEDIA" "$OUT" --chapter-mode strict --from-stage 5
```

检查 `$OUT/_中间文件/chapter_plan.json` 的 `cuts`、`kind`、`notes` 和 `target_warnings`，以及 `$OUT/timestamps.json`、`timestamps.csv`、`subtitles.srt`、`transcript.txt`、`review_report.md`、`task_metrics.json`。确认首尾覆盖原音频、相邻范围不重叠且不遗漏；对 word/silence 及低置信度切点听原音并人工核对字幕和语义。切点时长达标率是时间指标，不能代替人工质量。原视频与提取音频之间存在时间轴偏移时，先用同步点校准。

在上述已完成任务上重复运行最后一条命令，检查日志中的缓存跳过、`task_metrics.json` 的 `resume_count`、历史阶段记录和文件哈希是否保持一致。真正的强制中断测试应使用**另一个新输出目录**、在非生产样本上进行：在有已确认检查点后终止整个任务进程组，再用相同输入、配置和模式恢复。若中断阶段未记录结束时间，恢复后应标记 `interrupted` 且 `seconds` 为 null；不得把暂停时间或估计耗时写成实际推理耗时。需记录终止方式、恢复前后检查点和实际重复请求；不建议对生产任务模拟断电。

## 3. 纠错性能对照

必须在相同句子、同一 glossary、同一模型、相同参数和加载状态下比较。下述命令先核对 V2 原任务素材哈希及阶段输出哈希，再只读取旧文件；可将实际校验输出保存到验收记录中。

```bash
"$PY" - <<'PY'
import hashlib, json, os
from pathlib import Path
src = Path(os.environ['OLD_OUT']) / '_中间文件'
media = Path(os.environ['MEDIA'])
def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda: f.read(1024 * 1024), b''):
            h.update(b)
    return h.hexdigest()
state = json.loads((src / 'job_state.json').read_text(encoding='utf-8'))
assert state['identity']['video_sha256'] == sha(media), '素材哈希不一致'
for marker, files in [('stage_1.json', ['audio.wav', 'segments.json', 'sentences.jsonl']),
                      ('stage_2.json', ['body.jsonl']), ('stage_3.json', ['glossary.json'])]:
    outputs = json.loads((src / marker).read_text(encoding='utf-8'))['outputs']
    for name in files:
        assert outputs.get(name) == sha(src / name), f'{marker}: {name} 哈希不一致'
rows = [json.loads(x) for x in (src / 'body.jsonl').read_text(encoding='utf-8').splitlines() if x.strip()]
print('校验通过，输入句子数:', len(rows))
PY
```

如素材确为历史 75 句样本，人工核实句子数为 75；否则按实际样本记录，不能套用历史结果。V2 基线在新目录运行，保留同一份输入和 glossary，并以应用事件统计请求及 Token；执行前只加载 LLM。`time` 测的是进程墙钟时间，包含网络和应用开销。

```bash
BASE="$RUN_DIR/v2-full-5"
mkdir "$BASE"
cp "$OLD_OUT/_中间文件/body.jsonl" "$BASE/body.jsonl"
cp "$OLD_OUT/_中间文件/glossary.json" "$BASE/glossary.json"
export BASE PY
"$PY" - <<'PYTIME'
import os, subprocess, time
from pathlib import Path
base = Path(os.environ['BASE'])
env = dict(os.environ, FLASHRT_METRICS_PATH=str(base / 'metrics.jsonl'),
           FLASHRT_STAGE='3', FLASHRT_CORRECTION_BATCH_SIZE='5')
start = time.monotonic()
result = subprocess.run([os.environ['PY'], '/workspace/apps/auto-slice-v2/code/step3_correct.py', str(base)], env=env)
(base / 'wall_seconds.txt').write_text(f'{time.monotonic() - start:.6f}\n', encoding='utf-8')
raise SystemExit(result.returncode)
PYTIME
"$PY" scripts/benchmark_correction.py "$OLD_OUT/_中间文件/body.jsonl" \
  "$OLD_OUT/_中间文件/glossary.json" "$RUN_DIR/v3-batch5" --sizes 5 --modes standard
"$PY" - <<'PYREPORT'
import json, os
from pathlib import Path
base, run = Path(os.environ['BASE']), Path(os.environ['RUN_DIR'])
events = [json.loads(line) for line in (base / 'metrics.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
req = [e for e in events if e.get('kind') == 'http' and e.get('service') == 'llm']
usage = [e for e in events if e.get('kind') == 'llm_usage']
def tokens(key):
    values = [e[key] for e in usage if type(e.get(key)) is int]
    return sum(values) if values else None
summary = {'wall_seconds': float((base / 'wall_seconds.txt').read_text(encoding='utf-8').strip()),
           'http_attempts': len(req), 'input_tokens': tokens('input_tokens'), 'output_tokens': tokens('output_tokens'),
           'json_errors': sum(e.get('kind') == 'json_error' for e in events),
           'validation_errors': sum(e.get('kind') == 'validation_error' for e in events),
           'splits': sum(e.get('kind') in ('correction_fallback', 'correction_budget') for e in events),
           'quality': None}
(base / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print('V2 baseline:', json.dumps(summary, ensure_ascii=False))
print('V3 variants:', (run / 'v3-batch5' / 'benchmark.json').read_text(encoding='utf-8'))
PYREPORT
```

先逐句人工对照 `v2-full-5/body_fixed.jsonl` 和 `v3-batch5/standard-{full,sparse}-5/body_fixed.jsonl`，包括无修改批次。记录纠错正确、误改、漏改及复核人，无法判定时标记待复核；不要以字符串相等率直接当准确率。上述首轮通过后，按可用时间在新目录运行 `--sizes 5 10 20 40 --modes standard fast`，记录请求数、Token、错误、拆批和耗时，保持其他条件一致并考虑模型预热与顺序效应。模型不返回的字段留 null。

V2 用户提供的 639.26 秒、16 次请求、7656/2384 Token 是历史全阶段结果；是否包含 glossary 等开销需以当时记录为准。上面的基准预先提供 glossary，只测纠错批次，因此不能未经说明直接与该历史总时长相减。

## 4. 记录与停止条件

保存版本 SHA、命令、配置的非密钥参数、媒体哈希、运行时状态、原始 `metrics.jsonl`、各输出和人工抽查。`new_audio_seconds` 为有边界事件的唯一覆盖时长；`attempted_audio_seconds` 包含重复请求。`application_rtf` 包含应用端成功尝试的总耗时和重复处理，不是纯模型推理时间；旧指标没有边界时其唯一覆盖和 RTF 为 null。服务端 RTF、TTFT、TPS 缺失时保留 null，单独记录来源。

出现缓存校验失败、时间轴重叠或越界、词句错配、明显误改／漏改、任务状态异常、实际模型不符或进程失败时停止该组测试并保留日志。记录 V2/V3 同条件对比后，再安排第 5 份历史素材分章检查；冷启动、模型已加载和缓存复用分开统计。
