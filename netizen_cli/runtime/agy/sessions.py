"""Attach the exact persisted session to the sole execution stream in its process."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Literal, cast

from acp import Client, RequestError, schema

from ...bindings import BindingStore, BindingTaskFeedback, ThreadBinding
from ...blocking_requests import BlockingRequests, Decision
from ...mcp_callers import CallerIdentity, CallerUse
from ...ordinary_sessions import ExecutionHostGone
from ...progress_card_settings import ProgressCardSettings
from ..admission import OrdinaryAdmission
from ..contracts import InputRejected, InputResultUnknown
from ..execution_host import HostedExecutions
from .blocking import approval, form, form_answer, permission_answer
from .catalog import exact_workspace_row, session_directory
from .models import NativeModelOptions, model_options
from .session_resources import AgySessionResources, decode_caller
from .execution import SegmentDisplay, SessionMetadata, SessionStream
from .process import LOGIN_REQUIRED, AgyConnection, AgyProcess, login_required


class _Client:
    """Implement just the callbacks supported by this adapter's ACP declaration."""

    def __init__(self, sessions: AgySessions, number: int) -> None:
        self.sessions = sessions
        self.number = number

    def _stream(self, session_id: str) -> SessionStream | None:
        return self.sessions.attached.get(session_id) if self.number == self.sessions.number else None

    async def request_permission(
        self, session_id: str, tool_call: schema.ToolCallUpdate, options: list[schema.PermissionOption], **kwargs: object,
    ) -> schema.RequestPermissionResponse:
        stream = self._stream(session_id)
        decision = await stream.ask(approval(tool_call, options)) if stream else Decision("cancelled")
        return permission_answer(decision)

    async def create_elicitation(
        self, message: str, mode: schema.ElicitationMode, **kwargs: object,
    ) -> schema.CreateElicitationResponse:
        if not isinstance(mode, schema.ElicitationFormSessionMode):
            return form_answer(Decision("decline"))
        stream = self._stream(mode.session_id)
        decision = await stream.ask(form(message, mode)) if stream else Decision("cancelled")
        return form_answer(decision)

    async def session_update(self, session_id: str, update: object, **kwargs: object) -> None:
        if (session := self._stream(session_id)) and (self.sessions._accepting or session.segment is not None):
            session.update(update, compacting=self.sessions.is_compacting(session.binding_id))
        elif self.number == self.sessions.number and (metadata := self.sessions.pending_metadata.get(session_id)):
            metadata.update(update)


class _BindingLock(asyncio.Lock):
    """Count owners and waiters, including a woken waiter before it resumes."""

    def __init__(self, sessions: AgySessions) -> None:
        super().__init__()
        self._sessions = sessions
        self.entrants = 0

    async def acquire(self) -> Literal[True]:
        self.entrants += 1
        try:
            while self._sessions._switching is not None:
                await asyncio.shield(self._sessions._switching)
            return await super().acquire()
        except BaseException:
            self.entrants -= 1
            raise

    def release(self) -> None:
        super().release()
        self.entrants -= 1


