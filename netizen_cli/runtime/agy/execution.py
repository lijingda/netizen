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
from ...domain import ActiveState
from ...ordinary_sessions import BackgroundActivity, OrdinaryConclusion
from ...prompt_inputs import PreparedPrompt
from ...turn_activity import sanitize_activity_text
from ..admission import PendingInput
from ..contracts import (
    ContextCursorCommit, InputRejected, InputRejectedWithResult, InputResultUnknown, ScheduledInitialStartConflict, StopDisposition, Submission,
    SubmitDisposition, ThreadStopping, TurnActivitySnapshot, TurnObservationUnavailable,
)
from ..execution_host import HostedExecution, HostedExecutions
from ..turn_start import StartedTurn
from .activity import ExecutionUpdate, SegmentActivity
from .process import AgyConnection, AgyProcess


class SegmentDisplay(Protocol):
    """Schedule delivery outside ACP dispatch. Only the opening input owns its destination."""

    def opened(self, segment: Segment) -> None: ...
    def superseded(self, event: TurnSuperseded) -> None: ...
    def completed(self, conclusion: OrdinaryConclusion, receipt_attempt: asyncio.Event) -> None: ...


@dataclass(slots=True)
class Segment:
    execution: HostedExecution
    owner_id: str
    activity: SegmentActivity
    feedback_revision: int
    state: ActiveState = ActiveState.RUNNING
    revision: int = 1
    steer_count: int = 0
    opening_receipt: asyncio.Event = field(default_factory=asyncio.Event)
    stop_receipts: set[asyncio.Event] = field(default_factory=set)
    opening_accepted: bool = False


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


class SessionStream:
    def __init__(
        self, binding_id: str, session_id: str, cwd: Path, connection: AgyConnection, process: AgyProcess,
        host: HostedExecutions, generation: object, display: SegmentDisplay,
        feedback: Callable[[], tuple[BindingTaskFeedback, int]],
    ) -> None:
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

    def _open(self, origin: object | None, owner_id: str) -> Segment:
        turn = self._process.execution_id(self.binding_id, self.connection.generation)
        target = StartedTurn(self.binding_id, self.session_id, turn)
        feedback, revision = self._feedback()
        execution = self._host.open(self._generation, target, origin=origin)
        self.segment = Segment(execution, owner_id, SegmentActivity(feedback, background=origin is None), revision)
        return self.segment

    def update(self, event: object) -> None:
        if isinstance(event, ExecutionUpdate):
            opening = self.segment is None
            segment = self.segment or self._open(None, "")
            segment.activity.update(event)
            segment.revision += 1
            if opening:
                self._display.opened(segment)

    def snapshot(self) -> TurnActivitySnapshot | None:
        segment = self.segment
        if segment is None or not self._host.owns(segment.execution):
            return None
        target = segment.execution.target
        window = segment.activity.snapshot_window()
        settings = segment.activity.feedback.progress_card_settings
        assert settings is not None
        snapshot = BackgroundActivity if segment.execution.origin is None else TurnActivitySnapshot
        return snapshot(target.binding_id, target.thread_id, target.turn_id, segment.revision, segment.state,
                        segment.steer_count, window.plan_available, window.plan_generated, window.plan_may_be_stale,
                        window.steps, window.commentary, window.operations(settings), progress_card_settings=settings,
                        physical_turn_id=target.turn_id, process_items=window.process_items)

    async def prompt(
        self, input: PreparedPrompt, owner_id: str, origin: object, dispatched: Callable[[PendingInput], None], *,
        cursor: ContextCursorCommit | None = None, initial_run_id: str | None = None,
    ) -> None:
        blocks = _blocks(input)
        segment = self.segment
        if segment is not None and segment.state is ActiveState.STOPPING:
            raise ThreadStopping("当前任务正在停止，请稍后重发。")
        if segment is not None and segment.state is ActiveState.OBSERVATION_UNAVAILABLE:
            raise TurnObservationUnavailable("暂时无法确认当前任务的状态。")
        if initial_run_id is not None and segment is not None and segment.execution.origin is not None:
            raise ScheduledInitialStartConflict("本次定时任务需要单独开始。")
        if segment is not None and segment.execution.origin is None:
            old = segment.execution.target
            self._host.finish(segment.execution)
            self._display.superseded(TurnSuperseded(PresentationKey(old.binding_id, old.thread_id, old.turn_id)))
            segment = self.segment = None
        opening = segment is None
        if segment is None:
            segment = self._open(origin, owner_id)
        execution = segment.execution
        try:
            write = self._host.input(execution, cursor=cursor, initial_run_id=initial_run_id)
        except Exception:
            if opening:
                self._host.finish(execution)
                self.segment = None
            raise
        if opening:
            self._display.opened(segment)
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
            status, suffix = "failed", None
            if opening:
                segment.opening_receipt.set()
        except (Exception, asyncio.CancelledError) as error:
            if self._host.owns(execution):
                segment.state = ActiveState.OBSERVATION_UNAVAILABLE
                segment.revision += 1
                self._host.resolve(execution, write, InputResultUnknown("连接中断，无法确认这条消息的处理结果。"))
                if opening:
                    segment.opening_receipt.set()
            if isinstance(error, asyncio.CancelledError):
                raise
            return
        else:
            detail = None
            status = "interrupted" if reply.stop_reason == "cancelled" else "completed"
            suffix = _SUFFIX.get(reply.stop_reason)
            turn = execution.target
            proof = Submission(SubmitDisposition.STARTED if opening else SubmitDisposition.STEERED,
                               self.binding_id, self.session_id, turn.turn_id,
                               segment.opening_receipt.set if opening else None,
                               segment.activity.feedback, segment.feedback_revision, activity_on_dispatch=opening)
            if opening:
                segment.opening_accepted = True
            if not opening:
                segment.steer_count += 1
                segment.revision += 1
        if not self._host.resolve(execution, write, proof):
            return
        if execution.writes or segment.state is ActiveState.OBSERVATION_UNAVAILABLE:
            return
        answer = segment.activity.answer
        if suffix:
            answer = f"{answer}\n\n{suffix}" if answer else suffix
        segment.activity.window.close()
        conclusion = OrdinaryConclusion(self.binding_id, self.session_id, execution.target.turn_id,
                                        segment.owner_id, execution.origin, status, answer, error_detail=detail,
                                        task_feedback=segment.activity.feedback, feedback_revision=segment.feedback_revision,
                                        activity=self.snapshot(), cwd=self.cwd,
                                        terminal_notice=(f"任务未完成：{detail}" if detail else
                                                         "任务已中断。" if status == "interrupted" else None))
        self._host.finish(execution)
        self.segment = None
        self._display.completed(conclusion, segment.opening_receipt)

    async def stop(self, cancel_requests: Callable[[HostedExecution], None]) -> StopDisposition:
        segment = self.segment
        if segment is None:
            # An attached prompt-idle session may still have silent background work.
            await self.connection.client.cancel(session_id=self.session_id)
            return StopDisposition.SENT_UNCONFIRMED
        if segment.state is ActiveState.STOPPING:
            return StopDisposition.STOPPING
        if segment.state is ActiveState.OBSERVATION_UNAVAILABLE:
            raise TurnObservationUnavailable("连接中断，无法确认当前任务的状态。")
        input_owned = segment.execution.origin is not None
        if input_owned:
            segment.state = ActiveState.STOPPING
            segment.revision += 1
        cancel_requests(segment.execution)
        await self.connection.client.cancel(session_id=self.session_id)
        return StopDisposition.REQUESTED if input_owned else StopDisposition.SENT_UNCONFIRMED

