import asyncio
import base64
import json
import os
import subprocess
import unittest
from contextlib import closing
from io import BytesIO
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch

from docx import Document
from docx.shared import Inches, Pt
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from openpyxl import Workbook, load_workbook
from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation
from pptx.dml.color import RGBColor
from pypdfium2 import PdfDocument

from content.all_agent import AllAgent
from content.document_container import DocumentContainerError
from content.middleware.run_actions import RunActions, current_actions
from content.tools.document_execution import execute_document
from content.tools.document_tools import create_document
from content.workspace import get_workspace_root
from core import agent_setting as config
from support_chat import DocumentChat


IMAGE = os.getenv('CLOUDPIVOT_TEST_DOCUMENT_IMAGE', '')


class DocumentWorkspace(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.multiple(config, ROOT_PATH_AGENT=self.enterContext(TemporaryDirectory()),
                                         DOCUMENT_IMAGE=IMAGE))
        self.run_config: RunnableConfig = {'configurable': {'thread_id': 'document-session'}}
        self.root = get_workspace_root(self.run_config)
        self.root.mkdir(parents=True)

    async def run_script(self, script, outputs, *, inputs=(), language='python', timeout=90):
        message = await execute_document.ainvoke({
            'type': 'tool_call', 'name': 'execute_document', 'id': 'document-call', 'args': {
                'language': language, 'script': script, 'outputs': outputs, 'inputs': list(inputs), 'timeout': timeout,
            },
        }, self.run_config)
        self.assertIsInstance(message, ToolMessage)
        return message


