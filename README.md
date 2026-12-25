# Auto-Slice V4.5.1

V4.5.1 把日常入口收敛到 `autoslice`、`autoslice --help`、`autoslice --version` 和 `autoslice resume`。容器内一次安装命令链接后，从任意目录启动；首次运行配置并检查环境，后续复用保存的配置。宿主机 Model Manager 继续使用现有用户服务和阶段调度。

- [V4.5.1 CLI 安装与使用](docs/V4.5.1_CLI_DEPLOYMENT.md)
- [V4.5.1 本地测试与 K3 验收边界](docs/V4.5.1_TEST_REPORT.md)

# Auto-Slice V4.5 LLM 工作流专项

V4.5 在独立分支重构 LLM 纠错、完整 Prompt 预算、批量策略、模型 adapter 和独立 LLM-only Benchmark。Hybrid 是默认关闭的实验模式；不包含 K3 实测性能或质量结论。

- [V4.5 源码审计](docs/V4.5_SOURCE_AUDIT.md)
- [V4.5 架构说明](docs/V4.5_ARCHITECTURE.md)
- [V4.5 纠错优化](docs/V4.5_LLM_OPTIMIZATION.md)
- [V4.5 LLM Benchmark](docs/V4.5_BENCHMARK.md)
- [V4.5 测试报告](docs/V4.5_TEST_REPORT.md)
- [V4.5 K3 部署与回退](docs/V4.5_DEPLOYMENT.md)

# Auto-Slice V4.4

V4.3.1 增加 ASR 时间戳分级容错、有限诊断、旧任务部分缓存校验恢复和独立短音频诊断。默认兼容模式允许使用经过验证的句级时间戳，分块估算须显式选择。K3 异常原始响应尚未取得，真实故障仍需现场验证。

