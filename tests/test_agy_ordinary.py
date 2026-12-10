import asyncio
from contextlib import ExitStack
from unittest.mock import patch

from netizen_cli.runtime.contracts import ThreadActivityChanged
from tests.support.agy_channel import AgyChannelFixture
from tests.support.channel_cards import elements
from tests.support.channel_results import sent_result
from tests.test_agy_execution import ERROR, expect_prompt, response, text_update
from tests.test_agy_process import ScriptedAcpTest


class AgyChannelTests(AgyChannelFixture, ScriptedAcpTest):
    async def rejected_opener(self, cards):
        await self.channel(cards=cards)
        self.script(*self.new_session(), expect_prompt("one"), {"barrier": "release"}, {"reply": "one", "error": ERROR})
        owner = asyncio.create_task(self.message("opener"))
        await self.at_barrier()
        if cards:
            await self.until(lambda: self.transport.replies)
            self.assertEqual([anchor for anchor, _ in self.transport.replies], ["opener"])
        self.assertEqual(self.transport.reactions, [])
        (self.directory / "release").touch()
        await asyncio.wait_for(owner, 4)
        await self.runtime._delivery.drain()
        notices = [(anchor, str(value)) for anchor, value in self.transport.replies + self.transport.updates
                   if "synthetic rejection" in str(value)]
        (anchor, notice), = notices
        self.assertEqual(anchor, "running-card" if cards else "opener")
        self.assertIn("任务未完成：synthetic rejection", notice)
        self.assertNotIn("Codex", notice)
        self.assertEqual(self.transport.reactions, [("opener", "ERROR")])
        self.assertIsNone(self.runtime.active_turn(self.binding.id))

    async def test_rejected_opener_has_one_plain_failure(self):
        await self.rejected_opener(False)

    async def test_rejected_opener_finishes_the_open_card_once(self):
        await self.rejected_opener(True)

    async def test_stop_during_a_tool_keeps_the_preceding_text_once_on_the_card(self):
        await self.channel(cards=True)
        self.script(*self.new_session(), expect_prompt("one"), text_update("foreground progress"),
                    {"update": {"sessionUpdate": "tool_call", "toolCallId": "tool", "title": "tool"}},
                    {"expect": "session/cancel"}, response("one", "cancelled"))
        owner = asyncio.create_task(self.message("opener"))
        await self.until(lambda: self.transport.replies)
        await self.message("stop", "/stop")
        await asyncio.wait_for(owner, 4)
        await self.runtime._delivery.drain()
        anchor, final = self.transport.updates[-1]
        self.assertEqual(anchor, "running-card")
        body = "\n".join(item["content"] for item in elements(final["body"], "markdown"))
        self.assertEqual(body.count("foreground progress"), 1)
        self.assertIn("任务已中断", body)

    async def test_rejected_steer_only_reports_to_its_message_while_opener_runs(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("one"), expect_prompt("steer"), {"reply": "steer", "error": ERROR},
                    {"barrier": "release"}, text_update("final body"), response("one"))
        owner = asyncio.create_task(self.message("opener"))
        await self.until(lambda: self.runtime.active_turn(self.binding.id))
        await asyncio.wait_for(self.message("steer"), 4)
        self.assertEqual(self.transport.replies, [("steer", "synthetic rejection")])
        self.assertEqual(self.transport.reactions, [])
        self.assertIsNotNone(self.runtime.active_turn(self.binding.id))
        (self.directory / "release").touch()
        await asyncio.wait_for(owner, 4)
        await self.runtime._delivery.drain()
        self.assertEqual(self.transport.replies[-1], ("opener", "final body"))
        self.assertEqual(self.transport.reactions, [("opener", "Typing"), ("opener", "DONE")])

    async def test_stop_during_session_new_and_idle_stop_use_exact_target(self):
        await self.channel()
        cancel = {"expect": "session/cancel", "params": {"sessionId": "s"}}
        self.script(*self.new_session({"barrier": "start"}), expect_prompt("one"), cancel, response("one", "cancelled"),
                    cancel, expect_prompt("two"), response("two"))
        owner = asyncio.create_task(self.message("opener"))
        await self.at_barrier()
        stop = asyncio.create_task(self.message("stop", "/stop"))
        await self.until(lambda: self.transport.replies)
        self.assertIn("启动后将停止", self.transport.replies[0][1])
        self.assertFalse(owner.done())
        (self.directory / "start").touch()
        await asyncio.wait_for(asyncio.gather(stop, owner), 4)
        await self.runtime._delivery.drain()
        self.assertEqual(self.transport.replies[-1], ("opener", "任务已中断。"))
        expected = (await self.runtime.preview_stop(self.binding)).precondition
        await asyncio.wait_for(self.message("idle", "/stop"), 4)
        self.assertIn("无法确认是否已经停下", self.transport.replies[-1][1])
        with self.assertRaises(ThreadActivityChanged):
            await self.runtime.stop_exact(self.binding.id, expected_activity_revision=expected[0])
        await asyncio.wait_for(self.message("after"), 4)
        self.assertIn(("after", "Typing"), self.transport.reactions)

    async def test_caller_cancellation_during_pending_proof_keeps_the_native_observer(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("one"), {"barrier": "release"},
                    text_update("observed final"), response("one"))
        owner = asyncio.create_task(self.message("opener"))
        await self.at_barrier()
        owner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await owner
        (self.directory / "release").touch()
        await self.until(lambda: ("opener", "observed final") in self.transport.replies)
        self.assertEqual(self.transport.reactions, [("opener", "DONE")])

    async def test_gates_rechecked_after_native_attachment_before_first_prompt(self):
        await self.channel()
        self.script(*self.new_session({"barrier": "release"}))
        owner = asyncio.create_task(self.message("opener"))
        await self.at_barrier()
        self.blocked.return_value = True
        (self.directory / "release").touch()
        await asyncio.wait_for(owner, 4)
        self.assertEqual(self.store.get(self.binding.id).native_thread_id, "s")
        self.assertEqual(self.transport.reactions, [])
        self.assertIn("会话状态正在变更", self.transport.replies[0][1])

    async def test_slow_accepted_reaction_precedes_terminal_without_holding_native_observation(self):
        await self.channel(cards=True)
        self.script(*self.new_session(), expect_prompt("one"), {"barrier": "release"}, response("one"))
        typing = asyncio.Event()
        release = asyncio.Event()
        original = self.transport.add_reaction

        async def add(anchor, emoji):
            if emoji == "Typing":
                typing.set()
                await release.wait()
            return await original(anchor, emoji)

        with patch.object(self.transport, "add_reaction", add):
            owner = asyncio.create_task(self.message("opener"))
            await self.at_barrier()
            await self.until(lambda: self.transport.replies)
            (self.directory / "release").touch()
            await asyncio.wait_for(typing.wait(), 4)
            self.assertIsNone(self.runtime.active_turn(self.binding.id))
            self.assertEqual(len(self.transport.replies), 1)
            self.assertEqual(self.transport.updates, [])
            release.set()
            await owner
            await self.runtime._delivery.drain()
        self.assertEqual(self.transport.reactions, [("opener", "Typing"), ("opener", "DONE")])
        self.assertEqual([anchor for anchor, _ in self.transport.updates], ["running-card"])
        self.assertEqual(len(self.transport.replies), 1)

    async def supersede_background(self, *, during_post):
        await self.channel(cards=True)
        self.script(*self.new_session(), expect_prompt("one"), {"batch": [response("one"), text_update("wake")]},
                    expect_prompt("two"), {"barrier": "release"}, response("two"))
        started, lookup_cancelled = asyncio.Event(), asyncio.Event()
        late, returned = asyncio.Event(), asyncio.Event()

        async def lookup(*args):
            started.set()
            try:
                await asyncio.Future()
            finally:
                lookup_cancelled.set()

        async def background_post(chat, card, opts):
            started.set()
            await late.wait()
            returned.set()
            return sent_result("late-background-card", chat_id=chat)

        with ExitStack() as mocks:
            send = mocks.enter_context(patch.object(self.transport, "send", side_effect=background_post))
            if not during_post:
                mocks.enter_context(patch.object(self.app, "_binding_destination", side_effect=lookup))
            await asyncio.wait_for(self.message("first"), 4)
            await asyncio.wait_for(started.wait(), 4)
            self.transport.reply_results.append(sent_result("second-card", chat_id="oc_direct"))
            owner = asyncio.create_task(self.message("next"))
            try:
                await self.at_barrier()
                await self.until(lambda: any(anchor == "next" for anchor, _ in self.transport.replies))
                if during_post:
                    send.assert_awaited_once()
                    self.assertFalse(returned.is_set())
                    late.set()
                    await asyncio.wait_for(returned.wait(), 4)
                else:
                    self.assertTrue(lookup_cancelled.is_set())
                    send.assert_not_awaited()
                self.assertNotIn(("next", "Typing"), self.transport.reactions)
            finally:
                late.set()
                (self.directory / "release").touch()
                await asyncio.wait_for(owner, 4)
            await self.runtime._delivery.drain()
        self.assertEqual([anchor for anchor, _ in self.transport.updates], ["running-card", "second-card"])
        self.assertEqual(self.transport.reactions, [("first", "Typing"), ("first", "DONE"),
                                                   ("next", "Typing"), ("next", "DONE")])

    async def test_supersession_cancels_a_pending_destination_lookup_before_publication(self):
        await self.supersede_background(during_post=False)

    async def test_supersession_ignores_the_receipt_of_a_started_post(self):
        await self.supersede_background(during_post=True)

    async def test_host_exit_releases_occupancy_while_accepted_receipt_is_in_flight(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("one"), expect_prompt("two"), response("one"),
                    {"barrier": "release"}, "exit")
        typing = asyncio.Event()
        release = asyncio.Event()
        original = self.transport.add_reaction

        async def add(anchor, emoji):
            if emoji == "Typing":
                typing.set()
                await release.wait()
            return await original(anchor, emoji)

        with patch.object(self.transport, "add_reaction", add):
            owner = asyncio.create_task(self.message("opener"))
            await self.until(lambda: self.runtime.active_turn(self.binding.id))
            steer = asyncio.create_task(self.message("steer"))
            await asyncio.wait_for(typing.wait(), 4)
            (self.directory / "release").touch()
            await self.until(lambda: self.runtime.active_turn(self.binding.id) is None)
            await asyncio.wait_for(steer, 4)
            self.assertEqual([anchor for anchor, _ in self.transport.replies], ["steer"])
            self.assertIn("无法确认", self.transport.replies[0][1])
            release.set()
            await asyncio.wait_for(owner, 4)
            await self.runtime._delivery.drain()
        self.assertEqual(self.transport.replies[-1], ("opener", "执行进程已退出，本次执行的结果未知。"))
        self.assertEqual(self.transport.reactions, [("opener", "Typing")])
        self.assertEqual(len(self.transport.reaction_removals), 1)

    async def test_host_exit_publishes_last_text_as_progress_on_the_open_card(self):
        await self.channel(cards=True)
        self.script(*self.new_session(), expect_prompt("one"), {"barrier": "release"},
                    text_update("work in progress"), "exit")
        owner = asyncio.create_task(self.message("opener"))
        await self.at_barrier()
        await self.until(lambda: self.transport.replies)
        (self.directory / "release").touch()
        await asyncio.wait_for(owner, 4)
        await self.until(lambda: any("结果未知" in str(card) for _, card in self.transport.updates))
        anchor, card = self.transport.updates[-1]
        self.assertEqual(anchor, "running-card")
        self.assertIn("结果未知", str(card))
        self.assertIn("work in progress", str(card))

    async def test_delayed_preparation_cannot_start_another_turn_after_idle_aba(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("one"), response("one"))
        preparing = asyncio.Event()
        release = asyncio.Event()
        original = self.app._input_preparer.prepare

        async def prepare(**kwargs):
            if kwargs["source_message"].id == "slow":
                preparing.set()
                await release.wait()
            return await original(**kwargs)

        with patch.object(self.app._input_preparer, "prepare", prepare):
            old = asyncio.create_task(self.message("slow"))
            await asyncio.wait_for(preparing.wait(), 4)
            await asyncio.wait_for(self.message("current"), 4)
            self.assertIsNone(self.runtime.active_turn(self.binding.id))
            release.set()
            await asyncio.wait_for(old, 4)
        notices = [text for anchor, text in self.transport.replies if anchor == "slow"]
        self.assertEqual(len(notices), 1)
        self.assertIn("状态已变化", notices[0])
        self.assertNotIn(("slow", "Typing"), self.transport.reactions)

    async def test_cancellation_between_dispatch_and_receipt_handoff_releases_terminal(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("one"), {"barrier": "release"},
                    text_update("settled"), response("one"))
        opened = self.runtime._delivery.opened

        def cut_handoff(segment):
            opened(segment)
            asyncio.get_running_loop().call_soon(owner.cancel)

        with patch.object(self.runtime._delivery, "opened", cut_handoff):
            owner = asyncio.create_task(self.message("opener"))
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(owner, 4)
        await self.at_barrier()
        self.assertEqual(self.transport.reactions, [])
        (self.directory / "release").touch()
        await self.until(lambda: ("opener", "settled") in self.transport.replies)
        self.assertEqual(self.transport.reactions, [("opener", "DONE")])
