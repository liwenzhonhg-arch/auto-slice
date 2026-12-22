# Linux 工作台指南

## 使用条件

宿主机需要 Linux、Bash、Python 3.11 以上和 `flock`。Web 服务所在环境需要现有 `requirements.txt` 依赖、FFmpeg、ffprobe 和可用的视频编解码器。浏览器使用本地静态资源，运行期间无需联网。K3 和普通 Linux x86_64 使用相同代码。Model Manager 必须由普通用户运行。

先按 [README](../README.md) 配置宿主机管理器、模型权重及令牌。Web 服务的 `FLASHRT_CONFIG` 指向容器内或本机的 V4 配置，至少设置 `api_keys`、`allowed_input_dirs` 和数据目录。默认 Web 监听 `127.0.0.1:8000`。生产使用应配置足够随机的 API Key。密钥文件应仅允许当前用户读取。

## 容器身份与环境

容器默认 root 运行启动脚本时，脚本创建或复用 `autoslice` 普通用户，再降权运行。可用 `AUTOSLICE_RUN_USER` 指定已有普通用户。仅处理专用数据、日志、状态和私有配置目录的权限，项目和虚拟环境不递归改权。该用户需要读取项目、虚拟环境及素材目录。已有权限不足时应调整相应挂载的读取权限。管理器仍拒绝 root 身份。

默认状态目录为 `/var/lib/auto-slice-v4`，可通过 `AUTOSLICE_CONTAINER_STATE` 指定专用绝对路径。普通用户启动时沿用其现有权限和配置。脚本优先使用 `AUTOSLICE_PYTHON`、已激活的虚拟环境、项目的 `.venv` 或同级 `venvs` 目录中的对应环境，最后使用 `python3`。启动时不会安装依赖。

Debian Slim 需要 Bash、Python、FFmpeg、ffprobe、`useradd` 和 `flock`。缺少系统工具时可在容器 root 终端安装

~~~bash
apt-get update
apt-get install --no-install-recommends bash passwd util-linux coreutils ffmpeg
~~~

Python 3.13 或 riscv64 缺少 Pillow 预编译包时，可使用与该 Python 版本匹配的开发头文件编译。Debian 13 系统 Python 可安装以下构建依赖，再在现有虚拟环境中手动安装 Pillow

~~~bash
apt-get install --no-install-recommends build-essential python3-dev pkg-config \
  libjpeg62-turbo-dev zlib1g-dev libfreetype6-dev liblcms2-dev \
  libopenjp2-7-dev libtiff-dev libwebp-dev
/workspace/venvs/auto-slice-v4.2/bin/python -m pip install --no-binary=Pillow 'Pillow>=10'
~~~

自编译 Python 需提供与其版本匹配的 `Python.h`。已安装成功的环境无需执行上述安装命令。

## Demo 模式

在容器内运行，自动启动模拟管理器、Web 和临时 FFmpeg 示例素材。脚本输出访问地址和测试 API Key。按 Ctrl+C 结束并清理子进程。不会启动 FlashRT 模型

~~~bash
cd /workspace/apps/auto-slice-v4.2
export AUTOSLICE_PYTHON=/workspace/venvs/auto-slice-v4.2/bin/python
bash bin/start_gui_demo.sh
~~~

直接执行 `python tests/gui_fixture.py` 也会在容器 root 下自动降权。Demo 的数据位于临时目录，退出时清理。

管理器沿用全局互斥限制。同一网络命名空间已有管理器时，Demo 会报告启动失败并保留现有进程。可在独立容器中运行 Demo。

## Production 模式

先在宿主机检查网络及容器权限

~~~bash
docker inspect --format '{{.Name}} {{.HostConfig.NetworkMode}} privileged={{.HostConfig.Privileged}}' k3-ai-host
~~~

host 网络可使用 `http://127.0.0.1:8799`。桥接网络需使用容器可达的宿主机私有地址，并在管理器配置中限制 `allowed_clients`。Web 默认监听回环地址。远程访问可通过受控 SSH 隧道转发。

在宿主机的项目副本中，以普通用户启动已配置的真实管理器。配置和权重按 README 的准备步骤填写

~~~bash
cd "$HOME/auto-slice-v4"
export AUTOSLICE_MANAGER_CONFIG="$HOME/.config/auto-slice-v4/manager.json"
bash bin/gui_process.sh start manager
~~~

将管理器令牌通过受控方式放入容器的 `config/manager.token`，仅允许必要用户读取。容器 Web 会校验管理器连接，启动及停止 Web 时均不会启动或停止宿主机管理器。

在容器内创建 Web 配置。以下命令仅在文件不存在时生成随机登录密钥，按实际素材目录修改 `allowed_input_dirs`

