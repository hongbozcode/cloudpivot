# 任务 06 Linux 发布验收

验收日期为 2026-12-02。目标主机运行 CentOS 7 x86_64、Docker Engine 26.1.4 和 Compose 2.27.1。React 使用 `d7102b3` 构建。后端使用 `358c78e` 加任务 06 的代码，运行在 `cloudpivot-api:task06-final`，文档镜像为 `cloudpivot-document:task06`。

主机无法稳定访问 Docker Hub 和 PyPI。验收复用了现有 PostgreSQL 18.7、Redis 8.10.3 和文档基础镜像，从另一台机器传输了按 `uv.lock` 校验的 Linux 依赖。首次构建完成后，通过附加镜像层应用容器内的权限、日志和停机修正。依赖安装和运行态均已实测。默认基础镜像组合的联网全量重建未在这台主机执行。

发布的 Compose 项目运行一个 API 实例。`cloudpivot_postgres` 和 `cloudpivot_workspace` 为独立命名卷。Redis 使用临时文件系统。该主机上的 Compose 覆写取消了 API 的宿主机端口发布，测试通过 SSH 转发直接访问项目网络中的 API。最终部署启用了 Secure Cookie。

## 验收结果

| 项目 | 结果 |
| --- | --- |
| 浏览器登录、平台模型对话 | Edge 通过 SSH 转发登录，真实平台文本模型完成对话，并在工作台显示回复。 |
| 四类文档基础流程 | 在 Compose API 镜像内运行的 FastAPI 集成测试验证 PDF、PPTX、XLSX、DOCX 的生成、范围读取、预览和下载，并验证 XLSX 转 PPTX。 |
| 复杂文档执行 | 真实 Linux 文档容器通过扫描 PDF OCR、PPTX 模板及 DOCX 版式保留、XLSX 重算和未验证公式保留测试。测试校验声明输入范围、断网，以及失败、取消和超时后的清理。 |
| 浏览器预览与下载 | 真实平台文本模型生成 `release.pdf` 并发布独立 `release.png`。主文档入口和预览指向同一产物，预览截图与独立截图内容一致。第二个账号请求会话、附件、主文档和预览均收到 404。Edge 还验证了 Word、幻灯片逐页预览、窄屏 XLSX 图表和打印区域下载。 |
| 重建 API | 仅 API 容器 ID 改变。浏览器重新登录后可读取同一会话、聊天历史、上传件、PDF、独立截图及同版本预览，文件哈希一致。 |
| 重建 Redis | 仅 Redis 容器 ID 改变。浏览器再次验证会话、历史和下载，文件哈希一致。 |
| 执行中停止 API | 浏览器保持 SSE 连接时停止 API。正在运行的真实文档容器网络为 `none`、根文件系统只读且无绑定目录。API 在 11 秒内完成关停，文档容器无残留。重启后运行状态为 `interrupted`。 |
| 备份恢复 | 已将 PostgreSQL 转储和工作区归档恢复到新 Compose 项目的空卷。在恢复实例验证登录、会话、消息、上传件、主文档、预览和独立截图，下载哈希一致。 |
| 完整测试与范围 | 后端 47 项通过。前端现有套件在部署 URL 上 4 项通过、10 项依赖专用测试配置而跳过。另单独运行 1 项真实 Office 浏览器测试并通过。复杂文档集成用固定测试驱动，当前部署未重新测量平台视觉模型的判断质量。 |

## 持久化哈希

| 验收文件 | API 重建和 Redis 重建前后 SHA-256 |
| --- | --- |
| 上传件 `release-input.txt` | `484a150303599c462a8b062926176d9c2b75ce8c9c78d5630fccb508358da298` |
| 主文档 `release.pdf` | `c0e6a60685051718072fd39e14243fcc38ffc2aded4df58f9e71ffbf192d4928` |
| 独立截图 `release.png` 与同版本截图预览 | `c141f3a7d85b12311fdcfdb90ec5b4860186da9ff91b2a1e2456a145eca95be2` |

[发布、重建与恢复步骤](README.md) · [任务 05 性能对照](../../docs/performance/document-container-strategies.md)
