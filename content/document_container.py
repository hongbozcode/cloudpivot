import json
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from tempfile import TemporaryFile
from threading import Event, Lock
from time import monotonic, perf_counter, sleep
from typing import IO
from uuid import UUID, uuid4

from langchain_core.runnables.config import var_child_runnable_config

from content.run_timings import count, current_timings, measure
from utils.general_utils.loggers import logger as app_logger

logger = app_logger.getChild('document')
MAX_TRANSFER = 32 * 1024 * 1024
MAX_REPLY = MAX_TRANSFER * 4 // 3 + 1024 * 1024
MAX_JOB_TIMEOUT = 120
ENVIRONMENT_REQUIRED = '复杂文档任务需要可访问的 Linux Docker 和已构建的 CLOUDPIVOT_DOCUMENT_IMAGE。'
TIMEOUT = '复杂文档任务超时。请拆分任务后重试。'
CANCELLED = '复杂文档任务已取消。'
READY = b'CLOUDPIVOT_DOCUMENT_READY\n'
OUTPUT = b'CLOUDPIVOT_DOCUMENT_OUTPUT\n'
RUNNER_PHASES = ('input_receive', 'input_files', 'script', 'render', 'container_validation', 'output_files')
RUNNER_FAILURE = b'CLOUDPIVOT_DOCUMENT_FAILURE '
RUNNER_FAILURE_STAGES = {*RUNNER_PHASES, 'setup'}
RUNNER_REASONS = {'script_exit', 'timeout', 'missing_file', 'permission_denied', 'bad_request', 'subprocess_error', 'io_error'}
SCRIPT_ERRORS = {
    'AssertionError', 'AttributeError', 'FileNotFoundError', 'ImportError', 'IndentationError', 'IndexError',
    'KeyError', 'MemoryError', 'ModuleNotFoundError', 'NameError', 'OSError', 'PermissionError', 'ReferenceError',
    'SyntaxError', 'TypeError', 'ValueError', 'ENOENT', 'EACCES', 'ERR_MODULE_NOT_FOUND', 'MODULE_NOT_FOUND',
}


class DocumentContainerError(Exception):
    def __init__(self, message: str, *, stage: str = 'container', reason: str = 'operation_failed', **details: str | int):
        super().__init__(message)
        self.stage = stage
        self.reason = reason
        self.details = details


def log_document_failure(stage: str, reason: str, **details: str | int) -> None:
    config = var_child_runnable_config.get() or {}
    try:
        run_id = str(UUID(str(config.get('configurable', {}).get('thread_id'))))
    except ValueError:
        run_id = '-'
    fields = ' '.join(f'{key}={value}' for key, value in details.items())
    logger.warning('Document job failed run_id=%s stage=%s reason=%s %s', run_id, stage, reason, fields)


def _docker_reason(stderr: bytes) -> str:
    lower = stderr.lower()
    if b'permission denied' in lower:
        return 'permission_denied'
    if b'no such image' in lower:
        return 'image_missing'
    if b'cannot connect to the docker daemon' in lower or b'connection refused' in lower:
        return 'daemon_unreachable'
    if b'oci runtime' in lower:
        return 'oci_runtime_failed'
    return 'docker_command_failed'