~~~bash
cd /workspace/apps/auto-slice-v4.2
if [ ! -e code/config.json ]; then
  (umask 077; python3 - <<'PY'
import json, secrets
from pathlib import Path
material = Path("/workspace/materials/auto-slice")
config = {"host": "127.0.0.1", "port": 8000, "api_keys": [secrets.token_urlsafe(32)],
          "allowed_input_dirs": [str(material)] if material.is_dir() else [],
          "data_dir": "/var/lib/auto-slice-v4/data", "log_dir": "/var/lib/auto-slice-v4/logs"}
with Path("code/config.json").open("x", encoding="utf-8") as stream:
    json.dump(config, stream, ensure_ascii=False, indent=2)
PY
  )
fi
export AUTOSLICE_PYTHON=/workspace/venvs/auto-slice-v4.2/bin/python
export FLASHRT_CONFIG="$PWD/code/config.json"
export AUTOSLICE_MANAGER_URL=http://127.0.0.1:8799
export AUTOSLICE_MANAGER_TOKEN_FILE="$PWD/config/manager.token"
bash bin/start_gui_linux.sh
~~~

使用配置中的 API Key 登录。启动脚本输出访问地址，日志默认位于 `/var/lib/auto-slice-v4/gui/web.log`。停止 Web 和宿主机管理器分别执行

~~~bash
# 容器内
bash bin/stop_gui_linux.sh
# 宿主机普通用户，使用启动时相同的配置
AUTOSLICE_MANAGER_CONFIG="$HOME/.config/auto-slice-v4/manager.json" bash bin/gui_process.sh stop manager
~~~

仅停止本启动器记录且核实身份的进程。Web 停止时，未完成任务会在下次启动时重新排队。直接前台执行 `bash bin/start_gui_web.sh` 时用 Ctrl+C 停止。

更新时先在容器停止 Web，再检查工作区并拉取目标分支。保留本地配置、数据和现有虚拟环境

~~~bash
cd /workspace/apps/auto-slice-v4.2
bash bin/stop_gui_linux.sh
git status --short
git fetch origin
git pull --ff-only origin feature/v4.2-linux-gui
bash bin/start_gui_linux.sh
~~~

拉取前有未提交的代码改动时先处理改动。环境变量可保存在当前用户的 `~/.config/auto-slice-v4/gui.env`，该文件权限应为 `600`。同机普通 Linux 可通过 `bash bin/start_gui_linux.sh` 启停 Web 和管理器。宿主机也可用 `AUTOSLICE_CONTAINER` 和 `AUTOSLICE_CONTAINER_ROOT` 指定容器，由宿主机 Docker CLI 执行容器脚本。可选桌面入口通过 `bash bin/install_gui_desktop.sh` 安装。

## 工作台操作

1. 在新建任务中上传素材或浏览授权目录，选择单视频或批量模式。
2. 为各阶段选择注册模型并展开参数。未启用的可选阶段会跳过。批量素材可单独覆盖模型配置。可保存和复用模型预设。
3. 设置章节策略和输出选项，检查并预览执行计划。预览会核对模型版本、权重和参数。切换顺序及缓存状态由后端计算。
4. 在任务队列查看阶段、当前素材、实际模型状态及已完成阶段数。失败或取消后可恢复，批次也可单项重试。切换失败时查看任务日志。
5. 在任务历史打开结果，播放切片、预览字幕、下载单个文件或批量导出。结果和历史目录保持独立。

模型声明 `accuracy`、`precision` 或对应的精度启动参数时，页面直接显示精度等级及允许范围。未声明的参数不会显示。部署时需按现场 FlashCLI 帮助核对示例中的 `--accuracy-level`、取值范围和默认值。

Web 默认只监听本地地址。需要远程访问时，优先使用 SSH 本地转发并限制访问权限。GUI 会话在服务重启或到期后需要重新登录。

上传素材保存在 Web 数据目录的 `gui-uploads/` 下。已提交任务可能引用这些文件以便恢复，清理前应核对任务记录。原始素材和现有结果目录不会被工作台覆盖。计划检查会读取素材并校验内容，首次处理大文件可能需要较长时间。

## 截图

截图来自本地 Linux、模拟模型和真实 FFmpeg 环境。界面与 K3 实机性能尚未验收。

![新建任务，1366×768](screenshots/new-task.png)

![已上传素材和模型配置](screenshots/new-task-configured.png)

![新建任务，1920×1080](screenshots/new-task-1920.png)

![窄窗口，820×700](screenshots/new-task-820.png)

![执行计划](screenshots/plan-preview.png)

![任务详情](screenshots/task-detail.png)

![结果预览](screenshots/result-preview.png)

![视频播放](screenshots/result-playback.png)

![模型管理](screenshots/model-management.png)

## 测试

Linux 普通用户可运行以下命令。测试需要现有 Python 依赖、FFmpeg 和 ffprobe。

~~~bash
bash bin/test_gui.sh
bash bin/test_v4.sh
~~~

测试使用独立模拟模型进程和真实 FFmpeg。可运行 `python3 tests/gui_fixture.py` 启动临时浏览器联调环境，终止脚本后会清理临时任务和模型进程。脚本会输出本地地址和测试专用密钥。该环境不用于生产。
