# V3 测试与交接

本分支仍是开发候选，未通过 K3 实机验收。不要替换 V2 或删除历史输出。V2 基线为 `2472795f2578d1d2abcebe45540b973995922a47`；本文件不声称性能目标已达成。

## 已实现及边界

- 可选稀疏纠错、standard/fast/off 模式、批次检查点和拆批。默认完整输出；稀疏、fast 的漏改率和性能必须以同一输入在 K3 比较，空修改批次需抽查。
- ASR 异常响应有限重试，之后可按配置拆分；每个子块保留原始偏移。`asr_alignment_retries` 默认 1，`asr_split_depth` 默认 1，`asr_split_min_seconds` 默认 8。默认禁止估算回退；明确打开 `asr_allow_chunk_fallback` 时只写 `chunk_estimate`，不生成词级时间戳。峰值静音阈值只能识别低振幅音频，不等于可靠的语音/噪声分类。无语音输出一段完整覆盖的时间范围并标注。
- V2 指定基线的完整阶段缓存可经素材 SHA-256、来源实现指纹、模型设置、阶段文件哈希、WAV 和时间范围验证后导入。旧数据精度统一标为 `unknown_legacy`，不输出旧词级时间戳。来源任务若经过临时补丁、配置变更、缺少有效哈希或校验失败会拒绝复用；不要手动改哈希。Embedding 另按原有文本与模型合同验证。
- `balanced` 是默认模式；`semantic` 不执行时长强制补切；`strict` 依次尝试全局句子边界、经过文本和时间校验的词级边界、FFmpeg 检测到且不落在已识别句子内部的静音。词级和静音回退均标记人工复核，字幕按词级边界分配文本；找不到可行路径时保留可用边界并报告超限。历史精度未知或估算时间戳不会作为词级依据。静音候选按 1 秒采样并加入边界锚点，可能漏掉连续时间上存在的可行方案，不保证 95% 达标。时长合格不等于语义质量合格。
- 自动探测纯音频，或用 `--timestamps-only` 显式选择时间戳模式。不会编码视频；可用 `--descriptions` 开启分章标题导读，默认不调用该阶段 LLM。术语纠错默认仍调用 LLM，设置 `FLASHRT_CORRECTION_MODE=off` 才跳过。产物包括 CSV、JSON、SRT、文字稿、复核报告和指标；`--no-subtitles` 可关闭 SRT。HTTP 上传和章节查询支持时间戳任务，逐个提交可排队；命令行批量入口见下。
- 音频提取选择第一条音轨并解码到 16 kHz 单声道，输出时间轴基于解码后的音频。原视频的音轨起始偏移、容器编辑列表、剪辑、变速或重编码可能使两者不一致，必须先用同步点校准；不能假设直接等于原视频时间轴。
- `task_metrics.json` 基于已记录事件和阶段历史汇总，无法获得的服务端指标为 null；请求耗时包含网络与服务端处理。历史未记录的事件不能补造。某些细分的服务端 RTF、硬件指标、纠错质量、跨中断完整墙钟耗时仍不可用。ASR 重试/拆分的应用侧统计包含多次请求，不应作为唯一素材时长。

## K3 隔离部署与回滚

以下需在有仓库访问权限的容器中执行；实际服务地址、模型 ID 与非公开配置由现场提供。不要把配置或密钥提交到 Git：

```bash
cd /workspace/apps
test ! -e auto-slice-v3
git clone --branch feature/v3-performance https://github.com/liwenzhonhg-arch/auto-slice.git auto-slice-v3
cd /workspace/apps/auto-slice-v3
PY=/workspace/apps/auto-slice/runtime/venv/bin/python
export FLASHRT_CONFIG=/workspace/apps/auto-slice-v2/code/config.json
"$PY" -m compileall -q code tests scripts
"$PY" -m unittest discover -s tests -v
```

先确认所指配置文件存在且与实际 FlashRT 模型一致。升级时在新目录 `git fetch origin` 并检查目标 commit，保留 V2；若测试失败停止使用 V3，继续用 V2 原目录、原结果和原启动方式。不要通过覆盖 V2 数据回滚。

