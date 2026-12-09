import asyncio
from unittest.mock import AsyncMock, Mock, patch

from netizen_cli.bindings import BindingStore, BindingTaskFeedback
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.runtime.agy.ordinary import AgyOrdinarySessions
from netizen_cli.runtime.contracts import ThreadActivityChanged
from tests.support.channel_fixtures import ChannelFixture, _assembled_channel
from tests.support.channel_messages import FakeMessage
from tests.support.channel_results import sent_result
from tests.test_agy_execution import ERROR, expect_prompt, response, text_update
from tests.test_agy_process import ScriptedAcpTest


class AgyChannelTests(ScriptedAcpTest):
    async def channel(self, *, cards=False):
        self.store = BindingStore()
        self.addCleanup(self.store.close)
        self.blocked = Mock(return_value=False)
        self.cancel_requests = Mock()
        with self.environment():
            self.runtime = AgyOrdinarySessions(self.store, defaults=ProgressCardSettings,
                prove_cwd=AsyncMock(return_value=self.directory), blocked_by_lifecycle=self.blocked,
                cancel_requests=self.cancel_requests)
        f = await self.enterAsyncContext(_assembled_channel(self.directory, self.directory, self.store,
            app_id="cli_test", project_alias="test", fixture_type=ChannelFixture, history=None, ordinary=self.runtime))
        self.runtime.attach_channel(f.app)
        self.addAsyncCleanup(self.runtime.close)
        self.app, self.transport = f.app, f.channel
        self.binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user", task_feedback=BindingTaskFeedback(
                completion_mention_enabled=False, progress_card_enabled=cards))
        if cards:
            self.transport.reply_results.append(sent_result("running-card", chat_id="oc_direct"))

    def new_session(self, *between):
        return [{"expect": "session/new", "params": {"cwd": str(self.directory)}}, *between,
                {"reply": "session/new", "result": {"sessionId": "s"}}]

    def message(self, anchor, text="fixture"):
        return self.app.handle_message(FakeMessage(text, message_id=anchor))

    async def until(self, predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)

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
        self.cancel_requests.assert_called_once()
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

    async def test_background_post_in_flight_is_superseded_before_next_card(self):
        await self.channel(cards=True)
        self.script(*self.new_session(), expect_prompt("one"), {"batch": [response("one"), text_update("wake")]},
                    expect_prompt("two"), {"barrier": "release"}, response("two"))
        posting = asyncio.Event()
        revoked = asyncio.Event()

        async def background_post(*args):
            posting.set()
            try:
                await asyncio.Future()
            finally:
                revoked.set()

        with patch.object(self.transport, "send", background_post):
            await asyncio.wait_for(self.message("first"), 4)
            await asyncio.wait_for(posting.wait(), 4)
            self.transport.reply_results.append(sent_result("second-card", chat_id="oc_direct"))
            owner = asyncio.create_task(self.message("next"))
            await self.at_barrier()
            await self.until(lambda: any(anchor == "next" for anchor, _ in self.transport.replies))
            self.assertTrue(revoked.is_set())
            self.assertNotIn(("next", "Typing"), self.transport.reactions)
            (self.directory / "release").touch()
            await asyncio.wait_for(owner, 4)
            await self.runtime._delivery.drain()
        self.assertEqual([anchor for anchor, _ in self.transport.updates], ["running-card", "second-card"])
        self.assertEqual(self.transport.reactions, [("first", "Typing"), ("first", "DONE"),
                                                   ("next", "Typing"), ("next", "DONE")])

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
