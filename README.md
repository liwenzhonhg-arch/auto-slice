# Auto-Slice V4

V4 在 V3 的处理算法上增加宿主机模型管理和批量调度。项目独立保存在新目录，原有版本、素材和历史结果无需改动。

本地基线为 V3 开发提交 `43d37fc38e876eb64e710e2fd57eb522c5a8b0ef`。当前开发机无法认证访问 K3 宿主机，容器中的实际提交和网络模式仍需现场核对。验证范围见 [TEST_REPORT.md](TEST_REPORT.md)。

## 功能

- 单视频优先完成当前任务。批量模式先完成全部预处理，再按 ASR、纠错、向量规划、导读和标题、导出分组运行。
- 模型由宿主机普通用户启动。管理器验证 HTTP 模型 ID，串行切换并等待受管进程组退出。
- 沿用 V3 的纠错提示词、standard/fast/off、full/sparse、分章算法、字幕、视频和竖屏导出。音频仍自动进入时间戳模式。
- 任务状态、阶段记录、取消、重试和缓存保存在输出根目录的 `.auto-slice-v4` 中。每个任务的结果目录包含 V3 产物和 `task_metrics_v4.json`。
- V3 没有独立翻译步骤。V4 未新增翻译模型或业务提示词。

## 准备

在宿主机核对环境和容器网络

~~~bash
uname -m
uname -r
docker inspect --format '{{.Name}} {{.HostConfig.NetworkMode}} privileged={{.HostConfig.Privileged}}' k3-ai-host
docker exec k3-ai-host sh -c 'uname -m; ls -d /workspace/apps/auto-slice*'
~~~

核对 V3 的提交、模型配置和 FlashCLI 帮助。现场路径以实际检查为准。保留 V1、V2、V3 和历史结果，在 `/workspace/apps/auto-slice-v4` 部署独立副本。宿主机运行管理器需要 `host/` 与 `v4_runtime/`，也可使用完整项目副本。

在宿主机选择仅当前用户可读的配置目录，复制示例并编辑实际参数

~~~bash
V4_HOST="$HOME/auto-slice-v4"
CONF="$HOME/.config/auto-slice-v4"
install -d -m 700 "$CONF"
cp -n "$V4_HOST/config/manager.example.json" "$CONF/manager.json"
python3 "$V4_HOST/host/create_token.py" "$CONF/manager.token"
command -v flashcli
flashcli serve --help
~~~

示例中的模型路径、HTTP 模型 ID、版本标识和 CLI 参数均需按现场填写。`argv` 使用完整参数数组，管理器不执行 shell。三个模型必须以前台方式运行，分别监听宿主机回环地址。`revision` 应随模型文件变化而更新，推荐使用文件内容哈希。管理器还会对启动参数和已知运行时环境变量生成指纹，供缓存校验使用。

启动时先核对模型列表，再发送一次短推理请求验证服务。ASR 默认使用一秒 PCM 音调。若模型要求真实语音，可在 `asr` 配置中添加 `probe_audio`，指向宿主机上不超过 2 MiB 的 WAV 文件。预热耗时单独记录，并计入冷启动时间。

若容器使用 Linux host 网络，默认 `127.0.0.1:8799` 即可。若使用桥接网络，将管理器 `listen_host` 改为宿主机桥接网关的具体地址，`allowed_clients` 限制为容器地址或所需网段，并按现场防火墙配置限制访问。容器的 `127.0.0.1` 此时指向容器自身。不要绑定所有网卡。

启动管理器

~~~bash
bash "$V4_HOST/bin/start_manager.sh" "$CONF/manager.json"
~~~

管理器只监听配置地址，使用令牌认证。通过已有的受控方式将令牌提供给容器。若项目已部署到容器，可在宿主机通过标准输入写入 V4 专用文件

~~~bash
docker exec -i k3-ai-host sh -c 'umask 077; set -C; cat > /workspace/apps/auto-slice-v4/config/manager.token' < "$CONF/manager.token"
~~~

容器中设置 `AUTOSLICE_MANAGER_TOKEN_FILE` 指向该文件，`AUTOSLICE_MANAGER_URL` 指向实际管理器地址。也可用受控环境变量 `AUTOSLICE_MANAGER_TOKEN`。不要把令牌提交到 Git。应用沿用 V3 的 Python 3.11 以上、FFmpeg、ffprobe 和 `requirements.txt` 依赖，可使用已有兼容虚拟环境。`AUTOSLICE_PYTHON` 可指定其 Python 路径。

