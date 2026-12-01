from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID

from langchain_core.messages import ToolMessage


TOOL_LABELS = {
    'get_current_time': '查询时间',
    'get_file_content': '读取文件',
    'read_document': '读取文档',
    'create_document': '生成文档',
    'execute_document': '处理复杂文档',
    'inspect_document_layout': '检查文档版面',
    'export_document_screenshot': '导出文档截图',
    'read_file': '读取文件',
    'ls': '查看工作区',
    'glob': '查找文件',
    'grep': '搜索文件内容',
    'write_file': '写入文件',
    'copy_skill_asset': '复制技能资料',
    'edit_file': '编辑文件',
    'convert_file': '转换文档',
    'read_image': '分析图像',
    'generate_image': '生成图像',
    'tavily_search': '搜索网页',
    'tavily_extract': '读取网页',
    'write_todos': '更新待办',
    'task': '委派子任务',
    'run_command': '执行命令',
    'execute': '执行命令',
}


class RunProgress:
    def __init__(self, publish: Callable[[dict], Awaitable[None]]):
        self.publish = publish

    async def started(self, name: str, tool_id: UUID) -> None:
        await self.publish({
            'type': 'progress', 'tool_id': str(tool_id), 'summary': TOOL_LABELS.get(name, '运行工具'),
        })

    async def returned(
        self, name: str, tool_id: UUID, output: object, *,
        capture: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        content = output.content if isinstance(output, ToolMessage) else output
        failed = isinstance(output, ToolMessage) and output.status == 'error'
        if name == 'generate_image' and isinstance(content, str):
            failed |= content.startswith(('图像服务', '图像处理失败'))
        detail = None
        if name == 'get_current_time' and isinstance(content, str) and not failed:
            try:
                detail = datetime.strptime(content, '%Y-%m-%d %H:%M:%S').isoformat(sep=' ')
            except ValueError:
                pass
        if capture is not None and not failed:
            await capture()
        await self.result(name, tool_id, failed=failed, detail=detail)

    async def result(self, name: str, tool_id: UUID, *, failed: bool, detail: str | None = None) -> None:
        await self.publish({
            'type': 'tool_result', 'tool_id': str(tool_id), 'label': TOOL_LABELS.get(name, '运行工具'),
            'status': 'failed' if failed else 'completed', 'detail': detail,
        })
