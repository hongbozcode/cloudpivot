import asyncio
import json
from queue import Queue
from collections.abc import AsyncIterator
from typing import Any

import httpx
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult


class TestChatModel(BaseChatModel):
    @property
    def _llm_type(self) -> str:
        return 'cloudpivot-test-chat'

    def bind_tools(self, tools, **kwargs):
        return self.bind(**kwargs)

    def _generate(
        self, messages: list[BaseMessage], stop: list[str] | None = None,
        run_manager: Any = None, **kwargs: Any,
    ) -> ChatResult:
        text = '1' if str(messages[0].content).startswith('你是 CloudPivot 的进度摘要助手') else '这是流式回复。'
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop=stop, **kwargs)

    async def _astream(
        self, messages: list[BaseMessage], stop: list[str] | None = None,
        run_manager: Any = None, **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        prompt = next(message.content for message in reversed(messages) if isinstance(message, HumanMessage))
        tool_calls = {
            '请生成文件后等待': ('write_file', '{"file_path":"/report.txt","content":"已生成的内容"}'),
            '请查询时间并回答': ('get_current_time', '{}'),
            '请生成慢速报告': ('write_slow_report', '{}'),
        }
        if isinstance(prompt, str) and prompt.startswith('汇总上传的销售表'):
            if isinstance(messages[-1], HumanMessage):
                path = prompt.splitlines()[-1].removeprefix('- ')
                tool_calls[prompt] = ('get_file_content', json.dumps({'reade_file_path': path}))
            elif messages[-1].name == 'get_file_content' and '128000' in str(messages[-1].content):
                directory = prompt.splitlines()[-1].removeprefix('- ').rsplit('/', 1)[0]
                tool_calls[prompt] = ('write_file', json.dumps({
                    'file_path': f'{directory}/地区汇总.csv', 'content': '地区,销售额\n华东,128000\n',
                }))
        if isinstance(prompt, str) and prompt.startswith('修改上传的销售表') and isinstance(messages[-1], HumanMessage):
            path = prompt.splitlines()[-1].removeprefix('- ')
            tool_calls[prompt] = ('edit_file', json.dumps({
                'file_path': path, 'old_string': '128000', 'new_string': '96000',
            }))
        if prompt == '请使用销售 Skill':
            if isinstance(messages[-1], HumanMessage) and 'sales' in str(messages[0].content):
                tool_calls[prompt] = ('read_file', '{"file_path":"/skills/sales/SKILL.md"}')
            elif 'Check revenue.' in str(messages[-1].content):
                yield ChatGenerationChunk(message=AIMessageChunk(content='已读取迁入的销售 Skill。'))
                return
        if isinstance(prompt, str) and prompt in tool_calls and (
            isinstance(messages[-1], HumanMessage) or messages[-1].name == 'get_file_content'
        ):
            name, arguments = tool_calls[prompt]
            yield ChatGenerationChunk(message=AIMessageChunk(content='', tool_call_chunks=[{
                'name': name, 'args': arguments, 'id': f'run-{name}', 'index': 0,
            }]))
            return
        yield ChatGenerationChunk(message=AIMessageChunk(content=[
            {'type': 'reasoning', 'reasoning': 'hidden-reasoning'},
            {'type': 'text', 'text': '这是', 'index': 0},
        ]))
        if prompt == '请让运行失败':
            raise RuntimeError('internal traceback with secret-token')
        await asyncio.sleep(12 if prompt == '请生成文件后等待' else 0.9)
        yield ChatGenerationChunk(message=AIMessageChunk(content=[
            {'type': 'text', 'text': '流式回复。', 'index': 0},
        ]))


class TestPlatformChat(TestChatModel):
    model_id: str

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        prompt = next(message.content for message in reversed(messages) if isinstance(message, HumanMessage))
        if isinstance(prompt, str) and prompt.startswith('请识别图片'):
            if isinstance(messages[-1], HumanMessage):
                await asyncio.sleep(0.5)
                path = prompt.splitlines()[-1].removeprefix('- ')
                yield ChatGenerationChunk(message=AIMessageChunk(content='', tool_call_chunks=[{
                    'name': 'read_image', 'args': json.dumps({'image_path': path}), 'id': 'vision-request', 'index': 0,
                }]))
                return
            answer = f'{self.model_id}：{messages[-1].content}'
        else:
            answer = f'当前文本模型 {self.model_id}'
        yield ChatGenerationChunk(message=AIMessageChunk(content=answer))


class SkillChat(TestChatModel):
    @staticmethod
    def call(name, **arguments):
        return ChatGenerationChunk(message=AIMessageChunk(content='', tool_call_chunks=[{
            'name': name, 'args': json.dumps(arguments), 'id': f'skill-{name}', 'index': 0,
        }]))

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        prompt = next(message.content for message in reversed(messages) if isinstance(message, HumanMessage))
        if prompt in ('创建月报 Skill 并试用', '更新月报 Skill 并试用', '使用已发布的月报 Skill'):
            yield self.session_skill(messages, prompt)
            return
        if prompt not in ('等待后使用月报 Skill', '使用个人月报 Skill', '复制月报资料'):
            async for chunk in super()._astream(messages, stop, run_manager, **kwargs):
                yield chunk
            return
        last = messages[-1]
        if prompt == '等待后使用月报 Skill' and isinstance(last, HumanMessage):
            yield self.call('write_slow_report')
            return
        if last.name == 'read_file':
            answer = '已读取个人月报资料' if 'Private monthly checklist.' in last.text else '个人月报资料读取失败'
        elif last.name == 'copy_skill_asset':
            answer = '已复制月报资料' if '/checklist.txt' in last.text else '月报资料复制失败'
        elif '/personal-skills/monthly/SKILL.md' in messages[0].text:
            reference = '/personal-skills/monthly/references/checklist.txt'
            if prompt == '复制月报资料':
                yield self.call('copy_skill_asset', source_path=reference, destination_path='/checklist.txt')
            else:
                yield self.call('read_file', file_path=reference)
            return
        else:
            answer = '个人月报 Skill 不可用'
        yield ChatGenerationChunk(message=AIMessageChunk(content=answer))

    def session_skill(self, messages, prompt):
        last = messages[-1]
        reused = prompt == '使用已发布的月报 Skill'
        updated = prompt == '更新月报 Skill 并试用'
        path = ('/personal-skills/' if reused else '/skills/') + 'monthly-report/SKILL.md'
        if isinstance(last, HumanMessage) and not reused:
            if updated:
                return self.call('edit_file', file_path='/.' + path,
                                 old_string='Monthly workflow: draft', new_string='Monthly workflow: revised')
            return self.call('write_file', file_path=path, content=(
                '---\nname: monthly-report\ndescription: "Monthly workflow: draft"\n---\n# 月报整理\n按地区汇总收入。'
            ))
        if last.name == 'write_file' and path in messages[0].text:
            return self.call('write_file', file_path='/skills/monthly-report/references/steps.txt', content='地区汇总模板') if (
                'references/steps.txt' not in last.text
            ) else self.call('read_file', file_path=path)
        revision = 'revised' if updated or reused else 'draft'
        if last.name == 'read_file' and revision in last.text:
            answer = '已读取发布后的月报流程' if reused else ('已试用更新后的月报流程' if updated else '已试用新月报流程')
        elif path in messages[0].text and f'Monthly workflow: {revision}' in messages[0].text:
            return self.call('read_file', file_path=path)
        else:
            answer = '月报流程不可用'
        return ChatGenerationChunk(message=AIMessageChunk(content=answer))


class TestPlatformVision(TestChatModel):
    model_id: str

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        image = next(block['image_url']['url'] for block in messages[-1].content if block['type'] == 'image_url')
        if not image.startswith('data:image/png;base64,'):
            raise ValueError('Expected an uploaded PNG')
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=f'视觉模型 {self.model_id} 读取了 PNG'))])


