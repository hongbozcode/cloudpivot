from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import cast
from uuid import UUID

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph

from connection.chat import ChatStore, CompletedContext, RunInput, TerminalStatus
from connection.models import RunModels
from connection.tool_approvals import Decision
from content.document_container import DocumentContainerError, DocumentContainerScope, current_document_scope
from content.middleware.remote_tools import RunRemoteTools
from content.middleware.run_actions import RunActions, current_actions
from content.run_artifacts import RunArtifacts
from content.run_progress import RunProgress
from content.run_timings import RunTimings, current_timings
from content.skills_package import materialize_skills
from core import agent_setting as config

logger = logging.getLogger(__name__)
timing_logger = logging.getLogger('AllAgent')


class DeepChatAgent:
    def __init__(self, graph: CompiledStateGraph, *, langfuse_public_key: str | None = None):
        self.graph = graph
        self.langfuse_public_key = langfuse_public_key

    async def stream_answer(
        self, run_id: UUID, session_id: UUID, text: str,
        context: CompletedContext,
    ) -> AsyncGenerator[str, None]:
        state = {}
        if context.last_completed:
            snapshot = await self.graph.aget_state({'configurable': {'thread_id': str(context.last_completed)}})
            state = dict(snapshot.values)
            if not state and context.legacy_checkpoint_is_current:
                legacy = await self.graph.aget_state({'configurable': {'thread_id': str(session_id)}})
                if not legacy.next:
                    state = dict(legacy.values)
        if not state.get('messages'):
            state['messages'] = [
                (HumanMessage if message['role'] == 'user' else AIMessage)(content=message['text'])
                for message in context.messages
            ]
        state['messages'] = [*state['messages'], HumanMessage(content=text)]
        run_config: RunnableConfig = {
            'configurable': {'thread_id': str(run_id), 'workspace_id': str(session_id)},
        }
        if self.langfuse_public_key:
            from langfuse.langchain import CallbackHandler

            run_config['callbacks'] = [CallbackHandler(public_key=self.langfuse_public_key)]
            run_config['run_name'] = 'CloudPivot Agent'
            run_config['metadata'] = {'cloudpivot_run_id': str(run_id)}
        stream = self.graph.astream(
            state,
            config=run_config,
            stream_mode='messages', version='v2', durability='sync',
        )
        # LangGraph's astream is an async generator, exposed as AsyncIterator in its overloads.
        async with aclosing(cast(AsyncGenerator, stream)) as stream:
            async for part in stream:
                if part['type'] != 'messages':
                    continue
                message, metadata = part['data']
                if metadata.get('langgraph_node') != 'model' or not isinstance(message, AIMessageChunk):
                    continue
                for block in message.content_blocks:
                    if block['type'] == 'text' and block['text']:
                        yield block['text']


