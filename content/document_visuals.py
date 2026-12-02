import base64
from collections import OrderedDict
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock
from typing import Literal, TypeVar, cast

from content.document_container import run_document_container
from content.file_preview import MAX_PREVIEW_BYTES, VisualPreview, pdf_preview
from content.run_artifacts import ARTIFACT_NAMESPACE
from content.run_timings import count, measure
from core import agent_setting as config
from utils.doc_utils.os_utils import is_link


VisualView = Literal['page', 'chart', 'print']
PAGED_FORMATS = {'.pdf', '.docx', '.pptx'}
RENDER_TIMEOUT = 45
MAX_CACHE_BYTES = 64 * 1024 * 1024
T = TypeVar('T', bytes, VisualPreview)
cache: OrderedDict[tuple, tuple[bytes | VisualPreview, int]] = OrderedDict()
cache_size = 0
cache_lock = Lock()
render_locks = tuple(Lock() for _ in range(4))


class VisualUnavailable(ValueError):
    pass


def _cached(key: tuple, create: Callable[[], T], stopped: Event) -> T:
    global cache_size

    lock = render_locks[hash(key) % len(render_locks)]
    with measure('render_queue'):
        while not lock.acquire(timeout=0.1):
            if stopped.is_set():
                raise VisualUnavailable('文档渲染已取消。')
    try:
        if stopped.is_set():
            raise VisualUnavailable('文档渲染已取消。')
        with cache_lock:
            if key in cache:
                count('render_cache_hits')
                cache.move_to_end(key)
                return cast(T, cache[key][0])
        value = create()
        size = len(value.png if isinstance(value, VisualPreview) else value)
        with cache_lock:
            while cache and (cache_size + size > MAX_CACHE_BYTES or len(cache) >= 128):
                _, (_, removed) = cache.popitem(last=False)
                cache_size -= removed
            if size <= MAX_CACHE_BYTES:
                cache[key] = (value, size)
                cache_size += size
        return value
    finally:
        lock.release()


def document_bytes(path: Path) -> bytes:
    with path.open('rb') as stream:
        data = stream.read(MAX_PREVIEW_BYTES + 1)
    if not 0 < len(data) <= MAX_PREVIEW_BYTES:
        raise ValueError('文件超过在线预览大小上限或为空。')
    return data


def _convert(data: bytes, extension: str, view: VisualView, sheet: int, page: int, stopped: Event) -> tuple[bytes, int]:
    response = run_document_container(config.DOCUMENT_IMAGE, {
        'render': {'data': base64.b64encode(data).decode('ascii'), 'extension': extension,
                   'view': view, 'sheet': sheet, 'page': page},
        'timeout': RENDER_TIMEOUT,
    }, RENDER_TIMEOUT, stopped)
    if response.get('missing'):
        raise VisualUnavailable('所选工作表没有该图表。' if view == 'chart' else '所选工作表没有已定义的打印区域。')
    output = base64.b64decode(response['data'], validate=True)
    if not 0 < len(output) <= MAX_PREVIEW_BYTES:
        raise ValueError('渲染结果超出大小上限。')
    return output, int(response.get('count', 0))


def visual_preview(
    data: bytes, digest: str, extension: str, *, page: int, sheet: int = 0,
    view: VisualView = 'page', thumbnail: bool = False, stopped: Event | None = None,
) -> VisualPreview:
    stopped = stopped if stopped is not None else Event()
    if view == 'page':
        sheet = 0
    version = (extension, digest, config.DOCUMENT_IMAGE if extension != '.pdf' else '')
    if view == 'chart':
        def export_chart() -> VisualPreview:
            png, count = _convert(data, extension, view, sheet, page, stopped)
            if count <= page or not png.startswith(b'\x89PNG\r\n\x1a\n'):
                raise ValueError('图表渲染结果无效。')
            return VisualPreview(png, count)

        return _cached((version, view, sheet, page), export_chart, stopped)

    pdf = data if extension == '.pdf' else _cached(
        (version, view, sheet), lambda: _convert(data, extension, view, sheet, 0, stopped)[0], stopped,
    )
    return _cached(
        (version, view, sheet, page, thumbnail), lambda: _render_page(pdf, page, thumbnail), stopped,
    )


def _render_page(pdf: bytes, page: int, thumbnail: bool) -> VisualPreview:
    with measure('render'):
        return pdf_preview(pdf, page, thumbnail=thumbnail)


def quality_directory(workspace: Path, digest: str) -> Path:
    artifacts = workspace.parent.parent / ARTIFACT_NAMESPACE
    base = artifacts / 'document-quality-v1'
    session = base / workspace.name
    directory = session / digest
    if any(is_link(part, missing=False) for part in (artifacts, base, session, directory)):
        raise ValueError('质检图片必须位于常规目录中。')
    return directory


def read_quality_pages(workspace: Path, digest: str) -> dict[int, tuple[Path, int]]:
    directory = quality_directory(workspace, digest)
    pages = {}
    for path in directory.glob('*.png'):
        index, separator, count = path.stem.partition('-')
        if separator and index.isascii() and index.isdecimal() and count.isascii() and count.isdecimal():
            if int(index) < int(count) and not is_link(path) and path.is_file():
                pages[int(index)] = (path, int(count))
    return pages


def save_quality_page(workspace: Path, digest: str, page: int, preview: VisualPreview) -> None:
    directory = quality_directory(workspace, digest)
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(preview.png)
            stream.close()
            temporary.replace(directory / f'{page}-{preview.position_count}.png')
        finally:
            temporary.unlink(missing_ok=True)


def preview_file_visual(
    path: Path, extension: str, *, workspace: Path | None, page: int, sheet: int,
    view: VisualView, thumbnail: bool,
) -> tuple[VisualPreview, list[int]]:
    data = document_bytes(path)
    digest = sha256(data).hexdigest()
    quality = read_quality_pages(workspace, digest) if workspace is not None and view == 'page' else {}
    if page in quality and not thumbnail:
        image, count = quality[page]
        return VisualPreview(document_bytes(image), count), sorted(quality)
    return visual_preview(data, digest, extension, page=page, sheet=sheet, view=view, thumbnail=thumbnail), sorted(quality)