class DocumentDeliveryTest(DocumentWorkspace):
    async def test_document_failure_logs_docker_or_script_cause_without_raw_output(self):
        from uuid import uuid4

        run_id = str(uuid4())
        self.run_config['configurable'] = {'thread_id': run_id, 'workspace_id': 'document-session'}
        marker = (
            b'CLOUDPIVOT_DOCUMENT_FAILURE '
            b'{"stage":"script","reason":"script_exit","script_exit":1,"script_error":"FileNotFoundError"}\n'
        )
        cases = [
            ([(1, b'', b'Cannot connect to the Docker daemon: private-host')], 'docker_create', 'daemon_unreachable'),
            ([(0, b'', b''), (1, b'', b'private traceback\n' + marker)], 'script', 'script_exit'),
        ]
        for responses, stage, reason in cases:
            with self.subTest(stage=stage), patch.object(config, 'DOCUMENT_IMAGE', 'test-image'), patch(
                'content.document_container.shutil.which', return_value='docker',
            ), patch('content.document_container._capture', side_effect=responses), patch(
                'content.document_container._remove',
            ), self.assertLogs('AllAgent.document', level='WARNING') as captured:
                message = await self.run_script('private script', [{'path': '/private.pdf'}])
            self.assertEqual('error', message.status)
            logged = '\n'.join(captured.output)
            self.assertIn(f'run_id={run_id}', logged)
            self.assertIn(f'stage={stage}', logged)
            self.assertIn(f'reason={reason}', logged)
            if stage == 'script':
                self.assertIn('script_error=FileNotFoundError', logged)
            self.assertNotIn('private', logged)

    async def test_bad_output_declaration_is_logged_before_docker_starts(self):
        with patch.object(config, 'DOCUMENT_IMAGE', 'test-image'), patch(
            'content.tools.document_execution.run_document_container',
        ) as transport, self.assertLogs('AllAgent.document', level='WARNING') as captured:
            message = await self.run_script('private script', [{'path': '/private.json'}])
        self.assertEqual('error', message.status)
        transport.assert_not_called()
        self.assertIn('reason=unsupported_output_format', captured.output[0])
        self.assertNotIn('private', captured.output[0])

    async def test_missing_output_declaration_returns_a_logged_tool_error(self):
        with self.assertLogs('AllAgent.document', level='WARNING') as captured:
            message = await self.run_script('private script', [])
        self.assertEqual('error', message.status)
        self.assertIn('至少一个正式产物', message.text)
        self.assertIn('reason=invalid_tool_arguments', captured.output[0])
        self.assertNotIn('private', captured.output[0])

    async def test_complex_documents_explain_required_environment_when_disabled(self):
        with patch.object(config, 'DOCUMENT_IMAGE', ''):
            message = await self.run_script('raise AssertionError', [{'path': '/report.pdf'}])
            basic = await create_document.ainvoke({'file_path': '/basic.pdf', 'title': 'Basic report'}, self.run_config)
        self.assertEqual('error', message.status)
        self.assertIn('Linux Docker', message.text)
        self.assertEqual('/basic.pdf', basic)
        self.assertFalse((self.root / 'report.pdf').exists())

    async def test_invalid_output_keeps_original_and_prevents_delivery(self):
        original = self.root / 'template.docx'
        Document().save(str(original))
        original_data = original.read_bytes()
        transport = 'content.tools.document_execution.run_document_container'
        with patch.object(config, 'DOCUMENT_IMAGE', 'test-image'), patch(transport, return_value={'outputs': {
            '1.docx': {'data': base64.b64encode(original_data).decode()},
            '2.pdf': {'data': base64.b64encode(b'not a PDF').decode()},
        }}):
            message = await self.run_script('pass', [{'path': '/new.docx'}, {'path': '/bad.pdf'}])
        self.assertEqual('error', message.status)
        self.assertFalse((self.root / 'new.docx').exists())
        self.assertFalse((self.root / 'bad.pdf').exists())
        self.assertEqual(original_data, original.read_bytes())

        with patch.object(config, 'DOCUMENT_IMAGE', 'test-image'), patch(transport, return_value={'outputs': {
            '1.docx': {'data': base64.b64encode(b'not a DOCX').decode()},
        }}):
            message = await self.run_script('pass', [{'path': '/template.docx', 'overwrite': True}],
                                            inputs=['/template.docx'])
        self.assertEqual('error', message.status)
        self.assertEqual(original_data, original.read_bytes())

    async def test_concurrent_updates_cannot_overwrite_a_changed_original(self):
        original = self.root / 'template.docx'
        Document().save(str(original))
        ready = Barrier(2, timeout=5)

        def make_output(image, request, timeout, stopped):
            document = Document()
            document.add_paragraph(request['script'])
            buffer = BytesIO()
            document.save(buffer)
            ready.wait()
            return {'outputs': {'1.docx': {'data': base64.b64encode(buffer.getvalue()).decode()}}}

        with patch.object(config, 'DOCUMENT_IMAGE', 'test-image'), patch(
            'content.tools.document_execution.run_document_container', make_output,
        ):
            first, second = await asyncio.gather(*[
                self.run_script(text, [{'path': '/template.docx', 'overwrite': True}], inputs=['/template.docx'])
                for text in ('first', 'second')
            ])
        self.assertCountEqual(['success', 'error'], [first.status, second.status])
        self.assertEqual('first' if first.status == 'success' else 'second', Document(str(original)).paragraphs[0].text)

    async def test_conflicting_destinations_do_not_leave_files_or_directories(self):
        with patch.object(config, 'DOCUMENT_IMAGE', 'test-image'):
            message = await self.run_script('pass', [{'path': '/report.pdf'}, {'path': '/report.pdf/appendix.pdf'}])
        self.assertEqual('error', message.status)
        self.assertIn('产物路径', message.text)
        self.assertEqual([], list(self.root.iterdir()))

    async def test_cancelling_session_graph_waits_for_document_container_cleanup(self):
        started, cleaned = Event(), Event()
        (self.root / 'source.txt').write_text('Declared input', encoding='utf-8')

        def run_container(image, request, timeout, stopped):
            started.set()
            if stopped.wait(5):
                cleaned.set()
            raise DocumentContainerError('容器运行结束。')

        with patch.multiple(config, DOCUMENT_IMAGE='test-image', TAVILY_SEARCH_KEY=''), patch(
            'content.tools.document_execution.run_document_container', run_container,
        ):
            agent = AllAgent(model=DocumentChat()).agent
            actions = RunActions()
            token = current_actions.set(actions)
            try:
                async def stream_session():
                    async for _ in agent.astream({
                        'messages': [HumanMessage(content='校验取消复杂文档\n- /source.txt')],
                    }, self.run_config, stream_mode='messages'):
                        pass

                pending = asyncio.create_task(stream_session())
                try:
                    if not await asyncio.to_thread(started.wait, 10):
                        if pending.done():
                            pending.result()
                        self.fail('Session did not invoke the complex document tool')
                finally:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                    await actions.drain()
            finally:
                current_actions.reset(token)
        self.assertTrue(cleaned.is_set())
        self.assertTrue((self.root / '已交付.pdf').read_bytes().startswith(b'%PDF'))
        self.assertFalse((self.root / '未完成.pdf').exists())