## 运行

以下命令在容器内执行，路径需先核实

~~~bash
cd /workspace/apps/auto-slice-v4
export AUTOSLICE_MANAGER_URL=http://127.0.0.1:8799
export AUTOSLICE_MANAGER_TOKEN_FILE="$PWD/config/manager.token"
export AUTOSLICE_PYTHON=/workspace/apps/auto-slice/runtime/venv/bin/python

bash bin/start_v4.sh single /workspace/materials/auto-slice/video.mp4 /workspace/results/auto-slice/v4-single
bash bin/start_v4.sh batch /workspace/materials/auto-slice/*.mp4 \
  --out-root /workspace/results/auto-slice/v4-batch --chapter-mode strict
bash bin/start_v4.sh status --out-root /workspace/results/auto-slice/v4-batch
~~~

音频批量可传入 `*.flac`。视频可使用 `--timestamps-only`，音频可用 `--descriptions` 开启导读。`--semantic-only` 关闭目标时长，`--target-min` 和 `--target-max` 必须同时提供。纠错配置继续使用 V3 的 `FLASHRT_CORRECTION_MODE`、`FLASHRT_CORRECTION_OUTPUT` 等参数。

相同输入、配置和输出路径再次执行时，已完成且校验通过的任务自动跳过。失败任务使用 `--retry-failed` 重试，指定任务使用 `--retry TASK_ID`。取消后同样使用 `--retry TASK_ID` 恢复

~~~bash
bash bin/stop_v4.sh --out-root /workspace/results/auto-slice/v4-batch --task TASK_ID
bash bin/stop_v4.sh --out-root /workspace/results/auto-slice/v4-batch --batch BATCH_ID
bash bin/start_v4.sh status --out-root /workspace/results/auto-slice/v4-batch --batch BATCH_ID
~~~

单视频可用 `--reuse-from OLD_OUTPUT` 将校验通过的旧缓存导入新输出目录。原目录保持只读。模型 ID、版本、启动指纹、设置或文本不匹配时重新计算。V3 未记录启动指纹时默认重新计算。确认旧 `*_bundle`、模型 ID、启动参数及运行时设置与当前一致后，可同时传 `--trust-legacy-runtime-config`。配置或源码变化导致输出身份不同，应选择新的输出目录。

HTTP 服务沿用 V3 的任务、章节、文件和竖屏接口。启动时设置 `SMARTSLICE_API_KEYS` 或 V3 配置中的 `api_keys`，执行

~~~bash
bash bin/start_service_v4.sh
~~~

停止宿主机管理器时执行

~~~bash
bash "$V4_HOST/bin/stop_manager.sh" "$CONF/manager.json"
~~~

停止操作等待正在执行的请求结束并关闭本应用拥有的模型进程。应用服务在前台运行，使用 Ctrl+C 停止。任务取消和重试可通过上述命令或原有服务接口完成。

## 验证

~~~bash
bash bin/test_v4.sh
~~~

测试需要 Linux 普通用户、V3 依赖和 FFmpeg。测试使用模拟模型进程，不需要 K3。真实硬件对照可在现场使用同一素材和配置运行

~~~bash
python3 scripts/benchmark_v3_v4.py /workspace/materials/auto-slice/video.mp4 \
  --v3-project /workspace/apps/auto-slice-v3 \
  --output /workspace/results/auto-slice/v3-v4-benchmark-new \
  --manager-url "$AUTOSLICE_MANAGER_URL" --token-file "$AUTOSLICE_MANAGER_TOKEN_FILE" \
  --conditions "K3, record model revisions and warm-up conditions"
~~~

基准通过同一管理器运行 V3 原有流程和 V4 批次，模型按请求启动。多份素材可同时传入。用 `--order v4-first` 在另一个新目录复测顺序影响。脚本输出墙钟时间、阶段指标和可比性检查，切点、字幕、标题及术语准确性仍需人工复核。历史数据保留原样。

架构见 [ARCHITECTURE.md](ARCHITECTURE.md)，变更见 [CHANGELOG.md](CHANGELOG.md)。
