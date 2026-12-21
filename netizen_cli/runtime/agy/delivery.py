"""Hand segment observations to the one Channel presenter outside ACP dispatch."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from functools import partial
from pathlib import Path
from typing import Protocol

from ...bindings import BindingTaskFeedback
from ...blocking_requests import BlockingRequests
from ...channel.reply_events import Activity, PresentationKey, TurnSuperseded
from ...ordinary_sessions import OrdinaryConclusion, OrdinaryEvent
from ..contracts import CompactionOutcome, ThreadActivityDiscardedOutcome, TurnActivitySnapshot
from ..turn_start import StartedTurn
from .execution import Segment


class AgyReplyChannel(Protocol):
    blocking_requests: BlockingRequests | None

    async def open_background_turn(self, turn: StartedTurn, feedback: BindingTaskFeedback) -> bool: ...
    async def open_dispatched_turn(self, key: PresentationKey, origin: object, feedback: BindingTaskFeedback) -> None: ...
    async def handle_turn_superseded(self, event: TurnSuperseded) -> None: ...
    async def finish_background_turn(
        self, turn: StartedTurn, activity: Activity, answer: str | None, *, card_reply: bool, cwd: Path | None = None,
    ) -> None: ...
    async def handle_ordinary_completion(self, outcome: OrdinaryEvent) -> None: ...
    async def stop_dispatched_reaction(self, turn_id: str) -> None: ...
    async def host_execution_unknown(
        self, turn: StartedTurn, origin: object | None, activity: Activity | None = None, *, reason: str = ...,
    ) -> None: ...
    async def handle_discarded_activity(self, outcome: ThreadActivityDiscardedOutcome) -> None: ...
    async def handle_compaction_completion(self, outcome: CompactionOutcome) -> None: ...


class AgyDelivery:
    def __init__(self) -> None:
        self.channel: AgyReplyChannel
        self._opening: dict[PresentationKey, tuple[Segment, asyncio.Task[None]]] = {}
        self._superseding: dict[str, asyncio.Task[None]] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def tasks(self) -> tuple[asyncio.Task[None], ...]:
        return tuple(self._tasks)

    def _schedule(self, operation: Coroutine[object, object, None]) -> asyncio.Task[None]:
        def settled(task: asyncio.Task[None]) -> None:
            self._tasks.discard(task)
            if not task.cancelled() and (error := task.exception()) is not None:
                logging.getLogger(__name__).error("could not present agy execution", exc_info=error)

        task = asyncio.create_task(operation)
        self._tasks.add(task)
        task.add_done_callback(settled)
        return task

    def opened(self, segment: Segment) -> None:
        target, origin = segment.execution.target, segment.execution.origin
        key = PresentationKey(target.binding_id, target.thread_id, target.turn_id)
        superseding = self._superseding.pop(target.binding_id, None)

        async def open_activity() -> None:
            if superseding is not None:
                # Cancelling this opener cannot cancel the preceding card's final write.
                await asyncio.shield(asyncio.gather(superseding, return_exceptions=True))
            feedback = segment.activity.feedback
            if origin is None:
                await self.channel.open_background_turn(target, feedback)
            else:
                await self.channel.open_dispatched_turn(key, origin, feedback)

        self._opening[key] = segment, self._schedule(open_activity())

    def superseded(self, event: TurnSuperseded) -> None:
        self._retire_background(event.key, partial(self.channel.handle_turn_superseded, event))

    def background_idle(self, turn: StartedTurn, activity: TurnActivitySnapshot, answer: str | None, *, cwd: Path) -> None:
        key = PresentationKey(turn.binding_id, turn.thread_id, turn.turn_id)
        segment, _ = self._opening[key]
        self._retire_background(key, partial(self.channel.finish_background_turn, turn, activity, answer, cwd=cwd,
                                             card_reply=segment.activity.feedback.progress_card_enabled))

    def _retire_background(self, key: PresentationKey, finish: Callable[[], Coroutine[object, object, None]]) -> None:
        _, opening = self._opening.pop(key)

        async def retire() -> None:
            try:
                await finish()
            finally:
                # The binding destination read can still be ahead of presenter registration.
                opening.cancel()
                await asyncio.gather(opening, return_exceptions=True)
                if self._superseding.get(key.owner_id) is asyncio.current_task():
                    del self._superseding[key.owner_id]

        self._superseding[key.owner_id] = self._schedule(retire())

    def completed(self, conclusion: OrdinaryConclusion, receipt_attempt: asyncio.Event) -> None:
        key = PresentationKey(conclusion.binding_id, conclusion.thread_id, conclusion.turn_id)
        segment, opening = self._opening.pop(key)

        async def end() -> None:
            await asyncio.gather(opening, return_exceptions=True)
            await receipt_attempt.wait()
            for receipt in tuple(segment.stop_receipts):
                await receipt.wait()
            await self.channel.handle_ordinary_completion(conclusion)

        self._schedule(end())

    def host_gone(self, target: StartedTurn, origin: object | None) -> None:
        self._end_unknown(target, origin, "执行进程已退出")

    def unobserved(self, segment: Segment) -> None:
        self._end_unknown(segment.execution.target, segment.execution.origin, "无法读取执行结果")

    def opening_rejected(self, segment: Segment) -> None:
        target = segment.execution.target
        _, opening = self._opening[PresentationKey(target.binding_id, target.thread_id, target.turn_id)]

        async def stop_reaction() -> None:
            await asyncio.gather(opening, return_exceptions=True)
            await self.channel.stop_dispatched_reaction(target.turn_id)

        self._schedule(stop_reaction())

    def _end_unknown(self, target: StartedTurn, origin: object | None, reason: str) -> None:
        key = PresentationKey(target.binding_id, target.thread_id, target.turn_id)
        segment, opening = self._opening.pop(key)

        async def end_unknown() -> None:
            segment.activity.close(answer_as_result=False)
            activity = segment.snapshot()
            if origin is not None:
                await asyncio.gather(opening, return_exceptions=True)
                await segment.opening_receipt.wait()
            await self.channel.host_execution_unknown(target, origin, activity, reason=reason)
            if origin is None:
                opening.cancel()
                await asyncio.gather(opening, return_exceptions=True)

        self._schedule(end_unknown())

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)

    def discarded(self, target: StartedTurn) -> asyncio.Task[None]:
        key = PresentationKey(target.binding_id, target.thread_id, target.turn_id)
        segment, opening = self._opening.pop(key)

        async def retire() -> None:
            opening.cancel()
            await asyncio.gather(opening, return_exceptions=True)
            if segment.opening_accepted:
                await segment.opening_receipt.wait()
            await self.channel.handle_discarded_activity(
                ThreadActivityDiscardedOutcome(target.binding_id, target.thread_id, target.turn_id))

        return self._schedule(retire())
