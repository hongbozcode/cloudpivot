import json
import logging
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from tempfile import TemporaryFile
from threading import Event, Lock
from time import monotonic, perf_counter, sleep
from typing import IO
from uuid import uuid4

from content.run_timings import count, current_timings, measure

logger = logging.getLogger(__name__)
MAX_TRANSFER = 32 * 1024 * 1024
MAX_REPLY = MAX_TRANSFER * 4 // 3 + 1024 * 1024
MAX_JOB_TIMEOUT = 120
ENVIRONMENT_REQUIRED = '复杂文档任务需要可访问的 Linux Docker 和已构建的 CLOUDPIVOT_DOCUMENT_IMAGE。'
TIMEOUT = '复杂文档任务超时。请拆分任务后重试。'
CANCELLED = '复杂文档任务已取消。'
READY = b'CLOUDPIVOT_DOCUMENT_READY\n'
OUTPUT = b'CLOUDPIVOT_DOCUMENT_OUTPUT\n'
RUNNER_PHASES = ('input_receive', 'input_files', 'script', 'render', 'container_validation', 'output_files')


class DocumentContainerError(Exception):
    pass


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


def _capture(
    args: list[str], request: bytes, deadline: float, stopped: Event, launch_phase: str | None = None,
) -> tuple[int, bytes]:
    # FastAPI uses a Selector event loop on Windows, which cannot spawn asyncio subprocesses.
    with TemporaryFile() as source, ThreadPoolExecutor(max_workers=1) as readers:
        source.write(request)
        source.seek(0)
        launched = perf_counter()
        with subprocess.Popen(args, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            assert process.stdout is not None
            reply = readers.submit(copy_context().run, _read_reply, process.stdout, launched, launch_phase)
            try:
                while True:
                    if stopped.is_set():
                        raise DocumentContainerError(CANCELLED)
                    if monotonic() >= deadline:
                        raise DocumentContainerError(TIMEOUT)
                    status = process.poll()
                    if reply.done():
                        result = reply.result()
                        if len(result) > MAX_REPLY:
                            raise DocumentContainerError('容器返回的内容超出限制。')
                        if status is not None:
                            return status, result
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
    raise DocumentContainerError('无法清理文档容器，请检查 Docker 服务。')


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
        status, _ = _capture(args, b'', min(deadline, monotonic() + 15), Event())
    if status:
        raise DocumentContainerError(ENVIRONMENT_REQUIRED)
    count('containers_created')


def _request(docker: str, name: str, request: dict, deadline: float, stopped: Event) -> dict:
    if stopped.is_set():
        raise DocumentContainerError(CANCELLED)
    with measure('input_encode'):
        payload = json.dumps(request, ensure_ascii=False).encode()
    args = [docker, 'container', 'start', '--attach', '--interactive', name]
    status, result = _capture(args, payload, deadline, stopped, 'container_start')
    if status == 124 or (status == 137 and monotonic() >= deadline):
        raise DocumentContainerError(TIMEOUT)
    if status:
        raise DocumentContainerError('隔离执行失败。请检查脚本、输入文件和镜像依赖。')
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
    except DocumentContainerError:
        count('cleanup_errors')
        logger.error('Could not remove document container %s', name)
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
                    raise DocumentContainerError(CANCELLED)
                if monotonic() >= deadline:
                    raise DocumentContainerError(TIMEOUT)
        try:
            if self._closed or stopped.is_set():
                raise DocumentContainerError(CANCELLED)
            if monotonic() >= deadline:
                raise DocumentContainerError(TIMEOUT)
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
            self._discard()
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
    created = False
    try:
        _create(docker, image, name, deadline, timeout, auto_remove=True)
        created = True
        return _request(docker, name, request, deadline, stopped)
    finally:
        try:
            _cleanup(docker, name)
        except DocumentContainerError:
            if created:
                raise


def run_document_container(image: str, request: dict, timeout: int, stopped: Event) -> dict:
    docker = shutil.which('docker') if image and not image.startswith('-') else None
    if docker is None:
        raise DocumentContainerError(ENVIRONMENT_REQUIRED)
    deadline = monotonic() + timeout
    count('container_requests')
    try:
        if (scope := current_document_scope.get()) is not None:
            return scope.run(docker, image, request, deadline, stopped)
        return _run_isolated(docker, image, request, deadline, timeout, stopped)
    except DocumentContainerError:
        count('container_errors')
        raise
    except OSError as exc:
        raise DocumentContainerError(ENVIRONMENT_REQUIRED) from exc
    except (ValueError, RecursionError) as exc:
        raise DocumentContainerError('容器返回的结果无效。请检查执行镜像和脚本。') from exc
