# 智能切片 · Linux 后台服务版

没有窗口，只有 HTTP 接口：别的系统填 **接口地址 + API Key** 就能用。全部在本机运行，视频和语音不出服务器。

> **状态说明**：服务和流程已在 Windows（NVIDIA 显卡）上用真实视频通过接口测通；
> **Linux / RISC-V（进迭时空 K3）上尚未实测**，安装脚本和在 K3 上的识别速度需要在目标机器上验证（见文末“待验证”）。

## 1. 安装

```bash
git clone https://github.com/rainiko06/auto-slice.git && cd auto-slice
bash install_linux.sh       # 装 ffmpeg/Python 环境/Ollama/模型，生成 API Key（写在 code/config.json）
bash install_service.sh     # 装成 systemd 服务，开机自启
```

- 脚本会在 `runtime/venv` 建 Python 环境，模型放在 `models/`，任务数据在 `data/`。
- **RISC-V 机器**：官方 PyTorch 没有 riscv64 安装包，脚本会停下来提示，请先按厂商方法把 torch 装进 `runtime/venv` 再重跑；Ollama 用厂商的 spacemit-ollama。
- **不能联网**：在能联网的机器上准备好 `runtime/venv`、`models/` 和 Ollama 的模型目录，整个文件夹拷过去，再运行 `bash install_service.sh`。
- 检查环境：`runtime/venv/bin/python code/envcheck.py`；服务起来后 `GET /v1/health` 也能看。

## 2. 接口

交互式文档：浏览器打开 `http://服务器:8000/docs`（可在线试用）。所有 `/v1/*` 请求都要带 `Authorization: Bearer <API Key>`。

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/v1/jobs` | 提交切片任务（上传 `file`，或 `video_path` 服务器路径，或 `video_url`）。可选 `target`：`120-210`（每段 2~3.5 分钟，默认）/ `none`（按话题自然分） |
| GET | `/v1/jobs/{id}` | 查进度：`status`(queued/running/done/failed/cancelled)、`progress`(0-100)、`message`、`text_ready`(文字稿是否已出) |
| GET | `/v1/jobs/{id}/chapters` | 章节列表：标题、导读、起止秒、字幕、`needs_review`(切点是否建议人工确认)、视频文件路径 |
| PUT | `/v1/jobs/{id}/chapters/{n}` | 修改某章的 `title` / `summary` / `srt`（竖屏成片用改后的内容） |
| GET | `/v1/jobs/{id}/files/{path}` | 下载章节视频、字幕、竖屏成片、`复核报告.md` |
| POST | `/v1/jobs/{id}/vertical` | 做 9:16 竖屏成片（切片任务 `done` 之后）。可选：`chapters`、`title_size`、`sub_size`、`title_color`、`sub_color`，以及上传 `title_font`、`sub_font`、`background`、`logo` |
| POST | `/v1/jobs/{id}/cancel`、DELETE `/v1/jobs/{id}` | 取消 / 删除 |
| GET | `/v1/jobs`、`/v1/jobs/{id}/log`、`/v1/health` | 列表、日志、环境检查 |
| GET | `/healthz` | 存活检查（不需要 Key） |

**同一时间只处理一个任务**，其余排队；服务重启后未完成的任务会从断点继续。
**文字稿先出**：`text_ready` 变成 `true` 时，标题、导读、字幕已经可以取、可以改，视频还在切。

### 调用示例
```bash
KEY=你的Key; HOST=http://服务器:8000
# 1 提交
curl -H "Authorization: Bearer $KEY" -F file=@直播回放.mp4 -F target=120-210 $HOST/v1/jobs
# 2 查进度（把 JOB 换成上一步返回的 id）
curl -H "Authorization: Bearer $KEY" $HOST/v1/jobs/JOB
# 3 取章节
curl -H "Authorization: Bearer $KEY" $HOST/v1/jobs/JOB/chapters
# 4 下载第 1 章视频
curl -H "Authorization: Bearer $KEY" -o 01.mp4 "$HOST/v1/jobs/JOB/files/01_xxx/01_xxx.mp4"
```

## 3. 配置（`code/config.json`，只写要改的项）

| 项 | 默认 | 说明 |
|---|---|---|
| `api_keys` | 安装时随机生成 | 允许的 Key 列表（也可用环境变量 `SMARTSLICE_API_KEYS=a,b`） |
| `host` / `port` | 0.0.0.0 / 8000 | 监听地址 |
| `data_dir` | `data/` | 任务文件存放处（需要足够空间，一小时视频约 10GB） |
| `allowed_input_dirs` | `[]` | 允许 `video_path` 读取的目录；不配就只能上传或给链接 |
| `default_target` | `[120, 210]` | 默认每段时长(秒)，`null`=按话题分 |
| `max_upload_gb` | 20 | 单文件上传上限 |
| `asr_device` | `auto` | 语音识别设备：`auto`/`cuda:0`/`cpu` |
| `asr_dtype` | `auto` | `auto`（显卡 bfloat16，CPU float32）/ `float16` / ... |
| `asr_batch` | 2 | 识别批大小；CPU 内存充足时可调大 |
| `llm_model` / `emb_model` / `ollama_url` | qwen3:8b / qwen3-embedding:0.6b / localhost:11434 | 分章用的模型与 Ollama 地址（Ollama 可在别的机器） |

**安全**：不要把服务直接暴露到公网；放在内网，或前面加 Nginx + HTTPS。`config.json` 里有 Key，已被 `.gitignore` 排除，不要提交。

## 4. 待验证（在目标机器上）

1. `torch` + `qwen-asr` 能否在 RISC-V CPU 上加载并识别（`asr_device=cpu`）；识别 1 小时音频要多久。
2. Ollama（spacemit-ollama）下 `qwen3:8b` 的生成速度——纠错是逐句调用，约 400 句/小时，速度决定总耗时。
3. ffmpeg 的 CPU 编码速度（切视频、竖屏合成都是 libx264 软编码）。
4. 默认字幕字体用系统里的 Noto Sans CJK（`fonts-noto-cjk`），竖屏成片出来看字体是否正常。
