# K3 部署与联调

以下使用已有应用容器，先将 `CONTAINER` 设置为本机容器名。命令分别标明执行位置。三模型是否能同时驻留需观察宿主机实际内存。先按阶段启动模型可降低并发驻留需求。应用和模型服务默认只监听本机。

## 1. 检查宿主机与模型

在 K3 宿主机执行以下命令查看设备和容器状态。

```bash
read -r -p "Container name: " CONTAINER
uname -m
cat /etc/os-release
free -h
flashcli --version
docker inspect --format '{{.Name}} {{.HostConfig.NetworkMode}} {{.HostConfig.Privileged}} {{json .Mounts}}' "$CONTAINER"
docker stats --no-stream "$CONTAINER"
```

在宿主机设置 Bundle Ref 并查看当前 CLI 的专用帮助。以下帮助用于确认版本支持的参数、上下文预算和鉴权方式。

```bash
read -r -p "Authorized ASR bundle ref: " ASR
read -r -p "Authorized LLM bundle ref: " LLM
read -r -p "Authorized EMB bundle ref: " EMB
flashcli serve "$ASR" --help
flashcli serve "$LLM" --help
flashcli serve "$EMB" --help
```

以下是 serve 参数示例。确认本机帮助后，在宿主机的独立终端分别前台启动。先检查端口是否已被占用，遇到已有服务时选择其他端口并同步修改应用配置。

```bash
ss -ltn '( sport = :8790 or sport = :8791 or sport = :8792 )'
# ASR 终端
flashcli serve "$ASR" --host 127.0.0.1 --port 8790 --accuracy-level 0.99
# LLM 终端
flashcli serve "$LLM" --host 127.0.0.1 --port 8791 --accuracy-level 0.99 --max-seq 4096
# Embedding 终端
flashcli serve "$EMB" --host 127.0.0.1 --port 8792 --accuracy-level 0.99
```

每个终端需先设置对应的变量。按阶段运行时只启动当前所需服务。停止自己启动的前台服务可按 Ctrl+C，先确认没有任务正在使用它。

在宿主机查询实际 HTTP ID 和 ASR 限制。若服务设置了 Key，按其帮助为请求加上 Authorization 头，并在应用配置中填写对应 Key。

```bash
curl -fsS http://127.0.0.1:8790/v1/audio/spec
curl -fsS http://127.0.0.1:8791/v1/models
curl -fsS http://127.0.0.1:8792/v1/models
```

准备有权使用的短音频，将其路径设为 `WAV`。将下列请求中的模型 ID 替换为服务实际返回的 ID。以下请求用于独立核对实际返回结构。模型 ID 以查询结果为准。

```bash
curl -fsS http://127.0.0.1:8790/v1/audio/transcriptions \
  -F "file=@$WAV" \
  -F "model=<ASR_HTTP_MODEL_ID>" \
  -F response_format=verbose_json \
  -F 'timestamp_granularities[]=word' -F 'timestamp_granularities[]=segment'
curl -fsS http://127.0.0.1:8791/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"<LLM_HTTP_MODEL_ID>","stream":false,"max_tokens":64,"messages":[{"role":"user","content":"用一句话介绍视频字幕。"}]}'
curl -fsS http://127.0.0.1:8792/v1/embeddings \
  -H 'Content-Type: application/json' \
  -d '{"model":"<EMBEDDING_HTTP_MODEL_ID>","input":["第一句","第二句"]}'
```

ASR 检查文本、segments、words 和 x_gateway。LLM 检查 choices、message 和 usage。Embedding 检查 data 的 index、数量和维度。若参数不支持，先核对对应 Bundle help 和返回错误，再调整配置。

宿主机可用 `free -h` 查看整体内存，使用 `ps -eo pid,ppid,rss,args` 找到自己的模型服务及子进程。可按 PID 读取 `/proc/<PID>/smaps_rollup` 的 Pss 和 Rss。多个进程的 RSS 相加可能重复计算共享页。`docker stats --no-stream "$CONTAINER"` 单独反映容器指标，不能作为宿主机模型的精确内存值。

## 2. 获取代码与安装

在宿主机进入已有容器。下方使用已公开的独立仓库和 `main` 分支。

```bash
docker exec -it "$CONTAINER" bash
```

以下命令在容器内执行。检查现有项目和虚拟环境，先保留未提交的修改和配置。

```bash
read -r -p "Existing application path: " APP
PARENT=$(dirname "$APP")
REPO=https://github.com/liwenzhonhg-arch/auto-slice.git
BRANCH=main
ls -la "$APP"
test ! -d "$APP/.git" || git -C "$APP" status --short --branch
test ! -x "$APP/runtime/venv/bin/python" || "$APP/runtime/venv/bin/python" --version
```

如已有干净 Git 工作区，可获取目标分支并仅执行快进。发生分支分歧或存在未提交修改时先保留现场，核对后使用下方暂存方式。

```bash
git -C "$APP" fetch "$REPO" "$BRANCH"
git -C "$APP" merge --ff-only FETCH_HEAD
```

如现有目录不是 Git 工作区，先克隆到同级暂存目录。保留现有 runtime 和 data。下例备份已有源码，再从 Git 归档展开新源码。执行前先检查暂存仓库的文件清单，确认应用已停止且备份空间足够。

