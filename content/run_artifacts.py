import asyncio
import logging
import shutil
import stat
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from os import stat_result
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from core import agent_setting as config
from utils.doc_utils.os_utils import is_link, iter_files, resolve_within

logger = logging.getLogger(__name__)
ARTIFACT_NAMESPACE = 'run-artifacts-v1'
EXCLUDED_DIRECTORIES = (config.CONVERSATION_HISTORY_PATH, config.SKILL_DIR_PATH)
VERSIONED_FORMATS = {'.pdf', '.pptx', '.docx', '.xlsx'}
FileIdentity = tuple[int, int, int, int]


@dataclass(frozen=True)
class FileFingerprint:
    identity: FileIdentity
    changed_at: int


def file_fingerprint(info: stat_result) -> FileFingerprint:
    return FileFingerprint((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns), info.st_ctime_ns)


def artifact_path(run_id: UUID, artifact_id: UUID) -> Path:
    base = Path(config.ROOT_PATH_AGENT).resolve()
    directory = base / ARTIFACT_NAMESPACE
    path = directory / str(run_id) / str(artifact_id)
    if any(is_link(part, missing=False) for part in (directory, path.parent, path)):
        raise ValueError('运行产物必须位于常规目录中。')
    return path


def is_artifact_path(relative: Path) -> bool:
    return (
        bool(relative.parts)
        and relative.parts[0].casefold() not in EXCLUDED_DIRECTORIES
        and not any(part.startswith('.') for part in relative.parts)
    )


def _workspace_files(root: Path) -> dict[Path, FileFingerprint]:
    files = {}
    for path in iter_files(root, exclude=EXCLUDED_DIRECTORIES):
        relative = path.relative_to(root)
        if not is_artifact_path(relative):
            continue
        try:
            info = resolve_within(path, root).stat()
        except (ValueError, OSError):
            continue
        if stat.S_ISREG(info.st_mode):
            files[relative] = file_fingerprint(info)
    return files


class RunArtifacts:
    def __init__(
        self, run_id: UUID, session_id: UUID, publish: Callable[[dict], Awaitable[None]],
        screenshots: set[tuple[Path, FileIdentity]],
    ):
        from content.workspace import get_workspace_root

        self.run_id = run_id
        self.root = get_workspace_root({'configurable': {'thread_id': str(session_id)}})
        self.publish = publish
        self.screenshots = screenshots
        self.files: dict[Path, FileFingerprint] = {}
        self.lock = asyncio.Lock()

    async def start(self) -> None:
        self.files = await asyncio.to_thread(_workspace_files, self.root)

    async def capture(self) -> None:
        async with self.lock:
            files = await asyncio.to_thread(_workspace_files, self.root)
            for relative, fingerprint in files.items():
                if self.files.get(relative) == fingerprint:
                    continue
                screenshot = (relative, fingerprint.identity) in self.screenshots
                # Document URLs keep pointing to the bytes of the version the user opened.
                artifact_id = (uuid4() if screenshot or relative.suffix.lower() in VERSIONED_FORMATS
                               else uuid5(self.run_id, relative.as_posix()))
                try:
                    await asyncio.to_thread(self._copy, relative, artifact_id, fingerprint)
                except (OSError, ValueError) as exc:
                    logger.warning('Could not save artifact for run %s (%s)', self.run_id, type(exc).__name__)
                    continue
                name = ''.join(char for char in relative.name if char.isprintable()).strip()[:200] or '生成文件'
                event = {'type': 'artifact', 'artifact_id': str(artifact_id), 'name': name}
                if screenshot:
                    event['role'] = 'screenshot'
                await self.publish(event)
                self.files[relative] = fingerprint

    def _copy(self, relative: Path, artifact_id: UUID, fingerprint: FileFingerprint) -> None:
        source = self.root / relative
        if is_link(source) or resolve_within(source, self.root) != source or not source.is_file():
            raise ValueError('无法保存工作区文件。')
        path = artifact_path(self.run_id, artifact_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(str(uuid4()))
        try:
            shutil.copyfile(source, temporary)
            if file_fingerprint(source.stat()) != fingerprint:
                raise ValueError('工作区文件仍在更新。')
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
