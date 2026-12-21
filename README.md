# Auto-Slice · FlashRT SpacemiT K3

将长视频转写、纠错、按语义分章，并输出章节视频、SRT、标题、导读和复核报告。可通过 HTTP API 管理任务，也可用命令行分阶段运行。竖屏合成使用已有章节的标题和字幕。

## 架构

K3 宿主机上的 FlashCLI 提供 FlashRT 模型 HTTP 服务。现有 host 网络模式容器内运行 Auto-Slice、FastAPI 和 FFmpeg，通过 127.0.0.1 调用模型。容器不安装模型权重、PyTorch 或 Ollama。应用不会启动或停止宿主机服务。

| 用途 | 配置项 | 默认地址 |
|---|---|---|
| ASR | `asr_model`、`asr_bundle` | `http://127.0.0.1:8790` |
| LLM | `llm_model`、`llm_bundle` | `http://127.0.0.1:8791` |
| Embedding | `embedding_model`、`embedding_bundle` | `http://127.0.0.1:8792` |

部署时在本地配置实际 HTTP 模型 ID 和模型版本或缓存标识。标识可使用本地版本标签，模型变更时同步更新。配置文件和环境变量不要提交到 Git。

## 安装与启动

目标环境为现有 Debian 13 riscv64 Docker 容器，需 Python 3、FFmpeg 和中文字体。以下命令在容器内的项目根目录执行。

```bash
bash install_flashrt.sh
test -f code/config.json || cp code/config.flashrt.example.json code/config.json
# 按实际服务修改 code/config.json 中的地址和模型 ID。
read -r -s -p "Auto-Slice API Key: " KEY
export SMARTSLICE_API_KEYS="$KEY"
bash start_flashrt.sh
```

默认监听 `127.0.0.1:8000`。`/healthz` 检查应用存活，带 Key 的 `/v1/health` 检查应用和三个模型。应用可以在模型离线时启动。配置优先级为 `FLASHRT_<配置项大写>` 环境变量、`code/config.json`、内置默认值。另支持 `FLASHRT_CONFIG` 指定配置文件，保留 `SMARTSLICE_API_KEYS` 和 `SMARTSLICE_DATA` 环境变量。API Key 不提交到 Git。配置说明见 `code/config.flashrt.example.json`。

## HTTP 使用

以下示例在容器内或能访问该本机监听地址的宿主机执行。`KEY` 为应用配置的 Key，`VIDEO` 为本地视频路径。

```bash
HOST=http://127.0.0.1:8000
curl -fsS "$HOST/healthz"
curl -fsS -H "Authorization: Bearer $KEY" "$HOST/v1/health"
curl -fsS -H "Authorization: Bearer $KEY" -F "file=@$VIDEO" -F target=120-210 "$HOST/v1/jobs"
# 将返回的 id 填入 JOB
curl -fsS -H "Authorization: Bearer $KEY" "$HOST/v1/jobs/$JOB"
curl -fsS -H "Authorization: Bearer $KEY" "$HOST/v1/jobs/$JOB/chapters"
curl -fsS -H "Authorization: Bearer $KEY" "$HOST/v1/jobs/$JOB/log"
```

任务一次执行一个。`POST /v1/jobs/{id}/cancel` 取消，`POST /v1/jobs/{id}/resume` 恢复失败或已取消的任务，`DELETE /v1/jobs/{id}` 删除任务。`PUT /v1/jobs/{id}/chapters/{idx}` 修改标题、导读和 SRT。`GET /v1/jobs/{id}/files/{path}` 下载章节文件。切片完成后可通过 `POST /v1/jobs/{id}/vertical` 生成竖屏视频。交互文档位于 `/docs`。

命令行运行可使用 `runtime/venv/bin/python code/run.py "$VIDEO" "$OUT"`。阶段边界和模型切换见 [K3 部署](docs/K3_DEPLOYMENT.md)。

## 分章和纠错

分章目标的优先级依次为命令行、任务 JSON 的 `target`、配置中的 `default_target`。默认目标为 120 至 210 秒。任务中的 `target: null` 和命令行的 `--semantic-only` 均选择纯语义分章。HTTP 表单的 `target=none` 也选择纯语义分章。

```bash
python code/run.py "$VIDEO" "$OUT" --target-min 120 --target-max 210
python code/run.py "$VIDEO" "$OUT_SEMANTIC" --semantic-only
```

分章使用语义相似度、停顿、转折词和句子完整性评分。为满足时长补切的点会标为低置信度，无法满足目标时会在 `chapter_plan.json` 中记录原因。

`correction_batch_size` 默认 5，设为 1 可运行单句基线。上下文预算不足时缩小批次，响应校验失败时有限重试并拆分批次。默认 `correction_domain=general`，也支持 `technology` 和 `medical`。医学替换表仅在选择医学领域时启用。可通过 `custom_terms` 数组或 `custom_terms_file` 指定本地 JSON 术语数组，例如 `["Codex", "HyperFrames", "Claude Code"]`。

字幕优先使用可对齐的词级时间戳，保留英文单词和技术标识的完整性。纠错导致无法可靠对齐时按比例分配时间。已有标题和字幕文件会保留。

## 缓存迁移

修改源码或模型配置后，使用新的输出目录。下面的命令将校验旧任务并导入兼容的 ASR 和向量缓存，旧目录保持不变。

```bash
python code/run.py "$VIDEO" "$NEW_OUT" --reuse-from "$OLD_OUT"
```

导入结果记录在新目录的 `_中间文件/cache_import.json`。向量还须与纠错后的文本完全匹配。无法验证的阶段会重新运行。已有任务不能直接修改哈希继续使用。详细步骤见 [K3 部署](docs/K3_DEPLOYMENT.md)。

## 文档

- [适配说明](docs/FLASHRT_ADAPTATION.md)
- [K3 部署与联调](docs/K3_DEPLOYMENT.md)
- [测试报告](docs/TEST_REPORT.md)
- [交接记录](docs/HANDOVER.md)

本地模拟测试不能确认 K3 推理速度、实际显存或内存占用及三个模型同时驻留的可行性。部署后需按真实服务帮助和返回数据完成验收。

原项目来自 [rainiko06/auto-slice](https://github.com/rainiko06/auto-slice)。

V3 开发候选的音频时间戳、缓存迁移和测试说明见 [V3 测试与交接](docs/V3_HANDOVER.md)。该分支尚未通过 K3 实机验收。