class DocumentLayoutVision(TestChatModel):
    only_first_page: bool = False
    malformed_first_response: bool = False

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        from base64 import b64decode
        from io import BytesIO

        from PIL import Image

        prompt, *blocks = messages[-1].content
        assert all(word in prompt['text'] for word in ('裁切', '重叠', '图表位置', '字体回退'))
        if self.malformed_first_response:
            if len(blocks) % 2 == 0:
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content='输出格式错误'))])
            assert '仅返回有效 JSON' in blocks.pop()['text']
        results = []
        for label, image in zip(blocks[::2], blocks[1::2], strict=True):
            position = int(label['text'].split()[1])
            uri = image['image_url']['url']
            assert uri.startswith('data:image/png;base64,')
            with Image.open(BytesIO(b64decode(uri.split(',', 1)[1]))) as page:
                assert page.width >= 200 and page.height >= 200
                page.load()
            if not (self.only_first_page and results):
                results.append({'page': position, 'checked': True, 'findings': []})
        reply = json.dumps({'pages': results})
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=reply))])


class DocumentVisualChat(TestChatModel):
    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        last = messages[-1]
        prompt = next(message.text for message in reversed(messages) if isinstance(message, HumanMessage))
        if prompt.startswith('检查 Office 版面'):
            source = prompt.splitlines()[-1].removeprefix('- ')
            extension = source.rsplit('.', 1)[-1]
            if isinstance(last, HumanMessage):
                offset = 34 if extension == 'docx' else 234
                yield SkillChat.call('read_file', file_path=f'/builtin-skills/{extension}/SKILL.md', offset=offset, limit=36)
            elif last.name == 'read_file':
                instruction = 'render it and look at it' if extension == 'docx' else 'inspect every one'
                assert instruction in last.text
                yield SkillChat.call('inspect_document_layout', file_path=source, pages=[1, 2])
            else:
                assert last.name == 'inspect_document_layout' and last.status == 'success', last
                yield ChatGenerationChunk(message=AIMessageChunk(content=last.text))
            return
        if isinstance(last, HumanMessage):
            yield SkillChat.call('read_file', file_path='/builtin-skills/pdf/SKILL.md', limit=24)
        elif last.name == 'read_file':
            yield SkillChat.call('write_visual_sample', color='red')
        elif last.name == 'write_visual_sample' and not any(
            message.name == 'inspect_document_layout' for message in messages
        ):
            yield SkillChat.call('inspect_document_layout', file_path='/visual.pdf', pages=[1])
        elif last.name == 'inspect_document_layout':
            if json.loads(last.text).get('checked_pages') != [1]:
                yield ChatGenerationChunk(message=AIMessageChunk(content=f'质检失败：{last.text}'))
                return
            yield SkillChat.call('write_visual_sample', color='blue')
        elif last.name == 'write_visual_sample':
            yield SkillChat.call('export_document_screenshot', file_path='/visual.pdf', destination_path='/visual.png')
        else:
            assert last.name == 'export_document_screenshot' and last.status == 'success', last
            yield ChatGenerationChunk(message=AIMessageChunk(content='已修订文档并单独导出截图。'))