```bash
STAGE=$(mktemp -d "$PARENT/auto-slice-src.XXXXXX")
git clone --branch "$BRANCH" --single-branch "$REPO" "$STAGE"
git -C "$STAGE" rev-parse HEAD
git -C "$STAGE" ls-files
BACKUP=$(mktemp -d "$PARENT/auto-slice-backup.XXXXXX")
for name in README.md docs tests requirements.txt install_flashrt.sh start_flashrt.sh 素材 .gitignore .gitattributes; do
  if [ -e "$APP/$name" ]; then cp -a "$APP/$name" "$BACKUP/"; fi
done
if [ -d "$APP/code" ]; then mv "$APP/code" "$BACKUP/code-original"; fi
git -C "$STAGE" archive HEAD | tar -xf - -C "$APP"
```

备份可能包含原配置，保留在容器内受限目录。旧配置中的模型字段已变化，请按新示例手动迁移需要的设置。暂存仓库可保留供后续获取更新。

在容器内安装应用依赖，脚本复用 `runtime/venv`，缺少的 Debian 软件包只在容器内安装。无需重装基础 Python 或 Node.js。

```bash
cd "$APP"
bash install_flashrt.sh
test -f code/config.json || cp code/config.flashrt.example.json code/config.json
```

编辑 `code/config.json` 中的模型地址、HTTP ID、模型版本标识和上下文限制。版本标识用于缓存，可使用本地标签，模型变更时同步更新。环境变量 `FLASHRT_<配置项大写>` 优先于文件。可通过 `FLASHRT_DATA_DIR` 和 `FLASHRT_LOG_DIR` 指定容器内的任务及日志目录。

## 3. 连通性与启动

容器内执行以下命令，确认 host 网络能够访问宿主机服务。缺少某个模型时仍可启动应用，阶段运行时会检查对应服务。

```bash
curl -fsS http://127.0.0.1:8790/v1/audio/spec
curl -fsS http://127.0.0.1:8791/v1/models
curl -fsS http://127.0.0.1:8792/v1/models
runtime/venv/bin/python code/envcheck.py
read -r -s -p "Auto-Slice API Key: " KEY
export SMARTSLICE_API_KEYS="$KEY"
bash start_flashrt.sh
```

在另一个终端检查 `curl -fsS http://127.0.0.1:8000/healthz`。带 Key 访问 `/v1/health` 可查看各模型检查。需要局域网访问时，在配置中显式修改 `host`，并配置 API Key 和适当的网络访问控制。默认无 Key 时服务拒绝启动。

## 4. 视频切片与结果

在能访问服务的终端设置 `KEY`、`VIDEO` 和 `HOST`。上传视频后把返回的 id 设为 `JOB`。

```bash
HOST=http://127.0.0.1:8000
curl -fsS -H "Authorization: Bearer $KEY" -F "file=@$VIDEO" -F target=120-210 "$HOST/v1/jobs"
curl -fsS -H "Authorization: Bearer $KEY" "$HOST/v1/jobs/$JOB"
curl -fsS -H "Authorization: Bearer $KEY" "$HOST/v1/jobs/$JOB/log"
curl -fsS -H "Authorization: Bearer $KEY" "$HOST/v1/jobs/$JOB/chapters"
```

`chapters` 返回的 `video`、`vertical` 是相对文件路径。用 `/v1/jobs/$JOB/files/{path}` 下载，中文路径需 URL 编码。章节可通过 PUT 修改。任务完成后可调用竖屏接口。

```bash
curl -fsS -H "Authorization: Bearer $KEY" -X POST "$HOST/v1/jobs/$JOB/vertical"
```

任务目录位于 `data_dir/jobs/$JOB`，日志在其中的 `log.txt`。切片结果和 `task_metrics.json` 位于 `out`，逐请求记录位于 `out/_中间文件/metrics.jsonl`。竖屏任务的指标保存在对应任务目录。应用日志位于 `log_dir`。

## 5. 分阶段运行

在容器内设置本地视频和新的输出目录，按下列顺序运行。每次保持相同的输入、配置、源码和输出目录。

```bash
PY=runtime/venv/bin/python
"$PY" code/run.py "$VIDEO" "$OUT" --stop-after 1
# ASR 完成后，宿主机切换至 LLM
"$PY" code/run.py "$VIDEO" "$OUT" --from-stage 2 --stop-after 3
# 宿主机切换至 Embedding
"$PY" code/run.py "$VIDEO" "$OUT" --from-stage 4 --stop-after 4 --chapter-phase plan
# 宿主机切回 LLM
"$PY" code/run.py "$VIDEO" "$OUT" --from-stage 4 --stop-after 4 --chapter-phase describe
"$PY" code/run.py "$VIDEO" "$OUT" --from-stage 5
```

失败后修复对应服务，用相同命令重试。已校验的阶段和分段会复用。更换视频、模型配置或代码时使用新输出目录。服务任务失败或取消后也可调用 `POST /v1/jobs/$JOB/resume`。

结束时在运行 Auto-Slice 的前台终端按 Ctrl+C。容器、虚拟环境、任务结果和宿主机模型缓存均保留。需要停止自行启动的模型时，在各自的宿主机终端按 Ctrl+C。
