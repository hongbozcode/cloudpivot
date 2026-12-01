# 会话运行性能基线

重构前版本为 `c6886079fbdde1ded8d9912395125bea288853b1`。2026-12-01 在同一台
Windows 11 主机上使用 CPython 3.11.16、Deep Agents 0.7.37、FastAPI 0.164.0 和本地
PostgreSQL 17.9。测量时关闭 Redis、Excel 子 Agent、Tavily 和外部追踪。用测试模型
`BenchmarkModel` 固定工具选择和每次模型调用约 100 ms 的等待。每个样本预热一次，再取五次中位数。

| 用例 | 总耗时 ms | 首个工具进度 ms | 首个产物 ms | 模型调用总数 | 进度模型调用数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 普通对话 | 658.0 → 635.2 | — | — | 1 → 1 | 0 → 0 |
| 普通对话与只读时间工具 | 1115.7 → 809.4 | 631.5 → 498.7 | — | 3 → 2 | 1 → 0 |
| XLSX 销售表汇总为 CSV | 1599.9 → 1312.0 | 509.0 → 509.8 | 1261.1 → 950.4 | 5 → 3 | 2 → 0 |

时间从提交运行请求开始，到客户端从 SSE 收到对应事件为止。服务以 150 ms 间隔轮询
新事件，工作簿的首个进度在这次样本中基本持平。其首个产物提前约 311 ms，总耗时减少
约 18%。两个工作簿结果都通过下载验证，内容为 `Region,Sales\nEast,128000\n`。
测量反映本地受控的共有运行开销，线上模型、网络和工作区大小会影响实际耗时。

## 复测

[基准脚本](../../tests/benchmark_chat_runs.py)创建登录会话、上传固定工作簿、订阅 SSE
并回读产物。每次运行都有包含 200 个参考文件的会话工作区。工作簿样本保留重构前的
全文读取工具和 CSV 写入步骤，便于对照共有开销。后续比较文档处理和容器策略时，
可同时保留这组对照样本和单独的文档样本。

在当前源码目录用可以创建临时 schema 的 PostgreSQL 测试库运行：

```powershell
$env:CLOUDPIVOT_TEST_DATABASE_URL = '<本机测试库 PostgreSQL URL>'
$env:CLOUDPIVOT_TEST_REDIS_URL = ''
$env:LANGSMITH_TRACING = 'false'
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = $PWD.Path
uv run --locked python tests/benchmark_chat_runs.py
```

脚本输出逐次结果和中位数。复测旧版时，导出或签出上面的基线提交，只复制基准脚本
到旧版的 `tests/`，并从旧版源码目录运行同一命令。两组运行应使用同一版本的依赖和测试库。
