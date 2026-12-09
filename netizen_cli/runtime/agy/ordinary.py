"""Ordinary Binding admission, observation and stop on one instance-owned ACP process."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from ...bindings import BindingStore, ThreadBinding
from ...domain import ActiveState, MentionContextMode
from ...ordinary_sessions import PreparedPrompt, StopPreview
from ...progress_card_settings import ProgressCardSettings
from ..admission import OrdinaryAdmission, PendingInput, require_unchanged_revisions, revisions
from ..contracts import (
    ActiveTurnSnapshot, ContextCursorCommit, InputRejected, RuntimeClosed, SteerRace, StopAcknowledger,
    StopDisposition, SubmissionAdmission, ThreadActivityChanged, ThreadStopping, TurnActivitySnapshot,
    TurnObservationUnavailable,
)
from ...session_models import ModelWriteRejected, SessionModelChanged, SessionModelOptions
from ..execution_host import HostedExecutions
from ..turn_start import StartedTurn, StartFailure, TurnStartAttempt, acknowledge_stop
from .delivery import AgyDelivery
from .catalog import exact_workspace_row
from .execution import SessionStream
from .lifecycle import AgyLifecycle
from .process import AgyUnavailable
from .models import AgyModelWriter
from .session_resources import AgySessionResources
from .sessions import AgySessions

if TYPE_CHECKING:
    from ...channel.reply_adapters import NativeReplyChannel


class AgyOrdinarySessions(AgySessions):
    def __init__(
        self, bindings: BindingStore, *, defaults: Callable[[], ProgressCardSettings],
        resources: AgySessionResources, blocked_by_lifecycle: Callable[[str], bool] = lambda _: False,
    ) -> None:
        self._delivery = AgyDelivery()
        admission = OrdinaryAdmission(bindings, self.close_admission, "agy")
        super().__init__(bindings, admission, HostedExecutions(admission, self._delivery.host_gone),
                         self._delivery, defaults, resources,
                         lambda bid: self.lifecycle.blocked(bid) or blocked_by_lifecycle(bid))
        self._accepting = True
        self.lifecycle = AgyLifecycle(self)
        self._starting: dict[str, TurnStartAttempt] = {}
        self._feeds: set[asyncio.Task[None]] = set()

    def attach_channel(self, channel: NativeReplyChannel) -> None:
        self._delivery.channel = channel
        self.requests = channel.blocking_requests

    def close_admission(self) -> None:
        self._accepting = False

    def _stream(self, binding_id: str) -> SessionStream | None:
        session_id = self._bindings.get(binding_id).native_thread_id
        stream = self.attached.get(session_id) if session_id is not None else None
        if stream is not None and stream.binding_id != binding_id:
            raise InputRejected("此会话已绑定到其他位置。")
        return stream

    def options(self, binding: ThreadBinding) -> SessionModelOptions:
        stream = self._stream(binding.id)
        if stream is None or stream.session_id != binding.native_thread_id:
            return SessionModelOptions()
        return stream.model_options

    @asynccontextmanager
    async def edit(self, binding: ThreadBinding) -> AsyncIterator[AgyModelWriter]:
        async with self.lock(binding.id):
            stream = self._stream(binding.id)
            if stream is None or stream.session_id != binding.native_thread_id:
                raise SessionModelChanged("会话未连接，无法修改模型配置。")

            def require_current() -> None:
                if (not self._accepting or self._blocked(binding.id) or self._stream(binding.id) is not stream
                        or stream.segment is not None and stream.segment.state is not ActiveState.RUNNING):
                    raise ModelWriteRejected()
                self._bindings.worktrees.require_binding_not_deleting(binding.id)

            yield AgyModelWriter(stream, require_current)

    async def resolve_binding_cwd(self, binding_id: str, *, default_cwd: Path) -> Path:
        binding = self._bindings.get(binding_id)
        if binding.native_thread_id is None:
            return Path(binding.working_cwd) if binding.working_cwd is not None else default_cwd
        if stream := self._stream(binding_id):
            return stream.cwd
        client = (await self.process.acquire()).client
        row = await exact_workspace_row(client, binding.native_thread_id)
        if self._bindings.get(binding_id).native_thread_id != binding.native_thread_id:
            raise SteerRace("无法确认当前会话的工作目录。")
        return Path(row.cwd)

    def active_turn(self, binding_id: str) -> ActiveTurnSnapshot | None:
        stream = self._stream(binding_id)
        if stream is None or (segment := stream.segment) is None:
            return None
        return ActiveTurnSnapshot(binding_id, stream.session_id, segment.execution.target.turn_id,
                                  segment.owner_id, segment.state)

    def turn_activity(self, binding_id: str, *, thread_id: str, turn_id: str) -> TurnActivitySnapshot | None:
        stream = self._stream(binding_id)
        if (stream is None or stream.session_id != thread_id or stream.segment is None
                or stream.segment.execution.target.turn_id != turn_id):
            return None
        return stream.snapshot()

    def reply_blocked_by_lifecycle(self, binding_id: str) -> bool:
        return self._blocked(binding_id)

    def _require_available(self, binding_id: str) -> None:
        if self._blocked(binding_id):
            raise InputRejected("会话状态正在变更，请稍后重试。")
        self._bindings.worktrees.require_binding_not_deleting(binding_id)

    async def capture_submission_admission(self, binding_id: str) -> SubmissionAdmission:
        return self._capture(binding_id)

    def _capture(self, binding_id: str) -> SubmissionAdmission:
        if not self._accepting:
            raise RuntimeClosed("服务正在停止，暂不接受新任务。")
        self._require_available(binding_id)
        binding = self._bindings.get(binding_id)
        if not binding.active:
            raise SteerRace("当前会话已切换，请重新发送。")
        if binding.message_context_mode is MentionContextMode.CATCH_UP:
            raise InputRejected("当前会话不支持群聊消息补齐。")
        active = self.active_turn(binding_id)
        if active is not None and active.state is ActiveState.STOPPING:
            raise ThreadStopping("当前任务正在停止，请稍后重发。")
        if active is not None and active.state is ActiveState.OBSERVATION_UNAVAILABLE:
            raise TurnObservationUnavailable("暂时无法确认当前任务的状态。")
        turn_id = active.turn_id if active else None
        self._admission.require_scheduled_access(binding_id, joining_execution=turn_id)
        return SubmissionAdmission(binding_id, self._admission.revision(binding_id),
                                   active.thread_id if active else None, turn_id, *revisions(binding))

    async def submit(
        self, *, binding: ThreadBinding, cwd: Path | None, input: PreparedPrompt, owner_id: str,
        origin: object, admission: SubmissionAdmission, context_commit: ContextCursorCommit | None,
        skill_names: tuple[str, ...],
    ) -> PendingInput:
        if skill_names or context_commit is not None:
            raise InputRejected("当前会话不支持指定技能或补齐群聊消息。")
        bid = binding.id

        def revalidate(session_id: str | None) -> None:
            current = self._capture(bid)
            self._admission.require_version(bid, admission)
            require_unchanged_revisions(revisions(admission), revisions(current))
            self._admission.require_identity((admission.thread_id, admission.turn_id), (current.thread_id, current.turn_id))
            self._admission.require_identity(session_id, self._bindings.get(bid).native_thread_id,
                                             identity_race="会话身份已变化，请重新发送。")

        async with self.lock(bid):
            revalidate(binding.native_thread_id)
            active = self._host.current(bid)
            attempt = TurnStartAttempt() if active is None or active.origin is None else None
            if attempt is not None:
                self._starting[bid] = attempt
            try:
                stream = await self.attach_locked(bid, Path(binding.working_cwd) if binding.working_cwd else cwd,
                                                  before_attach=lambda: revalidate(binding.native_thread_id))
                ready: asyncio.Future[PendingInput] = asyncio.get_running_loop().create_future()

                def dispatched(write: PendingInput) -> None:
                    segment = stream.segment
                    assert segment is not None
                    if attempt is not None:
                        attempt.attach_acknowledgements(segment.stop_receipts)
                        attempt.resolve(segment.execution.target)
                    self._admission.advance(bid)
                    ready.set_result(write)

                async def feed() -> None:
                    # The Binding lock remains with submit until the typed write is handed off.
                    # Cancelling its caller must never discard an in-flight native response.
                    if ready.cancelled():
                        return
                    try:
                        revalidate(stream.session_id)
                        if self.attached.get(stream.session_id) is not stream:
                            raise InputRejected("执行进程已退出，本条消息未发送。")
                        await stream.prompt(input, owner_id, origin, dispatched)
                    except Exception as error:
                        if not ready.done():
                            ready.set_exception(error)
                        else:
                            logging.getLogger(__name__).exception("agy prompt observer failed")

                task = asyncio.create_task(feed())
                self._feeds.add(task)
                task.add_done_callback(self._feeds.discard)
                try:
                    return await ready
                except asyncio.CancelledError:
                    if ready.done() and not ready.cancelled() and ready.exception() is None:
                        ready.result().abandon()
                    raise
            except AgyUnavailable as error:
                raise InputRejected(str(error)) from error
            finally:
                if attempt is not None:
                    self._starting.pop(bid)
                    if not attempt.resolved.is_set():
                        attempt.resolve(StartFailure.REJECTED)

    def capture_turn_start(self, binding_id: str) -> TurnStartAttempt | None:
        return self._starting.get(binding_id)

    async def preview_stop(self, binding: ThreadBinding) -> StopPreview | None:
        if start := self.capture_turn_start(binding.id):
            return StopPreview("任务正在启动，启动后将停止任务、子任务和后台工作。", start)
        if self._stream(binding.id) is None:
            return None
        active = self.active_turn(binding.id)
        return StopPreview("正在停止当前任务、子任务和后台工作。",
                           precondition=(self._admission.revision(binding.id), active.turn_id if active else None))

    async def stop_exact(
        self, binding_id: str, *, acknowledge: StopAcknowledger | None = None,
        expected_activity_revision: int | None = None, expected_turn_id: str | None = None,
        start: StartedTurn | None = None,
    ) -> StopDisposition:
        if start is not None and (start.binding_id != binding_id or expected_activity_revision is not None):
            raise ValueError("stop needs one exact target")
        if expected_turn_id is not None and expected_activity_revision is None:
            raise ValueError("displayed target needs its revision")
        async with self.lock(binding_id):
            self._require_available(binding_id)
            stream = self._stream(binding_id)
            segment = stream.segment if stream else None
            target = segment.execution.target if segment else None
            if expected_activity_revision is not None:
                self._admission.stop_target_matches(binding_id, captured=expected_turn_id,
                    current=target.turn_id if target else None, revision=expected_activity_revision)
            if start is not None and not self._admission.stop_target_matches(binding_id, captured=start, current=target):
                return StopDisposition.NOT_RUNNING
            self._admission.advance(binding_id)
            if stream is None:
                return StopDisposition.NOT_RUNNING
            if segment is None or segment.execution.origin is None or acknowledge is None:
                return await stream.stop()
            receipt = asyncio.Event()
            segment.stop_receipts.add(receipt)
            try:
                result = await stream.stop()
                await acknowledge_stop(acknowledge, logging.getLogger(__name__), turn_id=segment.execution.target.turn_id)
                return result
            finally:
                receipt.set()
                segment.stop_receipts.discard(receipt)

    async def recheck_turn_exact(
        self, binding_id: str, *, expected_activity_revision: int, expected_turn_id: str,
    ) -> ActiveTurnSnapshot:
        self._require_available(binding_id)
        active = self.active_turn(binding_id)
        self._admission.stop_target_matches(binding_id, captured=expected_turn_id,
            current=active.turn_id if active else None, revision=expected_activity_revision)
        if active is None or active.state is not ActiveState.OBSERVATION_UNAVAILABLE:
            raise ThreadActivityChanged("任务状态已变化，请刷新。")
        # ACP cannot reread this execution. Only a reply or confirmed exit changes its state.
        return active

    async def close(self, *, deadline: float | None = None) -> None:
        self.close_admission()
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + 5
        await self.process.close(deadline=deadline)
        # Confirmed exit settled every owned write. Old prompt tasks can now be withdrawn.
        tasks = {*self._feeds, *self.lifecycle.owners}
        for task in tasks:
            task.cancel()
        async with asyncio.timeout_at(deadline):
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._delivery.drain()