class ChatRuns:
    def __init__(
        self, store: ChatStore,
        select_agent: Callable[[RunModels], Awaitable[DeepChatAgent]], *, timeout_seconds: int,
    ):
        self.store = store
        self.select_agent = select_agent
        self.timeout_seconds = timeout_seconds
        self.tasks: dict[UUID, asyncio.Task[None]] = {}
        self.stops: dict[UUID, asyncio.Task[None]] = {}

    def start(self, run_id: UUID, session_id: UUID, run_input: RunInput) -> None:
        if run_id in self.stops:
            return
        task = asyncio.create_task(self._run(run_id, session_id, run_input, perf_counter()))
        self.tasks[run_id] = task
        task.add_done_callback(lambda _: self.tasks.pop(run_id, None))

    async def stop(self, run_id: UUID) -> None:
        stopping = self.stops.get(run_id)
        if stopping is None:
            stopping = asyncio.create_task(self._stop(run_id))
            self.stops[run_id] = stopping
        await asyncio.shield(stopping)

    async def decide_approval(self, run_id: UUID, tool_id: UUID, decision: Decision) -> Decision | None:
        return await self.store.approvals.decide(run_id, tool_id, decision, stopping=lambda: run_id in self.stops)

    async def _stop(self, run_id: UUID) -> None:
        try:
            if task := self.tasks.get(run_id):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await self.store.finish(run_id, 'stopped')
        finally:
            self.stops.pop(run_id, None)

    async def close(self) -> None:
        await asyncio.gather(*self.stops.values(), return_exceptions=True)
        tasks = tuple(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.store.interrupt_pending()

    async def _run(self, run_id: UUID, session_id: UUID, run_input: RunInput, queued_at: float) -> None:
        status: TerminalStatus = 'completed'
        actions = RunActions()
        token = current_actions.set(actions)
        document_scope = DocumentContainerScope() if config.DOCUMENT_REUSE_PER_RUN else None
        document_token = current_document_scope.set(document_scope)
        timings = RunTimings() if config.DOCUMENT_TIMINGS else None
        timing_token = current_timings.set(timings)
        if timings is not None:
            timings.add('run_queue', perf_counter() - queued_at)
        artifacts = None
        skill_directory = None
        try:
            if not await self.store.is_running(run_id):
                return
            publish = partial(self.store.append_event, run_id)
            if run_input.remote_tools:
                actions.remote_tools = RunRemoteTools(run_input.remote_tools, self.store.approvals, run_id, publish)
            async with asyncio.timeout(self.timeout_seconds):
                if run_input.personal_skills:
                    skill_directory = TemporaryDirectory(prefix='cloudpivot-skills-')
                    skill_root = Path(skill_directory.name)
                    await actions.execute(lambda: asyncio.to_thread(materialize_skills, skill_root, run_input.personal_skills))
                    actions.personal_skills = skill_root
                agent = await self.select_agent(run_input.models)
                context = await self.store.completed_context(session_id)
                capture = RunArtifacts(run_id, session_id, publish, actions.screenshots)
                await capture.start()
                artifacts = capture
                actions.progress = RunProgress(publish)
                actions.capture_artifacts = artifacts.capture
                has_answer = False
                async with aclosing(agent.stream_answer(run_id, session_id, run_input.text, context)) as stream:
                    async for delta in stream:
                        await publish({'type': 'text_delta', 'text': delta})
                        has_answer |= bool(delta.strip())
                if not has_answer:
                    raise ValueError('The assistant returned no displayable text')
        except Exception as exc:
            logger.warning('Agent run %s failed (%s)', run_id, type(exc).__name__)
            status = 'failed'
        finally:
            settlement = asyncio.create_task(self._settle(run_id, actions, artifacts, skill_directory, document_scope))
            try:
                await asyncio.shield(settlement)
            except asyncio.CancelledError:
                await asyncio.gather(settlement, return_exceptions=True)
                raise
            except DocumentContainerError:
                status = 'failed'
            finally:
                if timings is not None:
                    timing_logger.info('Document run timings %s %s', run_id, json.dumps(timings.snapshot()))
                current_timings.reset(timing_token)
                current_document_scope.reset(document_token)
                current_actions.reset(token)
        try:
            await self.store.finish(run_id, status)
        except Exception as exc:
            logger.error('Could not persist run %s status %s (%s)', run_id, status, type(exc).__name__)

    async def _settle(
        self, run_id: UUID, actions: RunActions, artifacts: RunArtifacts | None,
        skill_directory: TemporaryDirectory | None, document_scope: DocumentContainerScope | None,
    ) -> None:
        try:
            await actions.drain()
            if artifacts is not None:
                await artifacts.capture()
        except Exception as exc:
            logger.warning('Could not capture artifacts for run %s (%s)', run_id, type(exc).__name__)
        finally:
            if skill_directory is not None:
                try:
                    await asyncio.to_thread(skill_directory.cleanup)
                except OSError as exc:
                    logger.warning('Could not clean up personal skills for run %s (%s)', run_id, type(exc).__name__)
            if document_scope is not None:
                await asyncio.to_thread(document_scope.close)
