import asyncio
import base64
import stat
from contextlib import ExitStack, closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import NamedTemporaryFile
from threading import Event, Lock
from typing import Annotated, Literal, TypedDict
from zipfile import ZipFile

from docx import Document
from langchain_core.tools import ToolException, tool
from openpyxl import load_workbook
from pptx import Presentation
from pydantic import BaseModel, Field
from pypdfium2 import PdfDocument

from content.document_container import (
    ENVIRONMENT_REQUIRED, MAX_JOB_TIMEOUT, MAX_TRANSFER, DocumentContainerError, log_document_failure,
    run_document_container,
)
from content.file_preview import MAX_PREVIEW_BYTES, pdf_lock
from content.run_artifacts import is_artifact_path
from content.run_timings import measure
from content.tools.document_tools import DOCUMENT_FORMATS, MAX_ARCHIVE_BYTES
from content.workspace import get_workspace_root
from core import agent_setting as config
from utils.doc_utils.os_utils import is_link, resolve_within, workspace_path


_publish_lock = Lock()
WorkspacePath = Annotated[str, Field(min_length=1, max_length=500)]


class DocumentOutput(BaseModel):
    path: WorkspacePath
    overwrite: bool = False


class DocumentDeliveryError(ToolException):
    def __init__(self, message: str, reason: str, *, stage: str = 'preflight'):
        super().__init__(message)
        self.reason = reason
        self.stage = stage


class FormulaReport(TypedDict):
    status: Literal['verified', 'unverified']
    unverified_cells: list[str]


def _checked_path(root: Path, path: str) -> Path:
    relative = PurePosixPath(path.lstrip('/'))
    if (not is_artifact_path(Path(*relative.parts))
            or relative.parts[0].casefold() in {'builtin-skills', 'personal-skills'}
            or any(part.endswith((' ', '.')) or PureWindowsPath(part).is_reserved()
                   or any(char in '\\:*?"<>|' or not char.isprintable() for char in part)
                   for part in relative.parts)):
        raise DocumentDeliveryError('请使用当前会话工作区中的文件路径。', 'invalid_path')
    candidate = root.joinpath(*relative.parts)
    if resolve_within(candidate, root) != candidate or any(
        is_link(parent, missing=False) for parent in (candidate, *candidate.parents) if parent.is_relative_to(root)
    ):
        raise DocumentDeliveryError('不能通过链接选择文件。', 'linked_path')
    return candidate


def _read_file(path: Path, limit: int) -> bytes:
    if not path.is_file() or not stat.S_ISREG(path.stat().st_mode):
        raise DocumentDeliveryError('声明的输入文件不存在。', 'file_missing')
    with path.open('rb') as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise DocumentDeliveryError('单文件限 25 MB，每次声明的文件合计限 32 MB。', 'file_limit')
    return content


def _validate_document(data: bytes, extension: str) -> None:
    if extension == '.pdf':
        with pdf_lock, PdfDocument(data) as pdf:
            if not len(pdf):
                raise ValueError('Empty PDF')
            with closing(pdf[0]) as page:
                page.get_size()
        return
    buffer = BytesIO(data)
    with ZipFile(buffer) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > MAX_ARCHIVE_BYTES or archive.testzip():
            raise ValueError('Invalid Office archive')
    buffer.seek(0)
    if extension == '.docx':
        Document(buffer)
    elif extension == '.pptx':
        if not len(Presentation(buffer).slides):
            raise ValueError('Empty presentation')
    else:
        workbook = load_workbook(buffer, read_only=True, keep_links=False)
        try:
            if not workbook.sheetnames:
                raise ValueError('Empty workbook')
        finally:
            workbook.close()


def _formula_report(value: object) -> FormulaReport:
    if not isinstance(value, dict):
        raise ValueError('Missing formula report')
    locations = value.get('unverified_cells')
    if not isinstance(locations, list) or any(
        not isinstance(cell, str) or len(cell) > 150 or not cell.isprintable() for cell in locations
    ):
        raise ValueError('Invalid formula report')
    status: Literal['verified', 'unverified'] = 'unverified' if locations else 'verified'
    if value.get('status') != status:
        raise ValueError('Inconsistent formula report')
    return {'status': status, 'unverified_cells': locations}


