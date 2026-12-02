"""Compare isolated and run-scoped containers through the authenticated FastAPI run API."""

import argparse
import json
import logging
import os
import platform
import statistics
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from zipfile import BadZipFile

from httpx import HTTPError
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGenerationChunk
from docx import Document
from openpyxl import Workbook, load_workbook
from PIL import Image
from pptx import Presentation
from pptx.util import Inches, Pt

from benchmark_chat_runs import BenchmarkModel, CASES as BASELINE_CASES, measure as measure_baseline, read_events
from connection.llm import get_llm, get_vlm
from content import document_visuals
from content.chat_runs import timing_logger
from content.run_timings import count
from core import agent_setting as config
from support_chat import SkillChat, TestChatModel
from test_account_chat_api import AccountChatIntegrationTest


MODES = ('per-call', 'per-run')
CASES = ('chat', 'basic_docx', 'complex_xlsx', 'visual_pptx')
TITLE = 'CloudPivot release review for the East region'
DOCX_TITLE = 'East region release notes'
DOCX_BODY = 'The East region reported 128000 in net sales.'
BASELINE_TARGETS = {
    'chat': {'total_ms': 691.0},
    'chat_with_tool': {'progress_ms': 550.0, 'total_ms': 950.0, 'progress_model_calls': 0},
    'workbook': {'progress_ms': 560.0, 'artifact_ms': 1100.0, 'total_ms': 1440.0, 'progress_model_calls': 0},
}


class TimingLog(logging.Handler):
    def __init__(self):
        super().__init__()
        self.runs = {}

    def emit(self, record):
        if record.msg == 'Document run timings %s %s':
            run, data = record.args
            self.runs[str(run)] = json.loads(data)


class VisionReviews(BaseCallbackHandler):
    def __init__(self):
        self.pages = []

    def on_llm_end(self, response, **kwargs):
        messages = [generation.message for row in response.generations for generation in row
                    if hasattr(generation, 'message')]
        for message in messages:
            text = message.text.strip()
            if text.startswith('```') and text.endswith('```'):
                text = '\n'.join(text.splitlines()[1:-1])
            try:
                pages = json.loads(text)['pages']
            except (ValueError, KeyError, TypeError):
                continue
            if isinstance(pages, list) and len(pages) == 1:
                page = pages[0]
                if (isinstance(page, dict) and type(page.get('page')) is int and page['page'] == 1
                        and page.get('checked') is True and isinstance(page.get('findings'), list)
                        and all(isinstance(finding, str) for finding in page['findings'])):
                    self.pages.append(pages)


class GuidedVisualChat(TestChatModel):
    """Pin the tool sequence and use the configured models for vision and the final response."""

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        prompt = next(message.text for message in reversed(messages) if isinstance(message, HumanMessage))
        tool_messages = [message for message in messages if message.type == 'tool']
        if prompt.startswith('使用附件作为演示文稿模板') and len(tool_messages) < 5:
            step = len(tool_messages)
            if step == 0:
                yield SkillChat.call('read_file', file_path='/builtin-skills/pptx/SKILL.md', limit=24)
            elif step in (1, 3):
                width, size = (2, 54) if step == 1 else (8, 22)
                source = prompt.splitlines()[-1].removeprefix('- ') if step == 1 else '/draft.pptx'
                target = '/draft.pptx' if step == 1 else '/final.pptx'
                script = (
                    'from pptx import Presentation\n'
                    'from pptx.enum.text import MSO_AUTO_SIZE\n'
                    'from pptx.util import Inches, Pt\n'
                    'deck = Presentation("inputs/1.pptx")\n'
                    'title = deck.slides[0].shapes[0]\n'
                    f'title.width = Inches({width})\n'
                    'title.text_frame.word_wrap = False\n'
                    'title.text_frame.auto_size = MSO_AUTO_SIZE.NONE\n'
                    f'title.text_frame.paragraphs[0].runs[0].font.size = Pt({size})\n'
                    'deck.save("outputs/1.pptx")\n'
                )
                yield SkillChat.call('execute_document', language='python', script=script, inputs=[source],
                                     outputs=[{'path': target}])
            else:
                name = '/draft.pptx' if step == 2 else '/final.pptx'
                yield SkillChat.call('inspect_document_layout', file_path=name, pages=[1])
            return
        if tool_messages:
            prompt = '请简要报告这次演示文稿的最后一次版面检查结果：\n' + tool_messages[-1].text
        count('provider_text_calls')
        async for chunk in get_llm().astream(prompt):
            yield ChatGenerationChunk(message=AIMessageChunk(content=chunk.text))


