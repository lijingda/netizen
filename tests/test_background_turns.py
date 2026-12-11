import asyncio
from contextlib import nullcontext
import json
import unittest
from dataclasses import fields, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from netizen_cli.bindings import BindingTaskFeedback
from netizen_cli.cards.reply import turn_progress_card
from netizen_cli.channel.reply_events import PresentationKey, TurnSuperseded
from netizen_cli.domain import FeishuScope, MessageContextAnchor, ScopeKind
from netizen_cli.ordinary_sessions import BackgroundActivity, ExecutionHostGone
from netizen_cli.process_activity import ObservedProcessItem
from netizen_cli.process_messages import Created, Ok
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.runtime.admission import OrdinaryAdmission
from netizen_cli.runtime.execution_host import HostedExecutions
from netizen_cli.runtime.turn_start import StartedTurn
from netizen_cli.turn_activity import TurnActivityEntrySnapshot, TurnActivityKind, TurnActivityStatus
from tests.support.channel_cards import elements
from tests.support.channel_fixtures import channel_fixture
from tests.support.channel_messages import FakeMessage
from tests.support.channel_results import retryable_sent_result, sent_result, turn_activity_snapshot


def background_snapshot(target, text):
    base = turn_activity_snapshot(binding_id=target.binding_id, thread_id=target.thread_id, turn_id=target.turn_id)
    row = TurnActivityEntrySnapshot(TurnActivityKind.COMMENTARY, TurnActivityStatus.COMPLETED, 1, text)
    source = replace(base, commentary=(row,))
    return BackgroundActivity(**{field.name: getattr(source, field.name) for field in fields(source)})


class BackgroundTurnTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = await self.enterAsyncContext(channel_fixture())
        self.app = self.f.app
        self.feedback = BindingTaskFeedback(progress_card_enabled=True, completion_mention_enabled=True)

    def binding(self, scope):
        binding = self.f.store.create_channel_binding(scope=scope, creator_id="ou_human", project_alias="test")
        self.f.runtime.materialize(binding.id, "native-" + binding.id, cwd=self.f.project)
        return self.f.store.get(binding.id)

    def observe(self, binding, execution):
        target = StartedTurn(binding.id, binding.native_thread_id, execution)
        self.f.runtime.turn_activity_values[binding.id] = background_snapshot(target, "agent text " + execution)
        return target

    async def test_only_the_header_title_differs_from_an_ordinary_card_in_each_state(self):
        binding = self.binding(FeishuScope("cli_test", "group", ScopeKind.GROUP))
        channel = self.f.channel
        for settings in (ProgressCardSettings(), ProgressCardSettings().without_content()):
            for status, title, answer in (
                ("completed", "后台活动已完成", "the answer"),
                ("completed", "后台活动已完成", None),
                ("interrupted", "后台活动已停止更新", None),
                ("failed", "执行进程已退出，结果未知", None),
            ):
                with self.subTest(status=status, answer=answer, process=settings.shows_content):
                    turn = self.observe(binding, f"wake-{len(channel.send_calls)}")
                    snapshot = replace(self.f.runtime.turn_activity_values[binding.id], progress_card_settings=settings)
                    self.f.runtime.turn_activity_values[binding.id] = snapshot
                    channel.send_results.append(sent_result("card", chat_id="group"))
                    await self.app.open_background_turn(turn, replace(self.feedback, progress_card_settings=settings))
                    running = channel.send_calls[-1][1].card
                    if status == "completed":
                        await self.app.finish_background_turn(turn, snapshot, answer, card_reply=True)
                    elif status == "interrupted":
                        key = PresentationKey(binding.id, turn.thread_id, turn.turn_id)
                        await self.app.handle_turn_superseded(TurnSuperseded(key, snapshot))
                    else:
                        await self.app.host_execution_unknown(turn, None, snapshot)
                    mid, final = channel.updates[-1]
                    self.assertEqual(mid, "card")
                    for card, state, heading, result in (
                        (running, None, "后台活动", None), (final, status, title, answer),
                    ):
                        ordinary = turn_progress_card(snapshot=snapshot, terminal_status=state,
                            collapsed=state is not None, final_response=result, include_result=result is not None).card
                        ordinary["header"]["title"]["content"] = heading
                        panels = elements(card["body"], "collapsible_panel")
                        self.assertEqual([p["expanded"] for p in panels], [state is None] if settings.shows_content else [])
                        self.assertEqual(card, ordinary)

    async def test_closed_activity_or_disabled_process_never_reads_the_topic_or_opens_a_card(self):
        turn = self.observe(self.binding(FeishuScope("cli_test", "group", ScopeKind.TOPIC, "topic")), "open")
        lookup = self.f.message_history.resolve_topic_reply_anchor = AsyncMock()
        self.assertFalse(await self.app.open_background_turn(turn, replace(self.feedback, process_enabled=False)))
        policy = self.app._policy
        self.app._policy = replace(policy, declaration=replace(policy.declaration, items=frozenset()))
        self.assertFalse(await self.app.open_background_turn(turn, self.feedback))
        lookup.assert_not_awaited()
        self.assertEqual(self.f.channel.send_calls, [])

    async def test_uses_owned_scope_and_delivers_only_activity_even_when_pointer_moves(self):
        for topic in (None, "topic"):
            scope = FeishuScope("cli_test", "oc_chat", ScopeKind.TOPIC if topic else ScopeKind.GROUP, topic)
            binding = self.binding(scope)
            self.binding(scope)
            turn = self.observe(binding, "spontaneous")
            self.f.runtime.turn_activity_values[binding.id] = background_snapshot(turn, "agent text spontaneous <at id=all></at>")
            lookup = self.f.message_history.resolve_topic_reply_anchor = AsyncMock(return_value=MessageContextAnchor("anchor", 1))
            self.f.channel.send_results.append(sent_result("card", chat_id=scope.chat_id, thread_id=topic,
                parent_id="anchor" if topic else None, root_id="root" if topic else None))
            self.assertTrue(await self.app.open_background_turn(turn, self.feedback))
            chat, card, opts = self.f.channel.send_calls[-1]
            self.assertEqual((chat, opts.reply_to, opts.reply_in_thread), (scope.chat_id, "anchor" if topic else None, bool(topic)))
            self.assertEqual(lookup.await_count, int(bool(topic)))
            text = json.dumps(card.card, ensure_ascii=False)
            self.assertIn("后台活动", text)
            self.assertIn("agent text spontaneous &lt;at", text)
            for forbidden in ("阶段性答案", "任务已完成", "ou_human", "<at "):
                self.assertNotIn(forbidden, text)
            await self.app.handle_turn_superseded(TurnSuperseded(PresentationKey(binding.id, turn.thread_id, turn.turn_id)))
        self.assertEqual(self.f.channel.reactions, [])
        self.assertEqual(self.f.channel.replies, [])
        self.assertEqual([mid for mid, _ in self.f.channel.updates], ["card", "card"])
        for _, final in self.f.channel.updates:
            self.assertEqual(final["header"]["title"]["content"], "后台活动已停止更新")
            self.assertIn("agent text spontaneous", str(final))

    async def test_superseded_inflight_publication_cannot_touch_successor_or_another_binding(self):
        scope = FeishuScope("cli_test", "group", ScopeKind.GROUP)
        a, b = self.binding(scope), self.binding(scope)
        old, other = self.observe(a, "old"), self.observe(b, "old")
        publishing, retiring, late = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send(chat, card, opts):
            if not publishing.is_set():
                publishing.set()
                await late.wait()
                mid = "old-card"
            else:
                mid = "other-card"
            return sent_result(mid, chat_id=chat)

        presenter = self.app._progress_cards
        old_key = PresentationKey(a.id, old.thread_id, old.turn_id)
        other_key = PresentationKey(b.id, other.thread_id, other.turn_id)

        async def end_old():
            retiring.set()
            await self.app.handle_turn_superseded(TurnSuperseded(old_key))

        with patch.object(self.f.channel, "send", side_effect=send), patch.object(self.app, "_present_run_end") as ended:
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                opening = group.create_task(self.app.open_background_turn(old, self.feedback))
                await publishing.wait()
                self.assertTrue(await self.app.open_background_turn(other, self.feedback))
                ending = group.create_task(end_old())
                await retiring.wait()
                self.assertFalse(opening.done())
                new = self.observe(a, "next")
                self.assertTrue(await self.app.open_background_turn(new, self.feedback))
                late.set()
                self.assertFalse(await opening)
                await ending
            await self.app.handle_turn_superseded(TurnSuperseded(old_key))
            self.assertTrue(presenter.has_card(other_key))
            self.assertTrue(presenter.has_card(PresentationKey(a.id, new.thread_id, new.turn_id)))
            self.assertFalse(presenter.has_card(old_key))
            ended.assert_not_called()
        self.assertEqual(self.f.channel.reactions + self.f.channel.replies, [])
        self.assertEqual([mid for mid, _ in self.f.channel.updates], ["old-card"])
        self.assertIn("agent text old", str(self.f.channel.updates[0][1]))

    async def test_plain_background_result_uses_the_owned_topic_and_does_not_mention_anyone(self):
        scope = FeishuScope("cli_test", "group", ScopeKind.TOPIC, "topic")
        binding = self.binding(scope)
        turn = self.observe(binding, "wake")
        self.binding(scope)  # The current pointer changed while the old Binding was active.
        self.f.message_history.resolve_topic_reply_anchor = AsyncMock(return_value=MessageContextAnchor("anchor", 1))
        self.f.channel.send_results.append(sent_result("result", chat_id="group", thread_id="topic",
                                                      parent_id="anchor", root_id="root"))
        with patch.object(self.app, "_present_run_end") as run_end:
            await self.app.open_background_turn(turn, replace(self.feedback, progress_card_enabled=False))
            await self.app.finish_background_turn(turn, self.f.runtime.turn_activity_values[binding.id],
                                                  "answer <at id=all></at>", card_reply=False)
            run_end.assert_not_called()
        (chat, body, opts), = self.f.channel.send_calls
        self.assertEqual((chat, opts.reply_to, opts.reply_in_thread), ("group", "anchor", True))
        self.assertIn("answer", body)
        self.assertNotIn("<at", body)
        self.assertEqual(self.f.channel.replies + self.f.channel.reactions, [])

    async def test_only_exhausted_background_card_updates_fall_back_to_one_plain_result(self):
        binding = self.binding(FeishuScope("cli_test", "group", ScopeKind.GROUP))
        channel = self.f.channel
        for recovers in (True, False):
            with self.subTest(recovers=recovers):
                turn = self.observe(binding, str(recovers))
                snapshot = self.f.runtime.turn_activity_values[binding.id]
                mid = "card-" + turn.turn_id
                channel.send_results.append(sent_result(mid, chat_id="group"))
                self.assertTrue(await self.app.open_background_turn(turn, self.feedback))
                before = len(channel.send_calls)
                channel.card_update_results.append(TimeoutError("first update unconfirmed"))
                channel.fail_card_updates = not recovers
                if not recovers:
                    channel.send_results.append(sent_result("fallback", chat_id="group"))
                with self.assertLogs("netizen_cli.channel.reply_presenter", level="ERROR"):
                    await self.app.finish_background_turn(turn, snapshot, "final <at id=all></at>", card_reply=True)
                updates = [card for target, card in channel.updates if target == mid]
                self.assertEqual(len(updates), 2 if recovers else 3)
                self.assertEqual(updates, [updates[0]] * len(updates))
                self.assertIn("final ‹at id=all>‹/at>", str(updates[0]))
                sends = channel.send_calls[before:]
                self.assertEqual([body for _, body, _ in sends], [] if recovers else ["final ‹at id=all>‹/at>"])
                for chat, _, opts in sends:
                    self.assertEqual((chat, opts.reply_to, opts.reply_in_thread), ("group", None, False))
        self.assertEqual(channel.replies + channel.reactions, [])

    async def test_terminal_only_card_resends_only_on_proven_rejection(self):
        binding = self.binding(FeishuScope("cli_test", "group", ScopeKind.GROUP))
        channel = self.f.channel
        for result, confirmed, fallback in (
            (sent_result("result", chat_id="group"), True, False),
            (TimeoutError("result card not confirmed"), False, False),
            (sent_result("result", chat_id="other"), False, False),
            (retryable_sent_result(), False, False),
            (sent_result("", chat_id="group", success=False), False, False),
            (sent_result("", chat_id="group", success=False, code=230001), False, True),
        ):
            with self.subTest(result=result):
                turn = self.observe(binding, "wake")
                before = len(channel.send_calls)
                channel.send_results.append(result)
                if fallback:
                    channel.send_results.append(sent_result("text", chat_id="group"))
                await self.app.open_background_turn(turn, replace(self.feedback, process_enabled=False))
                logs = nullcontext() if confirmed else self.assertLogs("netizen_cli.channel.background_turns", level="ERROR")
                with logs as captured:
                    await self.app.finish_background_turn(turn, self.f.runtime.turn_activity_values[binding.id], "final", card_reply=True)
                if captured:
                    self.assertEqual(len(captured.records), 1)
                bodies = [body for _, body, _ in channel.send_calls[before:]]
                self.assertIn("final", str(bodies[0].card["body"]))
                self.assertEqual(elements(bodies[0].card, "collapsible_panel"), [])
                self.assertEqual(bodies[1:], ["final"] if fallback else [])
        self.assertEqual(channel.updates + channel.reactions, [])

    async def test_terminal_only_card_that_cannot_render_sends_one_plain_result(self):
        binding = self.binding(FeishuScope("cli_test", "group", ScopeKind.GROUP))
        turn = self.observe(binding, "wake")
        self.f.channel.send_results.append(sent_result("text", chat_id="group"))
        with patch("netizen_cli.channel.background_turns.background_activity_card", side_effect=ValueError("too large")), self.assertLogs(
            "netizen_cli.channel.background_turns", level="ERROR"
        ):
            await self.app.finish_background_turn(turn, self.f.runtime.turn_activity_values[binding.id], "final", card_reply=True)
        self.assertEqual([body for _, body, _ in self.f.channel.send_calls], ["final"])

    async def test_empty_wake_closes_its_card_without_a_result_or_a_message(self):
        binding = self.binding(FeishuScope("cli_test", "group", ScopeKind.GROUP))
        turn = self.observe(binding, "wake")
        self.f.channel.send_results.append(sent_result("card", chat_id="group"))
        self.assertTrue(await self.app.open_background_turn(turn, self.feedback))
        await self.app.finish_background_turn(turn, self.f.runtime.turn_activity_values[binding.id], None, card_reply=True)
        (mid, card), = self.f.channel.updates
        self.assertEqual((mid, card["header"]["title"]["content"]), ("card", "后台活动已完成"))
        self.assertFalse(any(item.get("element_id") == "turnanswerv1" for item in elements(card["body"], "column_set")))
        self.assertEqual(len(self.f.channel.send_calls), 1)

    async def test_oversized_background_result_falls_back_with_its_full_text(self):
        binding = self.binding(FeishuScope("cli_test", "group", ScopeKind.GROUP))
        turn = self.observe(binding, "wake")
        self.f.channel.send_results.extend([sent_result("card", chat_id="group"), sent_result("fallback", chat_id="group")])
        self.assertTrue(await self.app.open_background_turn(turn, self.feedback))
        answer = "答" * 25_000
        with self.assertLogs("netizen_cli.channel.reply_presenter", level="ERROR"):
            await self.app.finish_background_turn(turn, self.f.runtime.turn_activity_values[binding.id], answer, card_reply=True)
        self.assertEqual(self.f.channel.updates, [])
        self.assertEqual([body for _, body, _ in self.f.channel.send_calls[1:]], [answer])

    async def test_idle_result_uses_the_card_id_from_an_inflight_publication(self):
        binding = self.binding(FeishuScope("cli_test", "group", ScopeKind.GROUP))
        turn = self.observe(binding, "wake")
        posting, release = asyncio.Event(), asyncio.Event()

        async def send(chat, card, opts):
            posting.set()
            await release.wait()
            return sent_result("late-card", chat_id=chat)

        with patch.object(self.f.channel, "send", side_effect=send) as sends:
            async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                opening = group.create_task(self.app.open_background_turn(turn, self.feedback))
                await posting.wait()
                asyncio.get_running_loop().call_soon(release.set)
                await self.app.finish_background_turn(turn, self.f.runtime.turn_activity_values[binding.id], "late result", card_reply=True)
            self.assertFalse(opening.result())
            sends.assert_awaited_once()
        (mid, card), = self.f.channel.updates
        self.assertEqual(mid, "late-card")
        self.assertIn("late result", [row["content"] for row in elements(card["body"], "markdown")])

    async def test_superseding_process_activity_finishes_the_exact_message_once(self):
        await self.check_process_finish(idle=False)

    async def test_inferred_idle_without_an_answer_finishes_only_the_process_message(self):
        await self.check_process_finish(idle=True)

    async def check_process_finish(self, *, idle):
        turn = self.observe(self.binding(FeishuScope("cli_test", "group", ScopeKind.GROUP)), "background")
        key = PresentationKey(turn.binding_id, turn.thread_id, turn.turn_id)
        snapshot = self.f.runtime.turn_activity_values[turn.binding_id]
        self.f.runtime.turn_activity_values[turn.binding_id] = replace(snapshot, process_items=(
            ObservedProcessItem("tool", "operation", "safe activity", 1_800_000_000),))
        updating, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        writes = []

        async def update(cot, mid, items):
            writes.append(("update", cot, mid, [item.finished_at is not None for item in items]))
            updating.set()
            await release.wait()
            return Ok()

        async def complete(cot, mid, reason):
            writes.append(("complete", cot, mid, reason))
            completed.set()
            return Ok()

        port = SimpleNamespace(create=AsyncMock(return_value=Created("cot", "mid")),
                               update=update, complete=complete)
        self.app._progress_cards._process_port = port
        async with asyncio.timeout(3):
            self.assertTrue(await self.app.open_background_turn(turn, replace(self.feedback, progress_card_enabled=False)))
            await updating.wait()
            if idle:
                await self.app.finish_background_turn(turn, self.f.runtime.turn_activity_values[turn.binding_id], None, card_reply=False)
            else:
                await self.app.handle_turn_superseded(TurnSuperseded(key))
            await self.app.handle_turn_superseded(TurnSuperseded(key))
            release.set()
            await completed.wait()
        port.create.assert_awaited_once_with("group", None, False)
        self.assertEqual(writes, [("update", "cot", "mid", [False]), ("update", "cot", "mid", [True]),
                                  ("complete", "cot", "mid", "done")])
        self.assertEqual(self.f.channel.send_calls + self.f.channel.reactions + self.f.channel.replies, [])

    async def test_shutdown_finishes_inflight_background_card_when_receipt_arrives(self):
        turn = self.observe(self.binding(FeishuScope("cli_test", "group", ScopeKind.GROUP)), "open")
        publishing, late = asyncio.Event(), asyncio.Event()

        async def send(*args):
            publishing.set()
            await late.wait()
            return sent_result("closed-card", chat_id="group")

        with patch.object(self.f.channel, "send", side_effect=send):
            async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
                opening = tasks.create_task(self.app.open_background_turn(turn, self.feedback))
                await publishing.wait()
                closing = tasks.create_task(self.app.close())
                session, = self.app._progress_cards._sessions.values()
                await session.stopped.wait()
                late.set()
                self.assertFalse(await opening)
                await closing
        (mid, final), = self.f.channel.updates
        self.assertEqual((mid, final["header"]["title"]["content"]), ("closed-card", "后台活动已停止更新"))
        self.assertEqual(self.f.channel.replies + self.f.channel.reactions, [])

    async def test_host_exit_notifies_an_input_owner_and_keeps_a_runless_turn_silent_without_a_card(self):
        binding = self.binding(FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT))
        tasks = asyncio.TaskGroup()
        host = HostedExecutions(OrdinaryAdmission(self.f.store, self.fail, "sample"),
                                lambda *args: tasks.create_task(self.app.host_execution_unknown(*args)))
        origin = FakeMessage("work", message_id="om_work")
        async with tasks:
            for opener, execution in ((origin, "input"), (None, "background")):
                generation = host.start_generation()
                target = StartedTurn(binding.id, binding.native_thread_id, execution)
                host.open(generation, target, origin=opener)
                host.host_gone(ExecutionHostGone(generation))
        self.assertEqual(self.f.channel.replies, [("om_work", "执行进程已退出，本次执行的结果未知。")])
        self.assertEqual(self.f.channel.send_calls + self.f.channel.reactions + self.f.channel.updates, [])

    async def test_positive_host_exit_ends_background_card_unknown_without_a_run_end(self):
        scope = FeishuScope("cli_test", "group", ScopeKind.GROUP)
        turn = self.observe(self.binding(scope), "first")
        tasks = asyncio.TaskGroup()
        host = HostedExecutions(OrdinaryAdmission(self.f.store, self.fail, "sample"),
                                lambda *args: tasks.create_task(self.app.host_execution_unknown(*args)))
        generation = host.start_generation()
        host.open(generation, turn, origin=None)
        publishing, exiting = asyncio.Event(), asyncio.Event()
        async def send(*args):
            publishing.set()
            await exiting.wait()
            return sent_result("card", chat_id=scope.chat_id)

        async def finish_on_exit(*args, **kwargs):
            exiting.set()
            return await finish(*args, **kwargs)

        finish = self.app._progress_cards.finish
        with (patch.object(self.f.channel, "send", side_effect=send),
              patch.object(self.app._progress_cards, "finish", side_effect=finish_on_exit),
              patch.object(self.app, "_present_run_end") as ended):
            async with asyncio.timeout(3), tasks:
                opening = tasks.create_task(self.app.open_background_turn(turn, self.feedback))
                await publishing.wait()
                host.host_gone(ExecutionHostGone(generation))
                self.assertFalse(await opening)
            ended.assert_not_called()
        mid, card = self.f.channel.updates[0]
        self.assertEqual(mid, "card")
        text = json.dumps(card, ensure_ascii=False)
        self.assertIn("结果未知", text)
        self.assertIn("agent text first", text)
        self.assertNotIn("已中断", text)
        self.assertEqual(self.f.channel.reactions + self.f.channel.replies, [])
