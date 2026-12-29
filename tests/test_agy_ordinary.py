import asyncio
import json
import os
import sqlite3
from contextlib import ExitStack
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from lark_channel import OutboundPost, OutboundSender

from netizen_cli.bindings import BindingTurnSettings
from netizen_cli.domain import FeishuScope, ScheduledConversation, ScheduledOrigin, ScopeKind
from netizen_cli.process_messages import Created, Ok
from netizen_cli.runtime.agy.models import apply_opening_settings
from netizen_cli.runtime.contracts import InputResultUnknown, RuntimeClosed, ThreadActivityChanged
from netizen_cli.schedules.models import ScheduleRule
from netizen_cli.worktrees.policy import WorkspacePolicy
from tests.support.agy_channel import AgyChannelFixture
from tests.support.channel_cards import elements
from tests.support.channel_messages import PNG
from tests.support.channel_results import sent_result
from tests.test_agy_catalog import page
from tests.test_agy_execution import DAEMON, ERROR, UNFINISHED_NOTE, USAGE, expect_prompt, response, text_update, update_batch
from tests.test_agy_process import FILE_STORAGE, INITIALIZE, LOGIN_ERROR, ScriptedAcpTest, handshake
from tests.test_agy_session_resources import configs


class ScheduledOpeningTests(AgyChannelFixture, ScriptedAcpTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.channel()
        plan = self.store.schedules.create(workspace=WorkspacePolicy(), name="plan", instructions="work", project_alias="test",
            app_id="cli_test", chat_id="chat", schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
            request_id="scheduled", now=100)
        self.run_id = self.store.schedules.claim_due(plan.plan_id, app_id="cli_test", now=160).run.id
        self.store.schedules.set_run(self.run_id, phase="publishing_topic", root_message_id="root", topic_id="topic",
                                     origin_message_id="seed")
        self.scheduled = self.store.create_scheduled_binding(run_id=self.run_id,
            scope=FeishuScope("cli_test", "chat", ScopeKind.TOPIC, "topic"))
        self.origin = ScheduledOrigin("cli_test", "chat", "seed", ScheduledConversation("topic"), plan.plan_id, self.run_id)

    async def submit_initial(self):
        return await self.runtime.submit_initial(run_id=self.run_id, binding=self.scheduled, cwd=self.directory,
            input="scheduled", owner_id="scheduler", origin=self.origin)

    async def check_registered_failure(self, target, method):
        self.script(*self.new_session())
        client = (await self.runtime.process.acquire()).client
        with (patch.object(client, "prompt") as prompt, patch.object(client, "close_session") as close,
              patch.object(target, method, side_effect=sqlite3.OperationalError("write failed")),
              self.assertRaisesRegex(sqlite3.OperationalError, "write failed")):
            await self.submit_initial()
        prompt.assert_not_called()
        close.assert_not_called()
        self.assertEqual(self.store.get(self.scheduled.id).native_thread_id, "s")
        stream = self.runtime.attached["s"]
        self.assertFalse(self.runtime.pending_metadata)
        self.assertIsNone(stream.segment)
        self.assertIsNone(self.runtime._host.current(self.scheduled.id))
        run = self.store.schedules.get_run(self.run_id)
        self.assertEqual((run.barrier, run.error_code), ("released", "input_rejected"))
        await self.runtime.activate_exact(self.scheduled.id)
        self.assertIs(self.runtime.attached["s"], stream)
        self.assertEqual(self.store.get(self.scheduled.id).working_cwd, str(self.directory))

    async def test_workspace_sync_failure_keeps_registered_session_for_retry(self):
        await self.check_registered_failure(self.store, "sync_native_workspace")

    async def test_run_handoff_failure_keeps_registered_session_for_retry(self):
        await self.check_registered_failure(self.runtime.run_handoff, "register")

    async def test_shutdown_during_initialize_releases_the_run_before_creation(self):
        self.steps(INITIALIZE, {"barrier": "initialized"}, {"reply": "initialize", "result": handshake()},
                   *self.login(), *page())
        owner = asyncio.create_task(self.submit_initial())
        await self.at_barrier()
        self.runtime.close_admission()
        (self.directory / "initialized").touch()
        with self.assertRaises(RuntimeClosed):
            await owner
        # The peer expects list after the login check, without creating a Binding session.
        await (await self.runtime.process.acquire()).client.list_sessions()
        run = self.store.schedules.get_run(self.run_id)
        self.assertEqual((run.barrier, run.error_code), ("released", "input_rejected"))
        self.assertIsNone(self.store.get(self.scheduled.id).native_thread_id)
        self.assertIsNone(self.store.scheduled_initial_reservation(self.scheduled.id))

    async def test_lost_creation_response_keeps_the_run_unknown(self):
        self.script({"expect": "session/new"}, "exit")
        with self.assertRaises(InputResultUnknown):
            await self.submit_initial()
        run = self.store.schedules.get_run(self.run_id)
        self.assertEqual((run.barrier, run.error_code), ("unknown", "initial_start_unknown"))
        self.assertTrue(self.runtime.uncertain_attachment(self.scheduled.id))
        self.assertEqual(self.store.scheduled_initial_reservation(self.scheduled.id), self.run_id)


class AgyChannelTests(AgyChannelFixture, ScriptedAcpTest):
    async def test_new_session_login_rejection_marks_process_and_does_not_retry_input(self):
        await self.channel()
        self.script({"expect": "session/new"}, {"reply": "session/new", "error": LOGIN_ERROR})
        await self.message("denied")
        self.assertIn("没有读到有效的 agy 登录", str(self.transport.replies))
        self.assertEqual(self.runtime.process.generation_to_replace(), 1)
        self.assertIsNone(self.store.get(self.binding.id).native_thread_id)
        self.assertEqual(self.modes(), [None])

    async def test_file_fallback_leaves_replies_unchanged_and_each_process_starts_native(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("cancel"), response("cancel", "cancelled"),
                    expect_prompt("one"), text_update("first"), response("one"),
                    expect_prompt("two"), text_update("second"), response("two"), fallback=True)
        for anchor in ("cancel", "one", "two"):
            await self.message(anchor)
            self.assertTrue(await self.runtime.wait_idle(5))
        self.assertEqual(self.transport.replies, [
            ("cancel", "任务已中断。"), ("one", "first"), ("two", "second")])
        self.replace_executable()
        self.script(*page({"sessionId": "s", "cwd": str(self.directory)}),
                    {"expect": "session/resume"}, {"reply": "session/resume", "result": {}},
                    expect_prompt("three"), text_update("third"), response("three"), fallback=True)
        await self.message("three")
        self.assertTrue(await self.runtime.wait_idle(5))
        self.assertEqual(self.transport.replies[-1], ("three", "third"))
        self.assertEqual(self.modes(), [None, "1", None, "1"])

    async def test_user_selected_file_storage_has_one_start(self):
        with patch.dict(os.environ, {FILE_STORAGE: "1"}):
            await self.channel()
        self.script(*self.new_session(), expect_prompt("one"), text_update("done"), response("one"))
        await self.message("one")
        self.assertTrue(await self.runtime.wait_idle(5))
        self.assertEqual(self.transport.replies, [("one", "done")])
        self.assertEqual(self.modes(), ["1"])

    async def rejected_opener(self, cards):
        await self.channel(cards=cards)
        self.script(*self.new_session(), expect_prompt("one"), {"barrier": "release"}, {"reply": "one", "error": ERROR})
        owner = asyncio.create_task(self.message("opener"))
        await self.at_barrier()
        if cards:
            await self.until(lambda: self.transport.replies)
            self.assertEqual([anchor for anchor, _ in self.transport.replies], ["opener"])
        await self.until(lambda: self.transport.reactions)
        self.assertEqual(self.transport.reactions, [("opener", "Typing")])
        self.assertEqual(self.transport.reaction_removals, [])
        (self.directory / "release").touch()
        await asyncio.wait_for(owner, 4)
        await self.runtime._delivery.drain()
        notices = [(anchor, str(value)) for anchor, value in self.transport.replies + self.transport.updates
                   if "synthetic rejection" in str(value)]
        (anchor, notice), = notices
        self.assertEqual(anchor, "running-card" if cards else "opener")
        self.assertIn("任务未完成：synthetic rejection", notice)
        self.assertIn("/config", notice)
        self.assertNotIn("Codex", notice)
        self.assertEqual(self.transport.reactions, [("opener", "Typing"), ("opener", "ERROR")])
        self.assertEqual([anchor for anchor, _ in self.transport.reaction_removals], ["opener"])
        self.assertIsNone(self.runtime.active_turn(self.binding.id))

    async def test_rejected_opener_has_one_plain_failure(self):
        await self.rejected_opener(False)

    async def test_rejected_opener_finishes_the_open_card_once(self):
        await self.rejected_opener(True)

    async def test_unrecognized_stop_reason_reports_unknown_once_and_allows_a_new_segment(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("open"), response("open", "new-native-reason"),
                    expect_prompt("next"), text_update("recovered"), response("next"))
        await self.message("opening")
        await self.runtime._delivery.drain()
        self.assertIsNone(self.runtime.active_turn(self.binding.id))
        (mid, notice), = self.transport.replies
        self.assertEqual(mid, "opening")
        self.assertIn("结果未知", notice)
        self.assertNotIn("/config", notice)
        self.assertNotIn("进程已退出", notice)
        self.assertEqual([mid for mid, _ in self.transport.reaction_removals], ["opening"])
        await self.message("next")
        await self.runtime._delivery.drain()
        self.assertEqual(self.transport.replies[-1], ("next", "recovered"))

    async def test_unreadable_steer_does_not_override_the_final_valid_opening_reply(self):
        await self.channel(cards=True)
        self.script(*self.new_session(), expect_prompt("open"), expect_prompt("steer"),
                    response("steer", "new-native-reason"), {"barrier": "release"}, text_update("final answer"), response("open"))
        owner = asyncio.create_task(self.message("opening"))
        await self.until(lambda: self.transport.reactions)
        try:
            await self.message("steer")
            await self.at_barrier()
            self.assertIsNotNone(self.runtime.active_turn(self.binding.id))
            self.assertEqual(self.transport.updates, [])
            self.assertIn("无法确认", [text for mid, text in self.transport.replies if mid == "steer"][0])
        finally:
            (self.directory / "release").touch()
            await asyncio.wait_for(owner, 4)
        await self.runtime._delivery.drain()
        self.assertIsNone(self.runtime.active_turn(self.binding.id))
        (mid, final), = self.transport.updates
        self.assertEqual(mid, "running-card")
        self.assertIn("final answer", str(final))
        self.assertNotIn("结果未知", str(final))

    async def test_rejected_opening_removes_its_running_reaction_while_another_prompt_is_outstanding(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("open"), expect_prompt("steer"),
                    {"reply": "open", "error": ERROR}, {"barrier": "release"}, response("steer"))
        owner = asyncio.create_task(self.message("opening"))
        await self.until(lambda: self.transport.reactions)
        joined = asyncio.create_task(self.message("steer"))
        try:
            await owner
            await self.until(lambda: self.transport.reaction_removals)
            self.assertIsNotNone(self.runtime.active_turn(self.binding.id))
        finally:
            (self.directory / "release").touch()
            await joined
        await self.runtime._delivery.drain()
        self.assertEqual([mid for mid, _ in self.transport.reaction_removals], ["opening"])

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

    async def test_unfinished_note_is_a_trailing_quote_in_the_card_result(self):
        await self.channel(cards=True)
        self.script(*self.new_session(), expect_prompt("one"), DAEMON, {"barrier": "release"},
                    text_update("answer"), response("one"))
        owner = asyncio.create_task(self.message("opener"))
        await self.at_barrier()
        await self.until(lambda: self.transport.replies)
        (self.directory / "release").touch()
        await owner
        await self.runtime._delivery.drain()
        (anchor, card), = self.transport.updates
        self.assertEqual(anchor, "running-card")
        answers = [item["content"] for item in elements(card["body"], "markdown") if "后台还有" in item["content"]]
        self.assertEqual(answers, ["answer\n\n" + UNFINISHED_NOTE.format(1)])

    async def test_unfinished_note_is_a_trailing_quote_in_the_post_and_survives_an_empty_answer(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("empty"), DAEMON, response("empty"),
                    expect_prompt("limited"), text_update("answer"), response("limited", "max_tokens"))
        for anchor in ("empty", "limited"):
            await self.message(anchor)
            await self.runtime._delivery.drain()
        driver = AsyncMock()
        driver.reply_message.return_value = {"code": 0, "data": {"message_id": "result"}}
        sender = OutboundSender(driver)
        for anchor, body in self.transport.replies:
            await sender.send(OutboundPost(markdown=body), receive_id="oc_direct", reply_to=anchor)
        posts = [call.kwargs for call in driver.reply_message.await_args_list]
        self.assertEqual([(p["message_id"], p["msg_type"]) for p in posts], [("empty", "post"), ("limited", "post")])
        note = UNFINISHED_NOTE.format(1)
        for post, expected in zip(posts, (note, "answer\n\n已达到输出长度上限。\n\n" + note), strict=True):
            self.assertEqual(json.loads(post["content"])["zh_cn"]["content"], [[{"tag": "md", "text": expected}]])

    async def test_rejected_steer_only_reports_to_its_message_while_opener_runs(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("one"), expect_prompt("steer"), {"reply": "steer", "error": ERROR},
                    {"barrier": "release"}, text_update("final body"), response("one"))
        owner = asyncio.create_task(self.message("opener"))
        await self.until(lambda: self.runtime.active_turn(self.binding.id))
        await asyncio.wait_for(self.message("steer"), 4)
        self.assertEqual(self.transport.replies, [("steer", "synthetic rejection")])
        self.assertEqual(self.transport.reactions, [("opener", "Typing")])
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
        await asyncio.wait_for(self.runtime._delivery.drain(), 4)
        self.assertEqual(self.transport.reactions, [("opener", "Typing"), ("opener", "DONE")])

    async def test_gates_rechecked_after_native_attachment_before_first_prompt(self):
        await self.channel()
        self.script(*self.new_session({"barrier": "release"}),
                    {"expect": "session/close", "params": {"sessionId": "s"}}, {"reply": "session/close", "result": {}})
        owner = asyncio.create_task(self.message("opener"))
        await self.at_barrier()
        self.blocked.return_value = True
        (self.directory / "release").touch()
        await asyncio.wait_for(owner, 4)
        self.assertIsNone(self.store.get(self.binding.id).native_thread_id)
        self.assertFalse(self.runtime.attached)
        self.assertEqual(self.transport.reactions, [])
        self.assertIn("会话状态正在变更", self.transport.replies[0][1])

    def new_binding(self, settings=None):
        return self.store.create_channel_binding(scope=self.store.get_scope(self.binding.scope_key).scope,
            project_alias="test", creator_id="ou_user", turn_settings=settings, task_feedback=self.binding.task_feedback)

    async def switched_during_creation(self, settings):
        await self.channel()
        target = self.new_binding(settings)
        self.script(*self.new_session({"barrier": "release"}),
                    {"expect": "session/close", "params": {"sessionId": "s"}}, {"reply": "session/close", "result": {}}, "exit")
        owner = asyncio.create_task(self.message("opener"))
        await self.at_barrier()
        connection = await self.runtime.process.acquire()
        self.new_binding()
        with patch.object(connection.client, "prompt") as prompt, patch.object(
                connection.client, "close_session", wraps=connection.client.close_session) as close:
            (self.directory / "release").touch()
            await asyncio.wait_for(owner, 4)
            prompt.assert_not_called()
            close.assert_called_once_with(session_id="s")
        await asyncio.wait_for(self.runtime.process.wait_for_exit(connection.generation), 4)
        self.assertIn("当前会话已切换", self.transport.replies[0][1])
        self.assertIsNone(self.store.get(target.id).native_thread_id)
        self.script({"expect": "session/new"}, {"reply": "session/new", "result": {
            "sessionId": "fresh", "configOptions": configs("b")}}, expect_prompt("retry", "fresh"), response("retry"))
        self.assertIsNone((await self.runtime.activate_exact(target.id)).native_thread_id)
        await self.message("retry")
        self.assertEqual(self.store.get(target.id).native_thread_id, "fresh")
        self.assertEqual(len(self.starts()), 2)

    async def test_switch_during_creation_keeps_binding_lazy_across_restart(self):
        await self.switched_during_creation(None)

    async def test_switch_during_creation_with_settings_keeps_binding_lazy_across_restart(self):
        await self.switched_during_creation(BindingTurnSettings("b", "small", "default"))

    async def drift_before_dispatch(self, *, existing):
        await self.channel()
        target = self.new_binding(BindingTurnSettings("b", "small", "default"))
        creation = self.new_session()
        creation[-1]["result"]["configOptions"] = configs("b")
        self.script(*creation, *([expect_prompt("first"), response("first")] if existing else []),
                    {"expect": "session/list"},
                    {"update": {"sessionUpdate": "config_option_update", "configOptions": configs("a")}},
                    {"reply": "session/list", "result": {"sessions": []}},
                    *([] if existing else [{"expect": "session/close"}, {"reply": "session/close", "result": {}}]))
        if existing:
            await self.message("first")
            await self.runtime._delivery.drain()
        configured, release = asyncio.Event(), asyncio.Event()

        async def configure(*args):
            await apply_opening_settings(*args)
            configured.set()
            await release.wait()

        client = (await self.runtime.process.acquire()).client
        with (patch("netizen_cli.runtime.agy.ordinary.apply_opening_settings", configure),
              patch.object(client, "prompt") as prompt, patch.object(client, "close_session", wraps=client.close_session) as close):
            async with asyncio.timeout(5):
                owner = asyncio.create_task(self.message("drift"))
                await configured.wait()
                await client.list_sessions()
                release.set()
                await owner
            prompt.assert_not_called()
            self.assertEqual(close.call_count, int(not existing))
        self.assertEqual(self.store.get(target.id).native_thread_id, "s" if existing else None)
        self.assertEqual(self.transport.replies[-1], ("drift", "无法确认模型设置，本条消息未发送。请重发或通过 /config 修改。"))

    async def test_model_drift_before_first_prompt_closes_provisional_session(self):
        await self.drift_before_dispatch(existing=False)

    async def test_model_drift_before_next_segment_refuses_only_that_input(self):
        await self.drift_before_dispatch(existing=True)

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
            await asyncio.wait_for(typing.wait(), 4)
            self.assertIsNotNone(self.runtime.active_turn(self.binding.id))
            (self.directory / "release").touch()
            await self.until(lambda: self.runtime.active_turn(self.binding.id) is None)
            self.assertEqual(len(self.transport.replies), 1)
            self.assertEqual(self.transport.updates, [])
            release.set()
            await owner
            await self.runtime._delivery.drain()
        self.assertEqual(self.transport.reactions, [("opener", "Typing"), ("opener", "DONE")])
        self.assertEqual([anchor for anchor, _ in self.transport.updates], ["running-card"])
        self.assertEqual([anchor for anchor, _ in self.transport.reaction_removals], ["opener"])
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
                if during_post:
                    send.assert_awaited_once()
                    self.assertFalse(returned.is_set())
                    late.set()
                    await asyncio.wait_for(returned.wait(), 4)
                await self.until(lambda: any(anchor == "next" for anchor, _ in self.transport.replies))
                if not during_post:
                    self.assertTrue(lookup_cancelled.is_set())
                    send.assert_not_awaited()
                self.assertIn(("next", "Typing"), self.transport.reactions)
            finally:
                late.set()
                (self.directory / "release").touch()
                await asyncio.wait_for(owner, 4)
            await self.runtime._delivery.drain()
        expected = ["running-card", "late-background-card", "second-card"] if during_post else ["running-card", "second-card"]
        self.assertEqual([anchor for anchor, _ in self.transport.updates], expected)
        self.assertEqual(len(self.transport.reactions), 4)
        for message in ("first", "next"):
            self.assertEqual([emoji for anchor, emoji in self.transport.reactions if anchor == message], ["Typing", "DONE"])

    async def test_supersession_cancels_a_pending_destination_lookup_before_publication(self):
        await self.supersede_background(during_post=False)

    async def test_supersession_uses_the_receipt_of_a_started_post_to_finish_only_that_card(self):
        await self.supersede_background(during_post=True)

    async def test_shutdown_timeout_preserves_feedback_before_display_registration(self):
        await self.channel()
        self.transport.send_results.append(sent_result("background", chat_id="oc_direct"))
        self.script(*self.new_session(), expect_prompt("first"), response("first"),
                    *update_batch(text_update("wake"), USAGE),
                    expect_prompt("second"), {"expect": "session/cancel"}, response("second", "cancelled"))
        await self.message("first")
        await self.runtime._delivery.drain()
        stream = self.runtime.attached["s"]
        sending, release = asyncio.Event(), asyncio.Event()
        send = self.transport.send

        async def background_send(*args, **kwargs):
            sending.set()
            await release.wait()
            return await send(*args, **kwargs)

        with (patch.object(self.transport, "send", background_send),
              patch("netizen_cli.runtime.agy.execution.BACKGROUND_IDLE_GRACE_SECONDS", 0)):
            async with asyncio.timeout(8):
                try:
                    await stream.connection.client.list_sessions()
                    await sending.wait()
                    second = asyncio.create_task(self.message("second"))
                    await self.until(lambda: stream.segment and stream.segment.execution.origin is not None)
                    turn_id = stream.segment.execution.target.turn_id
                    self.runtime.close_admission()
                    await self.runtime.interrupt_all()
                    await second
                    self.assertIsNone(stream.segment)
                    self.assertFalse(await self.runtime.wait_idle(0))
                    self.assertFalse(any(key.turn_id == turn_id for key in self.app._progress_cards._sessions))
                    await self.app.close()
                finally:
                    release.set()
                await self.runtime._delivery.drain()
        replies = [text for anchor, text in self.transport.replies if anchor == "second"]
        self.assertTrue(any("任务已中断" in text or "结果未知" in text for text in replies), replies)

    async def test_background_stop_ends_its_card_and_later_execution_opens_another(self):
        await self.channel(cards=True)
        sync = {"reply": "session/list", "result": {"sessions": []}}
        self.script(*self.new_session(), expect_prompt("one"), {"batch": [response("one"), text_update("first wake")]},
                    {"expect": "session/list"}, {"batch": [text_update(" latest text"),
                        {"update": {"sessionUpdate": "usage_update", "used": 1, "size": 2}}, sync]},
                    {"expect": "session/cancel", "params": {"sessionId": "s"}}, {"expect": "session/list"},
                    {"batch": [text_update("second wake"), sync]})
        for mid in ("first-wake-card", "second-wake-card"):
            self.transport.send_results.append(sent_result(mid, chat_id="oc_direct"))
        await asyncio.wait_for(self.message("first"), 4)
        stream = self.runtime.attached["s"]
        await self.until(lambda: self.transport.send_calls)
        first_key = stream.snapshot().turn_id
        await stream.connection.client.list_sessions()
        self.assertEqual(stream.snapshot().turn_id, first_key)
        await asyncio.wait_for(self.message("stop", "/stop"), 4)
        self.assertIn("无法确认", self.transport.replies[-1][1])
        self.assertIsNone(stream.snapshot())
        await stream.connection.client.list_sessions()
        await self.runtime._delivery.drain()
        self.assertNotEqual(stream.snapshot().turn_id, first_key)
        final = dict(self.transport.updates)["first-wake-card"]
        self.assertEqual(final["header"]["title"]["content"], "后台活动已停止更新")
        self.assertIn("first wake latest text", str(final))
        self.assertNotIn("second wake", str(final))
        self.assertIn("second wake", str(self.transport.send_calls[-1][1].card))

    async def test_idle_wake_finishes_its_card_with_the_full_last_run_in_place(self):
        await self.channel(cards=True)
        answer = "final " * 100 + "end"
        self.script(*self.new_session(), expect_prompt("one"),
                    {"batch": [response("one"), text_update("earlier"),
                               text_update("private", kind="agent_thought_chunk"), text_update("\n " + answer + "\n")]},
                    *update_batch(USAGE), *update_batch(text_update("later")))
        for mid in ("wake-card", "next-card"):
            self.transport.send_results.append(sent_result(mid, chat_id="oc_direct"))
        await self.message("one")
        stream = self.runtime.attached["s"]
        await self.runtime._delivery.drain()
        await self.until(lambda: self.transport.send_calls)
        first = stream.snapshot().turn_id
        with (patch("netizen_cli.runtime.agy.execution.BACKGROUND_IDLE_GRACE_SECONDS", 0),
              patch.object(self.app, "_present_run_end") as run_end):
            await stream.connection.client.list_sessions()
            await self.until(lambda: stream.snapshot() is None)
            await self.runtime._delivery.drain()
            run_end.assert_not_called()
        wake_finals = [card for mid, card in self.transport.updates if mid == "wake-card"]
        self.assertEqual([card["header"]["title"]["content"] for card in wake_finals], ["后台活动已完成"])
        final, = wake_finals
        result, = [block for block in elements(final["body"], "column_set") if block.get("element_id") == "turnanswerv1"]
        self.assertEqual([row["content"] for row in elements(result, "markdown")], [answer])
        self.assertEqual(str(final).count(answer), 1)  # Only Result carries the full text.
        self.assertEqual(str(final).count("final "), answer.count("final "))
        self.assertIn("earlier", str(final))
        self.assertNotIn("private", str(final))
        self.assertEqual(len(self.transport.send_calls), 1)
        self.assertTrue(all(anchor == "one" for anchor, _ in self.transport.replies + self.transport.reactions))
        await stream.connection.client.list_sessions()
        await self.runtime._delivery.drain()
        self.assertNotEqual(stream.snapshot().turn_id, first)
        self.assertIn("later", str(self.transport.send_calls[-1][1].card))

    async def test_idle_wake_uploads_local_image_once_for_card_and_plain_fallback(self):
        await self.channel(cards=True)
        image = self.directory / "result.png"
        image.write_bytes(PNG)
        answer = f"![first](result.png) ![second]({image}) <at id=all></at>"
        self.script(*self.new_session(), expect_prompt("one"), response("one"),
                    *update_batch(text_update(answer)), *update_batch(USAGE))
        await self.message("one")
        await self.runtime._delivery.drain()
        stream = self.runtime.attached["s"]
        self.transport.send_results.extend(sent_result(mid, chat_id="oc_direct") for mid in ("wake", "fallback"))
        await stream.connection.client.list_sessions()
        await self.runtime._delivery.drain()
        self.transport.fail_card_updates = True
        with (patch("netizen_cli.runtime.agy.execution.BACKGROUND_IDLE_GRACE_SECONDS", 0),
              patch("netizen_cli.channel.reply_presenter._TERMINAL_CARD_RETRY_SECONDS", 0),
              patch.object(self.app, "_present_run_end") as run_end,
              patch.object(self.app, "_task_completion_files") as files,
              self.assertLogs("netizen_cli.channel.reply_presenter", level="ERROR")):
            await stream.connection.client.list_sessions()
            await self.until(lambda: stream.snapshot() is None)
            await self.runtime._delivery.drain()
            run_end.assert_not_called()
            files.assert_not_called()
        (source, kind), = self.transport.upload_calls
        self.assertEqual((source.buffer, kind), (PNG, "image"))
        cards = [card for mid, card in self.transport.updates if mid == "wake"]
        self.assertTrue(cards)
        (_, plain, _), = self.transport.send_calls[1:]
        for body in [*map(str, cards), plain]:
            self.assertIn("![first](img_uploaded_1) ![second](img_uploaded_1)", body)
            self.assertNotIn("result.png", body)
            self.assertNotIn("<at", body)

    async def test_idle_wake_finishes_process_message_with_only_earlier_progress_and_sends_answer_once(self):
        await self.channel()
        boundary = text_update("private", kind="agent_thought_chunk")
        self.script(*self.new_session(), expect_prompt("open"), response("open"),
                    *update_batch(text_update("first row"), boundary, text_update("wake answer"), boundary),
                    *update_batch(USAGE))
        await self.message("open")
        await self.runtime._delivery.drain()
        stream = self.runtime.attached["s"]
        port = SimpleNamespace(create=AsyncMock(return_value=Created("cot", "process")),
                               update=AsyncMock(return_value=Ok()), complete=AsyncMock(return_value=Ok()))
        self.app._progress_cards._process_port = port
        self.transport.send_results.append(sent_result("answer", chat_id="oc_direct"))
        await stream.connection.client.list_sessions()
        await self.until(lambda: port.update.await_count)
        self.assertIn("wake answer", str(port.update.await_args.args[-1]))
        with patch("netizen_cli.runtime.agy.execution.BACKGROUND_IDLE_GRACE_SECONDS", 0):
            await stream.connection.client.list_sessions()
            await self.until(lambda: port.complete.await_count)
        await self.runtime._delivery.drain()
        self.assertIn("first row", str(port.update.await_args.args[-1]))
        self.assertNotIn("wake answer", str(port.update.await_args.args[-1]))
        port.complete.assert_awaited_once_with("cot", "process", "done")
        self.assertEqual([body for _, body, _ in self.transport.send_calls], ["wake answer"])

    async def check_unknown_notice_order(self, order, cards):
        await self.channel(cards=cards)
        exit_gate = self.directory / ("exit-" + "-".join(order) + str(cards))
        port = SimpleNamespace(create=AsyncMock(return_value=Created("cot", "process")),
                               update=AsyncMock(return_value=Ok()), complete=AsyncMock(return_value=Ok()))
        self.app._progress_cards._process_port = port
        self.app._progress_cards._poll_seconds = 0.01
        self.script(*self.new_session(), expect_prompt("opening"), expect_prompt("joined"), DAEMON, "disconnect",
                    {"barrier": exit_gate.name}, "exit")
        client = (await self.runtime.process.acquire()).client
        prompt = client.prompt
        release = [asyncio.Event(), asyncio.Event()]
        failed = asyncio.Event()
        pending = iter(release)

        async def delayed_prompt(**kwargs):
            gate = next(pending)
            try:
                return await prompt(**kwargs)
            except (ConnectionError, EOFError):
                failed.set()
                await gate.wait()
                raise

        def notices():
            return [(anchor, body) for anchor, body in self.transport.replies if isinstance(body, str)]

        async with asyncio.timeout(8):
            with patch.object(client, "prompt", side_effect=delayed_prompt):
                opening = asyncio.create_task(self.message("opening"))
                await self.until(lambda: self.transport.reactions)
                joined = asyncio.create_task(self.message("joined"))
                try:
                    await failed.wait()
                    await self.until(lambda: self.transport.replies if cards else port.update.await_count)
                    for event in order:
                        if event == "loss":
                            # Release the opening error while the joined write is still pending.
                            release[0].set()
                            await opening
                            release[1].set()
                            await joined
                            if event == order[0]:
                                self.assertEqual([anchor for anchor, _ in notices()], ["joined"])
                                self.assertIsNotNone(self.runtime.active_turn(self.binding.id))
                        elif event == "exit":
                            exit_gate.touch()
                            await self.until(lambda: self.runtime.number is None)
                            await self.runtime._delivery.drain()
                        else:
                            await self.app.close()
                    shutdown_first = order.index("close") < order.index("exit")
                    reason = "服务正在停止" if shutdown_first else "执行进程已退出"
                    joined_reason = ("连接中断，无法确认这条消息的处理结果。" if order.index("loss") < order.index("exit")
                                     else "执行进程已退出，无法确认本条消息是否已被处理。")
                    expected = [("joined", joined_reason)]
                    if shutdown_first or not cards:
                        expected.append(("opening", f"{reason}，本次执行的结果未知。"))
                    self.assertCountEqual(notices(), expected)
                    if cards:
                        headings = [card["header"]["title"]["content"] for _, card in self.transport.updates]
                        self.assertEqual([h for h in headings if "结果未知" in h], [f"{reason}，结果未知"])
                    else:
                        port.complete.assert_awaited_once_with("cot", "process", "timeout")
                finally:
                    exit_gate.touch()
                    for gate in release:
                        gate.set()
                    await asyncio.gather(opening, joined, return_exceptions=True)
                    await self.runtime.close()

    async def test_unknown_notice_ownership_across_loss_exit_and_close(self):
        for order in permutations(("loss", "exit", "close")):
            for cards in (False, True):
                with self.subTest(order=order, cards=cards):
                    await self.check_unknown_notice_order(order, cards)

    async def check_shutdown_display(self, cards):
        await self.channel(cards=cards)
        port = SimpleNamespace(create=AsyncMock(return_value=Created("cot", "process")),
                               update=AsyncMock(return_value=Ok()), complete=AsyncMock(return_value=Ok()))
        self.app._progress_cards._process_port = port
        self.app._progress_cards._poll_seconds = 0.01
        self.script(*self.new_session(), expect_prompt("one"), DAEMON, {"barrier": "hold"})
        owner = asyncio.create_task(self.message("one"))
        try:
            await self.at_barrier()
            await self.until(lambda: self.transport.replies if cards else port.update.await_count)
            self.runtime.close_admission()
            await self.app.close()
            self.assertIsNotNone(self.runtime.active_turn(self.binding.id))
            if cards:
                # The progress poller may refresh the running card before shutdown; only the last write is the final.
                self.assertEqual({mid for mid, _ in self.transport.updates}, {"running-card"})
                final = self.transport.updates[-1][1]
                self.assertEqual(final["header"]["title"]["content"], "服务正在停止，结果未知")
            else:
                port.complete.assert_awaited_once_with("cot", "process", "timeout")
            await self.runtime.close()
            notices = [(mid, text) for mid, text in self.transport.replies if "结果未知" in str(text)]
            self.assertEqual(notices, [("one", "服务正在停止，本次执行的结果未知。")])
        finally:
            await self.runtime.close()
            await asyncio.gather(owner, return_exceptions=True)

    async def test_shutdown_finishes_foreground_card(self):
        await self.check_shutdown_display(True)

    async def test_shutdown_finishes_foreground_process_message(self):
        await self.check_shutdown_display(False)

    async def test_service_stop_retires_a_wake_and_late_output_cannot_reopen_it(self):
        await self.channel(cards=True)
        self.script(*self.new_session(), expect_prompt("one"), response("one"),
                    *update_batch(text_update("wake"), USAGE), *update_batch(text_update("late"), USAGE))
        self.transport.send_results.append(sent_result("wake-card", chat_id="oc_direct"))
        await self.message("one")
        stream = self.runtime.attached["s"]
        await stream.connection.client.list_sessions()
        await self.runtime._delivery.drain()
        timer = stream.segment.idle_check
        self.runtime.close_admission()
        await stream.connection.client.list_sessions()
        await self.runtime._delivery.drain()
        self.assertTrue(timer.cancelled())
        self.assertIsNone(stream.snapshot())
        self.assertEqual(len(self.transport.send_calls), 1)
        final, = [card for mid, card in self.transport.updates if mid == "wake-card"]
        self.assertEqual(final["header"]["title"]["content"], "后台活动已停止更新")

    async def test_stopping_a_second_wake_cannot_revoke_the_first_cards_final_write(self):
        await self.channel(cards=True)
        cancel = {"expect": "session/cancel", "params": {"sessionId": "s"}}
        self.script(*self.new_session(), expect_prompt("one"), {"batch": [response("one"), text_update("first wake")]},
                    cancel, {"expect": "session/list"}, {"batch": [text_update("second wake"),
                        {"reply": "session/list", "result": {"sessions": []}}]}, cancel)
        posting, release, second_ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
        finish = self.app.handle_turn_superseded

        async def post(chat, card, opts):
            posting.set()
            await release.wait()
            return sent_result("first-wake-card", chat_id=chat)

        async def end(event):
            await finish(event)
            if event.key.turn_id != first:
                second_ended.set()

        with (patch.object(self.transport, "send", side_effect=post) as sends,
              patch.object(self.app, "handle_turn_superseded", end)):
            async with asyncio.timeout(4):
                try:
                    await self.message("first")
                    await posting.wait()
                    stream = self.runtime.attached["s"]
                    first = stream.snapshot().turn_id
                    await self.message("first-stop", "/stop")
                    await stream.connection.client.list_sessions()
                    self.assertNotEqual(stream.snapshot().turn_id, first)
                    await self.message("second-stop", "/stop")
                    await second_ended.wait()
                finally:
                    release.set()
                await self.runtime._delivery.drain()
            sends.assert_awaited_once()
        updates = [card for mid, card in self.transport.updates if mid == "first-wake-card"]
        self.assertEqual(len(updates), 1)
        self.assertIn("后台活动已停止更新", str(updates[0]))
        self.assertIn("first wake", str(updates[0]))
        self.assertNotIn("second wake", str(updates[0]))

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
        self.assertEqual(self.transport.reactions, [("steer", "OnIt"), ("opener", "Typing")])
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

    async def test_exit_flushes_unpolled_background_text_to_its_open_card(self):
        await self.channel(cards=True)
        self.transport.send_results.append(sent_result("wake-card", chat_id="oc_direct"))
        self.script(*self.new_session(), expect_prompt("one"), response("one"), text_update("wake"),
                    {"barrier": "exit"}, text_update(" latest"), "exit")
        await self.message("one")
        await self.at_barrier()
        await self.runtime._delivery.drain()
        self.assertEqual(len(self.transport.send_calls), 1)
        with patch.object(self.app, "_present_run_end") as run_end:
            (self.directory / "exit").touch()
            await self.until(lambda: any(mid == "wake-card" for mid, _ in self.transport.updates))
            await self.runtime._delivery.drain()
            run_end.assert_not_called()
        final = dict(self.transport.updates)["wake-card"]
        self.assertIn("结果未知", str(final))
        self.assertIn("wake latest", str(final))
        self.assertNotIn("<at", str(final))
        self.assertEqual([mid for mid, _ in self.transport.reactions], ["one", "one"])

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
        await self.until(lambda: self.transport.reactions)
        self.assertEqual(self.transport.reactions, [("opener", "Typing")])
        (self.directory / "release").touch()
        await self.until(lambda: ("opener", "settled") in self.transport.replies)
        await asyncio.wait_for(self.runtime._delivery.drain(), 4)
        self.assertEqual(self.transport.reactions, [("opener", "Typing"), ("opener", "DONE")])
