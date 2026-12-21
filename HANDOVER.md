# V3 开发交接（未完成，禁止当作发布版本部署）

基线：2472795f2578d1d2abcebe45540b973995922a47。本分支仅实现首批实验性 P0，尚不满足 V3 验收要求。没有 K3 实机或真实性能数据。

## 已实现

- `correction_output` 可选 `full`（默认）和 `sparse`，稀疏响应不更改缺席句子的 ID、文本和时间戳；校验重复/未知 ID 和空文本。`correction_mode` 支持 standard、fast 和 off；fast 提示词和稀疏模式尚未经过质量对照。off 不调用纠错模型，仍输出后续阶段需要的文件。
- ASR 拒绝零长度词时间戳，对解析失败有限重试。默认不降级；可显式设置 `asr_allow_chunk_fallback`，此时记录 `chunk_estimate`，不输出词级时间戳。该粗略范围不可用于声称精确对齐。原有无词时间戳的 `chunk` 数据同样属于低精度。
- 增补部分任务汇总计数及阶段开始/结束时间。基准脚本仅比较纠错部分；Token 缺失为 null，质量需人工评估。

## 关键未完成事项

1. V2 ASR 缓存迁移：当前实现严格比较 ASR 代码和配置，本分支变更导致 V2 ASR 缓存不能直接复用；需实现逐条验证的安全迁移，并将历史未知精度标记为未知。不要绕过哈希校验。Embedding 仍按既有合同校验。
2. ASR 仍无异常块细分、语音/噪声分类和完整时间轴验证；回退当前仅适合作受控试验。静音检测使用现有峰值阈值，不能等同语音检测。
3. balanced/strict/semantic 正式模式、长静音与首末段处理、低置信度报告和目标达标率尚未完成；现有句边界规划仍可能生成超长章节。
4. 原生音频时间戳工作流、批量导出、完整恢复及性能汇总均未完成。不能以当前分支处理生产任务或宣称任务已完成。
5. 未确认 FlashRT 的思考开关、流式、缓存或服务端指标能力；未添加未证实的接口。质量、性能和实机兼容均未验证。
6. 基准脚本应在相同模型、服务状态、输入、glossary 和参数下运行；它保存每组原始输出和事件，不自动判断纠错质量。注意短样本顺序效应，复测时应调整运行顺序并记录模型加载状态。

## 本机验证

`python -m compileall -q code scripts tests`；`python -m unittest discover -s tests -v`。Windows 本地 mock 测试结果见交付说明；WSL 若缺依赖不能视为 Linux 全量通过。

## K3 纠错专项操作（完成缓存迁移并验证后才能执行）

在容器内已有隔离 checkout 中，配置 `FLASHRT_CONFIG` 指向本机非公开配置，启动对应模型且不提交配置：

```bash
cd /workspace/apps/auto-slice-v3
PY=/workspace/apps/auto-slice/runtime/venv/bin/python
"$PY" -m unittest discover -s tests -v
"$PY" scripts/benchmark_correction.py /path/to/verified/body.jsonl /path/to/verified/glossary.json /workspace/results/auto-slice/v3-benchmark-unique --sizes 5 10 20 40 --modes standard fast
```

输出目录必须不存在。对 `benchmark.json` 中每组状态、请求、Token、错误和耗时作对照，人工逐句审阅 `body_fixed.jsonl` 并检查空修改批次；不能把 mock 结果作为性能数据。不要开始完整长音频测试，直到短样本和专项测试通过。

本轮 Windows：首次 18 项通过；后一次完整运行 17 项通过、取消任务接口测试发生一次 HTTP 500，随后该测试所在的 6 项套件重跑通过；该间歇失败原因未定位。WSL 系统 Python：13 项通过、2 项因缺少 python-multipart 失败、3 项因缺少 FFmpeg 跳过。均为本地 mock，不能作为 K3 性能或质量结论。
