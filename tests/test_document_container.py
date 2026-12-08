import os
import shutil
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event
from time import monotonic, sleep
from unittest.mock import MagicMock, patch

from content.document_container import (
    DocumentContainerError, DocumentContainerScope, current_document_scope, run_document_container,
)


class DocumentContainerScopeTest(unittest.TestCase):
    def test_reuse_is_lazy_and_limited_to_one_scope(self):
        with (
            patch.object(shutil, 'which', return_value='docker'),
            patch.object(subprocess, 'Popen') as popen,
            patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as remove,
        ):
            def spawn(args, **_kwargs):
                process = MagicMock()
                process.__enter__.return_value = process
                process.poll.return_value = 0
                process.stdout = BytesIO(b'{}' if args[1:3] == ['container', 'start'] else b'')
                process.stderr = BytesIO()
                return process

            popen.side_effect = spawn
            for operations in (0, 2, 1):
                scope = DocumentContainerScope()
                token = current_document_scope.set(scope)
                try:
                    for _ in range(operations):
                        self.assertEqual({}, run_document_container('test-image', {}, 10, Event()))
                    scope.close()
                finally:
                    current_document_scope.reset(token)
            names = [call.args[0][-1] for call in remove.call_args_list]
            self.assertNotEqual(*names)
            commands = [call.args[0] for call in popen.call_args_list]
            self.assertEqual(2, sum(command[2] == 'create' for command in commands))
            self.assertEqual(3, sum(command[2] == 'start' for command in commands))


IMAGE = os.getenv('CLOUDPIVOT_TEST_DOCUMENT_IMAGE')


@unittest.skipUnless(IMAGE, '需要 Linux 文档镜像')
class LinuxDocumentContainerScopeTest(unittest.TestCase):
    @staticmethod
    def containers():
        result = subprocess.run(
            ['docker', 'container', 'ls', '-a', '--filter', 'label=cloudpivot.document-job=1', '--format', '{{.Names}}'],
            capture_output=True, check=True, text=True, timeout=10,
        )
        return set(result.stdout.splitlines())

    def setUp(self):
        self.before = self.containers()
        self.scope = DocumentContainerScope()
        self.addCleanup(self.scope.close)

    def execute(self, script, timeout=15, stopped=None):
        token = current_document_scope.set(self.scope)
        try:
            assert IMAGE is not None
            return run_document_container(IMAGE, {
                'language': 'python', 'script': script, 'inputs': [], 'outputs': [], 'timeout': timeout,
            }, timeout, stopped or Event())
        finally:
            current_document_scope.reset(token)

    def test_reuses_docker_container_and_removes_it_on_close(self):
        first = (
            'from pathlib import Path\n'
            'import subprocess\n'
            'Path("/tmp/document-marker").write_text("example")\n'
            'Path("/dev/shm/document-marker").write_text("example")\n'
            'subprocess.Popen(["sleep", "20"], start_new_session=True, '
            'stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
        )
        self.assertEqual({'outputs': {}}, self.execute(first))
        active = self.containers() - self.before
        self.assertEqual(1, len(active))
        second = (
            'from pathlib import Path\n'
            'assert not list(Path("inputs").iterdir())\n'
            'assert not Path("/tmp/document-marker").exists()\n'
            'assert not Path("/dev/shm/document-marker").exists()\n'
        )
        self.assertEqual({'outputs': {}}, self.execute(second))
        self.assertEqual(active, self.containers() - self.before)
        self.scope.close()
        self.assertFalse(self.containers() - self.before)

    def test_timeout_discards_the_container_before_returning(self):
        self.execute('pass')
        with self.assertRaisesRegex(DocumentContainerError, '超时'):
            self.execute('import time; time.sleep(30)', timeout=5)
        self.assertFalse(self.containers() - self.before)

    def test_cancelled_request_discards_the_container_before_returning(self):
        self.execute('pass')
        name, = self.containers() - self.before
        stopped = Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            script = 'from pathlib import Path; import time; Path("/tmp/document-started").touch(); time.sleep(30)'
            result = pool.submit(self.execute, script, 15, stopped)
            try:
                deadline = monotonic() + 8
                while monotonic() < deadline:
                    marker = subprocess.run(['docker', 'container', 'exec', name, 'test', '-f', '/tmp/document-started'],
                                            capture_output=True, timeout=5)
                    if marker.returncode == 0:
                        break
                    sleep(0.1)
                else:
                    self.fail('The document script did not start')
            finally:
                stopped.set()
            with self.assertRaisesRegex(DocumentContainerError, '取消'):
                result.result(timeout=10)
        self.assertFalse(self.containers() - self.before)

    @unittest.skipUnless(os.getenv('CLOUDPIVOT_TEST_DATABASE_URL'), '需要 PostgreSQL 集成测试库')
    def test_stopping_fastapi_run_removes_container_before_terminal_status(self):
        from langchain_core.messages import HumanMessage
        from support_chat import SkillChat
        from test_account_chat_api import AccountChatIntegrationTest
        from core import agent_setting as config

        class SlowDocumentChat(SkillChat):
            async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
                if isinstance(messages[-1], HumanMessage):
                    yield self.call('read_file', file_path='/builtin-skills/pdf/SKILL.md', limit=24)
                elif messages[-1].name == 'read_file':
                    yield self.call('execute_document', language='python', script='import time; time.sleep(45)',
                                    outputs=[{'path': '/report.pdf'}])

        test = AccountChatIntegrationTest()
        self.addCleanup(test.doCleanups)
        test.setUp()
        test.enterContext(patch.object(test, 'chat_model', SlowDocumentChat))
        test.enterContext(patch.multiple(config, DOCUMENT_IMAGE=IMAGE, DOCUMENT_REUSE_PER_RUN=True))
        test.login('operator', 'operator-test-pass')
        session = test.client.post('/api/sessions').json()['id']
        response = test.client.post(f'/api/sessions/{session}/runs', json={'text': '制作 PDF 报告'})
        self.assertEqual(202, response.status_code, response.text)
        deadline = monotonic() + 12
        while not self.containers() - self.before and monotonic() < deadline:
            sleep(0.1)
        self.assertTrue(self.containers() - self.before)
        run_id = response.json()['id']
        stopped = test.client.post(f'/api/runs/{run_id}/stop', json={})
        self.assertEqual('stopped', stopped.json()['status'])
        self.assertFalse(self.containers() - self.before)