def _artifacts(test, url):
    return {event['name']: event['artifact_id'] for event in test.client.get(url).json()[0]['artifacts']}


def _container_names():
    result = subprocess.run(
        ['docker', 'container', 'ls', '-a', '--filter', 'label=cloudpivot.document-job=1', '--format', '{{.Names}}'],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return set(result.stdout.splitlines())


def _sample(case):
    if case == 'chat':
        return '你好', None
    if case == 'basic_docx':
        return f'请用 create_document 创建 basic.docx。标题为 {DOCX_TITLE}，正文只有一段：{DOCX_BODY}', None

    content = BytesIO()
    if case == 'complex_xlsx':
        workbook = Workbook()
        workbook.active.append(['Region', 'Sales'])
        workbook.active.append(['East', 128000])
        workbook.save(content)
        name = 'sales.xlsx'
        text = (
            '请只调用一次 execute_document，以附件为输入，在同一调用中用 openpyxl 修改这个表格。'
            'C1 写 Double sales，C2 写公式 =B2*2，保留原表格其余内容，'
            '交付路径 /summary.xlsx。先读取对应文档 Skill。'
        )
    else:
        slides = Presentation()
        slide = slides.slides.add_slide(slides.slide_layouts[6])
        box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(7), Inches(1.5))
        box.text_frame.paragraphs[0].add_run().text = TITLE
        slides.save(content)
        name = 'template.pptx'
        text = (
            '使用附件作为演示文稿模板，保留封面的英文标题和原始文字。先读取对应文档 Skill。'
            '请在本次运行中实际执行以下顺序：'
            '1. 用 execute_document 修改附件，用 python-pptx 把第一页唯一文本框的宽度设为 2 英寸、'
            '关闭自动换行和自动调整大小，并把标题字号设为 54 磅，另存为 /draft.pptx。'
            '2. 用 inspect_document_layout 检查 /draft.pptx 的第 1 页。'
            '3. 根据检查修订，以 /draft.pptx 为输入再次用 execute_document 将文本框宽度调到 8 英寸、'
            '标题字号调到 22 磅。位置和标题文字保持原样，另存为 /final.pptx。'
            '4. 再用 inspect_document_layout 检查 /final.pptx 的第 1 页。'
            '这是布局迭代测试，两个版本都要交付，无需额外导出截图。'
        )
    return text, (name, content.getvalue())


def _request(test, session, sample):
    text, attachment = sample
    if attachment is None:
        return {'text': text}
    name, data = attachment
    upload = test.client.post(f'{session}/files', params={'name': name}, content=data)
    upload.raise_for_status()
    return {'text': text, 'attachment_ids': [upload.json()['id']]}


def _verify_artifacts(test, case, session, run, events, reviews, screenshot_dir):
    artifacts = _artifacts(test, f'{session}/runs')
    quality = {'case': case, 'artifacts': sorted(artifacts), 'passed': True}

    def get(name):
        file_url = f'{run}/artifacts/{artifacts[name]}'
        download = test.client.get(file_url)
        download.raise_for_status()
        return file_url, BytesIO(download.content)

    if case == 'chat':
        assert not artifacts and any(event['type'] == 'text_delta' for event in events)
    elif case == 'basic_docx':
        _, content = get('basic.docx')
        paragraphs = [item.text for item in Document(content).paragraphs]
        assert DOCX_TITLE in paragraphs and DOCX_BODY in paragraphs
    elif case == 'complex_xlsx':
        executions = [event for event in events if event['type'] == 'tool_result' and event['label'] == '处理复杂文档']
        assert len(executions) == 1 and executions[0]['status'] == 'completed'
        _, content = get('summary.xlsx')
        for data_only, expected in ((False, '=B2*2'), (True, 256000)):
            content.seek(0)
            workbook = load_workbook(content, data_only=data_only, read_only=True)
            try:
                assert workbook.active['B2'].value == 128000 and workbook.active['C1'].value == 'Double sales'
                assert workbook.active['C2'].value == expected
            finally:
                workbook.close()
    else:
        steps = [event['label'] for event in events if event['type'] == 'tool_result' and event['status'] == 'completed'
                 and event['label'] in {'处理复杂文档', '检查文档版面'}]
        assert steps == ['处理复杂文档', '检查文档版面'] * 2
        for name, width, size in (('draft.pptx', 2, 54), ('final.pptx', 8, 22)):
            file_url, content = get(name)
            slide, = Presentation(content).slides
            title, = slide.shapes
            assert title.text == TITLE and title.width == Inches(width)
            assert title.text_frame.paragraphs[0].runs[0].font.size == Pt(size)
            rendered = test.client.get(f'{file_url}/preview')
            rendered.raise_for_status()
            assert rendered.headers.get('X-CloudPivot-Quality-Pages') == '0'
            with Image.open(BytesIO(rendered.content)) as screenshot:
                with screenshot.convert('L') as grayscale, grayscale.point(lambda level: 255 if level < 80 else 0) as ink:
                    bounds = ink.getbbox()
                    assert bounds is not None
                    right_edge = bounds[2] / screenshot.width
                    assert right_edge >= 0.98 if name == 'draft.pptx' else right_edge < 0.95
            if screenshot_dir is not None:
                screenshot_dir.mkdir(parents=True, exist_ok=True)
                (screenshot_dir / f'{Path(name).stem}.png').write_bytes(rendered.content)
        assert len(reviews) == 2
    return quality


