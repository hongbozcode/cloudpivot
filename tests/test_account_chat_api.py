import json
import os
import unittest
from contextlib import ExitStack
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from core.web_settings import WebSettings
from main import create_app


class AccountChatEndpointTest(unittest.TestCase):
    def test_run_timeout_defaults_to_thirty_minutes_and_rejects_invalid_values(self):
        with patch.dict(os.environ):
            os.environ.pop('CLOUDPIVOT_RUN_TIMEOUT_SECONDS', None)
            self.assertEqual(1800, WebSettings(_env_file=None).run_timeout_seconds)
            for value in ('', '0', '-1', '2.5', '2.0', 'two'):
                with self.subTest(value=value):
                    os.environ['CLOUDPIVOT_RUN_TIMEOUT_SECONDS'] = value
                    with self.assertRaisesRegex(ValueError, 'CLOUDPIVOT_RUN_TIMEOUT_SECONDS'):
                        create_app(settings=WebSettings(_env_file=None))

    def test_account_features_require_database_configuration(self):
        with TestClient(create_app(settings=WebSettings(database_url='', redis_url='', _env_file=None))) as client:
            response = client.get('/api/auth/me')

        self.assertEqual(503, response.status_code)

    def test_redis_configuration_never_selects_database_zero(self):
        with patch.dict(os.environ, {
            'CLOUDPIVOT_DATABASE_URL': '',
            'CLOUDPIVOT_REDIS_URL': '127.0.0.1:6379',
            'CLOUDPIVOT_REDIS_PASSWORD': '',
        }):
            self.assertEqual('redis://127.0.0.1:6379/1', WebSettings().redis_url)
        with self.assertRaisesRegex(ValueError, 'DB 1'):
            WebSettings(redis_url='redis://127.0.0.1:6379/0')