## 短样本、缓存迁移和分阶段运行

先设定现场真实路径，`OUT` 必须是新的输出目录：

```bash
cd /workspace/apps/auto-slice-v3
PY=/workspace/apps/auto-slice/runtime/venv/bin/python
MEDIA=/workspace/materials/auto-slice/audio/test01.flac
OLD_OUT=/workspace/results/auto-slice/verified-v2-test01
OUT=/workspace/results/auto-slice/v3-test01-new
"$PY" code/run.py "$MEDIA" "$OUT" --reuse-from "$OLD_OUT" --stop-after 1
cat "$OUT/_中间文件/cache_import.json"
"$PY" code/run.py "$MEDIA" "$OUT" --from-stage 2 --stop-after 3
"$PY" code/run.py "$MEDIA" "$OUT" --from-stage 4 --stop-after 4 --chapter-phase plan
"$PY" code/run.py "$MEDIA" "$OUT" --from-stage 4 --stop-after 4 --chapter-phase describe
"$PY" code/run.py "$MEDIA" "$OUT" --from-stage 5
```

按阶段切换 ASR、LLM、Embedding 服务；不要同时驻留三个大模型。若 `MEDIA` 与旧素材文件的字节不同，迁移会因 SHA-256 不匹配而拒绝，即使它们来自同一视频。首次未复用时先启动 ASR。配置、脚本或模式变化须使用新输出目录；重新运行相同命令可复用已验证阶段。`--reuse-from` 只用于第一次创建新任务。

独立纠错基准需要已验证的相同 `body.jsonl` 和 `glossary.json`：

```bash
"$PY" scripts/benchmark_correction.py "$OUT/_中间文件/body.jsonl" "$OUT/_中间文件/glossary.json" /workspace/results/auto-slice/v3-benchmark-new --sizes 5 10 20 40 --modes standard fast
```

人工对照所有纠错结果和空修改批次，记录模型版本、配置、加载状态、请求、Token 和耗时，不能以耗时降低替代质量验证。V2 的 639.26 秒、16 次请求及 7656/2384 Token 是用户提供的短样本历史记录；本分支尚无可比较的 K3 实测结果。

## 音频批量与后台日志

```bash
cd /workspace/apps/auto-slice-v3
PY=/workspace/apps/auto-slice/runtime/venv/bin/python
nohup "$PY" scripts/batch_audio.py /workspace/materials/auto-slice/audio/*.flac --out-root /workspace/results/auto-slice/v3-batch --chapter-mode balanced > /workspace/results/auto-slice/v3-batch.log 2>&1 < /dev/null &
tail -f /workspace/results/auto-slice/v3-batch.log
```

批量任务逐个处理；目录由素材名和内容哈希确定，重跑同一输入会验证并恢复原任务。各模型仍需按现场加载状态安排，不代表脚本会自动切换服务。查看每个任务的 `_中间文件/job_state.json`、`task_metrics.json` 和批次报告。建议先跑短样本，再用历史结果专项检查第 5 份素材，最后才安排完整长音频；缓存、冷启动、模型已加载的数据分别统计。

## 尚未完成

硬件监控、部分阶段/服务端性能指标、K3 实机质量与性能对照及原视频音轨偏移自动校正。词级边界只用于与原文完全可对齐的可靠词时间戳，静音候选使用有限采样；不可行时明确告警，不保证所有素材达标。不要将本地模拟测试视为 K3 验证。

## 本地验证记录

Windows：源码稳定后的全套 24 项通过（FlashRT 为模拟服务，FFmpeg 为本机工具）；随后对缓存音频时长汇总作了小幅修改，再运行 7 项 V3 单元测试及 3 项视频、音频、静音流程测试均通过。此前在测试进行时改动源码曾触发身份校验失败，不作为稳定版本的性能或兼容结果。WSL Ubuntu 系统 Python：7 项 V3 单元测试通过；完整套件因缺少 `python-multipart` 和 FFmpeg 未通过环境准备，未验证完整 Linux 流程。没有执行真实 K3 推理或性能测试。

## 本轮分章、指标与恢复

