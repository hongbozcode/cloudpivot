"""Measure the existing authenticated run and SSE interfaces on a local test database."""

import asyncio
import json
import platform
import statistics
from collections import Counter
from io import BytesIO
from time import perf_counter
from typing import ClassVar
from unittest.mock import patch

from langchain_core.messages import AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGenerationChunk
from openpyxl import Workbook

from support_chat import TestChatModel
from test_account_chat_api import AccountChatIntegrationTest


MODEL_DELAY = 0.1
REPORT = b'Region,Sales\nEast,128000\n'
CASES = ('chat', 'chat_with_tool', 'workbook')


class BenchmarkModel(TestChatModel):
    calls: ClassVar[Counter] = Counter()

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls['progress'] += 1
        await asyncio.sleep(MODEL_DELAY)
        return await super()._agenerate(messages, stop, run_manager, **kwargs)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls['main'] += 1
        await asyncio.sleep(MODEL_DELAY)
        prompt = next(message.text for message in reversed(messages) if isinstance(message, HumanMessage))
        last = messages[-1]
        call = None
        if prompt.startswith('Summarize the attached workbook'):
            source = prompt.splitlines()[-1].removeprefix('- ')
            if isinstance(last, HumanMessage):
                call = 'get_file_content', {'reade_file_path': source}
            elif last.name == 'get_file_content':
                assert '128000' in last.text, last.text
                output = source.rsplit('/', 1)[0] + '/summary.csv'
                call = 'write_file', {'file_path': output, 'content': REPORT.decode()}
        elif prompt == '请查询时间并回答' and isinstance(last, HumanMessage):
            call = 'get_current_time', {}
        if call:
            tool, arguments = call
            yield ChatGenerationChunk(message=AIMessageChunk(content='', tool_call_chunks=[{
                'name': tool, 'args': json.dumps(arguments), 'id': f'benchmark-{tool}', 'index': 0,
            }]))
        else:
            yield ChatGenerationChunk(message=AIMessageChunk(content='处理完成。'))


async def read_events(app, path, cookie, started, *, timeout=15, events=None):
    metrics = {'progress_ms': None, 'artifact_ms': None, 'total_ms': None}
    artifact = None
    first_request = True

    async def receive():
        nonlocal first_request
        if first_request:
            first_request = False
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        await asyncio.Future()

    async def send(message):
        nonlocal artifact
        if message['type'] == 'http.response.start':
            assert message['status'] == 200, message['status']
        elif message['type'] == 'http.response.body':
            elapsed = round((perf_counter() - started) * 1000, 1)
            for line in message['body'].decode().splitlines():
                if not line.startswith('data: '):
                    continue
                event = json.loads(line[6:])
                if events is not None:
                    events.append(event)
                if event['type'] == 'progress' and metrics['progress_ms'] is None:
                    metrics['progress_ms'] = elapsed
                if event['type'] == 'artifact' and artifact is None:
                    metrics['artifact_ms'] = elapsed
                    artifact = event['artifact_id']
                if event['type'] == 'done':
                    if events is None:
                        assert event['status'] == 'completed', event
                    metrics['total_ms'] = elapsed

    try:
        async with asyncio.timeout(timeout):
            await app({
                'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'}, 'method': 'GET',
                'scheme': 'http', 'http_version': '1.1', 'path': path, 'query_string': b'',
                'headers': [(b'host', b'testserver'), (b'cookie', cookie)],
            }, receive, send)
    except TimeoutError:
        if events is None:
            raise
    if events is None:
        assert metrics['total_ms'] is not None
    return metrics, artifact


def measure(test, case):
    session = test.client.post('/api/sessions').json()['id']
    base = f'/api/sessions/{session}'
    request = {'text': '你好'}
    if case == 'chat_with_tool':
        request = {'text': '请查询时间并回答'}
    elif case == 'workbook':
        workbook = Workbook()
        workbook.active.append(['Region', 'Sales'])
        workbook.active.append(['East', 128000])
        output = BytesIO()
        workbook.save(output)
        source = test.client.post(f'{base}/files', params={'name': 'sales.xlsx'}, content=output.getvalue())
        assert source.status_code == 201, source.text
        request = {'text': 'Summarize the attached workbook', 'attachment_ids': [source.json()['id']]}
    # Allow for a session with a realistic directory listing, without timing fixture setup.
    from content.workspace import get_workspace_root
    workspace = get_workspace_root({'configurable': {'thread_id': session}})
    for directory in range(10):
        folder = workspace / 'reference' / str(directory)
        folder.mkdir(parents=True, exist_ok=True)
        for index in range(20):
            (folder / f'{index}.txt').write_text('reference', encoding='utf-8')
    BenchmarkModel.calls.clear()
    started = perf_counter()
    run = test.client.post(f'{base}/runs', json=request)
    assert run.status_code == 202, run.text
    run_path = f"/api/runs/{run.json()['id']}"
    path = f'{run_path}/events'
    cookie = test.client.build_request('GET', path).headers['cookie'].encode()
    metrics, artifact = test.client.portal.call(read_events, test.app, path, cookie, started)
    assert (artifact is not None) == (case == 'workbook')
    if artifact:
        assert test.client.get(f'{run_path}/artifacts/{artifact}').content == REPORT
    return {**metrics, 'model_calls': sum(BenchmarkModel.calls.values()),
            'progress_model_calls': BenchmarkModel.calls['progress']}


if __name__ == '__main__':
    test = AccountChatIntegrationTest()
    with patch('support_chat.TestChatModel', BenchmarkModel):
        try:
            test.setUp()
            test.login('operator', 'operator-test-pass')
            samples = {case: [] for case in CASES}
            for iteration in range(6):
                for case in CASES:
                    result = measure(test, case)
                    if iteration:
                        samples[case].append(result)
        finally:
            test.doCleanups()
    print(json.dumps({
        'environment': platform.platform(), 'python': platform.python_version(),
        'model': 'BenchmarkModel', 'model_delay_ms': MODEL_DELAY * 1000,
        'samples': samples,
        'medians': {case: {metric: statistics.median(sample[metric] for sample in rows)
                            if rows[0][metric] is not None else None for metric in rows[0]}
                    for case, rows in samples.items()},
    }, indent=2))
