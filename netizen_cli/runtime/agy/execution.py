"""One serial reducer for the typed prompt replies and updates of an attached session."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from acp import RequestError, schema

from ...bindings import BindingTaskFeedback
from ...channel.reply_events import PresentationKey, TurnSuperseded
from ...blocking_requests import Approval, BlockingRequests, Decision, RequestForm, RequestTarget
from ...domain import ActiveState, FeishuScope, ScheduledBindingOrigin
from ...ordinary_sessions import BackgroundActivity, OrdinaryConclusion
from ...prompt_inputs import PreparedPrompt
from ...turn_activity import sanitize_activity_text
from ..admission import PendingInput
from ..contracts import (
    ContextCursorCommit, ContextWindowUsage, InputRejected, InputRejectedWithResult, InputResultUnknown, InputResultUnknownWithResult,
    ScheduledInitialStartConflict, StopDisposition, Submission,
    SubmitDisposition, ThreadStopping, TurnActivitySnapshot, TurnObservationUnavailable,
)
from ..execution_host import HostedExecution, HostedExecutions
from ..turn_start import StartedTurn
from .activity import ExecutionUpdate, SegmentActivity
from .models import NativeModelOptions, model_options
from .process import AgyConnection, AgyProcess


BACKGROUND_IDLE_GRACE_SECONDS = 3.0


class SegmentDisplay(Protocol):
    """Schedule delivery outside ACP dispatch. Only the opening input owns its destination."""

    def opened(self, segment: Segment) -> None: ...
    def superseded(self, event: TurnSuperseded) -> None: ...
    def background_idle(self, turn: StartedTurn, activity: TurnActivitySnapshot, answer: str | None, *, cwd: Path) -> None: ...
    def completed(self, conclusion: OrdinaryConclusion, receipt_attempt: asyncio.Event) -> None: ...
    def unobserved(self, segment: Segment) -> None: ...
    def opening_rejected(self, segment: Segment) -> None: ...


@dataclass(slots=True)
class Segment:
    execution: HostedExecution
    owner_id: str
    activity: SegmentActivity
    feedback_revision: int
    state: ActiveState = ActiveState.RUNNING
    revision: int = 1
    steer_count: int = 0
    inputs: list[PendingInput] = field(default_factory=list)
    opening_receipt: asyncio.Event = field(default_factory=asyncio.Event)
    stop_receipts: set[asyncio.Event] = field(default_factory=set)
    scheduled_opening: bool = False
    opening_accepted: bool = False
    connection_lost: bool = False
    idle_check: asyncio.TimerHandle | None = None

    def count_steer(self) -> None:
        self.steer_count += 1
        self.revision += 1

    def cancel_idle_check(self) -> None:
        if self.idle_check is not None:
            self.idle_check.cancel()
            self.idle_check = None

    def snapshot(self) -> TurnActivitySnapshot:
        target = self.execution.target
        window = self.activity.snapshot_window()
        settings = self.activity.feedback.progress_card_settings
        assert settings is not None
        snapshot = BackgroundActivity if self.execution.origin is None else TurnActivitySnapshot
        return snapshot(target.binding_id, target.thread_id, target.turn_id, self.revision, self.state,
                        self.steer_count, window.plan_available, window.plan_generated, window.plan_may_be_stale,
                        window.steps, window.commentary, window.operations(settings), progress_card_settings=settings,
                        physical_turn_id=target.turn_id, process_items=window.process_items)


def _blocks(input: PreparedPrompt) -> list[schema.TextContentBlock | schema.ImageContentBlock]:
    blocks: list[schema.TextContentBlock | schema.ImageContentBlock] = []
    for image in input.images:
        header, comma, data = image.data_url.partition(",")
        if not comma or not header.startswith("data:image/") or not header.endswith(";base64") or not data:
            raise InputRejected("图片格式无法读取。")
        blocks.extend((schema.TextContentBlock(text=image.label),
                       schema.ImageContentBlock(data=data, mime_type=header[5:-7])))
    blocks.append(schema.TextContentBlock(text=input.text))
    return blocks


_SUFFIX = {"max_tokens": "已达到输出长度上限。", "max_turn_requests": "已达到本次请求次数上限。",
           "refusal": "agy 拒绝继续执行。"}


def _background_note(count: int) -> str:
    return f"> 后台还有 {count} 项工作在运行。"


@dataclass(slots=True)
class SessionMetadata:
    commands: frozenset[str] = frozenset()
    commands_reported: asyncio.Event = field(default_factory=asyncio.Event)
    context_usage: ContextWindowUsage | None = None
    model_options: NativeModelOptions | None = None

    def update(self, event: object) -> None:
        if isinstance(event, schema.AvailableCommandsUpdate):
            self.commands = frozenset(command.name for command in event.available_commands)
            self.commands_reported.set()
        elif isinstance(event, schema.ConfigOptionUpdate):
            self.model_options = model_options(event.config_options)
        elif isinstance(event, schema.UsageUpdate) and type(event.used) is int and event.used >= 0:
            window = event.size if type(event.size) is int and event.size > 0 else None
            self.context_usage = ContextWindowUsage(event.used, window)


class SessionStream:
    def __init__(
        self, binding_id: str, session_id: str, cwd: Path, connection: AgyConnection, process: AgyProcess,
        host: HostedExecutions, generation: object, display: SegmentDisplay,
        feedback: Callable[[], tuple[BindingTaskFeedback, int]], scope: FeishuScope,
        requests: BlockingRequests | None, blocked_by_lifecycle: Callable[[str], bool], options: NativeModelOptions,
        release_opening: Callable[[str, str], None],
    ) -> None:
        self._scope = scope
        self._blocked = blocked_by_lifecycle
        self._requests = requests
        self._request_lifetime: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._release_opening = release_opening
        self.metadata = SessionMetadata()
        self._initial_options = options
        self.binding_id = binding_id
        self.session_id = session_id
        self.cwd = cwd
        self.connection = connection
        self._process = process
        self._host = host
        self._generation = generation
        self._display = display
        self._feedback = feedback
        self.segment: Segment | None = None
        self._cancelling: Segment | None = None
        self._background_tools: set[str] = set()

    @property
    def model_options(self) -> NativeModelOptions:
        return self.metadata.model_options or self._initial_options

    @model_options.setter
    def model_options(self, options: NativeModelOptions) -> None:
        self.metadata.model_options = options

    @property
    def background_work(self) -> int:
        return len(self._background_tools)

    @property
    def has_pending_request(self) -> bool:
        return self._requests is not None and self._requests.has_pending(self._request_lifetime)

    @property
    def idle(self) -> bool:
        return self.segment is None and not self.background_work and not self.has_pending_request

    def _open(self, origin: object | None, owner_id: str) -> Segment:
        turn = self._process.execution_id(self.binding_id, self.connection.generation)
        target = StartedTurn(self.binding_id, self.session_id, turn)
        feedback, revision = self._feedback()
        execution = self._host.open(self._generation, target, origin=origin)
        self.segment = Segment(execution, owner_id, SegmentActivity(feedback, background=origin is None), revision)
        return self.segment

    def update(self, event: object, *, compacting: bool = False) -> None:
        self.metadata.update(event)
        # Tool completion can outlive its segment, even during compaction.
        if isinstance(event, (schema.ToolCallStart, schema.ToolCallProgress)) and event.status in ("completed", "failed"):
            self._background_tools.discard(event.tool_call_id)
        if isinstance(event, schema.UsageUpdate):
            segment = self.segment
            if (segment is not None and segment.execution.origin is None and segment is not self._cancelling
                    and segment.idle_check is None and not segment.activity.running_tools
                    and not self.has_pending_request):
                segment.idle_check = asyncio.get_running_loop().call_later(
                    BACKGROUND_IDLE_GRACE_SECONDS, self._end_background_display, segment, True)
        elif isinstance(event, ExecutionUpdate) and not compacting:
            opening = self.segment is None
            segment = self.segment or self._open(None, "")
            segment.cancel_idle_check()
            segment.activity.update(event)
            segment.revision += 1
            if opening:
                self._display.opened(segment)

    def snapshot(self) -> TurnActivitySnapshot | None:
        segment = self.segment
        if segment is None or not self._host.owns(segment.execution):
            return None
        return segment.snapshot()

    def _end_background_display(self, segment: Segment, idle: bool = False) -> None:
        segment.cancel_idle_check()
        if not self._host.finish(segment.execution):
            return  # The captured segment was already retired, e.g. by process exit during cancel.
        self.segment = None
        target = segment.execution.target
        segment.activity.close(answer_as_result=idle)
        if idle:
            activity = segment.activity.background_result_activity(segment.snapshot())
            answer = segment.activity.answer
            if answer and self._background_tools:
                answer += "\n\n" + _background_note(self.background_work)
            self._display.background_idle(target, activity, answer, cwd=self.cwd)
        else:
            key = PresentationKey(target.binding_id, target.thread_id, target.turn_id)
            self._display.superseded(TurnSuperseded(key, segment.snapshot()))

    def end_background(self) -> None:
        if self.segment is not None and self.segment.execution.origin is None:
            self._end_background_display(self.segment)

    async def prompt(
        self, input: PreparedPrompt, owner_id: str, origin: object, dispatched: Callable[[PendingInput], None], *,
        cursor: ContextCursorCommit | None = None, initial_run_id: str | None = None,
        before_open: Callable[[], None] | None = None,
    ) -> None:
        blocks = _blocks(input)
        segment = self.segment
        if segment is not None and segment.state is ActiveState.STOPPING:
            raise ThreadStopping("当前任务正在停止，请稍后重发。")
        if segment is not None and segment.state is ActiveState.OBSERVATION_UNAVAILABLE:
            raise TurnObservationUnavailable("暂时无法确认当前任务的状态。")
        if initial_run_id is not None and segment is not None and segment.execution.origin is not None:
            raise ScheduledInitialStartConflict("本次定时任务需要单独开始。")
        if before_open is not None and (segment is None or segment.execution.origin is None):
            before_open()
        if segment is not None and segment.execution.origin is None:
            self._end_background_display(segment)
            segment = None
        opening = segment is None
        if segment is None:
            segment = self._open(origin, owner_id)
        execution = segment.execution
        try:
            write = self._host.input(execution, cursor=cursor, initial_run_id=initial_run_id,
                scheduled_run_id=origin.run_id if isinstance(origin, ScheduledBindingOrigin) else None)
        except Exception:
            if opening:
                self._host.finish(execution)
                self.segment = None
            raise
        if opening:
            segment.scheduled_opening = initial_run_id is not None
            self._display.opened(segment)
        position = len(segment.inputs)
        segment.inputs.append(write)
        dispatched(write)
        # Do not await a separate prompt task. The continuation below and the synchronous
        # update callback reduce their own typed frames before yielding to the next frame.
        try:
            reply = await self.connection.client.prompt(session_id=self.session_id, prompt=[*blocks])
        except RequestError as error:
            detail: str | None = sanitize_activity_text(str(error)) or "agy 未接受这条消息。"
            rejection = (InputRejectedWithResult if opening and execution.writes == {write}
                         and segment.state is not ActiveState.OBSERVATION_UNAVAILABLE else InputRejected)
            proof: Submission | InputRejected | InputResultUnknown = rejection(detail)
            status, stop_reason = "failed", None
            if opening:
                segment.opening_receipt.set()
        except (Exception, asyncio.CancelledError) as error:
            if self._host.owns(execution):
                if isinstance(error, (ConnectionError, EOFError)):
                    segment.state = ActiveState.OBSERVATION_UNAVAILABLE
                    segment.revision += 1
                    # A lost transport retains occupancy until confirmed process exit.
                    segment.connection_lost = True
                end_owns_notice = opening and (segment.connection_lost or execution.writes == {write})
                unknown = InputResultUnknownWithResult if end_owns_notice else InputResultUnknown
                notice = "连接中断，无法确认这条消息的处理结果。" if segment.connection_lost else "无法确认这条消息的处理结果。"
                try:
                    self._host.resolve(execution, write, unknown(notice))
                finally:
                    if opening:
                        segment.opening_receipt.set()
                    self._finish_unobserved(segment)
            if isinstance(error, asyncio.CancelledError):
                raise
            return
        else:
            if not self._host.owns(execution):
                return
            detail = None
            stop_reason = reply.stop_reason
            status = "interrupted" if stop_reason == "cancelled" else "completed"
            turn = execution.target
            proof = Submission(SubmitDisposition.STARTED if opening else SubmitDisposition.STEERED,
                               self.binding_id, self.session_id, turn.turn_id,
                               segment.opening_receipt.set if opening else None,
                               segment.activity.feedback, segment.feedback_revision, activity_on_dispatch=opening)
            if opening:
                segment.opening_accepted = True
            elif not write.received:
                segment.count_steer()
            if stop_reason == "end_turn" and position + 1 < len(segment.inputs):
                following = segment.inputs[position + 1]
                if following in execution.writes and following.mark_received():
                    segment.count_steer()
        if not self._host.owns(execution):
            return
        try:
            self._host.resolve(execution, write, proof)
        finally:
            if not execution.writes and not segment.connection_lost:
                self._complete(segment, status, stop_reason, detail)
        if isinstance(proof, InputRejected):
            if opening and execution.writes:
                self._display.opening_rejected(segment)
            if self._requests is not None:
                await self._requests.repost(self._request_lifetime, origin)

    def _finish_unobserved(self, segment: Segment) -> None:
        if segment.execution.writes or segment.connection_lost:
            return
        self._host.discard(segment.execution, "无法确认这条消息的处理结果。")
        self.segment = None
        self._display.unobserved(segment)

    def _complete(self, segment: Segment, status: str, stop_reason: str | None, detail: str | None) -> None:
        execution = segment.execution
        suffix = _SUFFIX.get(stop_reason) if stop_reason else None
        note = None
        if status == "completed" and segment.state is not ActiveState.STOPPING:
            if stop_reason == "end_turn":
                self._background_tools.update(segment.activity.running_tools)
            if self._background_tools:
                note = _background_note(self.background_work)
        answer = "\n\n".join(part for part in (segment.activity.answer, suffix, note) if part) or None
        segment.activity.close(answer_as_result=status == "completed")
        conclusion = OrdinaryConclusion(self.binding_id, self.session_id, execution.target.turn_id,
                                        segment.owner_id, execution.origin, status, answer, error_detail=detail,
                                        task_feedback=segment.activity.feedback, feedback_revision=segment.feedback_revision,
                                        activity=self.snapshot(), cwd=self.cwd,
                                        terminal_notice="任务已中断。" if status == "interrupted" else None)
        self._host.finish(execution)
        self.segment = None
        try:
            if segment.scheduled_opening:
                self._release_opening(self.binding_id, execution.target.turn_id)
        finally:
            self._display.completed(conclusion, segment.opening_receipt)

    async def ask(self, request: Approval | RequestForm | None) -> Decision:
        segment = self.segment
        if (self._requests is None or segment is None or segment.state is not ActiveState.RUNNING
                or self._blocked(self.binding_id) or not self._host.owns(segment.execution)):
            return Decision("cancelled")
        if segment is self._cancelling:
            return Decision("cancelled")
        segment.cancel_idle_check()
        target = RequestTarget(self._scope, segment.execution.target, self._generation, self._request_lifetime)
        return await self._requests.ask(target, request, origin=segment.execution.origin,
                                        owner_id=segment.owner_id or None)

    def process_exited(self) -> None:
        self._request_lifetime.cancel()

    async def cancel_native_work(self) -> None:
        """Settle pending human requests and cancel this session for stop, release or deletion."""
        self._background_tools.clear()
        if self._requests is not None:
            self._requests.cancel(self._request_lifetime)
        await self.connection.client.cancel(session_id=self.session_id)

    async def stop(self) -> StopDisposition:
        segment = self.segment
        if segment is None:
            # An attached prompt-idle session may still have silent background work.
            await self.cancel_native_work()
            return StopDisposition.SENT_UNCONFIRMED
        if segment.state is ActiveState.STOPPING:
            return StopDisposition.STOPPING
        if segment.state is ActiveState.OBSERVATION_UNAVAILABLE:
            raise TurnObservationUnavailable("连接中断，无法确认当前任务的状态。")
        if segment.execution.origin is not None:
            segment.state = ActiveState.STOPPING
            segment.revision += 1
            await self.cancel_native_work()
            return StopDisposition.REQUESTED
        self._cancelling = segment
        segment.cancel_idle_check()
        try:
            await self.cancel_native_work()
        finally:
            self._cancelling = None
        self._end_background_display(segment)
        return StopDisposition.SENT_UNCONFIRMED

