"""Map accepted Codex starts and existing native observations to presentation events."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from lark_channel import OutboundCard, OutboundPost, SendResult

from ...bindings import BindingTaskFeedback
from ...ordinary_sessions import OrdinarySessionPort
from .replies import codex_result, goal_conclusion
from ...channel.modules import ChannelModules, required
from ...channel.reply_events import (
    Activity,
    ActivityChanged,
    PresentationKey,
    ReplyTarget,
    TurnOpened,
)


class CodexReplyEvents:
    def __init__(self, modules: ChannelModules, ordinary: OrdinarySessionPort) -> None:
        self.modules = modules
        self.ordinary = ordinary

    def opened(
        self,
        key: PresentationKey,
        origin: object,
        feedback: BindingTaskFeedback,
        *,
        reply: Callable[[OutboundCard], Awaitable[SendResult]] | None,
        reply_partial: Callable[[OutboundPost], Awaitable[SendResult]],
        validate_reply: Callable[[SendResult], Awaitable[bool]] | None = None,
        goal: bool = False,
        allow_partials: bool = True,
        root_message_id: str | None = None,
    ) -> TurnOpened:
        target = ReplyTarget(key, origin)
        owner, thread, turn = key.index

        def read() -> Activity | None:
            if key.side:
                return required(self.modules.sides).side_turn_activity(
                    owner, thread_id=thread, turn_id=turn, refresh_plan=False
                )
            if goal:
                return required(self.modules.goals).goal_reply_activity(owner, thread_id=thread, logical_turn_id=turn)
            return self.ordinary.turn_activity(owner, thread_id=thread, turn_id=turn)

        def observe() -> ActivityChanged | None:
            snapshot = read()
            if snapshot is not None and not allow_partials:
                return ActivityChanged(target, snapshot, ())
            return ActivityChanged.from_snapshot(target, snapshot, presentation_id=turn if goal else None)

        def blocked_by_lifecycle() -> bool:
            if key.side:
                return False
            return self.ordinary.reply_blocked_by_lifecycle(owner)

        return TurnOpened(
            target, feedback, observe, blocked_by_lifecycle,
            reply, reply_partial, validate_reply, reuse_existing=goal,
            process_root_id=root_message_id,
        )

    # Compatibility for callers constructing a Codex result directly.
    result = staticmethod(codex_result)
    goal_conclusion = staticmethod(goal_conclusion)
