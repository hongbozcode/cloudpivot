# cloudpivot

## React 前端 API

在后端 `.env` 配置默认模型、MinIO 和 CloudPivot 专用 PostgreSQL。数据库连接支持完整
PostgreSQL URL，也支持 `CLOUDPIVOT_DATABASE_URL=主机:端口` 与独立的
`CLOUDPIVOT_DATABASE_NAME`、`CLOUDPIVOT_DATABASE_USER`、`CLOUDPIVOT_DATABASE_PASSWORD`。
FastAPI 启动时通过 SQLAlchemy 初始化业务表，通过 LangGraph PostgreSQL Saver 初始化检查点表。
Redis 可选，可用 `主机:端口` 或 `redis://主机:端口/1`。缓存只使用 DB 1。

运营页默认提供 `BASE_LLM` 和 `BASE_VLM`。如需切换模型，在 `CLOUDPIVOT_PLATFORM_LLMS` 和
`CLOUDPIVOT_PLATFORM_VLMS` 中添加逗号分隔的模型 ID。模型共用已配置的 `MODEL_API_BASE_URL`
和 `OPENAI_API_KEY`。保存后的选择从下一次运行生效。每日运行上限初始为 20 次，按北京时间重置。

用户可在「模型配置」里保存公网 HTTPS 的 OpenAI 兼容服务、API Key 和模型参数。默认模型按
LLM、VLM 分别选择，会话标题菜单可覆盖其中任意一项。发起运行时固定所选配置；采用平台配置的运行计入平台额度。
输入预算以估算的 token 数计算，历史超过预算时生成摘要，并优先保留当前请求和近期对话。最大输出长度单独发给服务。

在后端目录安装依赖，然后交互式创建首个运营账号。登录后从工作台进入「用户邀请」生成邀请链接。

```powershell
uv sync --locked
uv run --locked python -m api.manage create-operator operator
```

本机 HTTP 联调时将 `CLOUDPIVOT_COOKIE_SECURE` 设为 `false`，HTTPS 部署使用默认值 `true`。
启动 FastAPI，使用一个应用进程连接对应的 PostgreSQL schema。

```powershell
uv run --locked python main.py
```

在 PyCharm 中选择项目的 `.venv` 解释器，直接运行根目录的 `main.py`。服务默认监听
`127.0.0.1:8000`，可在运行配置的环境变量中设置 `UVICORN_PORT` 更换端口。

`GET /api/health` 返回 `{"status":"ok"}`，用于验证浏览器能访问 FastAPI。
留空数据库配置时可单独验证连通性。前端默认通过同源 `/api` 访问，推荐由前端反向代理。
同一站点使用独立 API 子域名时，设置 `CLOUDPIVOT_CORS_ORIGINS` 为允许的前端源，
例如 `https://app.example.com`。多个源使用逗号分隔。

后端测试使用 `uv run --locked python -m unittest discover -s tests -v`。
设置 `CLOUDPIVOT_TEST_DATABASE_URL` 启用真实 PostgreSQL 集成测试，连接账号须能创建临时 schema。
可设置 `CLOUDPIVOT_TEST_REDIS_URL` 以同时测试 Redis DB 1，使用以 `/1` 结尾的 Redis URL。

## 会话文档

在会话中可以按 PDF 页、PPTX 幻灯片、DOCX 段落或表格、XLSX 工作表及行列范围读取附件。
也可以直接请 Agent 根据当前对话创建这四种格式的基础文档，在会话文件中下载产物。
这些操作使用会话的模型配置，在 Windows 和 Linux 上均可直接运行。
旧版 `.xls` 仍可使用已有文件读取入口。

内置文档 Skill 随仓库部署，版本与许可证见 [Anthropic Skill 来源](content/skills/ANTHROPIC_SOURCE.md)。
共有运行开销的复测方法见[会话运行性能基线](docs/performance/chat-run-baseline.md)。

### 复杂文档任务

扫描 PDF 的 OCR、按模板生成 PPTX、XLSX 公式重算和保留排版的 Word 编辑使用一次性 Linux 容器。
Windows 可以用 Docker Desktop 的 Linux 容器模式。确认当前 Docker 引擎类型，并在仓库根目录构建镜像。

```powershell
docker info --format '{{.OSType}}'
docker build -f docker/document/Dockerfile -t cloudpivot-document:1 .
```

将 `CLOUDPIVOT_DOCUMENT_IMAGE=cloudpivot-document:1` 写入后端 `.env` 后启动 CloudPivot。
容器每次调用独立创建，仅接收当前会话中声明的输入，执行时断网。文件校验通过后才会交付。
编辑默认另存，明确要求覆盖时会先校验再替换原件。工作簿保留未能重算的公式并报告相关单元格。

文件抽屉可查看 PDF、PPTX 和 DOCX 的指定页面或缩略图，并下载当前截图。XLSX 可以在表格、
图表和已定义的打印区域之间切换。Office 预览使用上述镜像内的 LibreOffice，已有镜像需要从当前
Dockerfile 重新构建。PPTX 和 DOCX 的版面质检使用会话图像模型，检查过的页面会随该版本显示。

也可以在 Linux 虚拟机里使用现有的 Docker Engine。Windows 只需在 `PATH` 中提供 Docker CLI，
并在启动 CloudPivot 的环境中设置 `DOCKER_HOST=ssh://账号@虚拟机地址`。SSH 账号需要密钥登录和
运行 Docker 的权限，镜像需要构建在这个引擎上。声明的文件通过 Docker 连接传输，虚拟机无需挂载工作区。

用下面的命令可运行真实容器验收，覆盖四种文档、输入范围、断网和容器清理。

```powershell
$env:CLOUDPIVOT_TEST_DOCUMENT_IMAGE = 'cloudpivot-document:1'
uv run --locked python -m unittest discover -s tests -p test_document_execution.py -v
```

## 会话工作区

在 LangGraph Studio 或 Agent Chat UI 中创建会话后发送消息。直接调用图时，请传入
`config={"configurable": {"thread_id": "<会话 ID>"}}`。继续使用同一个 ID 可以读取该会话已保存的文件。

工作区默认存放在 `/agent_files/sessions-v1/<thread_id 的 SHA-256>`，可通过
`AGENT_WORKSPACE_ROOT` 指定父目录。Agent 使用的虚拟路径仍从 `/` 开始。上传、生成文件、
自定义 Skill、Excel 和下载归档都使用当前会话目录。内置 Skill 从只读的 `/builtin-skills/` 加载。

运营人员可从「旧工作区迁入」选择旧会话 ID 或服务端目录，预览文件及会话 Skill 后迁入目标账号的新会话。
目录来源以 `CLOUDPIVOT_LEGACY_WORKSPACE_ROOT` 为根，默认使用 `AGENT_WORKSPACE_ROOT` 对应的目录。
迁入保留原文件和 Skill 的工作区路径，新会话从迁入后开始记录消息。
部署多个实例时，为工作区配置共同的持久卷。对外提供多用户服务时，在 LangGraph API 配置身份验证
和线程所有权校验，确保调用者拥有当前线程的访问权限。

Windows 上如果 `langgraph dev` 遇到 OpenAPI 文档的 GBK 解码错误，可在 PowerShell 启动前设置
`$env:PYTHONUTF8 = "1"`。