def _measure(test, case, sample, timings, reviews, screenshot_dir=None, guided=False):
    session = f"/api/sessions/{test.client.post('/api/sessions').json()['id']}"
    request = _request(test, session, sample)
    # Compare with a cold render cache in every timed sample.
    with document_visuals.cache_lock:
        document_visuals.cache.clear()
        document_visuals.cache_size = 0
    before = _container_names()
    reviews.pages.clear()
    started = perf_counter()
    response = test.client.post(f'{session}/runs', json=request)
    response.raise_for_status()
    run_id = response.json()['id']
    run = f'/api/runs/{run_id}'
    path = f'{run}/events'
    cookie = test.client.build_request('GET', path).headers['cookie'].encode()
    events = []
    observed, _ = test.client.portal.call(lambda: read_events(
        test.app, path, cookie, started, timeout=330, events=events,
    ))
    status = next((event['status'] for event in events if event['type'] == 'done'), 'observer_timeout')
    if status == 'observer_timeout':
        test.client.post(f'{run}/stop', json={}).raise_for_status()
    failed_tools = [event['label'] for event in events if event['type'] == 'tool_result' and event['status'] == 'failed']
    leaks = _container_names() - before
    result = timings.runs.pop(run_id, {'stage_ms': {}, 'counts': {}})
    counts = result['counts']
    try:
        quality = _verify_artifacts(test, case, session, run, events, reviews.pages, screenshot_dir)
    except (AssertionError, AttributeError, KeyError, ValueError, OSError, HTTPError, BadZipFile) as exc:
        quality = {'passed': False, 'error': type(exc).__name__}
    text_counter = 'provider_text_calls' if guided else 'agent_model_calls'
    return {**observed, **result, 'status': status, 'failed_tools': failed_tools,
            'model_calls': counts.get(text_counter, 0) + counts.get('vision_model_calls', 0),
            'artifact_quality': quality, 'leftover_containers': len(leaks), 'vision_reviews': list(reviews.pages)}


