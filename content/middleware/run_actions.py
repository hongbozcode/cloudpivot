import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, TypeVar
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware

from content.run_progress import RunProgress
from content.run_timings import count
from core.agent_setting import SKILL_DIR_PATH

if TYPE_CHECKING:
    from content.middleware.remote_tools import RunRemoteTools
    from content.run_artifacts import FileIdentity

T = TypeVar('T')

# Unknown tools may write to the workspace. Only these known tools skip capture.
READ_ONLY_TOOLS = {
    'get_current_time', 'get_file_content', 'read_document', 'inspect_document_layout', 'read_file', 'ls', 'glob', 'grep',
    'read_image', 'tavily_search', 'tavily_extract', 'write_todos', 'run_command',
}
DESTINATION_ARGS = {
    'write_file': 'file_path', 'edit_file': 'file_path',
    'copy_skill_asset': 'destination_path', 'create_document': 'file_path', 'export_document_screenshot': 'destination_path',
}
CANCELLABLE_TOOLS = {'execute_document', 'inspect_document_layout', 'export_document_screenshot'}


class RunActions:
    """Let an already started tool settle before another run uses the workspace."""

    def __init__(self):
        self.accepting = True
        self.progress: RunProgress | None = None
        self.capture_artifacts: Callable[[], Awaitable[None]] | None = None
        self.screenshots: set[tuple[Path, FileIdentity]] = set()
        self.remote_tools: RunRemoteTools | None = None
        self.personal_skills: Path | None = None
        self.pending: set[asyncio.Future] = set()
        self.cancellable: set[asyncio.Future] = set()
        self.directory_revision = 0
        self.skills_revision = 0
        self.loaded_skills_revision: int | None = None
        self.directory_context: tuple[int, str] | None = None

    def workspace_changed(self, name: str, arguments: dict) -> None:
        if name != 'edit_file':
            self.directory_revision += 1
        if name == 'execute_document':
            return
        destination = arguments.get(DESTINATION_ARGS.get(name, ''))
        parts = PurePosixPath(destination.replace('\\', '/').strip('/')).parts if isinstance(destination, str) else ()
        if not parts or '..' in parts or ':' in parts[0] or parts[0].casefold() == SKILL_DIR_PATH.casefold():
            self.skills_revision += 1

    async def execute(self, operation: Callable[[], Awaitable[T]], *, cancellable: bool = False) -> T:
        if not self.accepting:
            raise asyncio.CancelledError
        task = asyncio.ensure_future(operation())
        self.pending.add(task)
        if cancellable:
            self.cancellable.add(task)
        task.add_done_callback(self._done)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if cancellable and isinstance(task, asyncio.Task) and not task.cancelling():
                task.cancel()
            raise

    def _done(self, task: asyncio.Future) -> None:
        self.pending.discard(task)
        self.cancellable.discard(task)
        if not task.cancelled():
            task.exception()

    async def drain(self) -> None:
        self.accepting = False
        for task in self.cancellable:
            if isinstance(task, asyncio.Task) and not task.cancelling():
                task.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)


current_actions: ContextVar[RunActions | None] = ContextVar('run_actions', default=None)


class RunActionsMiddleware(AgentMiddleware):
    async def awrap_model_call(self, request, handler):
        count('agent_model_calls')
        return await handler(request)

    async def awrap_tool_call(self, request, handler):
        actions = current_actions.get()
        if actions is None:
            return await handler(request)
        call = request.tool_call
        name = call['name']
        tool_id = uuid4()
        progress = actions.progress
        may_write = name not in READ_ONLY_TOOLS
        if not actions.accepting:
            raise asyncio.CancelledError

        async def invoke():
            if progress is not None:
                await progress.started(name, tool_id)
            try:
                output = await handler(request)
            except Exception:
                if progress is not None:
                    await progress.result(name, tool_id, failed=True)
                raise
            finally:
                if may_write:
                    actions.workspace_changed(name, call['args'])
            if progress is not None:
                await progress.returned(
                    name, tool_id, output, capture=actions.capture_artifacts if may_write else None,
                )
            return output

        if name == 'task':
            # Subagents can stop between their own tool calls.
            return await invoke()
        return await actions.execute(invoke, cancellable=name in CANCELLABLE_TOOLS)