def _runner_failure(stderr: bytes) -> tuple[str, str, dict[str, str | int]] | None:
    for line in reversed(stderr.splitlines()):
        if line.startswith(RUNNER_FAILURE) and len(line) <= 1024:
            try:
                data = json.loads(line[len(RUNNER_FAILURE):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(data, dict):
                continue
            stage, reason = data.get('stage'), data.get('reason')
            if (not isinstance(stage, str) or stage not in RUNNER_FAILURE_STAGES
                    or not isinstance(reason, str) or reason not in RUNNER_REASONS):
                continue
            details: dict[str, str | int] = {}
            if type(code := data.get('script_exit')) is int and -255 <= code <= 255:
                details['script_exit'] = code
            if type(number := data.get('script_line')) is int and 1 <= number <= 32_000:
                details['script_line'] = number
            if isinstance(error := data.get('script_error'), str) and error in SCRIPT_ERRORS:
                details['script_error'] = error
            if isinstance(alias := data.get('output_alias'), str) and re.fullmatch(r'[1-6]\.(?:pdf|pptx|docx|xlsx)', alias):
                details['output_alias'] = alias
            return stage, reason, details
    return None


def _read_reply(stream: IO[bytes], launched: float, launch_phase: str | None) -> bytes:
    with stream:
        first = stream.readline(MAX_REPLY + 1)
        if first != READY:
            return first + stream.read(MAX_REPLY + 1 - len(first))
        if launch_phase is not None and (timings := current_timings.get()) is not None:
            timings.add(launch_phase, perf_counter() - launched)
        if stream.readline(len(OUTPUT) + 1) != OUTPUT:
            return b''
        with measure('output_receive'):
            return stream.read(MAX_REPLY + 1)


def _read_stderr(stream: IO[bytes]) -> bytes:
    tail = b''
    with stream:
        while chunk := stream.read(4096):
            tail = (tail + chunk)[-8192:]
    return tail


def _capture(
    args: list[str], request: bytes, deadline: float, stopped: Event, launch_phase: str | None = None,
) -> tuple[int, bytes, bytes]:
    # FastAPI uses a Selector event loop on Windows, which cannot spawn asyncio subprocesses.
    with TemporaryFile() as source, ThreadPoolExecutor(max_workers=2) as readers:
        source.write(request)
        source.seek(0)
        launched = perf_counter()
        with subprocess.Popen(args, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            assert process.stdout is not None and process.stderr is not None
            reply = readers.submit(copy_context().run, _read_reply, process.stdout, launched, launch_phase)
            errors = readers.submit(_read_stderr, process.stderr)
            try:
                while True:
                    if stopped.is_set():
                        raise DocumentContainerError(CANCELLED, reason='cancelled')
                    if monotonic() >= deadline:
                        raise DocumentContainerError(TIMEOUT, stage=launch_phase or 'docker_create', reason='timeout')
                    status = process.poll()
                    if reply.done():
                        result = reply.result()
                        if len(result) > MAX_REPLY:
                            raise DocumentContainerError('容器返回的内容超出限制。', stage='output_receive', reason='response_too_large')
                        if status is not None and errors.done():
                            return status, result, errors.result()
                    stopped.wait(0.05)
            finally:
                if process.poll() is None:
                    process.kill()


def _remove(docker: str, name: str) -> None:
    for attempt in range(2):
        if attempt:
            sleep(0.25)
        try:
            result = subprocess.run([docker, 'container', 'rm', '--force', name], capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0 or b'No such container' in result.stderr:
            return
    raise DocumentContainerError('无法清理文档容器，请检查 Docker 服务。', stage='docker_cleanup', reason='remove_failed')


def _create(
    docker: str, image: str, name: str, deadline: float, timeout: int, *, auto_remove: bool,
) -> None:
    args = [
        docker, 'container', 'create', '--interactive', *(['--rm'] if auto_remove else []), '--name', name,
        '--label', 'cloudpivot.document-job=1', '--pull=never', '--network=none', '--read-only',
        '--user=65532:65532', '--cap-drop=ALL', '--security-opt=no-new-privileges', '--init',
        '--tmpfs', '/tmp:rw,nosuid,nodev,size=256m,mode=1777', '--memory=768m', '--memory-swap=768m',
        '--cpus=1.5', '--pids-limit=96', '--log-driver=none', '--entrypoint=/usr/bin/timeout',
        image, '--kill-after=3s', f'{timeout}s', '/usr/local/bin/python3', '-I', '/opt/cloudpivot/runner.py', 'framed',
    ]
    # Wait for the named create operation to settle before removing it on cancellation.
    with measure('container_create'):
        status, _, stderr = _capture(args, b'', min(deadline, monotonic() + 15), Event())
    if status:
        raise DocumentContainerError(
            ENVIRONMENT_REQUIRED, stage='docker_create', reason=_docker_reason(stderr),
            container=name, docker_exit=status,
        )
    count('containers_created')


def _request(docker: str, name: str, request: dict, deadline: float, stopped: Event) -> dict:
    if stopped.is_set():
        raise DocumentContainerError(CANCELLED, reason='cancelled')
    with measure('input_encode'):
        payload = json.dumps(request, ensure_ascii=False).encode()
    args = [docker, 'container', 'start', '--attach', '--interactive', name]
    status, result, stderr = _capture(args, payload, deadline, stopped, 'container_start')
    if status:
        stage, reason, details = _runner_failure(stderr) or ('container_start', _docker_reason(stderr), {})
        message = '隔离执行失败。请检查脚本、输入文件和镜像依赖。'
        if status == 124 or (status == 137 and monotonic() >= deadline):
            message, reason = TIMEOUT, 'timeout'
        elif stage == 'output_files' and reason == 'missing_file':
            message = '脚本未生成声明的正式产物。请核对 outputs/ 下的编号文件名。'
        raise DocumentContainerError(message, stage=stage, reason=reason, container=name, docker_exit=status, **details)
    with measure('output_decode'):
        response = json.loads(result)
    if not isinstance(response, dict):
        raise ValueError('Expected a JSON object')
    phases = response.pop('timings', None)
    if isinstance(phases, dict) and (timings := current_timings.get()) is not None:
        for phase in RUNNER_PHASES:
            value = phases.get(phase)
            if type(value) in (float, int) and 0 <= value <= 120:
                timings.add(phase, value)
        count('runner_replies_measured')
    return response


def _cleanup(docker: str, name: str) -> None:
    try:
        with measure('container_cleanup'):
            _remove(docker, name)
    except DocumentContainerError as exc:
        count('cleanup_errors')
        log_document_failure(exc.stage, exc.reason, container=name)
        raise
    count('containers_cleaned')


class DocumentContainerScope:
    """Own an experimental container for one web run."""

    def __init__(self):
        self._lock = Lock()
        self._container: tuple[str, str] | None = None
        self._closed = False

    def run(self, docker: str, image: str, request: dict, deadline: float, stopped: Event) -> dict:
        with measure('container_queue'):
            while not self._lock.acquire(timeout=0.05):
                if stopped.is_set():
                    raise DocumentContainerError(CANCELLED, reason='cancelled')
                if monotonic() >= deadline:
                    raise DocumentContainerError(TIMEOUT, stage='container_queue', reason='timeout')
        try:
            if self._closed or stopped.is_set():
                raise DocumentContainerError(CANCELLED, reason='cancelled')
            if monotonic() >= deadline:
                raise DocumentContainerError(TIMEOUT, stage='container_queue', reason='timeout')
            if self._container is None:
                name = f'cloudpivot-document-{uuid4().hex}'
                self._container = docker, name
                _create(docker, image, name, deadline, MAX_JOB_TIMEOUT, auto_remove=False)
            else:
                count('container_reuses')
            docker, name = self._container
            # Runner exit ends the runtime. The next start rebuilds its tmpfs and namespaces.
            return _request(docker, name, request, deadline, stopped)
        except Exception:
            try:
                self._discard()
            except DocumentContainerError:
                pass  # The cleanup failure is already logged. Preserve the first failure.
            raise
        finally:
            self._lock.release()

    def _discard(self) -> None:
        if self._container is not None:
            _cleanup(*self._container)
            self._container = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._discard()


current_document_scope: ContextVar[DocumentContainerScope | None] = ContextVar('document_scope', default=None)


def _run_isolated(docker: str, image: str, request: dict, deadline: float, timeout: int, stopped: Event) -> dict:
    name = f'cloudpivot-document-{uuid4().hex}'
    try:
        _create(docker, image, name, deadline, timeout, auto_remove=True)
        response = _request(docker, name, request, deadline, stopped)
    except BaseException:
        try:
            _cleanup(docker, name)
        except DocumentContainerError:
            pass  # The cleanup failure is already logged. Preserve the first failure.
        raise
    _cleanup(docker, name)
    return response


def run_document_container(image: str, request: dict, timeout: int, stopped: Event) -> dict:
    docker = shutil.which('docker') if image and not image.startswith('-') else None
    if docker is None:
        reason = 'docker_cli_missing' if image and not image.startswith('-') else 'invalid_image_configuration'
        log_document_failure('environment', reason)
        raise DocumentContainerError(ENVIRONMENT_REQUIRED)
    deadline = monotonic() + timeout
    operation = 'render' if 'render' in request else 'execute'
    count('container_requests')
    try:
        if (scope := current_document_scope.get()) is not None:
            return scope.run(docker, image, request, deadline, stopped)
        return _run_isolated(docker, image, request, deadline, timeout, stopped)
    except DocumentContainerError as exc:
        count('container_errors')
        if exc.reason != 'cancelled' and exc.stage != 'docker_cleanup':
            log_document_failure(exc.stage, exc.reason, operation=operation, **exc.details)
        raise
    except OSError as exc:
        log_document_failure('docker_cli', 'io_error', operation=operation, error_type=type(exc).__name__)
        raise DocumentContainerError(ENVIRONMENT_REQUIRED) from exc
    except (ValueError, RecursionError) as exc:
        log_document_failure('output_decode', 'invalid_response', operation=operation, error_type=type(exc).__name__)
        raise DocumentContainerError('容器返回的结果无效。请检查执行镜像和脚本。') from exc