class DocumentChat(TestChatModel):
    @staticmethod
    def read(messages, format_name, **arguments):
        path = f'/builtin-skills/{format_name}/SKILL.md'
        assert path in messages[0].text
        if isinstance(messages[-1], HumanMessage):
            return SkillChat.call('read_file', file_path=path)
        assert messages[-1].name == 'read_file' and messages[-1].status == 'success'
        return SkillChat.call('read_document', **arguments)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        prompt = next(message.text for message in reversed(messages) if isinstance(message, HumanMessage))
        last = messages[-1]
        if prompt == '请将刚才的项目说明生成 Word':
            path = '/builtin-skills/docx/SKILL.md'
            if isinstance(last, HumanMessage):
                assert path in messages[0].text
                yield SkillChat.call('read_file', file_path=path)
                return
            if last.name == 'read_file':
                assert 'DOCX creation, editing, and analysis' in last.text
                assert any(message.text == '项目说明：灰度发布覆盖华东区。' for message in messages)
                yield SkillChat.call(
                    'create_document', file_path='/项目说明.docx', title='项目说明', paragraphs=['灰度发布覆盖华东区。'],
                )
                return
            assert '/项目说明.docx' in last.text
        elif prompt == '生成基础 PDF 和 XLSX':
            if isinstance(last, HumanMessage):
                yield SkillChat.call('read_file', file_path='/builtin-skills/pdf/SKILL.md')
                return
            if last.name == 'read_file' and 'PDF Processing Guide' in last.text:
                yield SkillChat.call(
                    'create_document', file_path='/区域报告.pdf', title='区域报告', paragraphs=['华东区收入：128000'],
                )
                return
            if last.name == 'create_document' and last.text == '/区域报告.pdf':
                yield SkillChat.call('read_file', file_path='/builtin-skills/xlsx/SKILL.md')
                return
            if last.name == 'read_file' and 'XLSX creation, editing, and analysis' in last.text:
                yield SkillChat.call('create_document', file_path='/区域数据.xlsx', worksheets=[
                    {'name': '摘要', 'rows': [['摘要']]},
                    {'name': '销售', 'rows': [['地区', '销售额'], ['华东', 128000], ['华南', 110000]]},
                ])
                return
            assert last.text == '/区域数据.xlsx'
        elif prompt.startswith('把附件中的销售额做成 PPTX'):
            source = prompt.splitlines()[-1].removeprefix('- ')
            paths = ['/builtin-skills/xlsx/SKILL.md', '/builtin-skills/pptx/SKILL.md']
            assert all(path in messages[0].text for path in paths)
            if isinstance(last, HumanMessage):
                yield SkillChat.call('read_file', file_path=paths[0])
                return
            if last.name == 'read_file' and 'XLSX creation, editing, and analysis' in last.text:
                yield SkillChat.call('read_file', file_path=paths[1])
                return
            if last.name == 'read_file':
                assert 'PPTX' in last.text
                yield SkillChat.call('read_document', file_path=source, sheet='销售',
                                     start=2, end=2, start_column=2, end_column=2)
                return
            if last.name == 'read_document':
                data = json.loads(last.text)
                assert data['items'] == [{'index': 2, 'values': [128000]}], data
                yield SkillChat.call('create_document', file_path='/销售汇报.pptx', slides=[
                    {'title': '销售汇报'}, {'title': '华东区销售额', 'bullets': [str(data['items'][0]['values'][0])]},
                ])
                return
            assert last.text == '/销售汇报.pptx'
        elif prompt.startswith('检查指定文档范围'):
            _, format_name, *options = prompt.splitlines()[0].split()
            source = prompt.splitlines()[-1].removeprefix('- ')
            if last.name != 'read_document':
                selection = {'start': 2, 'end': 2}
                if format_name == 'xlsx':
                    selection = {'start': int(options[0]), 'end': int(options[1])}
                elif options:
                    selection['section'] = options[0]
                yield self.read(messages, format_name, file_path=source, **selection)
                return
            yield ChatGenerationChunk(message=AIMessageChunk(content=last.text))
            return
        elif prompt == '尝试在隐藏目录生成 PDF':
            if isinstance(last, HumanMessage):
                yield SkillChat.call('read_file', file_path='/builtin-skills/pdf/SKILL.md', limit=24)
                return
            if last.name == 'read_file':
                yield SkillChat.call('create_document', file_path='/.private/报告.pdf', title='报告')
                return
            assert last.status == 'error'
            yield ChatGenerationChunk(message=AIMessageChunk(content=last.text))
            return
        elif prompt.startswith('校验取消复杂文档'):
            if isinstance(last, HumanMessage):
                yield SkillChat.call('read_file', file_path='/builtin-skills/pdf/SKILL.md', limit=24)
                return
            if last.name == 'read_file':
                yield SkillChat.call('create_document', file_path='/已交付.pdf', title='Ready report')
                return
            if last.name == 'create_document':
                source = prompt.splitlines()[-1].removeprefix('- ')
                yield SkillChat.call('execute_document', language='python', script='pass', inputs=[source],
                                     outputs=[{'path': '/未完成.pdf'}])
                return
            yield ChatGenerationChunk(message=AIMessageChunk(content=last.text))
            return
        elif prompt.startswith('读取旧工作簿'):
            if isinstance(last, HumanMessage):
                path = prompt.splitlines()[-1].removeprefix('- ')
                yield SkillChat.call('get_file_content', reade_file_path=path)
                return
            yield ChatGenerationChunk(message=AIMessageChunk(content=last.text))
            return
        yield ChatGenerationChunk(message=AIMessageChunk(content='处理完成。'))


