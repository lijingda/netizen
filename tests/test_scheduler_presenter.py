from __future__ import annotations

import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from lark_channel import OutboundCard, OutboundPost, SendResult

from netizen_cli.channel.reply_events import PresentationKey, ReplyTarget
from tests.support.reply_events import open_card, terminal_answers
from netizen_cli.cards import turn_progress_card
from netizen_cli.channel.reply_presenter import _ReplyCardPresenter
from netizen_cli.partial_answers import PartialAnswer
from netizen_cli.runtime.codex_ordinary import CodexOrdinarySessions
from netizen_cli.runtime.contracts import ActiveState, TurnActivitySnapshot


class ScheduledReplyPresenterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("netizen_cli.channel.reply_presenter._TERMINAL_CARD_RETRY_SECONDS", 0.01))
        self.identity = {
            "binding_id": "binding-scheduled",
            "thread_id": "native-scheduled",
            "turn_id": "initial-turn",
        }
        self.activity = TurnActivitySnapshot(
            **self.identity,
            revision=1,
            state=ActiveState.RUNNING,
            steer_count=0,
            plan_available=True,
            plan_generated=False,
            plan_may_be_stale=False,
            steps=(),
        )
        self.result = SendResult(success=True, message_id="om_progress")
        self.channel = SimpleNamespace(
            reply=AsyncMock(return_value=self.result),
            update_card=AsyncMock(return_value=SendResult(success=True)),
        )
        self.runtime = SimpleNamespace(
            turn_activity=Mock(return_value=self.activity),
            lifecycle_state=Mock(return_value=None),
        )
        self.ordinary = CodexOrdinarySessions(self.runtime)
        self.presenter = _ReplyCardPresenter(self.channel, poll_seconds=60)
        self.addAsyncCleanup(self.presenter.close)
        self.origin = object()

    async def start(self, **kwargs):
        return await open_card(self.presenter, self.runtime,
            **self.identity,
            origin=self.origin,
            **kwargs,
        )

    async def finish(self, **kwargs):
        render = kwargs.pop("render", lambda snapshot: turn_progress_card(
            snapshot=snapshot,
            final_response="Finished scheduled work",
            terminal_status="completed",
            collapsed=True,
        ))
        return await self.presenter.finish(key=PresentationKey(*self.identity.values()), activity=self.activity, render=render, **kwargs)

    async def test_default_route_and_terminal_update_remain_ordinary(self):
        self.assertTrue(await self.start())
        self.channel.reply.assert_awaited_once()
        origin, card = self.channel.reply.await_args.args
        self.assertIs(origin, self.origin)
        self.assertIsInstance(card, OutboundCard)
        attempt = await self.finish()
        self.assertIsNotNone(attempt)
        self.assertTrue(attempt.updated)
        self.assertEqual(attempt.message_id, "om_progress")
        self.assertIs(attempt.result, self.channel.update_card.return_value)
        self.channel.update_card.assert_awaited_once()
        self.assertEqual(self.channel.update_card.await_args.args[0], "om_progress")

    async def test_custom_reply_is_validated_before_terminal_uses_its_exact_id(self):
        events = []
        routed_result = SendResult(success=True, message_id="om_topic_progress")

        async def reply(card):
            self.assertIsInstance(card, OutboundCard)
            events.append("reply")
            return routed_result

        async def validate(result):
            self.assertIs(result, routed_result)
            events.append("validate")
            return True

        self.assertTrue(await self.start(reply=reply, validate_reply=validate))
        self.assertEqual(events, ["reply", "validate"])
        self.channel.reply.assert_not_awaited()
        attempt = await self.finish()
        self.assertIsNotNone(attempt)
        self.assertTrue(attempt.updated)
        self.assertEqual(attempt.message_id, "om_topic_progress")
        self.assertIs(attempt.result, self.channel.update_card.return_value)
        self.channel.update_card.assert_awaited_once()
        self.assertEqual(
            self.channel.update_card.await_args.args[0], "om_topic_progress"
        )

    async def test_failed_initial_validation_keeps_only_validated_no_card_partial_delivery(self):
        for error in (None, RuntimeError("topic confirmation unavailable")):
            with self.subTest(error=error):
                partial = PartialAnswer(thread_id=self.identity["thread_id"],
                    turn_id=self.identity["turn_id"], item_id="partial-one", text="scheduled partial")
                self.runtime.turn_activity.return_value = replace(self.activity, partial_answers=(partial,))
                self.presenter._poll_seconds = 0.001
                partial_result = SendResult(success=True, message_id="om_partial")
                reply_partial = AsyncMock(return_value=partial_result)
                partial_checked = asyncio.Event()

                async def check(result):
                    if result is partial_result:
                        partial_checked.set()
                    if error is not None:
                        raise error
                    return False

                validate = AsyncMock(side_effect=check)
                with self.assertLogs("netizen_cli.channel.reply_presenter", "ERROR"):
                    self.assertTrue(await self.start(validate_reply=validate, reply_partial=reply_partial))
                    await asyncio.wait_for(partial_checked.wait(), 1)
                    session = self.presenter._sessions[PresentationKey(*self.identity.values())]
                    self.assertIsNone(session.message_id)
                    self.assertIsNotNone(session.task)
                    delivery = await self.presenter.prepare_partial_answers(
                    target=ReplyTarget(PresentationKey(self.identity['binding_id'], self.identity['thread_id'], self.identity['turn_id']), self.origin),
                    reply=reply_partial)
                self.assertEqual([call.args[0] for call in validate.await_args_list],
                    [self.result, partial_result])
                reply_partial.assert_awaited_once_with(OutboundPost(markdown="**阶段性答案**\n\nscheduled partial"))
                self.assertEqual(session.confirmed_partials, set())
                self.assertIsNone(await self.finish())
                self.assertFalse(await self.presenter.deliver_partial_answers(delivery, terminal_answers(delivery.target, (partial,))))
                reply_partial.assert_awaited_once()
                self.assertEqual(self.presenter._sessions, {})
                self.channel.update_card.assert_not_awaited()

    async def test_validation_obeys_initial_reply_operation_deadline(self):
        presenter = _ReplyCardPresenter(self.channel, operation_timeout_seconds=0.01)
        self.addAsyncCleanup(presenter.close)
        entered = asyncio.Event()

        async def validate(result):
            entered.set()
            await asyncio.Event().wait()
            return True

        with patch.object(presenter, "_poll", new_callable=AsyncMock) as poll:
            with self.assertLogs("netizen_cli.channel.reply_presenter", "ERROR"):
                self.assertTrue(await asyncio.wait_for(open_card(presenter, self.runtime,
                    **self.identity, origin=self.origin, validate_reply=validate,
                ), 1))
            poll.assert_called_once()
        self.assertTrue(entered.is_set())
        session = presenter._sessions[PresentationKey(*self.identity.values())]
        self.assertIsNone(session.message_id)
        render = Mock()
        self.assertIsNone(await presenter.finish(key=PresentationKey(*self.identity.values()), activity=self.activity, render=render))
        render.assert_not_called()
        self.channel.update_card.assert_not_awaited()

    async def test_shutdown_finishes_card_whose_initial_reply_is_in_flight(self):
        posted, release = asyncio.Event(), asyncio.Event()
        async def publish(card):
            posted.set()
            await release.wait()
            return self.result
        notify = AsyncMock(return_value=SendResult(success=True))
        async with asyncio.timeout(2):
            opening = asyncio.create_task(open_card(self.presenter, self.runtime, **self.identity, origin=self.origin, reply=publish))
            await posted.wait()
            session, = self.presenter._sessions.values()
            closing = asyncio.create_task(self.presenter.close(notify))
            await session.stopped.wait()
            release.set()
            self.assertFalse(await opening)
            await closing
        self.channel.update_card.assert_awaited_once()
        mid, card = self.channel.update_card.await_args.args
        self.assertEqual((mid, card["header"]["title"]["content"]), ("om_progress", "服务正在停止，结果未知"))
        notify.assert_awaited_once_with(self.origin, "服务正在停止，本次执行的结果未知。")

    async def test_shutdown_flushes_other_turns_while_one_notice_stalls(self):
        self.presenter._operation_timeout_seconds = 0.2
        for turn in ("slow", "fast"):
            identity = {**self.identity, "turn_id": turn}
            self.runtime.turn_activity.return_value = replace(self.activity, turn_id=turn)
            self.assertTrue(await open_card(self.presenter, self.runtime, **identity, origin=turn,
                reply=AsyncMock(return_value=SendResult(success=True, message_id=turn))))
        canceled = asyncio.Event()
        notified = []
        async def notify(origin, message):
            notified.append(origin)
            if origin == "slow":
                try:
                    await asyncio.Future()
                finally:
                    canceled.set()
            return SendResult(success=True)
        with self.assertLogs("netizen_cli.channel.reply_presenter", "WARNING"):
            async with asyncio.timeout(2):
                await self.presenter.close(notify)
        self.assertTrue(canceled.is_set())
        self.assertCountEqual(notified, ["slow", "fast"])
        self.assertCountEqual([c.args[0] for c in self.channel.update_card.await_args_list], ["slow", "fast"])
        await self.presenter.close(notify)
        self.assertEqual(len(notified), 2)

    async def test_terminal_retries_preserve_explicit_rejection_or_unknown_result(self):
        rejected = SendResult(success=False, raw={"code": 230017})
        for response in (rejected, SendResult(success=False), RuntimeError("update unavailable")):
            with self.subTest(response=response):
                self.assertTrue(await self.start())
                self.channel.update_card.reset_mock()
                self.channel.update_card.side_effect = [response, response, response]
                with self.assertLogs("netizen_cli.channel.reply_presenter", "ERROR"):
                    attempt = await self.finish()
                self.assertIsNotNone(attempt)
                self.assertEqual(attempt.message_id, "om_progress")
                self.assertFalse(attempt.updated)
                self.assertIs(attempt.result, rejected if response is rejected else None)
                self.assertIsNone(await self.finish())
                self.assertEqual(self.channel.update_card.await_count, 3)

    async def test_render_failure_does_not_attempt_terminal_update(self):
        self.assertTrue(await self.start())
        render = Mock(side_effect=RuntimeError("invalid card"))
        with self.assertLogs("netizen_cli.channel.reply_presenter", "ERROR"):
            self.assertIsNone(await self.finish(render=render))
        render.assert_called_once_with(self.activity)
        self.assertIsNone(await self.finish())
        self.channel.update_card.assert_not_awaited()
        self.channel.reply.assert_awaited_once()

    async def test_terminal_preserves_unconfirmed_sdk_response_for_caller(self):
        self.assertTrue(await self.start())
        # Public update_card can report success without a raw acknowledgment.
        # Ordinary display retains its projection; Channel can inspect the same
        # response before confirming scheduled terminal delivery.
        result = SendResult(success=True, message_id="om_progress", raw=None)
        self.channel.update_card.return_value = result
        attempt = await self.finish()
        self.assertIsNotNone(attempt)
        self.assertTrue(attempt.updated)
        self.assertIs(attempt.result, result)
        self.assertIsNone(await self.finish())
        self.channel.update_card.assert_awaited_once()
        self.channel.reply.assert_awaited_once()

    async def test_cancellation_of_reply_or_validation_propagates_without_polling(self):
        for operation in ("reply", "validate_reply"):
            with self.subTest(operation=operation):
                callback = AsyncMock(side_effect=asyncio.CancelledError())
                with patch.object(self.presenter, "_poll", new_callable=AsyncMock) as poll:
                    with self.assertRaises(asyncio.CancelledError):
                        await self.start(**{operation: callback})
                    poll.assert_not_called()
                self.assertIsNone(await self.finish())
        self.channel.update_card.assert_not_awaited()

    async def test_cancellation_of_update_propagates_without_another_attempt(self):
        self.assertTrue(await self.start())
        self.channel.update_card.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.finish()
        self.assertIsNone(await self.finish())
        self.channel.update_card.assert_awaited_once()

    async def test_terminal_update_timeout_retains_an_unknown_attempt(self):
        self.assertTrue(await self.start())
        self.presenter._operation_timeout_seconds = 0.01
        entered = asyncio.Event()

        async def pending_update(*args):
            entered.set()
            await asyncio.Event().wait()

        self.channel.update_card.side_effect = pending_update
        with self.assertLogs("netizen_cli.channel.reply_presenter", "WARNING"):
            attempt = await self.finish()
        self.assertTrue(entered.is_set())
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt.message_id, "om_progress")
        self.assertIsNone(attempt.result)
        self.assertFalse(attempt.updated)
        self.assertIsNone(await self.finish())
        self.channel.update_card.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