@unittest.skipUnless(IMAGE, '需要预构建的 Linux Docker 文档镜像')
class LinuxDocumentAcceptanceTest(DocumentWorkspace):
    async def deliver(self, script, *paths, inputs=(), language='python'):
        message = await self.run_script(script, [{'path': path} for path in paths], inputs=inputs, language=language)
        self.assertEqual('success', message.status, message.text)
        return json.loads(message.text)['outputs']

    async def test_ocr_reads_only_declared_inputs_and_publishes_searchable_pdf(self):
        page = Image.new('RGB', (1800, 900), 'white')
        font = ImageFont.load_default(size=96)
        ImageDraw.Draw(page).text((125, 380), 'CloudPivot OCR sample', font=font, fill='black')
        page.save(self.root / 'scan.pdf', 'PDF', resolution=150)
        (self.root / 'undeclared.txt').write_text('other attachment', encoding='utf-8')
        other = get_workspace_root({'configurable': {'thread_id': 'other-account-session'}})
        other.mkdir()
        secret = other / 'other-account.txt'
        secret.write_text('other account', encoding='utf-8')
        await self.deliver(f'''
from pathlib import Path
import subprocess
assert [file.name for file in Path('inputs').iterdir()] == ['1.pdf']
assert not Path({str(secret)!r}).exists()
assert set(path.name for path in Path('/sys/class/net').iterdir()) == {{'lo'}}
subprocess.run(['ocrmypdf', '--jobs', '1', '--optimize', '0', '--output-type', 'pdf',
                'inputs/1.pdf', 'outputs/1.pdf'], check=True)
Path('outputs/unrequested.txt').write_text('intermediate')
''', '/searchable.pdf', inputs=['/scan.pdf'])
        with PdfDocument(self.root / 'searchable.pdf') as pdf, closing(pdf[0]) as page, closing(page.get_textpage()) as text:
            self.assertIn('CloudPivot OCR sample', text.get_text_bounded())
        self.assertEqual({'scan.pdf', 'undeclared.txt', 'searchable.pdf'}, {item.name for item in self.root.iterdir()})

    async def test_template_slides_and_word_edits_keep_layout(self):
        word = Document()
        word.sections[0].left_margin = Inches(0.75)
        run = word.add_heading().add_run('{{title}}')
        run.bold = True
        run.font.size = Pt(27)
        word.save(str(self.root / 'template.docx'))
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        box = slide.shapes.add_textbox(Inches(1.3), Inches(0.6), Inches(7), Inches(0.8))
        title = box.text_frame.paragraphs[0].add_run()
        title.text = '{{title}}'
        title.font.color.rgb = RGBColor.from_string('008050')
        deck.save(str(self.root / 'template.pptx'))

        await self.deliver('''
from docx import Document
from pptx import Presentation
word = Document('inputs/1.docx')
word.paragraphs[0].runs[0].text = 'Launch report'
word.save('outputs/1.docx')
deck = Presentation('inputs/2.pptx')
deck.slides[0].shapes[0].text_frame.paragraphs[0].runs[0].text = 'Launch deck'
deck.save('outputs/2.pptx')
''', '/edited.docx', '/edited.pptx', inputs=['/template.docx', '/template.pptx'])
        word = Document(str(self.root / 'edited.docx'))
        run = word.paragraphs[0].runs[0]
        self.assertEqual(('Launch report', True, Pt(27)), (run.text, run.bold, run.font.size))
        self.assertEqual(Inches(0.75), word.sections[0].left_margin)
        self.assertEqual('{{title}}', Document(str(self.root / 'template.docx')).paragraphs[0].text)
        slide = Presentation(str(self.root / 'edited.pptx')).slides[0]
        self.assertEqual(Inches(1.3), slide.shapes[0].left)
        title = slide.shapes[0].text_frame.paragraphs[0].runs[0]
        self.assertEqual(('Launch deck', '008050'), (title.text, str(title.font.color.rgb)))

    async def test_recalculation_keeps_unsupported_formula_and_returns_verified_cache(self):
        workbook = Workbook()
        workbook.active.title = 'Results'
        workbook.active.append([4, 6, '=SUM(A1:B1)', '=CLOUDPIVOT_UNKNOWN(A1)'])
        for row in range(2, 106):
            workbook.active.cell(row, 4, '=CLOUDPIVOT_UNKNOWN(A1)')
        workbook.save(self.root / 'template.xlsx')
        [result] = await self.deliver('''
const {copyFileSync} = require('node:fs');
copyFileSync('inputs/1.xlsx', 'outputs/1.xlsx');
''', '/checked.xlsx', inputs=['/template.xlsx'], language='javascript')
        self.assertEqual([f'Results!D{row}' for row in range(1, 106)], result['formulas']['unverified_cells'])
        workbook = load_workbook(self.root / 'checked.xlsx', data_only=False)
        self.assertEqual('=CLOUDPIVOT_UNKNOWN(A1)', workbook['Results']['D1'].value)
        workbook.close()
        cached = load_workbook(self.root / 'checked.xlsx', data_only=True)
        self.assertEqual(10, cached['Results']['C1'].value)
        cached.close()

    def containers(self):
        result = subprocess.check_output([
            'docker', 'container', 'ls', '-aq', '--filter', 'label=cloudpivot.document-job=1',
        ], timeout=10)
        return set(result.splitlines())

    async def test_failed_cancelled_and_timed_out_jobs_are_removed(self):
        before = self.containers()
        output = [{'path': '/missing.pdf'}]
        for script, timeout in [('raise ValueError()', 20), ('import time; time.sleep(60)', 5)]:
            message = await self.run_script(script, output, timeout=timeout)
            self.assertEqual('error', message.status)
            self.assertEqual(before, self.containers())
        pending = asyncio.create_task(self.run_script('import time; time.sleep(60)', output))
        try:
            async with asyncio.timeout(12):
                while self.containers() == before:
                    await asyncio.sleep(0.1)
        finally:
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertEqual(before, self.containers())
        self.assertFalse((self.root / 'missing.pdf').exists())
