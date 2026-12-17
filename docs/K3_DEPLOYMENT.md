# K3 部署与安全更新

## 环境

应用运行在已有的 Debian 13 riscv64 容器。容器使用 host 网络，不需要特权模式或宿主机目录挂载。宿主机管理 FlashCLI、FlashRT 和模型权重，应用通过三个独立 HTTP 端口访问服务。模型按阶段切换。

## 更新现有容器

先在宿主机检查容器。以下命令使用现有容器名。

~~~bash
CONTAINER=k3-ai-host
docker inspect --format '{{.Name}} {{.HostConfig.NetworkMode}} {{.HostConfig.Privileged}} {{json .Mounts}}' "$CONTAINER"
docker exec -it "$CONTAINER" bash
~~~

以下在容器内执行。输入现有应用目录，保留原源码、配置、虚拟环境、素材和历史任务。新版本克隆到同级新目录。

~~~bash
set -e
read -r -p "Existing application directory: " APP
APP=$(realpath "$APP")
test -d "$APP/code"
NEW="${APP%/}.update-$(date +%Y%m%d-%H%M%S)"
test ! -e "$NEW"
command -v git
git clone --branch main --single-branch https://github.com/liwenzhonhg-arch/auto-slice.git "$NEW"
git -C "$NEW" rev-parse HEAD
git -C "$NEW" status --short --branch
~~~

如果容器没有 Git，可由容器管理员使用 APT 安装 `git` 后再执行克隆。不要将含私有配置的旧目录加入 Git。

保留现有配置及其数据目录。下面按标准虚拟环境路径读取旧配置，实际路径不同请先调整 `OLDPY`。如服务原来使用 `FLASHRT_CONFIG`，继续使用该文件。

~~~bash
OLDPY="$APP/runtime/venv/bin/python"
CFG="${FLASHRT_CONFIG:-$APP/code/config.json}"
test -x "$OLDPY"
test -f "$CFG"
CFG=$(realpath "$CFG")
DATA=$(FLASHRT_CONFIG="$CFG" "$OLDPY" -c 'import sys; sys.path.insert(0,sys.argv[1]); import config; print(config._cfg["data_dir"])' "$APP/code")
LOG=$(FLASHRT_CONFIG="$CFG" "$OLDPY" -c 'import sys; sys.path.insert(0,sys.argv[1]); import config; print(config._cfg["log_dir"])' "$APP/code")
export FLASHRT_CONFIG="$CFG" FLASHRT_DATA_DIR="$DATA" FLASHRT_LOG_DIR="$LOG"
export FLASHRT_VENV="$APP/runtime/venv"
if ! "$FLASHRT_VENV/bin/python" "$NEW/code/envcheck.py" --local-only; then
  export FLASHRT_VENV="$NEW/runtime/venv"
  bash "$NEW/install_flashrt.sh"
  "$FLASHRT_VENV/bin/python" "$NEW/code/envcheck.py" --local-only
fi
~~~

已有环境只做检查。检查失败时在新目录建立独立环境，原虚拟环境仍保留。

若使用自定义术语文件，将 `FLASHRT_CUSTOM_TERMS_FILE` 设为原文件的绝对路径。确认旧任务已完成或取消，停止原 Auto-Slice 服务后，在同一容器终端启动新版本。沿用原服务的 API Key 环境变量或配置。

~~~bash
cd "$NEW"
read -r -s -p "Auto-Slice API key: " KEY
echo
export SMARTSLICE_API_KEYS="$KEY"
bash start_flashrt.sh
~~~

在另一宿主机终端检查服务。失败时停止新服务，使用原目录及原配置启动旧服务。新目录和旧任务均保留。

~~~bash
curl -fsS http://127.0.0.1:8000/healthz
~~~

如监听端口有自定义配置，使用实际端口。带应用鉴权访问 `/v1/health` 可检查模型。模型仅需在相应阶段运行。