class RemoteToolChat(TestChatModel):
    def bind_tools(self, tools, **kwargs):
        remote_name = next((tool.name for tool in tools if getattr(tool, 'name', '').startswith('mcp_')), None)
        return self.bind(remote_name=remote_name, **kwargs)

    async def _astream(self, messages, stop=None, run_manager=None, *, remote_name=None, **kwargs):
        prompt = next(message.content for message in reversed(messages) if isinstance(message, HumanMessage))
        if prompt != '查询十月销售':
            async for chunk in super()._astream(messages, stop, run_manager, **kwargs):
                yield chunk
            return
        if remote_name and isinstance(messages[-1], HumanMessage):
            yield ChatGenerationChunk(message=AIMessageChunk(content='', tool_call_chunks=[{
                'name': remote_name, 'args': '{"month":"十月","api_key":"private-test-token"}',
                'id': 'remote-request', 'index': 0,
            }]))
            return
        yield ChatGenerationChunk(message=AIMessageChunk(content='远程工具流程已结束。'))


class ControlledMcp:
    def __init__(self):
        self.calls = []

    async def respond(self, request):
        if request.method != 'POST':
            return httpx.Response(405)
        if request.url.path != '/mcp':
            return httpx.Response(503)
        message = json.loads(await request.aread())
        if 'id' not in message:
            return httpx.Response(202)
        method = message['method']
        if method == 'initialize':
            result = {
                'protocolVersion': message['params']['protocolVersion'], 'capabilities': {'tools': {}},
                'serverInfo': {'name': 'Controlled MCP', 'version': '1'},
            }
        elif method == 'tools/list':
            result = {'tools': [{
                'name': 'sales', 'description': '按月读取销售记录。',
                'inputSchema': {'type': 'object', 'properties': {
                    'month': {'type': 'string'}, 'api_key': {'type': 'string', 'writeOnly': True},
                }},
            }]}
        elif method == 'tools/call':
            self.calls.append(message['params'])
            result = {'content': [{'type': 'text', 'text': '销售记录'}]}
        else:
            return httpx.Response(400)
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': message['id'], 'result': result})


def listen_for_event(client, app, path, event_type):
    """Read one live SSE event without TestClient buffering the complete response."""
    events = Queue()

    async def subscribe():
        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {'type': 'http.request', 'body': b'', 'more_body': False}
            await asyncio.Future()

        async def send(message):
            if message['type'] == 'http.response.start' and message['status'] != 200:
                events.put({'http_status': message['status']})
            if message['type'] == 'http.response.body':
                for line in message['body'].decode().splitlines():
                    if line.startswith('data: '):
                        event = json.loads(line[6:])
                        if event['type'] == event_type:
                            events.put(event)

        await app({
            'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'}, 'method': 'GET',
            'scheme': 'http', 'http_version': '1.1', 'path': path, 'query_string': b'',
            'headers': [(b'host', b'testserver'), (b'cookie', cookie)],
        }, receive, send)

    cookie = client.build_request('GET', path).headers['cookie'].encode()
    listener = client.portal.start_task_soon(subscribe)
    try:
        return events.get(timeout=8)
    finally:
        listener.cancel()
