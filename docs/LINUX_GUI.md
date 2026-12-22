# Linux 工作台指南

## 使用条件

宿主机需要 Linux、Bash、Python 3.11 以上和 `flock`。Web 服务所在环境需要现有 `requirements.txt` 依赖、FFmpeg、ffprobe 和可用的视频编解码器。浏览器使用本地静态资源，运行期间无需联网。K3 和普通 Linux x86_64 使用相同代码。Model Manager 必须由普通用户运行。

先按 [README](../README.md) 配置宿主机管理器、模型权重及令牌。Web 服务的 `FLASHRT_CONFIG` 指向容器内或本机的 V4 配置，至少设置 `api_keys`、`allowed_input_dirs` 和数据目录。默认 Web 监听 `127.0.0.1:8000`。生产使用应配置足够随机的 API Key。密钥文件应仅允许当前用户读取。

## 宿主机与容器

在宿主机检查现有网络和权限

~~~bash
docker inspect --format '{{.Name}} {{.HostConfig.NetworkMode}} privileged={{.HostConfig.Privileged}}' k3-ai-host
~~~

使用 host 网络时，容器可以访问宿主机的 `127.0.0.1:8799` 和宿主机浏览器可以访问容器的 `127.0.0.1:8000`。模型管理器令牌须通过受控方式提供给容器。Web 进程读取容器内的令牌文件。令牌与 API Key 不应提交到 Git。

桥接网络中容器的回环地址属于容器自身。需按现有网络配置提供管理器可达的宿主机私有地址，限制管理器 `allowed_clients`。Web 端口可由已配置的容器端口映射仅发布到宿主机回环地址。容器内监听地址通过 `FLASHRT_HOST` 设置，端口通过 `FLASHRT_PORT` 设置。脚本不会重建容器、修改防火墙、开启 privileged 或挂载 Docker Socket。远程使用时可通过受控 SSH 隧道访问宿主机的回环端口。

## 一键启动

将宿主机和容器各自需要的项目文件放在稳定目录。可在 `~/.config/auto-slice-v4/gui.env` 保存本地启动配置。该文件由 Bash 加载，权限应设为 `600`。以下路径按实际部署调整

~~~bash
AUTOSLICE_CONTAINER=k3-ai-host
AUTOSLICE_CONTAINER_ROOT=/workspace/apps/auto-slice-v4
AUTOSLICE_MANAGER_CONFIG=/home/user/.config/auto-slice-v4/manager.json
AUTOSLICE_MANAGER_URL=http://127.0.0.1:8799
AUTOSLICE_MANAGER_TOKEN_FILE=/workspace/apps/auto-slice-v4/config/manager.token
AUTOSLICE_PYTHON=/workspace/venv/bin/python
FLASHRT_CONFIG=/workspace/apps/auto-slice-v4/code/config.json
AUTOSLICE_GUI_URL=http://127.0.0.1:8000/
~~~

`AUTOSLICE_MANAGER_CONFIG` 是宿主机路径，`AUTOSLICE_MANAGER_TOKEN_FILE` 和 `FLASHRT_CONFIG` 是容器路径。也可通过环境变量传入 `SMARTSLICE_API_KEYS`，或在 Web 配置中设置 `api_keys`。脚本只转发已列出的环境变量。省略 `AUTOSLICE_CONTAINER` 可在同一 Linux 环境启动两项服务。可用 `AUTOSLICE_HOST_PYTHON` 指定宿主机 Python。

~~~bash
bash bin/start_gui_linux.sh
bash bin/stop_gui_linux.sh
~~~

打开脚本输出的地址，输入 API Key 登录。停止脚本只处理记录并核实身份的本次启动器进程。Web 服务停止时，未完成任务会在下次启动时重新排队。管理器只关闭其拥有的模型进程组。运行日志位于 `~/.local/state/auto-slice-v4/gui/`，可用 `AUTOSLICE_GUI_STATE` 调整。容器内与宿主机的状态目录各自独立。

也可前台运行 `bash bin/start_gui_manager.sh` 和 `bash bin/start_gui_web.sh`。可选桌面入口通过 `bash bin/install_gui_desktop.sh` 安装到当前用户的应用菜单。安装脚本不覆盖已有同名入口。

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