严格模式的切点保存在 `chapter_plan.json` 的 `cuts` 字段，包含 `kind`（sentence、word、silence）和原始时间；复核说明位于 `notes`。词级切点会将同一句分配到相邻章节，章节字幕和导读使用各自文字片段，完整转写保持原文。无语音长录音也可根据已检测静音切分。FFmpeg 静音检测不是语音识别结果，低置信度切点须听原音复核。

Embedding 已完成批次存放在 `_中间文件/embedding_batches`，ASR 拆分子块存放在 `_中间文件/asr_chunks`；检查点绑定输入、模型及配置身份，写入采用原子替换。纠错仍按句持久保存批次进度。被强制中断且没有记录结束的阶段，在恢复时标记 `interrupted`，持续时间为 null，不纳入累计已知耗时；未恢复前不可自动知道进程是否已终止。`task_metrics.json` 增加业务操作级 LLM 调用和 Token、拆分缓存命中及恢复次数，历史缺失的指标不会补造。

先前 V3 `c41de9f` 和指定 V2 基线的完整 ASR 可按来源、素材、模型和阶段哈希检查迁移；历史精度标为未知。旧版已完成 Embedding 可以按源码合同、输入文本和模型配置校验后复用。对仍在运行或被中断的旧版本任务，应先停止并保留原目录，在新版本新输出目录使用 `--reuse-from`；不兼容的部分会重新执行。该导入仅支持已完成的阶段，不迁移旧版本未完成的细粒度检查点。

## 本轮验证

Windows：本轮完整回归 30 项通过；随后针对缓存迁移和切点标记的小幅改动，重新运行 Windows 15 项 V3 测试、9 项维护测试和 8 项 FlashRT 模拟服务及 FFmpeg 流程测试，均通过。WSL Ubuntu 系统 Python 的 15 项 V3 测试通过。完整 Linux 流程依然因该环境缺少项目依赖与 FFmpeg 未验证。所有推理响应均来自模拟服务；无 K3 实机性能、纠错质量或 95% 时长目标的验证结果。

K3 短样本的逐阶段命令、缓存只读校验、V2/V3 对照和停止条件见 [K3 短样本验收操作单](K3_SHORT_ACCEPTANCE.md)。

## Linux 与 K3 实机验收准备

WSL Ubuntu-24.04 x86_64 已安装系统 FFmpeg/ffprobe 6.1.1；隔离环境位于 `F:/claude_project/venvs/auto-slice-v3-linux-acceptance`，Python 3.12.3，实际安装版本记录在该目录的 `requirements-frozen.txt`。Pip 缓存位于 `F:/claude_project/caches/pip-linux`。Linux 全量 34 项通过，随后新增真实 FFmpeg 静音检测与严格分章导出专项 1 项通过；包括真实 SIGKILL 后恢复。之后仅调整缺失指标的 null 行为，并重跑 Linux 和 Windows 各 16 项 V3 单元测试通过。Windows 另运行 FlashRT 流程 9 项（1 项 Linux 专属跳过）、维护测试 9 项及真实 FFmpeg 专项 1 项，均通过。所有推理使用 mock；这不是 riscv64 K3 性能或质量验证。

新增 `--import-only --reuse-from OLD_OUT`，仅检查并导入缓存后暂停，不检查或调用模型；后续以相同输入和配置恢复时不要再次指定 `--reuse-from`。ASR 指标现在区分有边界事件的唯一覆盖时长 `new_audio_seconds` 和包含重复处理的 `attempted_audio_seconds`；旧事件缺少边界时唯一覆盖和应用 RTF 为 null。运行不完整时，缺失的应用耗时也为 null。

完整的现场参数、严格模式、真实中断、V2/V3 纠错对照、指标口径和停止条件见 [K3 短样本验收操作单](K3_SHORT_ACCEPTANCE.md)。文档里的 5 个 Bash 命令块通过 `bash -n` 语法检查，未在 K3 执行；路径和服务状态须现场核实。
最后的指标 null 调整后，Linux 的真实 SIGKILL 恢复测试和 Windows 的阶段恢复／只导入缓存流程测试也分别复跑通过。