@unittest.skipUnless(os.getenv('CLOUDPIVOT_TEST_DATABASE_URL'), '需要 PostgreSQL 集成测试库')
class AccountChatIntegrationTest(unittest.TestCase):
    def setUp(self):
        import asyncio
        import threading

        from langchain.tools import tool
        from psycopg import connect, sql
        from psycopg.conninfo import make_conninfo

        from api.bootstrap import event_loop
        from api.manage import create_operator
        from core import agent_setting as config
        from core.security import hash_password
        from content.all_agent import AllAgent
        from content.workspace import get_workspace_root
        from support_chat import TestChatModel

        self.writer_started = threading.Event()
        self.finish_writing = threading.Event()

        @tool
        def write_slow_report() -> str:
            """Write a report after a controlled delay."""
            self.writer_started.set()
            if not self.finish_writing.wait(timeout=5):
                raise TimeoutError
            root = get_workspace_root()
            root.mkdir(parents=True, exist_ok=True)
            (root / 'slow-report.txt').write_text('慢速报告', encoding='utf-8')
            return '报告完成'

        @tool
        def write_visual_sample(color: str) -> str:
            """Write one version of the PDF used for visual acceptance."""
            from PIL import Image

            root = get_workspace_root()
            root.mkdir(parents=True, exist_ok=True)
            with Image.new('RGB', (320, 240), color) as image:
                image.save(root / 'visual.pdf')
            return 'visual.pdf'

        class TestAgent(AllAgent):
            def _get_tools(self):
                return [*super()._get_tools(), write_slow_report, write_visual_sample]

        database_url = os.environ['CLOUDPIVOT_TEST_DATABASE_URL']
        schema_name = f'cloudpivot_test_{uuid4().hex}'
        schema = sql.Identifier(schema_name)
        with connect(database_url, autocommit=True) as conn:
            conn.execute(sql.SQL('CREATE SCHEMA {}').format(schema))

        def cleanup():
            with connect(database_url, autocommit=True) as conn:
                conn.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(schema))

        self.addCleanup(cleanup)
        test_url = make_conninfo(database_url, options=f'-c search_path={schema_name}')

        with asyncio.Runner(loop_factory=event_loop) as runner:
            runner.run(create_operator(test_url, 'operator', hash_password('operator-test-pass')))
        self.enterContext(patch.multiple(
            config, TAVILY_SEARCH_KEY='', ROOT_PATH_AGENT=self.enterContext(TemporaryDirectory()),
        ))
        settings = WebSettings(
            database_url=test_url,
            redis_url=os.getenv('CLOUDPIVOT_TEST_REDIS_URL', ''),
            cookie_secure=False,
            _env_file=None,
        )
        self.chat_model = TestChatModel
        self.app = create_app(settings=settings, agent_factory=lambda saver: TestAgent(
            model=self.chat_model(), checkpointer=saver,
        ).agent)
        self.clients = self.enterContext(ExitStack())
        self.client = self.clients.enter_context(TestClient(self.app, backend_options={'loop_factory': event_loop}))

    def login(self, username, password='member-test-pass'):
        self.client.cookies.clear()
        response = self.client.post('/api/auth/login', json={'username': username, 'password': password})
        self.assertEqual(200, response.status_code, response.text)
        self.assertIn('httponly', response.headers['set-cookie'].lower())
        return response.json()

    def create_invite(self):
        response = self.client.post('/api/ops/invitations', json={})
        self.assertEqual(201, response.status_code, response.text)
        return response.json()['token']

    def register(self, username, token):
        return self.client.post('/api/auth/register', json={
            'username': username, 'password': 'member-test-pass', 'token': token,
        })

    def test_imported_skills_are_private_and_pinned_for_the_running_agent(self):
        from io import BytesIO
        from zipfile import ZipFile

        from support_chat import SkillChat

        self.chat_model = SkillChat
        self.enterContext(patch('content.middleware.minio_middle.MinioMiddle._publish_archive', return_value=None))
        self.login('operator', 'operator-test-pass')
        for username in ('skill-owner', 'skill-other'):
            self.assertEqual(201, self.register(username, self.create_invite()).status_code)
        self.login('skill-owner')
        library = '/api/skills'
        plain = b'---\nname: weekly\ndescription: Weekly notes\n---\nWeekly checklist.'
        reply = self.client.post(library, params={'name': 'SKILL.md'}, content=plain)
        self.assertEqual(201, reply.status_code, reply.text)
        self.assertEqual(plain.decode(), self.client.get(f"{library}/{reply.json()['id']}").json()['markdown'])

        archive = BytesIO()
        with ZipFile(archive, 'w') as bundle:
            bundle.writestr('monthly/SKILL.md', b'---\nname: monthly\ndescription: Monthly summary\n---\nRead references/checklist.txt.')
            bundle.writestr('monthly/references/checklist.txt', b'Private monthly checklist.')
        reply = self.client.post(library, params={'name': 'monthly.zip'}, content=archive.getvalue())
        self.assertEqual(201, reply.status_code, reply.text)
        skill = f"{library}/{reply.json()['id']}"
        asset = skill + '/asset?path=references/checklist.txt'
        self.assertEqual('Private monthly checklist.', self.client.get(asset).json()['text'])
        self.assertFalse(reply.json()['enabled'])
        self.assertEqual(422, self.client.post(library, params={'name': 'SKILL.md'}, content=b'Invalid').status_code)
        malformed = plain.replace(b'---\nWeekly', b'metadata: {created: 2026-99-99}\n---\nWeekly')
        self.assertEqual(422, self.client.post(library, params={'name': 'SKILL.md'}, content=malformed).status_code)
        for path in ('../escaped.txt', '汉' * 100 + '.txt'):
            with ZipFile(archive := BytesIO(), 'w') as bundle:
                bundle.writestr('SKILL.md', plain)
                bundle.writestr(path, b'invalid')
            self.assertEqual(422, self.client.post(library, params={'name': 'bad.zip'}, content=archive.getvalue()).status_code)

        self.assertTrue(self.client.patch(skill, json={'enabled': True}).json()['enabled'])
        session = self.client.post('/api/sessions').json()['id']
        run = self.client.post(f'/api/sessions/{session}/runs', json={'text': '等待后使用月报 Skill'})
        self.assertEqual(202, run.status_code, run.text)
        self.assertTrue(self.writer_started.wait(timeout=8))
        try:
            self.assertFalse(self.client.patch(skill, json={'enabled': False}).json()['enabled'])
        finally:
            self.finish_writing.set()
        self.assertIn('已读取个人月报资料', self.client.get(f"/api/runs/{run.json()['id']}/events").text)

        self.login('skill-other')
        self.assertEqual([], self.client.get(library).json())
        for response in (self.client.get(skill), self.client.get(asset), self.client.patch(skill, json={'enabled': True})):
            self.assertEqual(404, response.status_code)
        self.assertIn('个人月报 Skill 不可用', self.run_skill_task('使用个人月报 Skill'))
        self.login('skill-owner')
        self.assertIn('个人月报 Skill 不可用', self.run_skill_task('使用个人月报 Skill'))
        self.assertTrue(self.client.patch(skill, json={'enabled': True}).json()['enabled'])
        self.assertIn('已读取个人月报资料', self.run_skill_task('使用个人月报 Skill'))
        target = self.client.post('/api/sessions').json()['id']
        self.assertIn('已复制月报资料', self.run_skill_task('复制月报资料', target))
        files = f'/api/sessions/{target}/files'
        reference = next(file for file in self.client.get(files).json() if file['name'] == 'checklist.txt')
        self.assertEqual(b'Private monthly checklist.', self.client.get(f"{files}/{reference['id']}/download").content)

    def run_skill_task(self, text, session=None):
        session = session or self.client.post('/api/sessions').json()['id']
        run = self.client.post(f'/api/sessions/{session}/runs', json={'text': text})
        self.assertEqual(202, run.status_code, run.text)
        return self.client.get(f"/api/runs/{run.json()['id']}/events").text

    def test_session_skill_is_refreshed_during_the_run_and_published_explicitly(self):
        from support_chat import SkillChat

        self.chat_model = SkillChat
        publish_archive = self.enterContext(patch('content.middleware.minio_middle.minio_client.create_bucket'))
        self.login('operator', 'operator-test-pass')
        for username in ('session-skill-owner', 'session-skill-other'):
            self.assertEqual(201, self.register(username, self.create_invite()).status_code)
        self.login('session-skill-owner')
        session = self.client.post('/api/sessions').json()['id']
        library = '/api/skills'
        skills = f'/api/sessions/{session}/skills'
        skill = skills + '/monthly-report'

        self.assertIn('已试用新月报流程', self.run_skill_task('创建月报 Skill 并试用', session))
        self.assertEqual('monthly-report', self.client.get(skills).json()[0]['name'])
        draft = self.client.get(skill).json()
        self.assertIn('Monthly workflow: draft', draft['markdown'])
        self.assertEqual([], self.client.get(library).json())
        self.assertIn('月报流程不可用', self.run_skill_task('使用已发布的月报 Skill'))

        self.assertIn('已试用更新后的月报流程', self.run_skill_task('更新月报 Skill 并试用', session))
        detail = self.client.get(skill).json()
        self.assertIn('Monthly workflow: revised', detail['markdown'])
        self.assertFalse(detail['published'])
        self.assertEqual(409, self.client.post(skill + '/publish', json={'revision': draft['revision']}).status_code)
        publication = {'revision': detail['revision']}
        self.assertEqual(['references/steps.txt'], [asset['path'] for asset in detail['assets']])
        asset_url = skill + '/asset?path=references/steps.txt'
        self.assertEqual('地区汇总模板', self.client.get(asset_url).json()['text'])

        self.login('session-skill-other')
        for response in (self.client.get(skills), self.client.get(skill), self.client.get(asset_url),
                         self.client.post(skill + '/publish', json=publication)):
            self.assertEqual(404, response.status_code)
        self.login('session-skill-owner')
        reply = self.client.post(skill + '/publish', json=publication)
        self.assertEqual(201, reply.status_code, reply.text)
        saved = reply.json()
        self.assertTrue(self.client.get(skill).json()['published'])
        self.assertEqual(saved, self.client.post(skill + '/publish', json=publication).json())
        self.assertFalse(saved['enabled'])
        personal = f"{library}/{saved['id']}"
        download = self.client.get(f'{personal}/asset?path=references/steps.txt&download=true')
        self.assertEqual('地区汇总模板'.encode(), download.content)
        self.assertIn('attachment', download.headers['content-disposition'])
        self.assertIn('月报流程不可用', self.run_skill_task('使用已发布的月报 Skill'))
        self.assertTrue(self.client.patch(personal, json={'enabled': True}).json()['enabled'])
        self.assertIn('已读取发布后的月报流程', self.run_skill_task('使用已发布的月报 Skill'))
        publish_archive.assert_not_called()

    def test_remote_mcp_connection_belongs_to_the_account(self):
        self.login('operator', 'operator-test-pass')
        for username in ('mcp-owner', 'mcp-other'):
            self.assertEqual(201, self.register(username, self.create_invite()).status_code)

        self.login('mcp-owner')
        endpoint = '/api/mcp/connections'
        for address in (
            'http://8.8.8.8/mcp', 'https://127.0.0.1/mcp', 'https://[::1]/mcp',
            'https://8.8.8.8:invalid/mcp', 'https://user@8.8.8.8/mcp',
        ):
            self.assertEqual(422, self.client.post(endpoint, json={'name': '测试服务', 'url': address}).status_code)
        body = {'name': '测试服务', 'url': 'https://8.8.8.8/mcp'}
        response = self.client.post(endpoint, json=body)
        self.assertEqual(201, response.status_code, response.text)
        connection = response.json()
        self.assertEqual([], connection['tools'])
        self.assertEqual([connection], self.client.get(endpoint).json())

        self.login('mcp-other')
        self.assertEqual([], self.client.get(endpoint).json())
        url = f"{endpoint}/{connection['id']}"
        self.assertEqual(404, self.client.patch(url, json=body).status_code)
        self.assertEqual(404, self.client.post(f'{url}/test').status_code)

    def test_remote_mcp_approval_controls_the_actual_call_and_pins_settings(self):
        import httpx

        from api.bootstrap import event_loop
        from content.all_agent import AllAgent
        from support_chat import ControlledMcp, RemoteToolChat, listen_for_event

        self.clients.close()
        self.app = create_app(settings=self.app.state.settings, agent_factory=lambda saver: AllAgent(
            model=RemoteToolChat(), checkpointer=saver,
        ).agent)
        self.client = self.clients.enter_context(TestClient(self.app, backend_options={'loop_factory': event_loop}))
        remote = ControlledMcp()
        calls = remote.calls
        self.enterContext(patch.object(httpx.AsyncHTTPTransport, 'handle_async_request', side_effect=remote.respond))
        self.login('operator', 'operator-test-pass')
        for username in ('mcp-caller', 'mcp-bystander'):
            self.assertEqual(201, self.register(username, self.create_invite()).status_code)
        self.login('mcp-caller')
        settings = '/api/mcp/connections'
        service = {'name': '销售系统', 'url': 'https://8.8.8.8/unavailable'}
        connection = settings + '/' + self.client.post(settings, json=service).json()['id']
        self.assertEqual(502, self.client.post(connection + '/test').status_code)
        service['url'] = 'https://8.8.8.8/mcp'
        self.assertEqual(200, self.client.patch(connection, json=service).status_code)
        discovered = self.client.post(connection + '/test')
        self.assertEqual(200, discovered.status_code, discovered.text)
        tool, = discovered.json()['tools']
        self.assertEqual(('sales', False, 'confirm'), (tool['name'], tool['enabled'], tool['approval']))

        def configure(enabled, approval=None):
            tool = {'name': 'sales', 'enabled': enabled}
            if approval:
                tool['approval'] = approval
            response = self.client.patch(connection + '/tools', json={
                'catalog_id': discovered.json()['catalog_id'], 'tools': [tool],
            })
            self.assertEqual(200, response.status_code, response.text)

        session = '/api/sessions/' + self.client.post('/api/sessions').json()['id']

        def start():
            response = self.client.post(session + '/runs', json={'text': '查询十月销售'})
            self.assertEqual(202, response.status_code, response.text)
            return f"/api/runs/{response.json()['id']}"

        def pending(run):
            event = listen_for_event(self.client, self.app, run + '/events', 'tool_approval')
            self.assertEqual(('pending', '销售系统', 'sales'), (event['status'], event['service'], event['tool']))
            self.assertEqual('十月', event['arguments']['month'])
            self.assertNotIn('private-test-token', json.dumps(event))
            return f"{run}/approvals/{event['tool_id']}"

        configure(True)
        first = start()
        approval = pending(first)
        self.assertEqual([], calls)
        self.login('mcp-bystander')
        self.assertEqual(404, self.client.get(first + '/events').status_code)
        self.assertEqual(404, self.client.patch(connection + '/tools', json={
            'catalog_id': discovered.json()['catalog_id'], 'tools': [{'name': 'sales', 'enabled': False}],
        }).status_code)
        self.assertEqual(404, self.client.post(approval, json={'decision': 'approved'}).status_code)
        self.login('mcp-caller')
        configure(True, 'automatic')
        for _ in range(2):
            self.assertEqual(200, self.client.post(approval, json={'decision': 'approved'}).status_code)
        replay = self.client.get(first + '/events').text
        self.assertIn('"status": "approved"', replay)
        self.assertIn('"status": "completed"', replay)
        self.assertNotIn('private-test-token', replay)
        self.assertEqual([{'name': 'sales', 'arguments': {
            'month': '十月', 'api_key': 'private-test-token',
        }}], calls)

        automatic = start()
        configure(False)
        self.assertNotIn('"type": "tool_approval"', self.client.get(automatic + '/events').text)
        self.assertEqual(2, len(calls))
        self.client.get(start() + '/events')
        self.assertEqual(2, len(calls))

        configure(True)
        rejected = start()
        self.assertEqual(200, self.client.post(pending(rejected), json={'decision': 'rejected'}).status_code)
        self.assertIn('"status": "rejected"', self.client.get(rejected + '/events').text)
        self.assertEqual(2, len(calls))

        stopped = start()
        approval = pending(stopped)
        self.assertEqual('stopped', self.client.post(stopped + '/stop').json()['status'])
        self.assertEqual(409, self.client.post(approval, json={'decision': 'approved'}).status_code)
        self.assertIn('"status": "cancelled"', self.client.get(stopped + '/events').text)
        self.assertEqual(2, len(calls))

    def test_timeout_closes_pending_approval_and_retry_reads_original_attachment(self):
        from time import monotonic, sleep

        import httpx
        from langchain_core.messages import AIMessageChunk, HumanMessage
        from langchain_core.outputs import ChatGenerationChunk

        from api.bootstrap import event_loop
        from content.all_agent import AllAgent
        from support_chat import ControlledMcp, RemoteToolChat, SkillChat, listen_for_event

        class AttachmentChat(RemoteToolChat):
            async def _astream(self, messages, stop=None, run_manager=None, *, remote_name=None, **kwargs):
                last = messages[-1]
                if isinstance(last, HumanMessage):
                    path = last.text.splitlines()[-1].removeprefix('- ')
                    yield SkillChat.call('read_file', file_path=path)
                elif last.name == 'read_file':
                    assert 'original timeout material' in last.text
                    yield SkillChat.call(remote_name, month='October')
                else:
                    yield ChatGenerationChunk(message=AIMessageChunk(content='原附件已读取。'))

        self.clients.close()
        with patch.dict(os.environ, {'CLOUDPIVOT_RUN_TIMEOUT_SECONDS': '5'}):
            settings = WebSettings(
                database_url=self.app.state.settings.database_url,
                redis_url=self.app.state.settings.redis_url,
                cookie_secure=False,
                _env_file=None,
            )
        self.app = create_app(settings=settings, agent_factory=lambda saver: AllAgent(
            model=AttachmentChat(), checkpointer=saver,
        ).agent)
        self.client = self.clients.enter_context(TestClient(self.app, backend_options={'loop_factory': event_loop}))
        remote = ControlledMcp()
        self.enterContext(patch.object(httpx.AsyncHTTPTransport, 'handle_async_request', side_effect=remote.respond))
        self.login('operator', 'operator-test-pass')
        self.assertEqual(201, self.register('timeout-caller', self.create_invite()).status_code)
        self.login('timeout-caller')
        connections = '/api/mcp/connections'
        response = self.client.post(connections, json={'name': '销售系统', 'url': 'https://8.8.8.8/mcp'})
        self.assertEqual(201, response.status_code, response.text)
        connection = f"{connections}/{response.json()['id']}"
        discovered = self.client.post(connection + '/test')
        self.assertEqual(200, discovered.status_code, discovered.text)
        response = self.client.patch(connection + '/tools', json={
            'catalog_id': discovered.json()['catalog_id'], 'tools': [{'name': 'sales', 'enabled': True}],
        })
        self.assertEqual(200, response.status_code, response.text)

        session_id = self.client.post('/api/sessions').json()['id']
        session = f'/api/sessions/{session_id}'
        upload = self.client.post(session + '/files', params={'name': 'timeout.txt'}, content=b'original timeout material')
        self.assertEqual(201, upload.status_code, upload.text)
        attachment_id = upload.json()['id']
        response = self.client.post(session + '/runs', json={'text': '读取附件', 'attachment_ids': [attachment_id]})
        self.assertEqual(202, response.status_code, response.text)
        original = response.json()
        run = f"/api/runs/{original['id']}"
        approval = listen_for_event(self.client, self.app, run + '/events', 'tool_approval')
        self.assertEqual('pending', approval['status'])

        deadline = monotonic() + 9
        while monotonic() < deadline:
            terminal = self.client.get(session).json()['latest_run']
            if terminal['status'] != 'running':
                break
            sleep(0.1)
        self.assertEqual('failed', terminal['status'])
        self.assertEqual([], remote.calls)
        self.assertIn('"status": "cancelled"', self.client.get(run + '/events').text)
        response = self.client.post(f"{run}/approvals/{approval['tool_id']}", json={'decision': 'approved'})
        self.assertEqual(409, response.status_code)

        response = self.client.post(run + '/retry')
        self.assertEqual(202, response.status_code, response.text)
        retried = response.json()
        self.assertEqual(session_id, retried['session_id'])
        self.assertNotEqual(original['id'], retried['id'])
        run = f"/api/runs/{retried['id']}"
        approval = listen_for_event(self.client, self.app, run + '/events', 'tool_approval')
        response = self.client.post(f"{run}/approvals/{approval['tool_id']}", json={'decision': 'approved'})
        self.assertEqual(200, response.status_code, response.text)
        self.assertIn('"status": "completed"', self.client.get(run + '/events').text)
        messages = self.client.get(session + '/messages').json()
        self.assertEqual([attachment_id], messages[-2]['attachment_ids'])
        self.assertEqual('原附件已读取。', messages[-1]['text'])

    def test_operator_imports_a_reviewed_legacy_workspace_for_the_target_account(self):
        from pathlib import Path

        from content.workspace import get_workspace_root

        operator = self.login('operator', 'operator-test-pass')
        self.register('import-owner', self.create_invite())
        owner = self.login('import-owner')
        body = {'source_type': 'session', 'source': 'sales-oct', 'account_id': owner['id']}
        endpoint = '/api/ops/workspace-imports'
        self.assertEqual(403, self.client.post(endpoint + '/preview', json=body).status_code)
        self.login(operator['username'], 'operator-test-pass')
        self.assertEqual(404, self.client.post(endpoint + '/preview', json=body).status_code)
        root = get_workspace_root({'configurable': {'thread_id': 'sales-oct'}})
        skill = root / 'skills' / 'sales' / 'SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('---\nname: sales\ndescription: Sales checks\n---\nCheck revenue.', encoding='utf-8')
        (skill.parent / 'reference.md').write_text('Sales reference', encoding='utf-8')
        report = root / 'sales.txt'
        report.write_bytes(b'old report')
        history = root / 'conversation_history'
        history.mkdir()
        (history / 'old.txt').write_bytes(b'old chat')
        preview = self.client.post(endpoint + '/preview', json=body)
        self.assertEqual(200, preview.status_code, preview.text)
        self.assertEqual(404, self.client.post(endpoint + '/preview', json={**body, 'account_id': str(uuid4())}).status_code)
        self.assertEqual(['sales.txt'], preview.json()['files'])
        self.assertEqual(['skills/sales/SKILL.md'], preview.json()['skills'])
        self.assertEqual(['skills/sales/reference.md'], preview.json()['skill_files'])
        self.assertEqual(preview.json()['confirmation'], self.client.post(endpoint + '/preview', json={
            **body, 'source_type': 'directory', 'source': str(root),
        }).json()['confirmation'])
        self.assertEqual(422, self.client.post(endpoint + '/preview', json={
            **body, 'source_type': 'directory', 'source': '   ',
        }).status_code)
        report.write_bytes(b'updated report')
        self.assertEqual(409, self.client.post(endpoint, json={**body, 'confirmation': preview.json()['confirmation']}).status_code)
        preview = self.client.post(endpoint + '/preview', json=body).json()
        imported = self.client.post(endpoint, json={**body, 'confirmation': preview['confirmation']})
        self.assertEqual(201, imported.status_code, imported.text)
        session_id = imported.json()['session_id']
        self.assertEqual(session_id, self.client.post(
            endpoint, json={**body, 'confirmation': preview['confirmation']},
        ).json()['session_id'])
        session = f'/api/sessions/{session_id}'
        self.assertEqual(404, self.client.get(session + '/files').status_code)
        self.assertEqual(404, self.client.post(endpoint + '/preview', json={
            **body, 'source': session_id,
        }).status_code)
        self.login('import-owner')
        self.assertEqual([], self.client.get(session + '/messages').json())
        files = self.client.get(session + '/files').json()
        file_id = next(file['id'] for file in files if file['name'] == 'sales.txt')
        self.assertEqual(b'updated report', self.client.get(f'{session}/files/{file_id}/download').content)
        imported_root = get_workspace_root({'configurable': {'workspace_id': session_id}})
        self.assertEqual(skill.read_bytes(), (imported_root / Path('skills/sales/SKILL.md')).read_bytes())
        self.assertFalse((imported_root / 'conversation_history').exists())
        run = self.client.post(session + '/runs', json={'text': '请使用销售 Skill'})
        self.assertEqual(202, run.status_code, run.text)
        self.assertIn('已读取迁入的销售 Skill。', self.client.get(f"/api/runs/{run.json()['id']}/events").text)

    def test_uploaded_csv_drives_a_run_and_the_same_artifact_can_be_previewed_and_downloaded(self):
        self.login('operator', 'operator-test-pass')
        first, second = self.create_invite(), self.create_invite()
        self.assertEqual(201, self.register('file-owner', first).status_code)
        self.login('file-owner')
        session = self.client.post('/api/sessions').json()['id']
        files = f'/api/sessions/{session}/files'
        upload = self.client.post(files, params={'name': '明细.csv'}, content='地区,销售额\n华东,128000\n'.encode())
        self.assertEqual(201, upload.status_code, upload.text)
        source = upload.json()
        run = self.client.post(f'/api/sessions/{session}/runs', json={
            'text': '汇总上传的销售表', 'attachment_ids': [source['id']],
        })
        self.assertEqual(202, run.status_code, run.text)
        events = self.client.get(f"/api/runs/{run.json()['id']}/events").text
        self.assertIn('地区汇总.csv', events)
        listed = self.client.get(files).json()
        artifact, = [item for item in listed if item['kind'] == 'artifact']
        self.assertIn(source, listed)
        self.assertIn(artifact['id'], events)
        preview = f"{files}/{artifact['id']}/preview"
        download = f"{files}/{artifact['id']}/download"
        self.assertEqual([['地区', '销售额'], ['华东', '128000']], self.client.get(preview).json()['rows'])
        self.assertEqual('地区,销售额\n华东,128000\n', self.client.get(download).content.decode())
        self.assertEqual([source['id']], self.client.get(f'/api/sessions/{session}/messages').json()[0]['attachment_ids'])

        edited = self.client.post(f'/api/sessions/{session}/runs', json={
            'text': '修改上传的销售表', 'attachment_ids': [source['id']],
        })
        self.assertEqual(202, edited.status_code, edited.text)
        edited_events = self.client.get(f"/api/runs/{edited.json()['id']}/events").text
        self.assertIn('"status": "completed"', edited_events)
        copied, = [item for item in self.client.get(files).json() if item['kind'] == 'artifact' and item['name'] == '明细.csv']
        self.assertIn(copied['id'], edited_events)
        self.assertIn(b'128000', self.client.get(f"{files}/{source['id']}/download").content)
        self.assertIn(b'96000', self.client.get(f"{files}/{copied['id']}/download").content)

        self.assertEqual(201, self.register('file-other', second).status_code)
        self.login('file-other')
        for url in (files, preview, download):
            self.assertEqual(404, self.client.get(url).status_code)
        other_session = self.client.post('/api/sessions').json()['id']
        invalid = self.client.post(f'/api/sessions/{other_session}/runs', json={
            'text': '读取文件', 'attachment_ids': [source['id']],
        })
        self.assertEqual(422, invalid.status_code)

    def test_visual_review_export_and_download_are_scoped_to_the_immutable_document_version(self):
        from contextlib import closing
        from io import BytesIO

        from PIL import Image
        from pypdfium2 import PdfDocument

        from support_chat import DocumentLayoutVision, DocumentVisualChat

        self.chat_model = DocumentVisualChat
        self.enterContext(patch('content.tools.document_visual_tools.get_vlm',
                                return_value=DocumentLayoutVision(disable_streaming=True)))
        self.login('operator', 'operator-test-pass')
        for name in ('visual-owner', 'visual-other'):
            self.assertEqual(201, self.register(name, self.create_invite()).status_code)
        self.login('visual-owner')
        session = f"/api/sessions/{self.client.post('/api/sessions').json()['id']}"
        run = self.client.post(f'{session}/runs', json={'text': '检查版面、修订文档并导出 PNG 截图'}).json()['id']
        run_url = f'/api/runs/{run}'
        events = self.client.get(f'{run_url}/events').text
        final_event = json.loads([line[6:] for line in events.splitlines() if line.startswith('data: ')][-1])
        self.assertEqual(('done', 'completed'), (final_event['type'], final_event['status']), events)
        artifacts = self.client.get(f'{session}/runs').json()[0]['artifacts']
        self.assertEqual(3, len(artifacts), events)
        first, revised, screenshot = artifacts
        self.assertEqual(['visual.pdf', 'visual.pdf', 'visual.png'], [item['name'] for item in (first, revised, screenshot)])
        self.assertEqual('screenshot', screenshot['role'])

        routes = []
        for item, color in ((first, 0), (revised, 2)):
            artifact_id = item['artifact_id']
            workspace = f'{session}/files/{artifact_id}'
            artifact = f'{run_url}/artifacts/{artifact_id}'
            preview = self.client.get(f'{workspace}/preview')
            self.assertEqual(200, preview.status_code, preview.text[:200])
            self.assertEqual(preview.content, self.client.get(f'{artifact}/preview').content)
            with Image.open(BytesIO(preview.content)) as image:
                self.assertGreater(image.getpixel((20, 20))[color], 200)
                self.assertLess(image.getpixel((20, 20))[2 - color], 50)
            self.assertEqual('0' if color == 0 else None, preview.headers.get('X-CloudPivot-Quality-Pages'))
            download = self.client.get(f'{workspace}/download').content
            self.assertEqual(download, self.client.get(artifact).content)
            with PdfDocument(download) as document:
                with closing(document[0]) as page, closing(page.render(scale=1)) as bitmap, bitmap.to_pil() as image:
                    self.assertGreater(image.getpixel((20, 20))[color], 200)
                    self.assertLess(image.getpixel((20, 20))[2 - color], 50)
            routes.extend((f'{workspace}/preview', f'{workspace}/preview?download=true', f'{artifact}/preview'))

        screenshot_path = f"{session}/files/{screenshot['artifact_id']}/download"
        self.assertEqual(preview.content, self.client.get(screenshot_path).content)
        self.login('visual-other')
        for route in [*routes, screenshot_path]:
            self.assertEqual(404, self.client.get(route).status_code, route)

    @unittest.skipUnless(os.getenv('CLOUDPIVOT_TEST_DOCUMENT_IMAGE'), '需要 Linux 文档镜像')
    def test_word_and_powerpoint_skill_reviews_attach_the_two_rendered_pages(self):
        from pathlib import Path

        from support_chat import DocumentLayoutVision, DocumentVisualChat
        from test_visual_file_api import office_samples
        from core import agent_setting as config

        directory = Path(self.enterContext(TemporaryDirectory()))
        self.chat_model = DocumentVisualChat
        self.enterContext(patch.object(config, 'DOCUMENT_IMAGE', os.environ['CLOUDPIVOT_TEST_DOCUMENT_IMAGE']))
        self.login('operator', 'operator-test-pass')
        for kind, path in office_samples(directory).items():
            if kind not in ('pptx', 'docx'):
                continue
            with self.subTest(kind=kind):
                vision = DocumentLayoutVision(disable_streaming=True, only_first_page=kind == 'docx',
                                              malformed_first_response=kind == 'docx')
                session = f"/api/sessions/{self.client.post('/api/sessions').json()['id']}"
                files = f'{session}/files'
                source = self.client.post(files, params={'name': path.name}, content=path.read_bytes()).json()
                with patch('content.tools.document_visual_tools.get_vlm', return_value=vision):
                    run = self.client.post(f'{session}/runs', json={
                        'text': '检查 Office 版面', 'attachment_ids': [source['id']],
                    }).json()['id']
                    events = self.client.get(f'/api/runs/{run}/events').text
                expected = [1] if vision.only_first_page else [1, 2]
                messages = self.client.get(f'{session}/messages').json()
                self.assertEqual(expected, json.loads(messages[-1]['text'])['checked_pages'], events)
                self.assertEqual([source], self.client.get(files).json())
                for page in (0, 1):
                    preview = self.client.get(f"{files}/{source['id']}/preview", params={'page': page})
                    self.assertEqual('0' if vision.only_first_page else '0,1',
                                     preview.headers.get('X-CloudPivot-Quality-Pages'))

    def test_creates_and_downloads_word_from_conversation_without_attachments(self):
        from io import BytesIO

        from docx import Document
        from support_chat import DocumentChat

        self.chat_model = DocumentChat
        self.login('operator', 'operator-test-pass')
        session = self.client.post('/api/sessions').json()['id']
        self.run_skill_task('项目说明：灰度发布覆盖华东区。', session)
        events = self.run_skill_task('请将刚才的项目说明生成 Word', session)
        self.assertIn('"status": "completed"', events)
        files = f'/api/sessions/{session}/files'
        [artifact] = self.client.get(files).json()
        self.assertEqual(('项目说明.docx', 'artifact'), (artifact['name'], artifact['kind']))
        downloaded = self.client.get(f"{files}/{artifact['id']}/download")
        self.assertEqual(200, downloaded.status_code)
        self.assertEqual(
            ['项目说明', '灰度发布覆盖华东区。'],
            [paragraph.text for paragraph in Document(BytesIO(downloaded.content)).paragraphs],
        )

    def document_run(self, session, text, attachment_ids=None):
        run = self.client.post(f'/api/sessions/{session}/runs', json={
            'text': text, 'attachment_ids': attachment_ids or [],
        })
        self.assertEqual(202, run.status_code, run.text)
        stream = self.client.get(f"/api/runs/{run.json()['id']}/events")
        self.assertEqual(200, stream.status_code)
        events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith('data: ')]
        self.assertEqual('completed', events[-1]['status'], events)
        return ''.join(event['text'] for event in events if event['type'] == 'text_delta')

    def test_stop_cleans_up_complex_document_and_keeps_a_published_artifact(self):
        import base64
        import threading

        from core import agent_setting as config
        from content.document_container import DocumentContainerError
        from support_chat import DocumentChat

        received = []
        started = threading.Event()
        cleaned = threading.Event()

        def run_container(image, request, timeout, stopped):
            received.extend(base64.b64decode(item['data']) for item in request['inputs'])
            started.set()
            if stopped.wait(8):
                cleaned.set()
            raise DocumentContainerError('容器运行结束。')

        self.chat_model = DocumentChat
        self.login('operator', 'operator-test-pass')
        session = self.client.post('/api/sessions').json()['id']
        files = f'/api/sessions/{session}/files'
        upload = self.client.post(files, params={'name': 'source.txt'}, content=b'only this attachment',
                                  headers={'Content-Type': 'text/plain'})
        self.assertEqual(201, upload.status_code, upload.text)
        self.enterContext(patch.object(config, 'DOCUMENT_IMAGE', 'test-image'))
        self.enterContext(patch('content.tools.document_execution.run_document_container', run_container))
        response = self.client.post(f'/api/sessions/{session}/runs', json={
            'text': '校验取消复杂文档', 'attachment_ids': [upload.json()['id']],
        })
        self.assertEqual(202, response.status_code, response.text)
        run = f"/api/runs/{response.json()['id']}"
        self.assertTrue(started.wait(8))
        self.assertEqual([b'only this attachment'], received)
        self.assertEqual('stopped', self.client.post(f'{run}/stop', json={}).json()['status'])
        self.assertTrue(cleaned.is_set())
        events = [json.loads(line[6:]) for line in self.client.get(f'{run}/events').text.splitlines()
                  if line.startswith('data: ')]
        [artifact] = [event for event in events if event['type'] == 'artifact']
        self.assertEqual('已交付.pdf', artifact['name'])
        download = f"{run}/artifacts/{artifact['artifact_id']}"
        self.assertTrue(self.client.get(download).content.startswith(b'%PDF'))
        self.assertEqual(201, self.register('other-document-account', self.create_invite()).status_code)
        self.login('other-document-account')
        self.assertEqual(404, self.client.get(download).status_code)

    def test_creates_downloadable_pdf_and_workbook_and_turns_a_workbook_range_into_slides(self):
        from contextlib import closing
        from datetime import datetime
        from io import BytesIO

        from openpyxl import load_workbook
        from pptx import Presentation
        from pypdfium2 import PdfDocument
        from support_chat import DocumentChat

        self.chat_model = DocumentChat
        self.login('operator', 'operator-test-pass')
        session = self.client.post('/api/sessions').json()['id']
        self.document_run(session, '生成基础 PDF 和 XLSX')
        files = f'/api/sessions/{session}/files'
        artifacts = {item['name']: item for item in self.client.get(files).json()}
        self.assertEqual({'区域报告.pdf', '区域数据.xlsx'}, set(artifacts))

        def download(name):
            response = self.client.get(f"{files}/{artifacts[name]['id']}/download")
            self.assertEqual(200, response.status_code)
            return response.content

        def attach(name, data):
            response = self.client.post(files, params={'name': name}, content=data)
            self.assertEqual(201, response.status_code, response.text)
            return response.json()['id']

        with PdfDocument(download('区域报告.pdf')) as report:
            with closing(report[0]) as page, closing(page.get_textpage()) as text:
                self.assertIn('华东区收入：128000', text.get_text_bounded())
        workbook_bytes = download('区域数据.xlsx')
        with_dates = BytesIO()
        with closing(load_workbook(BytesIO(workbook_bytes))) as workbook:
            self.assertEqual(['摘要', '销售'], workbook.sheetnames)
            self.assertEqual(128000, workbook['销售']['B2'].value)
            page = workbook['摘要']
            page['B2'] = datetime(2026, 12, 1, 9, 30)
            for index in range(3, 29):
                page.cell(index, 2, index)
            workbook.save(with_dates)

        paged_source = attach('日期.xlsx', with_dates.getvalue())
        batch = json.loads(self.document_run(session, '检查指定文档范围 xlsx 2 28', [paged_source]))
        self.assertEqual({'index': 2, 'values': [None, '2026-12-01T09:30:00']}, batch['items'][0])
        self.assertEqual((25, 27), (len(batch['items']), batch['next_start']))
        tail = json.loads(self.document_run(session, f"检查指定文档范围 xlsx {batch['next_start']} 28", [paged_source]))
        self.assertEqual([27, 28], [row['index'] for row in tail['items']])
        self.assertIsNone(tail['next_start'])

        self.document_run(session, '把附件中的销售额做成 PPTX', [attach('销售源.xlsx', workbook_bytes)])
        artifacts.update({item['name']: item for item in self.client.get(files).json() if item['kind'] == 'artifact'})
        slides_bytes = download('销售汇报.pptx')
        slides = Presentation(BytesIO(slides_bytes)).slides
        self.assertEqual(2, len(slides))
        self.assertIn('128000', slides[1].placeholders[1].text)
        got = json.loads(self.document_run(session, '检查指定文档范围 pptx', [attach('演示源.pptx', slides_bytes)]))
        self.assertEqual([{'index': 2, 'blocks': [{'text': '华东区销售额'}, {'text': '128000'}]}], got['items'])
        self.assertIn('可交付文件路径', self.document_run(session, '尝试在隐藏目录生成 PDF'))
        self.assertEqual(201, self.register('slides-other', self.create_invite()).status_code)
        self.login('slides-other')
        self.assertEqual(404, self.client.get(f"{files}/{artifacts['销售汇报.pptx']['id']}/download").status_code)

    def test_reads_only_requested_pdf_pages_and_word_paragraphs_or_tables(self):
        from io import BytesIO

        from docx import Document
        from reportlab.pdfgen.canvas import Canvas
        from support_chat import DocumentChat

        self.chat_model = DocumentChat
        self.login('operator', 'operator-test-pass')
        session = self.client.post('/api/sessions').json()['id']
        files = f'/api/sessions/{session}/files'
        pdf = BytesIO()
        report = Canvas(pdf)
        word = BytesIO()
        document = Document()
        for index in range(1, 4):
            report.drawString(70, 700, f'Page {index}')
            report.showPage()
            document.add_paragraph(f'Paragraph {index}')
            document.add_table(rows=1, cols=1).cell(0, 0).text = f'Table {index}'
        report.save()
        document.save(word)
        sources = {}
        for format_name, data in [('pdf', pdf), ('docx', word)]:
            uploaded = self.client.post(files, params={'name': f'source.{format_name}'}, content=data.getvalue())
            self.assertEqual(201, uploaded.status_code, uploaded.text)
            sources[format_name] = uploaded.json()['id']
        for format_name, section, expected in [
            ('pdf', '', {'text': 'Page 2'}),
            ('docx', 'paragraphs', {'text': 'Paragraph 2'}),
            ('docx', 'tables', {'rows': [['Table 2']]}),
        ]:
            with self.subTest(format=format_name, section=section):
                result = self.document_run(session, f'检查指定文档范围 {format_name} {section}', [sources[format_name]])
                self.assertEqual({'count': 3, 'items': [{'index': 2, **expected}], 'next_start': None}, json.loads(result))
        self.assertEqual({'source'}, {item['kind'] for item in self.client.get(files).json()})
        self.assertEqual(201, self.register('document-other', self.create_invite()).status_code)
        self.login('document-other')
        self.assertEqual(404, self.client.get(f"{files}/{sources['docx']}/download").status_code)
        other = self.client.post('/api/sessions').json()['id']
        self.assertEqual(422, self.client.post(f'/api/sessions/{other}/runs', json={
            'text': '读取他人的附件', 'attachment_ids': [sources['docx']],
        }).status_code)

    def test_reads_and_previews_legacy_xls(self):
        from struct import pack

        from support_chat import DocumentChat

        def record(code, data):
            return pack('<HH', code, len(data)) + data

        def label(row, text):
            return record(4, pack('<HH3xB', row, 0, len(text)) + text)

        workbook = record(9, pack('<HH', 0, 16)) + label(0, b'Region') + label(1, b'Legacy East') + record(10, b'')
        self.chat_model = DocumentChat
        self.login('operator', 'operator-test-pass')
        session = self.client.post('/api/sessions').json()['id']
        files = f'/api/sessions/{session}/files'
        uploaded = self.client.post(files, params={'name': 'legacy.xls'}, content=workbook)
        self.assertEqual(201, uploaded.status_code, uploaded.text)
        file_id = uploaded.json()['id']
        self.assertIn('Legacy East', self.document_run(session, '读取旧工作簿', [file_id]))
        preview = self.client.get(f'{files}/{file_id}/preview')
        self.assertEqual(200, preview.status_code, preview.text)
        self.assertEqual([['Region'], ['Legacy East']], preview.json()['rows'])

    def test_preview_formats_and_download_fallback(self):
        from base64 import b64decode
        from io import BytesIO
        from pathlib import Path

        from openpyxl import Workbook
        from PIL import Image
        from pptx import Presentation
        from pypandoc import convert_text

        from core import agent_setting as config

        self.login('operator', 'operator-test-pass')
        session = self.client.post('/api/sessions').json()['id']

        def upload(name, data):
            path = f'/api/sessions/{session}/files'
            response = self.client.post(path, params={'name': name}, content=data)
            self.assertEqual(201, response.status_code, response.text)
            return f"{path}/{response.json()['id']}"

        book = Workbook()
        book.active.append(['工号', '销售额'])
        book.create_sheet('明细').append(['0017', 128000])
        data = BytesIO()
        book.save(data)
        url = upload('销售.xlsx', data.getvalue())
        preview = self.client.get(f'{url}/preview', params={'sheet': 1}).json()
        self.assertEqual(['Sheet', '明细'], preview['sheets'])
        self.assertEqual([['0017', 128000]], preview['rows'])
        self.assertEqual(data.getvalue(), self.client.get(f'{url}/download').content)

        png = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
        url = upload('图像.png', png)
        response = self.client.get(f'{url}/preview')
        self.assertEqual('image/png', response.headers['content-type'])
        self.assertEqual(png, response.content)

        pdf = BytesIO()
        with Image.new('RGB', (64, 64), 'red') as first, Image.new('RGB', (64, 64), 'blue') as second:
            first.save(pdf, format='PDF', save_all=True, append_images=[second])
        url = upload('双页.pdf', pdf.getvalue())
        response = self.client.get(f'{url}/preview', params={'page': 1})
        self.assertEqual('image/png', response.headers['content-type'])
        self.assertEqual('2', response.headers['X-CloudPivot-PDF-Pages'])
        with Image.open(BytesIO(response.content)) as rendered:
            red, _, blue = rendered.getpixel((32, 32))
            self.assertGreater(blue, red)
        self.assertEqual(pdf.getvalue(), self.client.get(f'{url}/download').content)

        for name, kind, body in [('笔记.txt', 'text', '会议纪要'), ('说明.md', 'markdown', '# 说明')]:
            url = upload(name, body.encode())
            self.assertEqual(kind, self.client.get(f'{url}/preview').json()['kind'])
        long_note = upload('长文本.txt', ('文本' * 80_000).encode('utf-16'))
        response = self.client.get(f'{long_note}/preview')
        self.assertEqual(200, response.status_code, response.text[:200])
        self.assertTrue(response.json()['truncated'])
        self.assertTrue(response.json()['text'].startswith('文本文本'))

        word = Path(self.enterContext(TemporaryDirectory())) / 'report.docx'
        convert_text('# 报告', 'docx', format='md', outputfile=str(word))
        presentation = BytesIO()
        Presentation().save(presentation)
        with patch.object(config, 'DOCUMENT_IMAGE', ''):
            for name, body in [('报告.docx', word.read_bytes()), ('汇报.pptx', presentation.getvalue())]:
                url = upload(name, body)
                self.assertEqual(503, self.client.get(f'{url}/preview').status_code)
                self.assertEqual(body, self.client.get(f'{url}/download').content)

        broken = upload('损坏.xlsx', b'broken spreadsheet')
        self.assertEqual(422, self.client.get(f'{broken}/preview').status_code)
        self.assertEqual(b'broken spreadsheet', self.client.get(f'{broken}/download').content)
        broken_pdf = upload('损坏.pdf', b'%PDF-1.4\n%%EOF\n')
        self.assertEqual(422, self.client.get(f'{broken_pdf}/preview').status_code)

    def test_daily_limit_changes_apply_to_followers_and_accounts_can_restore_the_default(self):
        self.login('operator', 'operator-test-pass')
        invites = [self.create_invite(), self.create_invite()]
        cap = '/api/ops/quotas'
        self.assertEqual(200, self.client.patch(cap, json={'daily_limit': 1}).status_code)
        for name, invite in zip(('quota-default', 'quota-custom'), invites):
            self.assertEqual(201, self.register(name, invite).status_code)
        accounts = {row['username']: row for row in self.client.get(cap).json()['accounts']}
        custom = f"{cap}/{accounts['quota-custom']['id']}"
        self.assertEqual(200, self.client.patch(custom, json={'daily_limit': 3}).status_code)

        def run(url):
            response = self.client.post(url, json={'text': '测试用量'})
            self.assertEqual(202, response.status_code, response.text)
            self.assertIn('"status": "completed"', self.client.get(f"/api/runs/{response.json()['id']}/events").text)

        self.login('quota-default')
        first = '/api/sessions/' + self.client.post('/api/sessions').json()['id']
        run(first + '/runs')
        self.assertEqual(429, self.client.post(first + '/runs', json={'text': '再试一次'}).status_code)
        self.assertEqual(200, self.client.get(first + '/messages').status_code)
        self.assertEqual(200, self.client.get(first + '/files').status_code)
        self.assertEqual(403, self.client.patch(cap, json={'daily_limit': 5}).status_code)
        self.assertEqual(403, self.client.patch(custom, json={'daily_limit': None}).status_code)
        self.assertEqual(403, self.client.patch('/api/ops/models', json={'llm': 'test', 'vlm': 'test'}).status_code)

        self.login('quota-custom')
        second = '/api/sessions/' + self.client.post('/api/sessions').json()['id']
        run(second + '/runs')
        self.login('operator', 'operator-test-pass')
        self.assertEqual(200, self.client.patch(cap, json={'daily_limit': 0}).status_code)
        rows = {row['username']: row for row in self.client.get(cap).json()['accounts']}
        self.assertEqual((1, 0), (rows['quota-default']['used'], rows['quota-default']['effective_limit']))
        self.assertEqual((1, 3), (rows['quota-custom']['used'], rows['quota-custom']['effective_limit']))

        self.login('quota-custom')
        run(second + '/runs')
        self.login('operator', 'operator-test-pass')
        self.assertEqual(200, self.client.patch(custom, json={'daily_limit': None}).status_code)
        restored = next(row for row in self.client.get(cap).json()['accounts'] if row['username'] == 'quota-custom')
        self.assertEqual((2, 0, None), (restored['used'], restored['effective_limit'], restored['daily_limit']))
        self.login('quota-custom')
        self.assertEqual(429, self.client.post(second + '/runs', json={'text': '再试一次'}).status_code)

    def test_personal_models_use_independent_defaults_and_session_overrides(self):
        from io import BytesIO

        from PIL import Image

        from api.bootstrap import event_loop
        from support_chat import TestPlatformChat

        self.clients.close()
        settings = self.app.state.settings.model_copy(update={
            'platform_llms': ('platform-chat',), 'platform_vlms': ('platform-vision',),
        })
        self.enterContext(patch('connection.llm.get_llm', side_effect=lambda model: TestPlatformChat(
            model_id=model if isinstance(model, str) else f'{model.model_id}/{model.max_output_tokens}',
        )))
        self.app = create_app(settings=settings)
        self.client = self.clients.enter_context(TestClient(self.app, backend_options={'loop_factory': event_loop}))
        self.login('operator', 'operator-test-pass')
        for username in ('model-owner', 'other-model-user'):
            self.assertEqual(201, self.register(username, self.create_invite()).status_code)
        self.login('model-owner')
        settings_url = '/api/models'
        secret = 'test-personal-secret'
        params = {
            'base_url': 'https://8.8.8.8/v1', 'model_id': 'personal-chat', 'api_key': secret,
            'input_budget': 32768, 'max_output_tokens': 4096, 'supports_temperature': False, 'temperature': None,
        }
        self.assertEqual(422, self.client.post(settings_url, json={
            **params, 'kind': 'llm', 'base_url': 'https://127.0.0.1/v1',
        }).status_code)
        model = self.client.post(settings_url, json={**params, 'kind': 'llm'})
        self.assertEqual(201, model.status_code, model.text)
        self.assertTrue(model.json()['has_api_key'])
        self.assertNotIn(secret, model.text)
        llm = model.json()['id']
        vision = self.client.post(settings_url, json={
            **params, 'kind': 'vlm', 'model_id': 'personal-vision', 'input_budget': 4096,
        }).json()['id']
        session = '/api/sessions/' + self.client.post('/api/sessions').json()['id']
        self.assertEqual('platform-chat', self.client.get(session + '/models').json()['effective']['llm']['model_id'])
        self.assertEqual(200, self.client.patch(settings_url + '/defaults', json={'llm': llm, 'vlm': None}).status_code)
        self.assertEqual(200, self.client.patch(session + '/models', json={'vlm': vision}).status_code)
        effective = self.client.get(session + '/models').json()['effective']
        self.assertEqual(('account', 'session'), (effective['llm']['source'], effective['vlm']['source']))

        def start():
            response = self.client.post(session + '/runs', json={'text': '你好'})
            self.assertEqual(202, response.status_code, response.text)
            return f"/api/runs/{response.json()['id']}/events"

        earlier = start()
        saved = self.client.patch(f'{settings_url}/{llm}', json={
            **params, 'api_key': None, 'model_id': 'updated-chat', 'max_output_tokens': 128,
        })
        self.assertEqual(200, saved.status_code, saved.text)
        self.assertIn('personal-chat/4096', self.client.get(earlier).text)
        self.assertIn('updated-chat/128', self.client.get(start()).text)
        image = BytesIO()
        Image.new('RGB', (2112, 2112)).save(image, format='PNG')
        upload = self.client.post(session + '/files', params={'name': 'large.png'}, content=image.getvalue())
        self.assertEqual(201, upload.status_code, upload.text)
        started = self.client.post(session + '/runs', json={
            'text': '请识别图片', 'attachment_ids': [upload.json()['id']],
        })
        self.assertEqual(202, started.status_code, started.text)
        self.assertIn('图片理解输入超过配置的预算。', self.client.get(
            f"/api/runs/{started.json()['id']}/events",
        ).text)
        self.assertEqual(200, self.client.patch(session + '/models', json={'llm': llm}).status_code)
        self.assertEqual({'llm': llm, 'vlm': None}, self.client.patch(
            session + '/models', json={'vlm': None},
        ).json()['overrides'])
        self.assertEqual('platform', self.client.get(session + '/models').json()['effective']['vlm']['source'])
        self.login('other-model-user')
        self.assertEqual([], self.client.get(settings_url).json()['models'])
        self.assertEqual(404, self.client.patch(f'{settings_url}/{llm}', json=params).status_code)
        self.assertEqual(404, self.client.get(session + '/models').status_code)

    def test_personal_input_budget_summarizes_history_and_keeps_recent_requests(self):
        import httpx

        from api.bootstrap import event_loop
        from content.workspace import get_workspace_root

        self.clients.close()
        requests = []

        def provider(request):
            payload = json.loads(request.content)
            requests.append(payload)
            text = '模型回答' if payload.get('tools') else '较早对话的保留摘要'
            response = {
                'id': 'local-provider', 'created': 0, 'model': payload['model'],
                'choices': [{'index': 0, 'finish_reason': 'stop'}],
            }
            if payload.get('stream'):
                response['choices'][0]['delta'] = {'role': 'assistant', 'content': text}
                return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                      content=f'data: {json.dumps(response)}\n\ndata: [DONE]\n\n')
            response['choices'][0]['message'] = {'role': 'assistant', 'content': text}
            return httpx.Response(200, json=response)

        mock = httpx.MockTransport(provider)
        self.enterContext(patch('connection.llm.public_clients', side_effect=lambda _base: (
            httpx.Client(transport=mock), httpx.AsyncClient(transport=mock),
        )))
        settings = self.app.state.settings.model_copy(update={
            'platform_llms': ('platform',), 'platform_vlms': ('vision',),
        })
        self.app = create_app(settings=settings)
        self.client = self.clients.enter_context(TestClient(self.app, backend_options={'loop_factory': event_loop}))
        self.login('operator', 'operator-test-pass')
        profile = self.client.post('/api/models', json={
            'kind': 'llm', 'base_url': 'https://8.8.8.8/v1', 'model_id': 'compat-text', 'api_key': 'test-api-key',
            'input_budget': 12000, 'max_output_tokens': 256, 'supports_temperature': True, 'temperature': 0.4,
        })
        self.assertEqual(201, profile.status_code, profile.text)
        self.assertEqual(200, self.client.patch('/api/models/defaults', json={'llm': profile.json()['id']}).status_code)
        session = self.client.post('/api/sessions').json()['id']

        def turn(prompt):
            started = self.client.post(f'/api/sessions/{session}/runs', json={'text': prompt})
            self.assertEqual(202, started.status_code, started.text)
            events = self.client.get(f"/api/runs/{started.json()['id']}/events").text
            lifecycle = [json.loads(line[6:]) for line in events.splitlines() if line.startswith('data: ')]
            self.assertEqual('completed', lifecycle[-1]['status'], events)

        for index in range(6):
            turn(f'old-history-{index} ' + 'earlier details ' * 335)
        turn('最近一个请求')
        root = get_workspace_root({'configurable': {'workspace_id': session}})
        root.mkdir(parents=True, exist_ok=True)
        for index in range(600):
            (root / f'wide-workspace-entry-{index:04d}-{"x" * 45}.txt').touch()
        turn('当前最终任务')
        last = next(payload for payload in reversed(requests) if payload.get('tools'))
        messages = [str(message['content']) for message in last['messages']]
        self.assertTrue(any('较早对话的保留摘要' in message for message in messages))
        self.assertIn('最近一个请求', messages)
        self.assertIn('当前最终任务', messages)
        self.assertFalse(any(message.startswith('old-history-0') for message in messages))
        self.assertFalse(any('wide-workspace-entry-0000' in message for message in messages))
        self.assertEqual(256, last['max_tokens'])
        self.assertEqual(0.4, last['temperature'])
        self.assertNotIn('max_completion_tokens', last)

    def test_model_switch_applies_to_the_next_chat_and_image_run(self):
        from base64 import b64decode

        from api.bootstrap import event_loop
        from support_chat import TestPlatformChat, TestPlatformVision

        self.clients.close()
        settings = self.app.state.settings.model_copy(update={
            'platform_llms': ('chat-a', 'chat-b'), 'platform_vlms': ('vision-a', 'vision-b'),
        })
        self.enterContext(patch('connection.llm.get_llm', side_effect=lambda name: TestPlatformChat(model_id=name)))
        self.enterContext(patch('content.tools.vlm_tools.get_vlm', side_effect=lambda name: TestPlatformVision(model_id=name)))
        self.app = create_app(settings=settings)
        self.client = self.clients.enter_context(TestClient(self.app, backend_options={'loop_factory': event_loop}))
        self.login('operator', 'operator-test-pass')
        models = '/api/ops/models'
        self.assertEqual('chat-a', self.client.get(models).json()['llm'])
        self.assertEqual(422, self.client.patch(models, json={'llm': 'unknown', 'vlm': 'vision-a'}).status_code)

        session = '/api/sessions/' + self.client.post('/api/sessions').json()['id']
        png = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
        upload = self.client.post(session + '/files', params={'name': '图.png'}, content=png)
        self.assertEqual(201, upload.status_code, upload.text)

        def start(text, attachments=None):
            response = self.client.post(session + '/runs', json={'text': text, 'attachment_ids': attachments or []})
            self.assertEqual(202, response.status_code, response.text)
            return response.json()['id']

        def events(run):
            return self.client.get(f'/api/runs/{run}/events').text

        self.assertIn('当前文本模型 chat-a', events(start('你好')))
        image = [upload.json()['id']]
        earlier = start('请识别图片', image)
        self.assertEqual(200, self.client.patch(models, json={'llm': 'chat-b', 'vlm': 'vision-b'}).status_code)
        self.assertIn('chat-a：视觉模型 vision-a 读取了 PNG', events(earlier))
        self.assertIn('chat-b：视觉模型 vision-b 读取了 PNG', events(start('请识别图片', image)))
        self.assertIn('当前文本模型 chat-b', events(start('你好')))

    def test_quota_is_shared_across_parallel_sessions_and_reconnecting_does_not_charge(self):
        from concurrent.futures import ThreadPoolExecutor

        self.login('operator', 'operator-test-pass')
        self.assertEqual(200, self.client.patch('/api/ops/quotas', json={'daily_limit': 1}).status_code)
        sessions = [self.client.post('/api/sessions').json()['id'] for _ in range(2)]

        def start(session):
            return self.client.post(f'/api/sessions/{session}/runs', json={'text': '请生成文件后等待'})

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(start, sessions))
        self.assertEqual([202, 429], sorted(response.status_code for response in responses))
        run = next(response.json() for response in responses if response.status_code == 202)
        duplicate = start(run['session_id'])
        self.assertEqual(202, duplicate.status_code, duplicate.text)
        self.assertFalse(duplicate.json()['created'])
        self.assertEqual(run['id'], duplicate.json()['id'])
        self.assertEqual(1, self.client.get('/api/ops/quotas').json()['accounts'][0]['used'])
        self.client.post(f"/api/runs/{run['id']}/stop")

    def test_invitation_is_single_use_and_operator_can_see_status(self):
        self.assertEqual(401, self.client.get('/api/auth/me').status_code)
        rejected = self.client.post('/api/auth/login', headers={'Origin': 'https://other.example'}, json={
            'username': 'operator', 'password': 'operator-test-pass',
        })
        self.assertEqual(403, rejected.status_code)
        self.assertEqual(400, self.register('newuser', 'invalid-token').status_code)
        self.assertEqual(401, self.client.post('/api/auth/login', json={
            'username': 'operator', 'password': 'wrong-password',
        }).status_code)
        self.login('operator', 'operator-test-pass')
        invite = self.create_invite()
        self.assertEqual(200, self.client.post('/api/auth/invitation', json={'token': invite}).status_code)
        self.assertEqual(201, self.register('alice', invite).status_code)
        self.assertEqual(400, self.register('bob', invite).status_code)
        row = self.client.get('/api/ops/invitations').json()[0]
        self.assertEqual(('registered', 'alice'), (row['status'], row['registered_username']))
        self.assertNotIn('token', row)
        pending = self.create_invite()
        self.assertEqual(409, self.register('Alice', pending).status_code)
        self.assertEqual(201, self.register('bob', pending).status_code)
        self.assertEqual('member', self.login('alice')['role'])
        self.assertEqual(403, self.client.get('/api/ops/invitations').status_code)
        self.assertEqual(403, self.client.post('/api/ops/invitations', json={}).status_code)
        cookie = self.client.cookies.get('cloudpivot_session')
        self.assertEqual(204, self.client.post('/api/auth/logout', json={}).status_code)
        self.client.cookies.set('cloudpivot_session', cookie)
        self.assertEqual(401, self.client.get('/api/auth/me').status_code)

    def test_streams_real_graph_and_retains_owned_session_and_history(self):
        self.login('operator', 'operator-test-pass')
        self.assertEqual(201, self.register('alice', self.create_invite()).status_code)
        self.assertEqual(201, self.register('bob', self.create_invite()).status_code)
        self.login('alice')
        session = self.client.post('/api/sessions', json={}).json()
        self.assertEqual('新任务', session['title'])
        session_id = session['id']
        second_id = self.client.post('/api/sessions', json={}).json()['id']
        path = f'/api/sessions/{session_id}'
        self.assertEqual('新标题', self.client.patch(path, json={'title': '新标题'}).json()['title'])
        run = self.client.post(f'{path}/runs', json={'text': '你好'}).json()
        repeated = self.client.post(f'{path}/runs', json={'text': '重复发送'}).json()
        self.assertEqual((run['id'], False), (repeated['id'], repeated['created']))
        stream = f'/api/runs/{run["id"]}/events'
        response = self.client.get(stream)
        self.assertEqual(200, response.status_code)
        self.assertIn('text/event-stream', response.headers['content-type'])
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        self.assertGreaterEqual(sum(event['type'] == 'text_delta' for event in events), 2)
        self.assertEqual('completed', events[-1]['status'])
        self.assertNotIn('hidden-reasoning', response.text)
        self.assertEqual('这是流式回复。', ''.join(event.get('text', '') for event in events))
        replayed = self.client.get(stream)
        self.assertEqual(
            [line for line in response.text.splitlines() if line.startswith(('id: ', 'data: '))],
            [line for line in replayed.text.splitlines() if line.startswith(('id: ', 'data: '))],
        )
        self.client.post('/api/auth/logout', json={})
        self.login('alice')
        messages = self.client.get(f'{path}/messages').json()
        self.assertEqual(['你好', '这是流式回复。'], [message['text'] for message in messages])
        tool_run = self.client.post(f'{path}/runs', json={'text': '请查询时间并回答'}).json()
        tool_events = self.client.get(f'/api/runs/{tool_run["id"]}/events').text
        self.assertIn('"summary": "查询时间"', tool_events)
        self.assertRegex(tool_events, r'"detail": "\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"')
        self.assertIn('"status": "completed"', tool_events)

        self.login('bob')
        self.assertEqual([], self.client.get('/api/sessions').json())
        for url in (path, f'{path}/messages', f'{path}/runs', stream):
            self.assertEqual(404, self.client.get(url).status_code)
        self.assertEqual(404, self.client.post(f'{path}/runs', json={'text': '越权'}).status_code)
        self.assertEqual(404, self.client.patch(path, json={'title': '越权'}).status_code)
        self.assertEqual(404, self.client.post(f'{path}/archive', json={}).status_code)

        self.login('alice')
        self.assertEqual(200, self.client.post(f'{path}/archive', json={}).status_code)
        self.assertEqual([second_id], [row['id'] for row in self.client.get('/api/sessions').json()])
        self.assertEqual(409, self.client.post(f'{path}/runs', json={'text': '归档后发送'}).status_code)

    def test_stop_keeps_partial_reply_and_replays_from_cursor(self):
        import time

        self.login('operator', 'operator-test-pass')
        session = self.client.post('/api/sessions', json={}).json()['id']
        path = f'/api/sessions/{session}'
        run = self.client.post(f'{path}/runs', json={'text': '请生成文件后等待'}).json()
        run_path = f'/api/runs/{run["id"]}'
        time.sleep(2)
        stopped = self.client.post(f'{run_path}/stop', json={})
        self.assertEqual(200, stopped.status_code, stopped.text)
        self.assertEqual('stopped', stopped.json()['status'])
        self.assertEqual(run['started_at'], stopped.json()['started_at'])
        self.assertEqual(['请生成文件后等待', '这是'], [
            message['text'] for message in self.client.get(f'{path}/messages').json()
        ])
        response = self.client.get(f'{run_path}/events')
        frames = [frame for frame in response.text.split('\n\n') if frame.startswith('id: ')]
        events = [json.loads(frame.split('\ndata: ', 1)[1]) for frame in frames]
        self.assertIn('progress', {event['type'] for event in events})
        self.assertIn('tool_result', {event['type'] for event in events})
        artifact = next(event for event in events if event['type'] == 'artifact')
        download = f'{run_path}/artifacts/{artifact["artifact_id"]}'
        self.assertEqual('已生成的内容', self.client.get(download).text)
        for secret in ('hidden-reasoning', '已生成的内容', '/report.txt'):
            self.assertNotIn(secret, response.text)
        self.assertEqual('stopped', events[-1]['status'])
        cursor = frames[-2].splitlines()[0][4:]
        replay = self.client.get(f'{run_path}/events?after={cursor}').text
        self.assertEqual([frames[-1]], [frame for frame in replay.split('\n\n') if frame.startswith('id: ')])
        self.assertEqual('stopped', self.client.post(f'{run_path}/stop', json={}).json()['status'])
        self.assertEqual(201, self.register('other', self.create_invite()).status_code)
        self.login('other')
        self.assertEqual(404, self.client.get(download).status_code)
        self.assertEqual(404, self.client.post(f'{run_path}/stop', json={}).status_code)
        self.assertEqual(404, self.client.post(f'{run_path}/retry', json={}).status_code)

    def test_stop_waits_for_an_inflight_writer_before_releasing_the_session(self):
        import time
        from concurrent.futures import ThreadPoolExecutor

        self.login('operator', 'operator-test-pass')
        session = self.client.post('/api/sessions', json={}).json()['id']
        path = f'/api/sessions/{session}/runs'
        run = self.client.post(path, json={'text': '请生成慢速报告'}).json()
        self.assertTrue(self.writer_started.wait(timeout=5))
        with ThreadPoolExecutor() as executor:
            stop = executor.submit(self.client.post, f'/api/runs/{run["id"]}/stop', json={})
            try:
                time.sleep(0.25)
                concurrent = self.client.post(path, json={'text': '并发发送'}).json()
                self.assertFalse(stop.done())
                self.assertEqual((run['id'], False), (concurrent['id'], concurrent['created']))
            finally:
                self.finish_writing.set()
            self.assertEqual('stopped', stop.result(timeout=5).json()['status'])
        [stopped] = self.client.get(path).json()
        [artifact] = stopped['artifacts']
        self.assertEqual('slow-report.txt', artifact['name'])
        self.assertEqual('慢速报告', self.client.get(
            f'/api/runs/{run["id"]}/artifacts/{artifact["artifact_id"]}'
        ).text)

    def test_failure_exposes_only_public_error_and_retry_preserves_history(self):
        self.login('operator', 'operator-test-pass')
        session = self.client.post('/api/sessions', json={}).json()['id']
        path = f'/api/sessions/{session}'
        run = self.client.post(f'{path}/runs', json={'text': '请让运行失败'}).json()
        initial = f'/api/runs/{run["id"]}'
        events = self.client.get(f'{initial}/events').text
        self.assertNotIn('secret-token', events)
        self.assertNotIn('RuntimeError', events)
        self.assertIn('run_failed', events)
        retry = self.client.post(f'{initial}/retry', json={}).json()
        self.assertTrue(retry['created'])
        self.assertNotEqual(run['id'], retry['id'])
        self.assertEqual(session, retry['session_id'])
        self.client.get(f'/api/runs/{retry["id"]}/events')
        history = self.client.get(f'{path}/runs').json()
        self.assertEqual([run['id'], retry['id']], [item['id'] for item in history])
        self.assertEqual(['failed', 'failed'], [item['status'] for item in history])
        self.assertEqual(['请让运行失败', '这是', '请让运行失败', '这是'], [
            message['text'] for message in self.client.get(f'{path}/messages').json()
        ])

    def test_restart_interrupts_live_run_and_keeps_saved_artifact(self):
        import time

        from api.bootstrap import event_loop

        self.login('operator', 'operator-test-pass')
        session = self.client.post('/api/sessions', json={}).json()['id']
        path = f'/api/sessions/{session}'
        run = self.client.post(f'{path}/runs', json={'text': '请生成文件后等待'}).json()
        cookie = self.client.cookies.get('cloudpivot_session')
        time.sleep(2)
        self.clients.close()
        self.client = self.clients.enter_context(TestClient(self.app, backend_options={'loop_factory': event_loop}))
        self.client.cookies.set('cloudpivot_session', cookie)
        row = self.client.get(f'{path}/runs').json()[0]
        self.assertEqual(run['id'], row['id'])
        self.assertEqual('interrupted', row['status'])
        self.assertEqual('run_interrupted', row['error']['code'])
        self.assertEqual('report.txt', row['artifacts'][0]['name'])
        messages = self.client.get(f'{path}/messages').json()
        self.assertEqual(['请生成文件后等待', '这是'], [message['text'] for message in messages])