K3 更新、恢复与诊断步骤见 [CLI 使用指南](docs/CLI_AGENT.md#v431-更新与故障恢复)。

V4.3 增加面向 K3 的中文终端工作台。它复用 V4 调度器、模型管理器和缓存，支持单视频、批量任务、模型预设、计划确认、进度、取消与恢复。V4.2 GUI 和 HTTP 接口继续保留。

首次配置和 K3 容器更新见 [CLI 使用指南](docs/CLI_AGENT.md)。配置完成后，在容器内运行

~~~bash
bash bin/start_cli.sh
~~~

环境检查使用 `bash bin/doctor_cli.sh`。测试范围见 [TEST_REPORT.md](TEST_REPORT.md)。

## V4.2 Linux 工作台

V4.2 提供离线中文 Web 工作台。可上传或选择素材、配置各阶段模型、预览执行计划、查看队列和结果。工作台沿用 V4.1 的模型管理器和调度器。

Linux 启动、容器网络、鉴权及桌面入口见 [Linux 工作台指南](docs/LINUX_GUI.md)。界面与 API 的实现见 [ARCHITECTURE.md](ARCHITECTURE.md)，验证范围见 [TEST_REPORT.md](TEST_REPORT.md)。V4.3 的 K3 实机验收尚未完成。

容器 root 可直接启动脚本。脚本会创建或复用普通用户并降权。Demo 在容器内使用模拟模型，Production 连接宿主机已启动的 Model Manager。

V4.4 增加全局命令安装和宿主机 Model Manager 用户服务，见 [V4.4 部署与日常启动](docs/V4.4_DEPLOYMENT.md)。

LLM 固定 Prompt 的 HTTP、streaming、冷启动和热模型测量方法见 [V4.4 LLM 性能诊断](docs/V4.4_LLM_BENCHMARK.md)。

纠错批量、长章节摘要压缩和双模型驻留配置见 [V4.4 部署与日常启动](docs/V4.4_DEPLOYMENT.md)。

源码审计与当前性能证据边界见 [V4.4 源码审计](docs/V4.4_SOURCE_AUDIT.md)，测试范围和结果见 [V4.4 测试报告](docs/V4.4_TEST_REPORT.md)。

V4.4.1 独立开发分支新增 SSE 代理、LLM 参数证据和可选 Token/Prompt/批量优化。源码路径见 [V4.4.1 源码审计](docs/V4.4.1_LLM_SOURCE_AUDIT.md)，选项与回退见 [V4.4.1 优化说明](docs/V4.4.1_LLM_OPTIMIZATION.md)，隔离试验见 [V4.4.1 Benchmark 方案](docs/V4.4.1_BENCHMARK.md)，验证边界见 [V4.4.1 测试报告](docs/V4.4.1_TEST_REPORT.md)。

~~~bash
cd /workspace/apps/auto-slice-v4.2
export AUTOSLICE_PYTHON=/workspace/venvs/auto-slice-v4.2/bin/python
bash bin/start_gui_demo.sh
~~~

Demo 按 Ctrl+C 退出。生产启动、停止、更新及配置步骤见 [Linux 工作台指南](docs/LINUX_GUI.md)。

V4 在 V3 的处理算法上增加宿主机模型管理和批量调度。项目独立保存在新目录，原有版本、素材和历史结果无需改动。

本地基线为 V3 开发提交 `43d37fc38e876eb64e710e2fd57eb522c5a8b0ef`。当前开发机无法认证访问 K3 宿主机，容器中的实际提交和网络模式仍需现场核对。验证范围见 [TEST_REPORT.md](TEST_REPORT.md)。

## 功能

- 单视频优先完成当前任务。批量模式先完成全部预处理，再按 ASR、纠错、向量规划、导读和标题、导出分组运行。
- 模型由宿主机普通用户启动。管理器默认串行切换并等待受管进程组退出；配置保守峰值估算和系统内存预留后可启用双模型驻留。
- 纠错支持 standard/optimized/fast/off、full/sparse 和固定/自适应批量。optimized 只提交局部替换并验证原文片段，响应不合规时回退到 standard。
- 沿用 V3 的分章算法、字幕、视频和竖屏导出。音频仍自动进入时间戳模式。
- 任务状态、阶段记录、取消、重试和缓存保存在输出根目录的 `.auto-slice-v4` 中。每个任务的结果目录包含 V3 产物和 `task_metrics_v4.json`。
- 创建任务时可选择模型和参数，按阶段覆盖默认模型。执行前可预览计划并保存预设。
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

V4 任务启动前会校验计划使用的模型权重。为每个模型填写 `weights`，并在 `argv` 中使用对应的绝对文件路径或包含该文件的模型目录。多文件权重需逐个填写 SHA-256。可在宿主机使用 `sha256sum` 获取哈希。旧配置缺少权重固定值时，请先补齐。管理器仍支持原有角色接口，V4 调度器会拒绝使用未校验的计划模型。

需要注册多个模型时，将 [config/model-registry.example.json](config/model-registry.example.json) 的 `model_registry` 对象合并到宿主机 `manager.json`。示例路径、哈希、模型 ID、版本和 FlashCLI 参数都需要按现场替换。每个注册项声明 `role`、`model_id`、`revision`、`weights` 和固定 `argv`，并复用该角色的监听地址。修改配置后按原方式停止并重新启动管理器。

`parameters` 只列出该模型实际支持的参数。`flag` 将校验后的值作为独立参数传给宿主机进程，`app` 设置 V3 已支持的应用参数。数值范围和字符串选项由宿主配置声明。布尔 flag 默认以 `true` 或 `false` 作为独立值传入；`switch: true` 表示布尔开关仅在启用时追加 flag。请先用现场的 `flashcli serve --help` 核对参数名称和格式。容器无法传入命令或模型文件路径。

启动时先核对模型列表，再发送一次短推理请求验证服务。ASR 默认使用一秒 PCM 音调。若模型要求真实语音，可在 `asr` 配置中添加 `probe_audio`，指向宿主机上不超过 2 MiB 的 WAV 文件。预热耗时单独记录，并计入冷启动时间。

监听地址、端口和模型路径须固定在注册项的 `argv` 中。动态参数不能覆盖这些选项，也不能与已有启动参数重复。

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
export AUTOSLICE_PYTHON=/workspace/venvs/auto-slice-v4.2/bin/python

bash bin/start_v4.sh single /workspace/materials/auto-slice/video.mp4 /workspace/results/auto-slice/v4-single
bash bin/start_v4.sh batch /workspace/materials/auto-slice/*.mp4 \
  --out-root /workspace/results/auto-slice/v4-batch --chapter-mode strict
bash bin/start_v4.sh status --out-root /workspace/results/auto-slice/v4-batch
~~~

音频批量可传入 `*.flac`。视频可使用 `--timestamps-only`，音频可用 `--descriptions` 开启导读。`--semantic-only` 关闭目标时长，`--target-min` 和 `--target-max` 必须同时提供。纠错配置继续使用 V3 的 `FLASHRT_CORRECTION_MODE`、`FLASHRT_CORRECTION_OUTPUT` 等参数。

## 任务模型和执行计划

先查看宿主机已注册的模型和参数定义

~~~bash
python3 code/models_v4.py list
~~~

复制 [config/task-models.example.json](config/task-models.example.json) 并按注册 ID 修改。`models` 设置 ASR、LLM、Embedding 的默认项，`stages` 可分别覆盖 `asr`、`correction`、`plan`、`describe`、`titles`。纠错、导读和标题都使用 LLM。未填写的阶段使用对应角色的默认项。任务配置不包含命令或凭据。

~~~bash
python3 code/models_v4.py preset-save daily config/task-models.example.json
python3 code/models_v4.py preset-list
python3 code/models_v4.py preset-show daily
bash bin/start_v4.sh single /workspace/materials/auto-slice/video.mp4 \
  /workspace/results/auto-slice/v4-single --preset daily --plan
bash bin/start_v4.sh batch /workspace/materials/auto-slice/*.mp4 \
  --out-root /workspace/results/auto-slice/v4-batch --preset daily --plan
~~~

`--plan` 输出模型版本、参数、阶段和预计加载顺序，不启动模型。确认后去掉 `--plan` 执行。缓存和是否有语音会影响实际阶段，调度时会再次判断。也可使用 `--model-config FILE` 直接传入配置。预设保存在 `AUTOSLICE_PRESET_DIR` 指定的目录，默认使用当前用户的 `~/.config/auto-slice-v4/presets`。预设保存已验证的版本、参数和权重指纹。模型变更后需重新保存。

批量任务可为每个视频单独配置。每个 JSON 任务沿用 V3 的 `video`、`out` 等字段，额外支持 `model_config` 或已验证的 `model_snapshot`。任务自己的配置优先于命令行默认配置。`--manifest FILE` 接受包含媒体或任务 JSON 路径的数组，路径相对于清单文件。

~~~json
{
  "video": "/workspace/materials/auto-slice/video.mp4",
  "model_config": {
    "stages": {
      "correction": {"id": "llm-editor", "parameters": {"tokens": 512}}
    }
  }
}
~~~

~~~bash
bash bin/start_v4.sh batch --manifest jobs.json --out-root /workspace/results/auto-slice/v4-batch
~~~

任务快照保存在调度状态中，输出根目录的 `.auto-slice-v4/plans` 保存启动时的计划。恢复时会重新核对模型版本、权重和配置。配置变更需使用新输出目录，或重新选择原配置恢复。切换失败后可用 `--retry-failed` 重试，已完成的任务会跳过。`--retry-cancelled` 可恢复取消的任务。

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

V4 HTTP 接口均使用现有 Bearer API Key。单视频 `POST /v1/jobs` 的表单可传 `model_config` JSON 字符串或 `model_preset` 名称。批量创建和计划预览使用 JSON，示例如下。

~~~json
{
  "mode": "batch",
  "items": [
    {"video_path": "/workspace/materials/auto-slice/a.mp4"},
    {"video_path": "/workspace/materials/auto-slice/b.mp4", "model_preset": "daily"}
  ],
  "model_preset": "daily"
}
~~~

| 接口 | 用途 |
| --- | --- |
| `GET /v1/models` | 查看注册模型和参数 |
| `GET /v1/model-presets` | 列出预设 |
| `PUT /v1/model-presets/{name}` | 使用任务模型配置 JSON 保存预设 |
| `GET /v1/model-presets/{name}` | 查看预设快照 |
| `DELETE /v1/model-presets/{name}` | 删除预设 |
| `POST /v1/plans/preview` | 预览单视频或批量计划 |
| `POST /v1/batches` | 创建批量任务 |
| `GET /v1/jobs/{id}` | 查看阶段、模型和进度 |
| `GET /v1/jobs/{id}/batch` | 查看批次报告 |
| `POST /v1/jobs/{id}/batch/retry` | 重试指定失败或取消的任务，JSON 使用 `task_ids` 数组 |
| `GET /v1/manager/status` | 查看宿主机当前运行模型 |

预览的 `mode` 可为 `single` 或 `batch`。单视频需提供一个 `items`。批量接口要求 `video_path` 位于服务配置的 `allowed_input_dirs`。每项可覆盖 `model_config` 或 `model_preset`。可选字段包括 `timestamps_only`、`descriptions`、`no_subtitles`、`chapter_mode` 和 `target`。现有任务查询、取消、恢复和文件下载接口继续可用。

上传或下载视频前也可省略 `items`，传入 `mode`、`model_config` 或 `model_preset`，以及 `timestamps_only`、`descriptions`。此时返回一个任务模板的加载顺序，媒体类型和缓存命中需在执行时确认。

停止宿主机管理器时执行

~~~bash
bash "$V4_HOST/bin/stop_manager.sh" "$CONF/manager.json"
~~~

停止操作等待正在执行的请求结束并关闭本应用拥有的模型进程。应用服务在前台运行，使用 Ctrl+C 停止。任务取消和重试可通过上述命令或原有服务接口完成。

## 验证

~~~bash
bash bin/test_v4.sh
~~~

测试需要 Linux、项目依赖和 FFmpeg。容器 root 执行测试时会自动降权。测试使用模拟模型进程，不需要 K3。真实硬件对照可在现场使用同一素材和配置运行

~~~bash
python3 scripts/benchmark_v3_v4.py /workspace/materials/auto-slice/video.mp4 \
  --v3-project /workspace/apps/auto-slice-v3 \
  --output /workspace/results/auto-slice/v3-v4-benchmark-new \
  --manager-url "$AUTOSLICE_MANAGER_URL" --token-file "$AUTOSLICE_MANAGER_TOKEN_FILE" \
  --conditions "K3, record model revisions and warm-up conditions"
~~~

基准通过同一管理器运行 V3 原有流程和 V4 批次，模型按请求启动。多份素材可同时传入。用 `--order v4-first` 在另一个新目录复测顺序影响。脚本输出墙钟时间、阶段指标和可比性检查，切点、字幕、标题及术语准确性仍需人工复核。历史数据保留原样。

架构见 [ARCHITECTURE.md](ARCHITECTURE.md)，变更见 [CHANGELOG.md](CHANGELOG.md)。
