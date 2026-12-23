# V4.3 K3 CLI 工作台

## V4.3.1 更新与故障恢复

### 容器更新

先在 CLI 菜单 4 确认没有正在运行的任务。退出 CLI 后台任务仍会继续。宿主机执行

~~~bash
docker exec -it k3-ai-host bash
~~~

如果现有目录是 `feature/v4.3-cli-agent` 的 Git 工作区，在容器内执行以下命令。命令在分支或提交不符合预期时停止。

~~~bash
cd /workspace/apps/auto-slice-v4.2
test "$(git branch --show-current)" = feature/v4.3-cli-agent || exit 1
test "$(git rev-parse HEAD)" = 549696b4151890fae50f0b704c4582e9d8e668ba || exit 1
git diff --quiet && git diff --cached --quiet || exit 1
git fetch origin feature/v4.3-cli-agent
git merge --ff-only FETCH_HEAD
git rev-parse HEAD
bash bin/doctor_cli.sh
bash bin/start_cli.sh
~~~

如果原目录不是对应的干净 Git 工作区，可在容器内克隆独立目录。保留原目录，沿用已有 CLI 配置和虚拟环境。

~~~bash
APP=/workspace/apps/auto-slice-v4.3.1
test ! -e "$APP" || exit 1
git clone --branch feature/v4.3-cli-agent --single-branch \
  https://github.com/liwenzhonhg-arch/auto-slice.git "$APP"
cd "$APP"
bash bin/doctor_cli.sh
bash bin/start_cli.sh
~~~

本次无宿主机管理器代码或配置变更。无需重启管理器、重建容器或重新安装依赖。更新后请核对 `git rev-parse HEAD` 与交付提交一致。

### 恢复失败任务

菜单 6 可从任务历史恢复，也可选择从 V4.3 旧输出恢复。没有历史记录时使用后者，输入旧输出目录及原始素材绝对路径，选择原模型配置和兼容模式。程序核对素材、模型配置、预处理哈希和各分段时间戳，在新的相邻目录保存结果。已校验的成功分段复用，损坏或无法证明质量的分段重新识别。旧缓存没有逐段内容哈希，迁移会做结构和时间校验，不能证明历史文本未被人工改动。

例如旧输出为 `/workspace/results/auto-slice-v4.3/4-4ce9389b41c4`，原始素材为 `/workspace/materials/auto-slice/audio/4.flac`。新输出路径会在确认计划前显示。若模型或配置不匹配，程序停止迁移，请使用原配置或创建新任务。原目录保持不变。

### 短音频 ASR 诊断

菜单 8 可选择模型、参数、区间和是否保存原始响应。也可在容器中执行

~~~bash
bash bin/diagnose_asr.sh --list-models
bash bin/diagnose_asr.sh --audio /workspace/materials/auto-slice/audio/4.flac \
  --start 0 --duration 20 --variant asr
~~~

已知失败分段编号时，使用从 0 开始的编号复测原区间

~~~bash
bash bin/diagnose_asr.sh --audio /workspace/materials/auto-slice/audio/4.flac \
  --segment-from /workspace/results/auto-slice-v4.3/4-4ce9389b41c4 --segment 0
~~~

将 `0` 替换为诊断日志中的实际分段编号。旧版没有诊断日志时，可查看任务日志最后一条 `进度 N/M`，下一段的编号为 `N`，尚未完成任何段时从 `0` 开始。`--segment-from` 会核对素材哈希。`--variant` 可重复，用 `ID=JSON` 指定已声明参数。以下示例仅在列表声明 `accuracy` 时适用

~~~bash
bash bin/diagnose_asr.sh --audio /workspace/materials/auto-slice/audio/4.flac \
  --start 0 --duration 20 --variant 'asr={"accuracy":0.99}' --variant 'asr={"accuracy":0.95}'
~~~

每次诊断输出独立目录及 `summary.json`、各模型的 `diagnostics.jsonl`。默认不保存转录文本。`--raw-response` 显式开启后，原始响应保存在私有 `raw/` 目录，可能含隐私信息。不会上传。`--policy strict|compatible|estimate` 选择对齐策略。先检查 `lease_released`，释放未确认时在管理器状态中核对租约。

先用短区间验证真实模型，再针对失败区间诊断。核对 `timing_source`、异常数量和原始与裁剪后的数值。确认文本、字幕和章节质量后再恢复长任务。兼容模式优先词级对齐，必要时使用可靠句级对齐。估算模式需人工复核。严格模式要求词级对齐。