def _execute(
    root: Path, language: str, script: str, inputs: list[str], outputs: list[DocumentOutput],
    timeout: int, stopped: Event,
) -> dict:
    if not config.DOCUMENT_IMAGE:
        raise DocumentDeliveryError(ENVIRONMENT_REQUIRED, 'image_not_configured')

    destinations = [_checked_path(root, output.path) for output in outputs]
    sources = [_checked_path(root, path) for path in inputs]
    destination_keys = {str(path).casefold() for path in destinations}
    if len(destination_keys) != len(destinations):
        raise DocumentDeliveryError('每个正式产物需要使用不同的路径。', 'duplicate_output_path')
    if any(str(parent).casefold() in destination_keys for target in destinations for parent in target.parents):
        raise DocumentDeliveryError('正式产物路径不能同时作为另一个产物的目录。', 'conflicting_output_paths')
    for output, target in zip(outputs, destinations, strict=True):
        if target.suffix.lower() not in DOCUMENT_FORMATS:
            raise DocumentDeliveryError('正式产物需要使用 PDF、PPTX、DOCX 或 XLSX 扩展名。', 'unsupported_output_format')
        if output.overwrite and target not in sources:
            raise DocumentDeliveryError('覆盖的原件需要同时声明为输入。', 'overwrite_input_missing')
        if target.exists() and not output.overwrite:
            raise DocumentDeliveryError('目标文件已存在，请另存为新文件。', 'output_exists')

    payload = []
    fingerprints = {}
    remaining = MAX_TRANSFER
    for index, source in enumerate(sources, 1):
        data = _read_file(source, min(remaining, MAX_PREVIEW_BYTES))
        remaining -= len(data)
        fingerprints[source] = sha256(data).digest()
        suffix = source.suffix.lower()
        name = f'{index}{suffix}' if suffix.isascii() and suffix[1:].isalnum() else str(index)
        payload.append({'name': name, 'data': base64.b64encode(data).decode('ascii')})
    declared = [f'{index}{target.suffix.lower()}' for index, target in enumerate(destinations, 1)]
    response = run_document_container(config.DOCUMENT_IMAGE, {
        'language': language, 'script': script, 'inputs': payload, 'outputs': declared,
        'timeout': timeout,
    }, timeout, stopped)
    returned = response.get('outputs')
    if not isinstance(returned, dict) or set(returned) != set(declared):
        raise DocumentDeliveryError('隔离执行未返回所有声明的正式产物。', 'incomplete_outputs', stage='host_validation')

    remaining = MAX_TRANSFER
    result = []
    with ExitStack() as staged:
        replacements = []
        for name, output, target in zip(declared, outputs, destinations, strict=True):
            try:
                record = returned[name]
                data = base64.b64decode(record['data'], validate=True)
                if not 0 < len(data) <= min(remaining, MAX_PREVIEW_BYTES):
                    raise ValueError('Invalid document size')
                with measure('host_validation'):
                    _validate_document(data, target.suffix.lower())
                    if target.suffix.lower() == '.xlsx':
                        formulas = _formula_report(record.get('formulas'))
                entry = {'path': workspace_path(target, root)}
                if target.suffix.lower() == '.xlsx':
                    entry['formulas'] = formulas
            except Exception as exc:
                raise DocumentDeliveryError(f'产物校验失败，未交付 {output.path}。', 'invalid_document', stage='host_validation') from exc
            result.append(entry)
            remaining -= len(data)
            target.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=target.parent, prefix='.', delete=False) as stream:
                temporary = Path(stream.name)
                staged.callback(temporary.unlink, missing_ok=True)
                stream.write(data)
            replacements.append((output, target, temporary))

        with _publish_lock:
            for output, target, _ in replacements:
                _checked_path(root, output.path)
                if output.overwrite:
                    if sha256(_read_file(target, MAX_PREVIEW_BYTES)).digest() != fingerprints[target]:
                        raise DocumentDeliveryError('原件在运行期间已更新，请重新读取后再覆盖。', 'original_changed', stage='publish')
                elif target.exists():
                    raise DocumentDeliveryError('目标文件已存在，请另存为新文件。', 'output_exists', stage='publish')
            if stopped.is_set():
                raise ToolException('复杂文档任务已取消。')
            for output, target, temporary in replacements:
                if output.overwrite:
                    temporary.replace(target)
                else:
                    target.hardlink_to(temporary)
    return {'outputs': result}


@tool
async def execute_document(
    language: Literal['python', 'javascript'],
    script: Annotated[str, Field(min_length=1, max_length=32_000)],
    outputs: Annotated[list[DocumentOutput], Field(min_length=1, max_length=6)],
    inputs: Annotated[list[WorkspacePath], Field(max_length=12)] | None = None,
    timeout: Annotated[int, Field(ge=5, le=MAX_JOB_TIMEOUT)] = 90,
) -> dict:
    """在一次性离线 Linux 容器中执行文档脚本并校验正式产物。

    inputs 按顺序映射为 inputs/1.pdf、inputs/2.docx 等（保留小写扩展名），脚本从当前目录读它们。
    outputs 按顺序映射为 outputs/1.pdf、outputs/2.pptx 等，path 是正式交付到会话工作区的位置。
    只有用户明确要求覆盖时才设置 overwrite=true，原件必须同时在 inputs。XLSX 输出会自动重算并报告未验证的公式。
    可在脚本内批量完成 OCR、模板编辑和校验。镜像含 ocrmypdf、LibreOffice、Python/Node 与常见文档库，
    官方文档 Skill 的配套文件在 /opt/cloudpivot/skills。正式产物以外的中间文件在调用结束时销毁。
    """
    stopped = Event()
    worker = asyncio.create_task(asyncio.to_thread(
        _execute, get_workspace_root(), language, script, inputs or [], outputs, timeout, stopped,
    ))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        stopped.set()
        await asyncio.gather(worker, return_exceptions=True)
        raise
    except DocumentDeliveryError as exc:
        log_document_failure(exc.stage, exc.reason, operation='execute', inputs=len(inputs or ()), outputs=len(outputs))
        raise
    except DocumentContainerError as exc:
        raise ToolException(str(exc)) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        log_document_failure('delivery', 'io_or_validation_error', operation='execute', error_type=type(exc).__name__)
        raise ToolException('无法读取输入或保存产物，请检查当前会话的文件路径。') from exc


def _invalid_tool_arguments(_error: Exception) -> str:
    log_document_failure('preflight', 'invalid_tool_arguments', operation='execute')
    return '请使用 Python 或 JavaScript 提供文档脚本，并声明至少一个正式产物。'


execute_document.handle_tool_error = True
execute_document.handle_validation_error = _invalid_tool_arguments
