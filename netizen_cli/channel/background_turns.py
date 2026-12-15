"""Binding-scoped Activity and exact display cleanup for an exited execution host."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial
import logging
from pathlib import Path

from lark_channel import FeishuChannelErrorCode, OutboundCard, SendOpts, SendResult

from ..backends import OperationId
from ..bindings import BindingTaskFeedback
from ..cards.reply import background_activity_card, feishu_answer_text, unknown_result_card
from ..domain import FeishuScope
from ..ordinary_sessions import BackgroundActivity, TerminalStatus
from ..runtime.turn_start import StartedTurn
from .constants import FEISHU_AT_TAG_START
from .messages import _send_result_error_code
from .presentation import CompletionPresentationChannel
from .reply_presenter import _TurnProgressCardSession
from .reply_events import Activity, ActivityChanged, PresentationKey, ReplyTarget, TurnOpened, TurnSuperseded
from .topics import validate_topic_message


@dataclass(frozen=True, slots=True)
class BindingDestination:
    scope: FeishuScope
    anchor: str | None


class _BackgroundMessageRejected(Exception):
    """The SDK proved that the message was not delivered."""


class _BackgroundCardSession(_TurnProgressCardSession):
    """Finish just this background card when its initial POST is still in flight."""

    shutdown_reason = "done"
    shutdown_notice = None
    shutdown_card = staticmethod(partial(background_activity_card, title="后台活动已停止更新", terminal_status="interrupted"))

    _publication: asyncio.Task[str | None] | None = None

    @staticmethod
    def running_card(snapshot: Activity) -> OutboundCard:
        return background_activity_card(snapshot)

    async def publish(self, event: TurnOpened, timeout: float) -> str | None:
        caller = asyncio.current_task()
        publish = super().publish

        async def post() -> str | None:
            # A revoked opener can still be queued before this task's first step.
            if self.stopped.is_set() or (caller is not None and caller.cancelling()):
                return None
            return await publish(event, timeout)

        self._publication = asyncio.create_task(post())
        return await asyncio.shield(self._publication)

    async def finish(self, timeout: float) -> str | None:
        await self.stop()
        if self.message_id is None and self._publication is not None:
            done, _ = await asyncio.wait((self._publication,), timeout=timeout)
            if done and not self._publication.cancelled():
                self.message_id = self._publication.result()
        return self.message_id


class HostedTurnChannel(CompletionPresentationChannel):
    async def _binding_destination(self, turn: StartedTurn) -> BindingDestination | None:
        binding = self._bindings.get(turn.binding_id)
        scope = self._bindings.get_scope(binding.scope_key).scope
        if binding.native_thread_id != turn.thread_id or scope.app_id != self._app_id:
            return None
        anchor = None
        if scope.topic_id:
            if self._message_history is None:
                return None
            anchor = (await self._message_history.resolve_topic_reply_anchor(scope)).message_id
        return BindingDestination(scope, anchor)

    async def _send_to_binding(self, dest: BindingDestination, content: OutboundCard | str) -> SendResult:
        result = await self._channel.send(dest.scope.chat_id, content, SendOpts(
            receive_id_type="chat_id", reply_to=dest.anchor, reply_in_thread=dest.scope.topic_id is not None,
            reply_target_gone="fail",
        ))
        if not result.success:
            error = result.error
            code = _send_result_error_code(result)
            if (error is not None and error.code in {
                FeishuChannelErrorCode.FORMAT_ERROR, FeishuChannelErrorCode.PERMISSION_DENIED,
                FeishuChannelErrorCode.TARGET_REVOKED, FeishuChannelErrorCode.RATE_LIMITED,
            }) or (code is not None and code > 0 and (error is None or not error.retryable)):
                raise _BackgroundMessageRejected(f"Feishu rejected the message (code={code})")
        sent = validate_topic_message(result, dest.scope.chat_id)
        if (sent.thread_id != dest.scope.topic_id or sent.parent_id != dest.anchor
                or (dest.scope.topic_id is None and not sent.is_main_line)):
            raise ValueError("activity destination was not confirmed")
        return result

    async def open_background_turn(self, turn: StartedTurn, feedback: BindingTaskFeedback) -> bool:
        operation = OperationId.REPLY_CARD if feedback.progress_card_enabled else OperationId.PROGRESS
        if not feedback.process_enabled or not self._policy.allows(operation):
            return False
        try:
            dest = await self._binding_destination(turn)
        except Exception:
            logging.getLogger(__name__).exception("could not resolve background Activity destination")
            return False
        if dest is None:
            return False
        key = PresentationKey(turn.binding_id, turn.thread_id, turn.turn_id)
        target = ReplyTarget(key, dest)

        def observe() -> ActivityChanged | None:
            snapshot = self._ordinary.turn_activity(turn.binding_id, thread_id=turn.thread_id, turn_id=turn.turn_id)
            return ActivityChanged(target, snapshot, ()) if isinstance(snapshot, BackgroundActivity) else None

        def blocked() -> bool:
            return self._ordinary.reply_blocked_by_lifecycle(turn.binding_id)

        if blocked():
            return False
        event = TurnOpened(target, feedback, observe, blocked, partial(self._send_to_binding, dest), None)
        return await self._progress_cards.open(event, session_type=_BackgroundCardSession)

    async def handle_turn_superseded(self, event: TurnSuperseded) -> None:
        await self._finish_background_activity(event.key, event.activity, "后台活动已停止更新", terminal_status="interrupted")

    async def _finish_background_activity(
        self, key: PresentationKey, activity: Activity | None, title: str, *, terminal_status: TerminalStatus,
        final_response: str | None = None,
    ) -> bool | None:
        had_card = self._progress_cards.has_card(key)
        self._progress_cards.process_result(key, "done", activity)
        render = partial(background_activity_card, title=title, terminal_status=terminal_status, final_response=final_response)
        attempt = await self._progress_cards.finish(key=key, activity=activity, render=render)
        if attempt is None:
            return False if had_card else None
        return attempt.updated

    async def finish_background_turn(self, turn: StartedTurn, activity: Activity, answer: str | None, *,
                                     card_reply: bool, cwd: Path | None = None) -> None:
        key = PresentationKey(turn.binding_id, turn.thread_id, turn.turn_id)
        content = feishu_answer_text(answer) if answer else None
        if content:
            if "![" in content:
                content = await self._prepare_result_images(content, cwd=cwd)
            content = FEISHU_AT_TAG_START.sub("‹", content)
        updated = await self._finish_background_activity(
            key, activity, "后台活动已完成", terminal_status="completed", final_response=content)
        if content and not updated and (dest := await self._binding_destination(turn)) is not None:
            if updated is None and card_reply and self._policy.allows(OperationId.REPLY_CARD):
                try:
                    card = background_activity_card(None, title="后台活动已完成", final_response=content)
                except Exception:
                    logging.getLogger(__name__).exception("could not render background result card")
                else:
                    try:
                        await self._send_to_binding(dest, card)
                        return
                    except Exception as error:
                        logging.getLogger(__name__).exception("failed to deliver background result card")
                        if not isinstance(error, _BackgroundMessageRejected):
                            return
            await self._send_to_binding(dest, content)

    async def host_execution_unknown(self, turn: StartedTurn, origin: object | None, activity: Activity | None = None,
                                     *, reason: str = "执行进程已退出") -> None:
        key = PresentationKey(turn.binding_id, turn.thread_id, turn.turn_id)
        if self._progress_cards.closed:
            # The shutdown display already owns the unknown notice for open turns.
            return
        self._progress_cards.process_result(key, "timeout", activity)
        self._reply_suppression.discard(turn.thread_id, turn.turn_id)
        if origin is not None:
            await self._reactions.stop(turn.turn_id)
        render = partial(unknown_result_card, reason=reason)
        receipt = await self._progress_cards.finish(key=key, activity=activity, render=render)
        if origin is not None and (receipt is None or not receipt.updated):
            await self._reply_to_origin(origin, f"{reason}，本次执行的结果未知。")
