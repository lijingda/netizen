"""Ordinary Binding admission, observation and stop on one instance-owned ACP process."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from pathlib import Path

from acp import RequestError, schema

from ...backends import AGY_STOP
from ...turn_activity import sanitize_activity_text
from ...schedules.deferred import DeferredRunHandoff
from ...bindings import BindingStore, BindingTaskFeedback, BindingTurnSettings, ThreadBinding
from ...domain import ActiveState, MentionContextMode, MessageContextAnchor
from ...model_settings import effort_label
from ...ordinary_sessions import PreparedPrompt, StopPreview
from ...progress_card_settings import ProgressCardSettings
from ..admission import OrdinaryAdmission, PendingInput, require_unchanged_revisions, revisions
from ..contracts import (
    CompactSubmission, CompactionFailed, CompactionOutcome, CompactionStateUnknown, ThreadCompacting, ThreadNotMaterialized,
    ActiveTurnSnapshot, ContextCursorCommit, InputRejected, RuntimeClosed, SteerRace, StopAcknowledger,
    StopDisposition, SubmissionAdmission, ThreadActivityChanged, ThreadStopping, TurnActivitySnapshot,
    ScheduledInitialStartConflict, ThreadRunningConfiguration, TurnObservationUnavailable, TurnProgressSnapshot,
)
from ...session_views import Availability, BackgroundWork, ContextUsageField, ModelStatusFields, SessionField
from ..execution_host import HostedExecutions
from ..turn_start import StartedTurn, StartFailure, TurnStartAttempt, acknowledge_stop
from .delivery import AgyDelivery, AgyReplyChannel
from .catalog import exact_workspace_row
from .execution import SessionStream
from .lifecycle import AgyLifecycle
from .process import AgyUnavailable, login_required
from .models import ModelField, NativeModelOptions, apply_opening_settings, require_opening_settings
from .session_resources import AgySessionResources
from .sessions import AgySessions


COMMAND_LIST_TIMEOUT = 2.0


class AgyOrdinarySessions(AgySessions):
    def __init__(
        self, bindings: BindingStore, *, defaults: Callable[[], ProgressCardSettings],
        resources: AgySessionResources, blocked_by_lifecycle: Callable[[str], bool] = lambda _: False,
        login_cwd: Path | None = None,
    ) -> None:
        self._delivery = AgyDelivery()
        self.run_handoff = DeferredRunHandoff(bindings)
        admission = OrdinaryAdmission(bindings, self.close_admission, "agy", handoff=self.run_handoff)
        super().__init__(bindings, admission, HostedExecutions(admission, self._delivery.host_gone, handoff=self.run_handoff),
                         self._delivery, defaults, resources,
                         lambda bid: self.lifecycle.blocked(bid) or blocked_by_lifecycle(bid), login_cwd=login_cwd)
        self.lifecycle = AgyLifecycle(self)
        self._starting: dict[str, TurnStartAttempt] = {}
        self._feeds: set[asyncio.Task[None]] = set()

    def _idle_for_switch(self, binding_id: str) -> bool:
        return not self.lifecycle.has_pending_operations() and super()._idle_for_switch(binding_id)

    async def _exited(self, number: int) -> None:
        self.lifecycle.process_exited(number)
        await super()._exited(number)

    def attach_channel(self, channel: AgyReplyChannel) -> None:
        self._delivery.channel = channel
        self.requests = channel.blocking_requests

    def close_admission(self) -> None:
        self._accepting = False
        for stream in self.attached.values():
            stream.end_background()

    async def activate_exact(self, binding_id: str, *, context_anchor: MessageContextAnchor | None = None) -> ThreadBinding:
        async with self.lock(binding_id):
            self.lifecycle.require_open()
            self.lifecycle.guard(binding_id)
            binding = self._bindings.get(binding_id)
            if context_anchor is not None or binding.message_context_mode is not MentionContextMode.CURRENT_ONLY:
                raise InputRejected("当前会话不支持群聊消息补齐。")
            if binding.native_thread_id is not None:
                await self.attach_locked(binding_id, None, before_attach=lambda: self._require_available(binding_id))
            self.lifecycle.require_open()
            self._require_available(binding_id)
            try:
                return self._bindings.activate(scope_key=binding.scope_key, binding_id=binding_id)
            finally:
                self._admission.advance(binding_id)

    async def configure_context_exact(
        self, *, binding_id: str, expected_settings_revision: int, expected_context_revision: int,
        expected_feedback_revision: int, settings: BindingTurnSettings | None, task_feedback: BindingTaskFeedback,
        message_context_mode: MentionContextMode, context_anchor: MessageContextAnchor | None,
    ) -> ThreadBinding:
        async with self.lock(binding_id):
            self.lifecycle.require_open()
            self.lifecycle.guard(binding_id)
            if message_context_mode is not MentionContextMode.CURRENT_ONLY or context_anchor is not None:
                raise InputRejected("当前会话不支持补齐群聊消息。")
            if self.is_compacting(binding_id):
                raise ThreadCompacting("当前会话正在压缩上下文，完成前不能修改会话配置。")
            if self.active_turn(binding_id) is not None:
                raise ThreadRunningConfiguration("当前任务正在执行，请在完成后修改会话设置。")
            updated = self._bindings.set_configuration(binding_id=binding_id, expected_settings_revision=expected_settings_revision,
                expected_context_revision=expected_context_revision, expected_feedback_revision=expected_feedback_revision,
                settings=settings, task_feedback=task_feedback, message_context_mode=message_context_mode, context_anchor=None)
            if revisions(updated) != (expected_settings_revision, expected_context_revision, expected_feedback_revision):
                self._admission.advance(binding_id)
            return updated

    async def compact(self, *, binding: ThreadBinding, owner_id: str, origin: object) -> CompactSubmission:
        bid = binding.id

        def require_idle() -> None:
            self.lifecycle.require_open()
            self._require_available(bid)
            current = self._bindings.get(bid)
            if not current.active or current.native_thread_id != binding.native_thread_id:
                raise SteerRace("当前会话已变化，本次未执行压缩。")
            self._admission.require_scheduled_access(bid)
            if self.is_compacting(bid):
                raise ThreadCompacting("当前会话已经在压缩上下文。")
            if self.active_turn(bid) is not None:
                raise ThreadRunningConfiguration("当前 Turn 正在执行，不能压缩上下文；请等待完成或先发送 /stop。")
            if current.native_thread_id is None:
                raise ThreadNotMaterialized("当前会话尚未在 Antigravity 中创建；请先发送一条真实任务，再使用 /compact。")

        async with self.lock(bid):
            require_idle()
            stream = await self.attach_locked(bid, None, before_attach=require_idle)
            try:
                async with asyncio.timeout(COMMAND_LIST_TIMEOUT):
                    await stream.metadata.commands_reported.wait()
            except TimeoutError:
                raise InputRejected("agy 尚未报告可用命令，请稍后重试。") from None
            require_idle()
            if self.attached.get(stream.session_id) is not stream:
                raise InputRejected("执行进程已退出，本次未执行压缩。")
            if "compact" not in stream.metadata.commands:
                raise InputRejected("agy 当前不支持压缩，本次未执行。")
            receipt = asyncio.Event()
            self._compacting.add(bid)
            self._admission.advance(bid)
            task = asyncio.create_task(self._run_compaction(stream, owner_id, origin, receipt))
            self._feeds.add(task)
            task.add_done_callback(self._feeds.discard)
            return CompactSubmission(bid, stream.session_id, receipt.set)

    async def _run_compaction(self, stream: SessionStream, owner_id: str, origin: object, receipt: asyncio.Event) -> None:
        error: Exception | None = None
        status = None
        try:
            result = await stream.connection.client.prompt(session_id=stream.session_id,
                prompt=[schema.TextContentBlock(text="/compact")])
            if result.stop_reason == "end_turn":
                status = "completed"
            else:
                error = CompactionFailed(f"agy 以 {result.stop_reason} 结束。")
        except RequestError as rejected:
            if login_required(rejected):
                self.process.reject_login(stream.connection.generation)
            error = CompactionFailed(sanitize_activity_text(str(rejected)) or "agy 未接受压缩请求。")
        except (ConnectionError, EOFError):
            await self.process.wait_for_exit(stream.connection.generation)
            error = CompactionStateUnknown("执行进程已退出，压缩结果未知。")
        except Exception:
            error = CompactionStateUnknown("无法确认压缩结果。")
        self._compacting.remove(stream.binding_id)
        self._admission.advance(stream.binding_id)
        await receipt.wait()
        await self._delivery.channel.handle_compaction_completion(
            CompactionOutcome(stream.binding_id, stream.session_id, owner_id, origin, status=status, error=error))

    async def background_work(self, binding: ThreadBinding) -> BackgroundWork:
        if binding.native_thread_id is None:
            return BackgroundWork(0)
        stream = self.attached.get(binding.native_thread_id)
        return BackgroundWork(stream.background_work if stream is not None and stream.binding_id == binding.id else 0)

    def context_usage(self, binding: ThreadBinding, active_turn: bool) -> ContextUsageField:
        source = "agy usage_update"
        if binding.native_thread_id is None:
            return ContextUsageField(Availability.NOT_APPLICABLE, source, None)
        stream = self.attached.get(binding.native_thread_id)
        if stream is None or stream.binding_id != binding.id or stream.metadata.context_usage is None:
            return ContextUsageField(Availability.UNOBSERVED, source, None)
        usage = stream.metadata.context_usage
        return ContextUsageField(Availability.OBSERVED, source, usage.observed_at, usage)

    async def model_status(self, binding: ThreadBinding) -> ModelStatusFields:
        sampled_at = time.time()
        configured = binding.turn_settings
        if configured is not None:
            return ModelStatusFields(SessionField(Availability.OBSERVED, "Binding settings", configured.model_id, sampled_at),
                SessionField(Availability.OBSERVED, "Binding settings", effort_label(configured.effort_id), sampled_at),
                configuration=SessionField(Availability.OBSERVED, "Binding settings", "configured", sampled_at))
        stream = self._stream(binding.id)
        options = stream.model_options if stream and stream.session_id == binding.native_thread_id else NativeModelOptions()

        def status(field: ModelField | None) -> SessionField:
            if field is None:
                return SessionField(Availability.UNOBSERVED, "会话配置")
            value = dict(field.choices).get(field.current) or field.current
            return SessionField(Availability.OBSERVED, "会话配置", value, sampled_at)

        return ModelStatusFields(model=status(options.model), effort=status(options.effort))

    def turn_progress(self, binding_id: str) -> TurnProgressSnapshot | None:
        stream = self._stream(binding_id)
        if stream is None or (activity := stream.snapshot()) is None:
            return None
        return TurnProgressSnapshot(binding_id, stream.session_id, activity.turn_id, activity.steer_count,
            activity.plan_available, activity.plan_generated, activity.plan_may_be_stale, activity.steps)

    def _stream(self, binding_id: str) -> SessionStream | None:
        session_id = self._bindings.get(binding_id).native_thread_id
        stream = self.attached.get(session_id) if session_id is not None else None
        if stream is not None and stream.binding_id != binding_id:
            raise InputRejected("此会话已绑定到其他位置。")
        return stream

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

    def _capture(self, binding_id: str, *, initial_run_id: str | None = None) -> SubmissionAdmission:
        if not self._accepting:
            raise RuntimeClosed("服务正在停止，暂不接受新任务。")
        self._require_available(binding_id)
        binding = self._bindings.get(binding_id)
        if not binding.active:
            raise SteerRace("当前会话已切换，请重新发送。")
        if self.is_compacting(binding_id):
            raise ThreadCompacting("当前会话正在压缩上下文，完成前暂不接受新消息。")
        if binding.message_context_mode is MentionContextMode.CATCH_UP:
            raise InputRejected("当前会话不支持群聊消息补齐。")
        active = self.active_turn(binding_id)
        if active is not None and active.state is ActiveState.STOPPING:
            raise ThreadStopping("当前任务正在停止，请稍后重发。")
        if active is not None and active.state is ActiveState.OBSERVATION_UNAVAILABLE:
            raise TurnObservationUnavailable("暂时无法确认当前任务的状态。")
        turn_id = active.turn_id if active else None
        if initial_run_id is None:
            self._admission.require_scheduled_access(binding_id, joining_execution=turn_id)
        elif self._bindings.scheduled_initial_reservation(binding_id) != initial_run_id:
            raise ScheduledInitialStartConflict("定时任务的首次执行会话已变化。")
        return SubmissionAdmission(binding_id, self._admission.revision(binding_id),
                                   active.thread_id if active else None, turn_id, *revisions(binding))

    async def submit_initial(self, *, run_id: str, binding: ThreadBinding, cwd: Path, input: str, owner_id: str,
                             origin: object, skill_names: tuple[str, ...] = ()) -> PendingInput:
        self._bindings.require_scheduled_initial(run_id, binding.id)
        try:
            return await self.submit(binding=binding, cwd=cwd, input=PreparedPrompt(input), owner_id=owner_id, origin=origin,
                skill_names=skill_names, context_commit=None, admission=self._capture(binding.id, initial_run_id=run_id),
                initial_run_id=run_id)
        except BaseException:
            # Fail a pre-dispatch refusal while we still own the binding_ready reservation.
            self._admission.fail_initial(run_id, binding.id, begun=False, rejected=True)
            raise

    async def submit(
        self, *, binding: ThreadBinding, cwd: Path | None, input: PreparedPrompt, owner_id: str,
        origin: object, admission: SubmissionAdmission, context_commit: ContextCursorCommit | None,
        skill_names: tuple[str, ...], initial_run_id: str | None = None,
    ) -> PendingInput:
        if skill_names or context_commit is not None:
            raise InputRejected("当前会话不支持指定技能或补齐群聊消息。")
        bid = binding.id

        def revalidate(session_id: str | None) -> None:
            current = self._capture(bid, initial_run_id=initial_run_id)
            self._admission.require_version(bid, admission)
            require_unchanged_revisions(revisions(admission), revisions(current))
            self._admission.require_identity((admission.thread_id, admission.turn_id), (current.thread_id, current.turn_id))
            self._admission.require_identity(session_id, self._bindings.get(bid).native_thread_id,
                                             identity_race="会话身份已变化，请重新发送。")

        async with self.lock(bid):
            revalidate(binding.native_thread_id)
            if initial_run_id is not None:
                self._bindings.begin_scheduled_initial(initial_run_id, bid)
            active = self._host.current(bid)
            attempt = TurnStartAttempt() if active is None or active.origin is None else None
            if attempt is not None:
                self._starting[bid] = attempt
            handed_off = False
            attachment_admitted = False
            provisional: SessionStream | None = None

            def before_attach() -> None:
                nonlocal attachment_admitted
                revalidate(binding.native_thread_id)
                attachment_admitted = True

            try:
                settings = self._bindings.get(bid).turn_settings
                stream = await self.attach_locked(bid, Path(binding.working_cwd) if binding.working_cwd else cwd,
                                                  before_attach=before_attach, defer_new=True)
                if binding.native_thread_id is None:
                    provisional = stream

                def check_stream() -> None:
                    revalidate(binding.native_thread_id)
                    if (self.number != stream.connection.generation or
                            (provisional is None and self.attached.get(stream.session_id) is not stream)):
                        raise InputRejected("执行进程已退出，本条消息未发送。")

                if settings is not None and (stream.segment is None or stream.segment.execution.origin is None):
                    await apply_opening_settings(stream, settings, check_stream)

                def before_open() -> None:
                    # No yield up to the public SDK call. The SDK may wait on its send lock before writing the frame.
                    if settings is not None:
                        require_opening_settings(stream.model_options, settings)
                    if initial_run_id is not None:
                        run = self._bindings.schedules.get_run(initial_run_id)
                        if run.phase != "starting_turn" or run.barrier != "held":
                            raise ScheduledInitialStartConflict("定时任务的首次执行会话已变化。")
                    if provisional is not None:
                        self.attach_stream(provisional, new=True)

                ready: asyncio.Future[PendingInput] = asyncio.get_running_loop().create_future()

                def dispatched(write: PendingInput) -> None:
                    nonlocal handed_off
                    handed_off = True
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
                        check_stream()
                        await stream.prompt(input, owner_id, origin, dispatched, initial_run_id=initial_run_id,
                                            before_open=before_open)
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
            except BaseException as error:
                if initial_run_id is not None and not handed_off:
                    unknown = attachment_admitted and self.uncertain_attachment(bid)
                    self._admission.fail_initial(initial_run_id, bid, begun=True, rejected=not unknown)
                if isinstance(error, AgyUnavailable):
                    raise InputRejected(str(error)) from error
                raise
            finally:
                if attempt is not None:
                    self._starting.pop(bid)
                    if not attempt.resolved.is_set():
                        attempt.resolve(StartFailure.REJECTED)
                if (provisional is not None and not handed_off
                        and self.pending_metadata.get(provisional.session_id) is provisional.metadata):
                    await self.close_provisional(provisional.connection, provisional.session_id)

    def capture_turn_start(self, binding_id: str) -> TurnStartAttempt | None:
        return self._starting.get(binding_id)

    async def preview_stop(self, binding: ThreadBinding) -> StopPreview | None:
        if start := self.capture_turn_start(binding.id):
            return StopPreview("任务正在启动，启动后将停止任务、子任务和后台工作。", start)
        if self._stream(binding.id) is None:
            return None
        active = self.active_turn(binding.id)
        return StopPreview(AGY_STOP.acknowledgement,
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
            if self.is_compacting(binding_id):
                return StopDisposition.COMPACTING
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

    async def interrupt_all(self, *, deadline: float | None = None) -> None:
        async with asyncio.timeout_at(deadline):
            await asyncio.gather(*(stream.cancel_native_work() for stream in tuple(self.attached.values())))

    async def wait_idle(self, timeout: float) -> bool:
        try:
            async with asyncio.timeout(timeout):
                # A feed can schedule terminal delivery just before it exits.
                while tasks := [t for t in (*self._feeds, *self._delivery.tasks) if not t.done()]:
                    await asyncio.wait(tasks)
                return True
        except TimeoutError:
            return False

    async def cancel_tasks(self) -> None:
        await self.close()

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
