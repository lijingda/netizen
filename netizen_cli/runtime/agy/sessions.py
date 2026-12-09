"""Attach the exact persisted session to the sole execution stream in its process."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

from acp import Client, RequestError, schema
from acp.client import ClientSideConnection

from ...bindings import BindingStore, BindingTaskFeedback
from ...blocking_requests import BlockingRequests, Decision
from ...mcp_callers import CallerIdentity, CallerUse
from ...ordinary_sessions import ExecutionHostGone
from ...progress_card_settings import ProgressCardSettings
from ..admission import OrdinaryAdmission
from ..contracts import InputRejected, InputResultUnknown
from ..execution_host import HostedExecutions
from .blocking import approval, form, form_answer, permission_answer
from .models import model_options
from .session_resources import AgySessionResources, decode_caller
from .execution import SegmentDisplay, SessionStream
from .process import AgyProcess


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
        if session := self._stream(session_id):
            session.update(update)


class AgySessions:
    def __init__(
        self, bindings: BindingStore, admission: OrdinaryAdmission, host: HostedExecutions, display: SegmentDisplay,
        defaults: Callable[[], ProgressCardSettings], prove_cwd: Callable[[ClientSideConnection, str], Awaitable[Path]],
        resources: AgySessionResources, blocked_by_lifecycle: Callable[[str], bool],
    ) -> None:
        self.resources = resources
        self._blocked = blocked_by_lifecycle
        self.requests: BlockingRequests | None = None
        self._bindings = bindings
        self._admission = admission
        self._host = host
        self._display = display
        self._defaults = defaults
        self._prove_cwd = prove_cwd
        self.number: int | None = None
        self._generation: object | None = None
        self.attached: dict[str, SessionStream] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # An unknown new session may persist. An unknown attachment ends with its process.
        self._uncertain: dict[str, int | None] = {}
        # Client is the SDK's full protocol. Its public router supports partial clients,
        # returning method-not-found for omitted callbacks.
        self.process = AgyProcess(lambda n: cast(Client, _Client(self, n)), self._exited)

    def lock(self, binding_id: str) -> asyncio.Lock:
        return self._locks.setdefault(binding_id, asyncio.Lock())

    def caller(self, meta: object, use: CallerUse) -> CallerIdentity:
        def current_execution(session_id: str) -> str | None:
            stream = self.attached.get(session_id)
            if stream is None or stream.segment is None:
                return None
            return stream.segment.execution.target.turn_id

        return decode_caller(meta, use, current_execution)

    async def _exited(self, number: int) -> None:
        if self.number != number or self._generation is None:
            return
        generation, self._generation = self._generation, None
        self.number = None
        for session in self.attached.values():
            if session.segment is None:
                self._admission.advance(session.binding_id)
            elif not session.segment.opening_accepted:
                session.segment.opening_receipt.set()
        self.attached.clear()
        await self._host.host_gone(ExecutionHostGone(generation))

    async def attach_locked(
        self, binding_id: str, chosen_cwd: Path | None, *, before_attach: Callable[[], None] | None = None,
    ) -> SessionStream:
        """Called under the Binding lock. A cold native ID must bring its own proven cwd."""
        binding = self._bindings.get(binding_id)
        handle = await self.process.acquire()
        if binding_id in self._uncertain and self._uncertain[binding_id] in (None, handle.generation):
            raise InputResultUnknown("无法确认上一次创建或恢复会话的结果，请检查会话后重启服务。")
        if self._generation is None:
            self._generation = self._host.start_generation()
            self.number = handle.generation
        session_id = binding.native_thread_id
        if session_id is not None and (attached := self.attached.get(session_id)):
            if attached.binding_id != binding_id:
                raise InputRejected("此会话已绑定到其他位置。")
            return attached
        cwd = chosen_cwd if session_id is None else await self._prove_cwd(handle.client, session_id)
        if cwd is None or not cwd.is_absolute():
            raise InputRejected("无法确认会话工作目录，本条消息未发送。")
        if self.number != handle.generation:
            raise InputRejected("执行进程已退出，本条消息未发送。")
        if before_attach is not None:
            before_attach()
        params = self.resources.for_binding(self._bindings, binding_id)
        try:
            if session_id is None:
                created = await handle.client.new_session(cwd=str(cwd), **params)
                session_id, options = created.session_id, created.config_options
            else:
                resumed = await handle.client.resume_session(session_id=session_id, cwd=str(cwd), **params)
                options = resumed.config_options
        except RequestError:
            raise InputRejected("agy 未接受创建或恢复会话的请求。") from None
        except (Exception, asyncio.CancelledError) as error:
            self._uncertain[binding_id] = handle.generation if binding.native_thread_id else None
            if isinstance(error, asyncio.CancelledError):
                raise
            raise InputResultUnknown("无法确认创建或恢复会话的结果，本条消息未发送。") from None
        if binding.native_thread_id is None:
            self._admission.register_target(binding_id, session_id)
        self._uncertain.pop(binding_id, None)
        if self.number != handle.generation or self._generation is None:
            raise InputRejected("执行进程已退出，本条消息未发送。")

        def feedback() -> tuple[BindingTaskFeedback, int]:
            record = self._bindings.get(binding_id)
            return record.task_feedback.capture(self._defaults), record.feedback_revision

        session = SessionStream(binding_id, session_id, cwd, handle, self.process, self._host,
                                self._generation, self._display, feedback, self._bindings.get_scope(binding.scope_key).scope,
                                self.requests, self._blocked, model_options(options))
        self.attached[session_id] = session
        return session