工作台在容器内运行，使用现有 Model Manager、V4 调度器和 V3 视频处理流程。真实模型由宿主机普通用户运行的 Model Manager 管理。CLI 不启动 Web 服务，也不会修改宿主机系统、Docker 网络或模型文件。

## 一次性准备

### 宿主机普通用户

先检查已有 V4.2.1 Model Manager。它的接口可供 V4.3 使用，已有服务和配置正常时可以继续使用。不要启动第二个管理器。若尚未配置，在宿主机普通用户终端克隆一份独立源码并运行向导。

~~~bash
HOST_APP="$HOME/auto-slice-v4.3"
test ! -e "$HOST_APP" || { echo "目录已存在，请使用现有源码"; exit 1; }
git clone --branch feature/v4.3-cli-agent --single-branch \
  https://github.com/liwenzhonhg-arch/auto-slice.git "$HOST_APP"
CONF="$HOME/.config/auto-slice-v4"
bash "$HOST_APP/bin/setup_host_cli.sh" --config "$CONF/manager.json"
~~~

向导复用已有配置时只做校验。新建配置时依次输入模型路径、HTTP 模型 ID、版本、启动参数和权重文件。先用本机的 `flashcli serve --help` 核对启动参数。向导不预设精度参数，模型支持的参数可在 `parameters` 中按 [模型配置说明](../README.md#准备) 声明。目录模型须逐一提供需要校验的权重文件。确认后才写入私有配置和令牌。

如已有其他位置的配置，使用其实际路径检查。

~~~bash
bash "$HOST_APP/bin/setup_host_cli.sh" --config /实际路径/manager.json --check
~~~

尚未运行管理器时，在宿主机普通用户终端启动。以下命令前台运行，使用已有的服务管理方式时沿用原方式。

~~~bash
bash "$HOST_APP/bin/start_manager.sh" "$CONF/manager.json"
~~~

管理器拒绝 root 启动。令牌文件须由该普通用户持有，权限为 0600。已有管理器使用其他令牌文件时，后面的容器配置应使用该文件。停止自行启动的管理器可运行 `bash "$HOST_APP/bin/stop_manager.sh" "$CONF/manager.json"`，先确认没有任务使用它。

### K3 容器

在宿主机检查现有容器的网络与挂载。管理器地址须从容器可达。使用 host 网络且管理器监听回环地址时，可用 `http://127.0.0.1:8799`。其他网络使用已配置且允许容器访问的宿主机地址。

~~~bash
docker inspect --format '{{.Name}} {{.HostConfig.NetworkMode}} {{json .Mounts}}' k3-ai-host
docker exec -it k3-ai-host bash
~~~

在容器内克隆到新目录，保留 V4.2.1 源码、虚拟环境和历史结果。

~~~bash
APP=/workspace/apps/auto-slice-v4.3
test ! -e "$APP" || { echo "目录已存在，请先核对"; exit 1; }
git clone --branch feature/v4.3-cli-agent --single-branch \
  https://github.com/liwenzhonhg-arch/auto-slice.git "$APP"
cd "$APP"
git rev-parse HEAD
bash bin/setup_cli.sh
~~~

首次向导询问管理器地址、素材目录、输出根目录和不回显的令牌。默认素材目录为 `/workspace/materials/auto-slice/`。选择普通用户可写的输出目录，建议使用容器已有的持久化目录。默认输出位于 CLI 私有状态目录，容器重建时须自行保留。配置和令牌保存后自动复用。

容器 root 入口自动复用或创建 `autoslice` 用户并降权。已有普通用户可直接运行脚本，其素材读取与输出权限须正常。入口优先使用显式 `AUTOSLICE_PYTHON`、活动虚拟环境或项目虚拟环境。K3 常见路径 `/workspace/venvs/auto-slice-v4.2/bin/python` 存在时可直接复用。也可使用具备 Python 3.11 以上及 FFmpeg 的系统 Python。

如果希望从宿主机一次性传递令牌，可在宿主机另开普通用户终端执行。以下示例使用已经可由容器普通用户写入的持久化输出目录，按实际位置替换。令牌从文件经标准输入传入，命令行不会包含令牌值。

~~~bash
CONF="$HOME/.config/auto-slice-v4"
docker exec -i k3-ai-host bash /workspace/apps/auto-slice-v4.3/bin/setup_cli.sh \
  --non-interactive --token-stdin \
  --manager-url http://127.0.0.1:8799 \
  --materials /workspace/materials/auto-slice \
  --output /workspace/results/auto-slice-v4.3 < "$CONF/manager.token"
~~~

已配置时，重新配置需交互确认或显式添加 `--force`。也可使用 `--token-file` 读取当前运行用户可访问的私有文件。配置默认保存在当前用户的配置目录。容器 root 降权模式下位于 `/var/lib/auto-slice-v4/cli/config.json`，令牌保存在同目录的私有文件。

检查环境

~~~bash
cd /workspace/apps/auto-slice-v4.3
bash bin/doctor_cli.sh
~~~

检查包括 Python、FFmpeg、ffprobe、libx264、运行用户、目录权限、管理器认证、注册模型及权重哈希。模型权重较大时首次校验可能需要较长时间。管理器离线时，先在宿主机检查其运行状态与容器网络。CLI 不会自动启动宿主机进程。

## 日常使用

~~~bash
docker exec -it k3-ai-host bash
cd /workspace/apps/auto-slice-v4.3
bash bin/start_cli.sh
~~~

主菜单可创建单视频或批量任务、管理预设、查看队列、历史、结果和环境。输入数字选择，按 Enter 使用默认值，菜单中的 0 或输入提示中的 b 返回上一级。素材列表显示类型、大小和时长。批量可输入 `1,3-5`、`a` 选择目录中的全部媒体，或用 `m` 输入文件或目录路径。路径可包含中文和空格。

模型配置可使用默认配置、已有预设或逐阶段选择 ASR、纠错、Embedding、导读和标题模型。列表和参数来自管理器。只有模型声明的参数才会显示，保存前会校验。预设由菜单 3 管理，可设置默认预设。

切片配置支持均衡、严格和仅语义分章，时长以秒输入。可选择仅导出时间戳、字幕、导读和短视频标题。音频自动使用时间戳模式。时间戳模式不生成短视频标题，开启导读时输出 `chapter_descriptions.md`。视频关闭导读且开启标题时，标题使用章节转写摘录作为输入。章节编号或章节名仍用于组织目录。可按需调整纠错模式、输出格式、领域和批大小。

确认前，工作台通过调度器预览阶段、缓存、模型加载顺序、输出目录和权重校验。实际语音内容与运行中生成的缓存可能改变后续加载。输入 n 取消创建。确认后任务进入后台队列，同一 CLI 状态目录的任务组串行运行。批量任务继续使用 V4 的阶段分组。

实时页面显示阶段数、当前模型、累计时间和模型就绪检查时间。管理器加载或切换状态可同时显示。无法取得精确进度时只显示阶段进度。Ctrl+C 返回菜单，后台任务继续运行。退出 CLI 也不会取消已启动的任务。要取消，请在菜单 4 选择任务组或已注册的单个素材，确认后调度器停止自身子进程并释放模型租约。

菜单 5 可查看历史、输出路径、各阶段耗时、模型加载和切换统计以及日志。菜单 6 可选择失败、取消或中断的素材恢复。恢复前重新校验模型配置和素材，原输出目录和有效检查点会复用。素材或配置变化导致身份不匹配时，请创建新任务并使用新的输出目录。进程异常退出后，已核实的调度器子进程由原有恢复机制处理。

## 状态与故障

任务记录、计划和后台日志保存在 CLI 私有状态目录。视频输出根目录下的 `.auto-slice-v4` 保存调度器状态、日志和批次报告。每个视频输出目录包含成品及 `task_metrics_v4.json`。不要手工修改这些状态文件。可通过 `AUTOSLICE_CLI_CONFIG`、`AUTOSLICE_CLI_STATE` 和 `AUTOSLICE_PRESET_DIR` 指定其他路径。容器重建时需保留所需的配置、状态和输出目录。

模型离线、认证失败或权重变化时，先运行 `bash bin/doctor_cli.sh`。检查宿主机管理器配置和日志，按需重新保存已变化的模型预设。管理器只处理自己启动并核实身份的进程。外部服务占用端口或计算资源时，须由其所有者处理。

V4.2 GUI 及 HTTP 接口仍可使用。CLI 不占用 GUI 端口。真实 K3 的模型兼容性、推理质量、资源占用及完整运行耗时需要现场验收。建议用一段短视频验证 ASR、纠错、分章、导读、标题、字幕和 FFmpeg 输出，再测试批量、取消与恢复。