def _median_rows(rows):
    metrics = ('progress_ms', 'artifact_ms', 'total_ms', 'model_calls')
    accepted = [row for row in rows if row['status'] == 'completed' and row['artifact_quality']['passed']
                and not row['failed_tools'] and not row['leftover_containers']]
    stages = set().union(*(row['stage_ms'] for row in accepted))
    stage_samples = {stage: [row['stage_ms'][stage] for row in accepted if stage in row['stage_ms']]
                     for stage in sorted(stages)}
    return {
        **{name: statistics.median(values) if (values := [row[name] for row in accepted if row[name] is not None])
           else None for name in metrics},
        'stage_ms': {stage: statistics.median(values) for stage, values in stage_samples.items()},
        'stage_samples': {stage: len(values) for stage, values in stage_samples.items()},
        'accepted': len(accepted),
        'completed': sum(row['status'] == 'completed' for row in rows),
        'quality_passed': sum(row['artifact_quality']['passed'] for row in rows),
        'failed_tools': sum(len(row['failed_tools']) for row in rows),
        'leftover_containers': sum(row['leftover_containers'] for row in rows),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--case', action='append', choices=CASES, help='Limit the live comparison to these cases.')
    parser.add_argument('--guided-visual', action='store_true',
                        help='Use a fixed PPTX tool sequence and the real vision and text models.')
    parser.add_argument('--screenshots', type=Path, help='Save synthetic PPTX verification screenshots for visual review.')
    parser.add_argument('--baseline', action='store_true', help='Replay task 01 with its original model and input.')
    parser.add_argument('--linux-engine', default='', help='Linux Docker host description for the report.')
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error('--repeat must be at least 1')
    if args.guided_visual and (args.baseline or (args.case and args.case != ['visual_pptx'])):
        parser.error('--guided-visual is a visual_pptx-only live benchmark')
    if not os.getenv('CLOUDPIVOT_TEST_DATABASE_URL'):
        parser.error('Set CLOUDPIVOT_TEST_DATABASE_URL to a disposable-schema PostgreSQL database.')
    image = os.getenv('CLOUDPIVOT_TEST_DOCUMENT_IMAGE', '')
    if not args.baseline and not image:
        parser.error('Set CLOUDPIVOT_TEST_DOCUMENT_IMAGE to the image built from docker/document/Dockerfile.')

    timings = TimingLog()
    timing_logger.addHandler(timings)
    test = AccountChatIntegrationTest()
    try:
        test.setUp()
        test.login('operator', 'operator-test-pass')
        if args.baseline:
            test.enterContext(patch.object(test, 'chat_model', BenchmarkModel))
            with patch.multiple(config, DOCUMENT_REUSE_PER_RUN=False, DOCUMENT_TIMINGS=False):
                for case in BASELINE_CASES:
                    measure_baseline(test, case)
                samples = {case: [measure_baseline(test, case) for _ in range(args.repeat)] for case in BASELINE_CASES}
            model = 'BenchmarkModel (100 ms)'
            medians = {
                case: {key: statistics.median(values) if (values := [row[key] for row in rows if row[key] is not None])
                       else None for key in rows[0]}
                for case, rows in samples.items()
            }
        else:
            test.enterContext(patch.object(test, 'chat_model', GuidedVisualChat if args.guided_visual else get_llm))
            model = {'text': get_llm().model_name, 'vision': get_vlm().model_name}
            cases = ('visual_pptx',) if args.guided_visual else tuple(dict.fromkeys(args.case or CASES))
            fixtures = {case: _sample(case) for case in {*cases, 'chat'}}
            reviews = VisionReviews()
            samples = {mode: {case: [] for case in cases} for mode in MODES}
            with (
                patch.multiple(config, DOCUMENT_IMAGE=image, DOCUMENT_TIMINGS=True),
                patch('content.tools.document_visual_tools.get_vlm',
                      side_effect=lambda model: get_vlm(model).with_config(callbacks=[reviews])),
            ):
                _measure(test, 'chat', fixtures['chat'], timings, reviews, guided=args.guided_visual)
                for iteration in range(args.repeat):
                    order = MODES if iteration % 2 == 0 else MODES[::-1]
                    for case in cases:
                        for mode in order:
                            with patch.object(config, 'DOCUMENT_REUSE_PER_RUN', mode == 'per-run'):
                                screenshots = args.screenshots / mode / str(iteration + 1) if args.screenshots else None
                                result = _measure(test, case, fixtures[case], timings, reviews, screenshots,
                                                  guided=args.guided_visual)
                                samples[mode][case].append(result)
                                print(f'{iteration + 1}/{args.repeat} {mode} {case}: '
                                      f'{result["status"]}, quality={result["artifact_quality"]["passed"]}',
                                      file=sys.stderr, flush=True)
            medians = {mode: {case: _median_rows(rows) for case, rows in cases.items()}
                       for mode, cases in samples.items()}
    finally:
        test.doCleanups()
        timing_logger.removeHandler(timings)
    print(json.dumps({'environment': platform.platform(), 'python': platform.python_version(),
                      'linux_engine': args.linux_engine, 'model': model, 'image': image or None,
                      'guided_visual': args.guided_visual,
                      'baseline_targets': BASELINE_TARGETS if args.baseline else None,
                      'samples': samples, 'medians': medians}, indent=2))


if __name__ == '__main__':
    main()
