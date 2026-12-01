import json
import logging
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryFile
from threading import Event
from time import monotonic, sleep
from typing import IO
from uuid import uuid4


logger = logging.getLogger(__name__)
MAX_TRANSFER = 32 * 1024 * 1024
MAX_REPLY = MAX_TRANSFER * 4 // 3 + 1024 * 1024
ENVIRONMENT_REQUIRED = '复杂文档任务需要可访问的 Linux Docker 和已构建的 CLOUDPIVOT_DOCUMENT_IMAGE。'


class DocumentContainerError(Exception):
    pass


def _read_reply(stream: IO[bytes]) -> bytes:
    with stream:
        return stream.read(MAX_REPLY + 1)


def _capture(args: list[str], request: bytes, deadline: float, stopped: Event) -> tuple[int, bytes]:
    # FastAPI uses a Selector event loop on Windows, which cannot spawn asyncio subprocesses.
    with TemporaryFile() as source, ThreadPoolExecutor(max_workers=1) as readers:
        source.write(request)
        source.seek(0)
        with subprocess.Popen(args, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            assert process.stdout is not None
            reply = readers.submit(_read_reply, process.stdout)
            try:
                while True:
                    if stopped.is_set():
                        raise DocumentContainerError('复杂文档任务已取消。')
                    if monotonic() >= deadline:
                        raise DocumentContainerError('复杂文档任务超时。请拆分任务后重试。')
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


def run_document_container(image: str, request: dict, timeout: int, stopped: Event) -> dict:
    docker = shutil.which('docker') if image and not image.startswith('-') else None
    if docker is None:
        raise DocumentContainerError(ENVIRONMENT_REQUIRED)

    name = f'cloudpivot-document-{uuid4().hex}'
    deadline = monotonic() + timeout
    create = [
        docker, 'container', 'create', '--interactive', '--rm', '--name', name,
        '--label', 'cloudpivot.document-job=1', '--pull=never', '--network=none', '--read-only',
        '--user=65532:65532', '--cap-drop=ALL', '--security-opt=no-new-privileges', '--init',
        '--tmpfs', '/tmp:rw,nosuid,nodev,size=256m,mode=1777', '--memory=768m', '--memory-swap=768m',
        '--cpus=1.5', '--pids-limit=96', '--log-driver=none', '--entrypoint=/usr/bin/timeout',
        image, '--kill-after=3s', f'{timeout}s', '/usr/local/bin/python3', '-I', '/opt/cloudpivot/runner.py',
    ]
    created = False
    try:
        # Give create time to return its result before acting on cancellation. The script
        # and inputs are sent only when attaching to the already named container.
        status, _ = _capture(create, b'', min(deadline, monotonic() + 15), Event())
        if status != 0:
            raise DocumentContainerError(ENVIRONMENT_REQUIRED)
        created = True
        if stopped.is_set():
            raise DocumentContainerError('复杂文档任务已取消。')
        payload = json.dumps(request, ensure_ascii=False).encode()
        status, result = _capture([docker, 'container', 'start', '--attach', '--interactive', name],
                                  payload, deadline, stopped)
        if status == 124:
            raise DocumentContainerError('复杂文档任务超时。请拆分任务后重试。')
        if status != 0:
            raise DocumentContainerError('隔离执行失败。请检查脚本、输入文件和镜像依赖。')
        response = json.loads(result)
        if not isinstance(response, dict):
            raise ValueError('Expected a JSON object')
        return response
    except OSError as exc:
        raise DocumentContainerError(ENVIRONMENT_REQUIRED) from exc
    except (ValueError, RecursionError) as exc:
        raise DocumentContainerError('容器返回的结果无效。请检查执行镜像和脚本。') from exc
    finally:
        try:
            _remove(docker, name)
        except DocumentContainerError:
            logger.error('Could not remove document container %s', name)
            if created:
                raise