## 分阶段运行

在容器内设置视频和一个新的输出目录。宿主机各自终端按已确认的 FlashCLI 帮助启动对应服务，保持端口与本地配置一致。每阶段完成后再切换模型。

在宿主机查看当前版本的帮助和端口。以下启动示例分别在对应的宿主机终端执行，模型引用仅在本地输入。

~~~bash
ss -ltn '( sport = :8790 or sport = :8791 or sport = :8792 )'
read -r -p "ASR bundle: " ASR
flashcli serve "$ASR" --help
flashcli serve "$ASR" --host 127.0.0.1 --port 8790 --accuracy-level 0.99
~~~

~~~bash
read -r -p "LLM bundle: " LLM
flashcli serve "$LLM" --help
flashcli serve "$LLM" --host 127.0.0.1 --port 8791 --accuracy-level 0.99 --max-seq 4096
~~~

~~~bash
read -r -p "Embedding bundle: " EMB
flashcli serve "$EMB" --help
flashcli serve "$EMB" --host 127.0.0.1 --port 8792 --accuracy-level 0.99
~~~

先确认本机帮助支持这些参数。切换前在自行启动的模型终端按 Ctrl+C，确认对应阶段已完成。

~~~bash
read -r -p "Video path: " VIDEO
read -r -p "New output path: " OUT
PY="$FLASHRT_VENV/bin/python"
"$PY" "$NEW/code/run.py" "$VIDEO" "$OUT" --stop-after 1
# Switch to LLM on the host
read -r -p "Press Enter after starting the LLM: "
"$PY" "$NEW/code/run.py" "$VIDEO" "$OUT" --from-stage 2 --stop-after 3
# Switch to Embedding on the host
read -r -p "Press Enter after starting Embedding: "
"$PY" "$NEW/code/run.py" "$VIDEO" "$OUT" --from-stage 4 --stop-after 4 --chapter-phase plan
# Switch to LLM on the host
read -r -p "Press Enter after starting the LLM: "
"$PY" "$NEW/code/run.py" "$VIDEO" "$OUT" --from-stage 4 --stop-after 4 --chapter-phase describe
"$PY" "$NEW/code/run.py" "$VIDEO" "$OUT" --from-stage 5
~~~

默认目标为 120 至 210 秒。自定义时每次运行都传相同的 `--target-min` 和 `--target-max`，纯语义模式每次传 `--semantic-only`。HTTP 任务的 `target` 可填 `120-210` 或 `none`，省略时使用配置默认值。

## 复用旧任务

选择旧任务的输出目录和一个尚不存在的新目录。首次运行传入 `--reuse-from`，后续阶段使用同一新目录并省略该参数。旧目录不会修改。

~~~bash
read -r -p "Old output directory: " OLD_OUT
read -r -p "New output directory: " NEW_OUT
"$PY" "$NEW/code/run.py" "$VIDEO" "$NEW_OUT" --reuse-from "$OLD_OUT" --stop-after 1
~~~

检查新目录内 `_中间文件/cache_import.json`。ASR 需通过视频、模型配置、实现版本和阶段产物哈希校验。向量需通过产物哈希、模型配置和实现版本校验，并在分章时核对文本。无法复用的阶段会重新运行。旧任务的人工标题和字幕留在原目录，需人工选择是否带到新结果。

## 验收

检查章节时长、低置信度切点、字幕和视频可解码性。保存 `task_metrics.json` 和 `_中间文件/metrics.jsonl`，分别比较单句与批量纠错。单句基线使用 `FLASHRT_CORRECTION_BATCH_SIZE=1`，批量默认 5，使用不同输出目录。服务端未提供的速度指标为 null。

宿主机用 `free -h` 和对应服务进程的 `/proc/<PID>/smaps_rollup` 观察内存。容器统计不能代表宿主机模型内存。真实 K3 性能须在部署后实测。
