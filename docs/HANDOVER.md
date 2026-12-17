# 交接记录

## 源码与提交

- 上游 [rainiko06/auto-slice](https://github.com/rainiko06/auto-slice) 默认分支为 `main`，本次克隆基于 `64c6c93c5e17a7bb1816148357e7adbc93e70da1`。
- 本发布版本基于上述上游提交，合并适配快照并移除具体模型标识及部署环境信息。最终提交使用 `git rev-parse HEAD` 查询。
- `origin` 指向 [liwenzhonhg-arch/auto-slice](https://github.com/liwenzhonhg-arch/auto-slice)。

## 修改文件

- `.gitattributes`、`.gitignore`、`README.md`、`requirements.txt`
- `code/config.py`、`code/envcheck.py`、`code/llm.py`、`code/run.py`
- `code/segmenter.py`、`code/service.py`、`code/step1_asr.py`、`code/step2_filter.py`
- `code/step3_correct.py`、`code/step4_chapters.py`、`code/step5_export.py`、`code/step6_vertical.py`
- `code/titles.py`、`code/util.py`

## 新增文件

- `code/config.flashrt.example.json`、`code/flashrt_client.py`、`code/metrics.py`、`code/state.py`
- `install_flashrt.sh`、`start_flashrt.sh`
- `docs/FLASHRT_ADAPTATION.md`、`docs/K3_DEPLOYMENT.md`、`docs/TEST_REPORT.md`、`docs/HANDOVER.md`
- `tests/mock_flashrt.py`、`tests/test_flashrt.py`

## 删除文件

- `README_LINUX.md`、`code/app.py`、`install_linux.sh`、`install_service.sh`
- `使用说明.txt`、`启动.bat`、`安装说明（给装机的人）.txt`、`检测这台电脑.bat`

## 完成情况

- 已替换 ASR、LLM、Embedding 调用，移除旧推理运行依赖和安装入口。
- 已保留静音分段、语义切点算法、术语纠错、字幕、章节视频和竖屏输出。
- 已实现配置覆盖、模型检查、单任务队列、取消和恢复、阶段边界、缓存身份及应用侧统计。
- 本地 Windows 模拟全流程和竖屏测试通过，Ubuntu 客户端测试通过。细节见 [测试报告](TEST_REPORT.md)。

## 本轮维护

本轮修复 Debian multipart 检查、纠错编号与批处理、标题回退、目标时长、通用领域提示词、字幕断行和阶段缓存迁移。详见 [测试报告](TEST_REPORT.md) 和 [K3 部署](K3_DEPLOYMENT.md)。提交记录以 Git 日志为准。

## 未完成与已知问题

- 首轮 K3 测试已完成，本轮修复后的 K3 安装、业务效果和性能仍需实测。按阶段切换模型。
- 部署前在本地核对模型版本和授权，并配置模型 ID 与版本标识。上游许可证元数据为空，附带素材的再分发授权需确认。
- TTFT 和解码速度仅在服务返回对应字段时记录。宿主机模型内存需单独测量。

## K3 下一步

按 [K3 部署与联调](K3_DEPLOYMENT.md) 检查 Bundle help、启动各服务、核对 HTTP 模型 ID、安装容器应用依赖并执行短视频测试。内存不足时使用阶段命令切换模型。保留宿主机内存记录、任务日志、`task_metrics.json` 和输出文件，再评估长视频性能。