class AgySessions:
    def __init__(
        self, bindings: BindingStore, admission: OrdinaryAdmission, host: HostedExecutions, display: SegmentDisplay,
        defaults: Callable[[], ProgressCardSettings],
        resources: AgySessionResources, blocked_by_lifecycle: Callable[[str], bool], *, login_cwd: Path | None,
        environment: dict[str, str] | None = None,
    ) -> None:
        self.resources = resources
        self._blocked = blocked_by_lifecycle
        self._accepting = True
        self._compacting: set[str] = set()
        self.requests: BlockingRequests | None = None
        self._bindings = bindings
        self._admission = admission
        self._host = host
        self._display = display
        self._defaults = defaults
        self.number: int | None = None
        self._generation: object | None = None
        self.attached: dict[str, SessionStream] = {}
        # A new, resumed or forked session can report metadata before stream publication.
        self.pending_metadata: dict[str, SessionMetadata] = {}
        self.unadopted: dict[str, tuple[Path, AgyConnection]] = {}
        self._locks: dict[str, _BindingLock] = {}
        self._switching: asyncio.Future[None] | None = None
        # An unknown new session may persist. An unknown attachment ends with its process.
        self._uncertain: dict[str, int | None] = {}
        # Client is the SDK's full protocol. Its public router supports partial clients,
        # returning method-not-found for omitted callbacks.
        self.process = AgyProcess(lambda n: cast(Client, _Client(self, n)), self._exited,
                                  login_cwd=login_cwd, environment=environment)
        self.directory = session_directory(self.process)

    def is_compacting(self, binding_id: str) -> bool:
        return binding_id in self._compacting

    def lock(self, binding_id: str) -> asyncio.Lock:
        return self._locks.setdefault(binding_id, _BindingLock(self))

    async def acquire_generation(self) -> AgyConnection:
        handle = await self.process.acquire()
        if self._generation is None:
            self._generation = self._host.start_generation()
            self.number = handle.generation
        return handle

    def uncertain_attachment(self, binding_id: str) -> bool:
        return binding_id in self._uncertain and self._uncertain[binding_id] in (None, self.number)

    def caller(self, meta: object, use: CallerUse) -> CallerIdentity:
        def current_execution(session_id: str) -> str | None:
            stream = self.attached.get(session_id)
            if stream is None or stream.segment is None:
                return None
            return stream.segment.execution.target.turn_id

        return decode_caller(meta, use, current_execution)

    def _idle_for_switch(self, binding_id: str) -> bool:
        return (not self._compacting and not self.unadopted
                and not any(lock.entrants for bid, lock in self._locks.items() if bid != binding_id)
                and all(stream.idle for stream in self.attached.values()))

    async def _switch(self, number: int) -> AgyConnection:
        # Stop, release and delete can write through a stream without acquiring a connection.
        self._switching = asyncio.get_running_loop().create_future()
        try:
            try:
                await self.process.retire(number)
            except asyncio.CancelledError:
                await self.process.wait_for_exit(number)
                raise
            return await self.acquire_generation()
        finally:
            self._switching.set_result(None)
            self._switching = None

    async def _exited(self, number: int) -> None:
        if self.number != number or self._generation is None:
            return
        generation, self._generation = self._generation, None
        self.number = None
        for session in self.attached.values():
            if session.segment is not None:
                session.segment.cancel_idle_check()
                if not session.segment.opening_accepted:
                    session.segment.opening_receipt.set()
            elif not session.idle:
                # The host advances open segments. Losing just the connection preserves admission.
                self._admission.advance(session.binding_id)
            session.process_exited()
        self.attached.clear()
        self.unadopted.clear()
        self.pending_metadata.clear()
        self._host.host_gone(ExecutionHostGone(generation))

    async def attach_locked(
        self, binding_id: str, chosen_cwd: Path | None, *, before_attach: Callable[[], None] | None = None,
        defer_new: bool = False,
    ) -> SessionStream:
        """Called under the Binding lock. A cold native ID must bring its own proven cwd."""
        binding = self._bindings.get(binding_id)
        # A catalog read can start a process before any session has joined its generation.
        number = self.process.generation_to_replace()
        if number is not None and self._idle_for_switch(binding_id):
            handle = await self._switch(number)
        else:
            handle = await self.acquire_generation()
        if self.uncertain_attachment(binding_id):
            raise InputResultUnknown("无法确认上一次创建或恢复会话的结果，请检查会话后重启服务。")
        session_id = binding.native_thread_id
        if session_id is not None and session_id in self.unadopted:
            raise InputRejected("分支会话正在交接，请稍后重试。")
        if session_id is not None and (attached := self.attached.get(session_id)):
            if attached.binding_id != binding_id:
                raise InputRejected("此会话已绑定到其他位置。")
            self._bindings.worktrees.require_cwd_not_deleting(attached.cwd)
            if binding.working_cwd != str(attached.cwd):
                self._bindings.sync_native_workspace(binding_id, expected_native_thread_id=session_id, working_cwd=str(attached.cwd))
            return attached
        cwd = chosen_cwd if session_id is None else Path((await exact_workspace_row(handle.client, session_id)).cwd)
        if cwd is None or not cwd.is_absolute():
            raise InputRejected("无法确认会话工作目录，本条消息未发送。")
        if self.number != handle.generation:
            raise InputRejected("执行进程已退出，本条消息未发送。")
        self._bindings.worktrees.require_cwd_not_deleting(cwd)
        if before_attach is not None:
            before_attach()
        params = self.resources.for_binding(self._bindings, binding_id)
        pending = None
        try:
            if session_id is None:
                created = await handle.client.new_session(cwd=str(cwd), **params)
                session_id, options = created.session_id, created.config_options
            else:
                pending = SessionMetadata()
                self.pending_metadata[session_id] = pending
                try:
                    resumed = await handle.client.resume_session(session_id=session_id, cwd=str(cwd), **params)
                finally:
                    # An exit can retire this generation while resume is outstanding.
                    if self.pending_metadata.get(session_id) is pending:
                        del self.pending_metadata[session_id]
                options = resumed.config_options
        except RequestError as error:
            if login_required(error):
                raise InputRejected(LOGIN_REQUIRED + "本条消息未发送。") from None
            raise InputRejected("agy 未接受创建或恢复会话的请求。") from None
        except (Exception, asyncio.CancelledError) as error:
            self._uncertain[binding_id] = handle.generation if binding.native_thread_id else None
            if isinstance(error, asyncio.CancelledError):
                raise
            raise InputResultUnknown("无法确认创建或恢复会话的结果，本条消息未发送。") from None
        try:
            stream = self.new_stream(binding, session_id, cwd, handle, model_options(options))
        except Exception:
            if binding.native_thread_id is None:
                await self.close_provisional(handle, session_id)
            raise
        self._uncertain.pop(binding_id, None)
        if pending is not None:
            if options is not None:
                # The response is newer than any preceding configuration notification.
                pending.model_options = stream.model_options
            stream.metadata = pending
        if binding.native_thread_id is None and defer_new:
            # Notifications can arrive while the first input is still being prepared.
            self.pending_metadata[session_id] = stream.metadata
            return stream
        self.attach_stream(stream, new=binding.native_thread_id is None)
        return stream

    def attach_stream(self, stream: SessionStream, *, new: bool) -> None:
        if new:
            self._bindings.worktrees.require_cwd_not_deleting(stream.cwd)
            self._admission.register_target(stream.binding_id, stream.session_id)
        self.attached[stream.session_id] = stream
        self.pending_metadata.pop(stream.session_id, None)
        self._bindings.sync_native_workspace(stream.binding_id, expected_native_thread_id=stream.session_id,
                                              working_cwd=str(stream.cwd))

    async def close_provisional(self, handle: AgyConnection, session_id: str) -> None:
        # No prompt was sent. This empty session cannot be found by the cold cwd lookup.
        if self.number == handle.generation:
            self.pending_metadata.pop(session_id, None)
        try:
            async with asyncio.timeout(5):
                await handle.client.close_session(session_id=session_id)
        except Exception:
            logging.getLogger(__name__).exception("could not confirm provisional session close")

    def new_stream(self, binding: ThreadBinding, session_id: str, cwd: Path, handle: AgyConnection,
                        options: NativeModelOptions) -> SessionStream:
        if self.number != handle.generation or self._generation is None:
            raise InputRejected("执行进程已退出，本条消息未发送。")

        def feedback() -> tuple[BindingTaskFeedback, int]:
            record = self._bindings.get(binding.id)
            return record.task_feedback.capture(self._defaults), record.feedback_revision

        return SessionStream(binding.id, session_id, cwd, handle, self.process, self._host,
                                self._generation, self._display, feedback, self._bindings.get_scope(binding.scope_key).scope,
                                self.requests, self._blocked, options, self._bindings.release_scheduled_initial_turn)
