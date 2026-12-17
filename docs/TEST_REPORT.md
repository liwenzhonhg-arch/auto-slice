# 测试报告

## 环境与范围

2026-12-17 在 Windows 开发电脑执行。Python 3.14.3，FFmpeg 8.1.1。应用依赖为 FastAPI 0.136.3、Uvicorn 0.48.0、python-multipart 0.0.30、Pillow 12.1.0。测试媒体由本地 FFmpeg 生成，模型请求由独立的本机 HTTP Mock 响应。Mock 不进行推理。

另在 Ubuntu 24.04 x86_64、Python 3.12.3 的 WSL 环境执行了三个纯客户端测试。该环境缺少 FFmpeg 和应用依赖，未执行完整业务流程。

## 已执行

| 命令 | 结果 |
|---|---|
| `python -m compileall -q code tests` | 通过 |
| `python code/envcheck.py --local-only` | Windows 本地依赖、FFmpeg、FFprobe、libx264、ASS 和字幕滤镜检查通过 |
| 导入配置、客户端、流程及业务模块 | 16 个模块导入通过 |
| `bash -n install_flashrt.sh`、`bash -n start_flashrt.sh` | Git Bash 语法检查通过 |
| `git diff --cached --check` | 代码提交前通过 |
| `python -m unittest discover -s tests -v` | 6 项通过，最后一次运行 20.773 秒 |

测试覆盖模型 ID 不匹配、服务离线、HTTP 错误、超时、无效 JSON、空响应、限流重试、非法向量、维度和数量不匹配、索引乱序及重复、批处理限制、音频上传失败、时间戳和文本校验、缓存身份变化及续跑。

端到端测试使用本地生成的短视频，完成分阶段转写、纠错、向量计划、导读、字幕和视频输出。FastAPI 测试覆盖存活检查、鉴权、上传、队列、日志、章节、取消、恢复、删除和受控视频 URL 下载。竖屏测试用 FFmpeg 生成成片，并用 FFprobe 确认 1080×1920。测试运行时间仅反映开发环境的测试耗时。

WSL 执行 `python3 -m unittest -v` 的客户端、JSON 和缓存、ASR 时间戳三个测试，全部通过。静态搜索未发现旧推理后端的运行调用。代码未包含模型权重或真实 API Key。

## 公开发布版本复测

移除具体模型标识后，使用模拟模型 ID 和版本标签重新执行 `python -m unittest discover -s tests -v`。6 项通过，耗时 105.946 秒。真实模型仍需在部署环境配置并联调。

## 待验证

尚未连接 K3 或真实 FlashCLI 服务。Debian 13 riscv64 安装、容器内系统包兼容性、真实模型 ID、时间戳和请求参数需按部署文档验证。三个模型同时驻留的可行性、实际 RTF、TTFT、生成速度、模型内存和长视频性能均未实测。应用非流式请求无法直接测得 TTFT 和解码速度。

实际部署应在本地核对模型版本及授权范围。上游仓库的 GitHub 许可证元数据为空，附带字体和图片的再分发授权需确认。
