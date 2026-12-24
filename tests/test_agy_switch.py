import asyncio
from unittest.mock import patch

from acp.client import ClientSideConnection

from netizen_cli.bindings import BindingNotFound
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.prompt_inputs import PreparedPrompt
from netizen_cli.runtime.agy.process import LOGIN_REQUIRED, AgyUnavailable
from netizen_cli.runtime.contracts import InputRejected, ReleaseDisposition, StopDisposition, SubmitDisposition, ThreadLifecycleError
from tests.support.agy_channel import AgyChannelFixture
from tests.support.channel_messages import FakeMessage
from tests.support.channel_results import sent_result
from tests.test_agy_blocking import PERMISSION
from tests.test_agy_catalog import page
from tests.test_agy_execution import DAEMON, expect_prompt, response, text_update, update_batch
from tests.test_agy_lifecycle import CHILD, SOURCE, close
from tests.test_agy_process import INITIALIZE, LOGIN_ERROR, ScriptedAcpTest, handshake


COMMANDS = {"session": SOURCE, "update": {"sessionUpdate": "available_commands_update",
            "availableCommands": [{"name": "compact", "description": "Compact"}]}}


def prompt(session="s"):
    return expect_prompt(session, session), text_update("done", session), response(session)


class AgySwitchTests(AgyChannelFixture, ScriptedAcpTest):
    async def attach_pair(self, *steps):
        await self.channel()
        self.life = self.runtime.lifecycle
        self.process = self.runtime.process
        other = self.store.create_channel_binding(scope=FeishuScope("cli_test", "other", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user", task_feedback=self.binding.task_feedback)
        self.script(*self.new_session(), {"expect": "session/new"},
                    {"reply": "session/new", "result": {"sessionId": SOURCE}}, *steps)
        for binding in (self.binding, other):
            async with self.runtime.lock(binding.id):
                await self.runtime.attach_locked(binding.id, self.directory)
        self.a = await self.runtime.capture_submission_admission(self.binding.id)
        self.b = await self.runtime.capture_submission_admission(other.id)
        self.assertEqual(self.runtime.number, 1)

    def resume(self, session="s"):
        row = {"sessionId": session, "cwd": str(self.directory)}
        return (*page(row), {"expect": "session/resume", "params": row}, {"reply": "session/resume", "result": {}})

    async def submit(self, admission, generation):
        binding = self.store.get(admission.binding_id)
        session = binding.native_thread_id
        origin = FakeMessage("input", message_id=session, chat_id=self.store.get_scope(binding.scope_key).scope.chat_id)
        async with asyncio.timeout(5):
            write = await self.runtime.submit(binding=binding, cwd=None, input=PreparedPrompt("input"), owner_id="ou_user",
                origin=origin, admission=admission, context_commit=None, skill_names=())
            accepted = await write.wait_accepted()
            accepted.release_receipt_attempt()
            self.assertEqual((accepted.disposition, accepted.thread_id), (SubmitDisposition.STARTED, session))
            self.assertEqual(self.runtime.number, generation)
            self.assertEqual(self.runtime.attached[session].connection.generation, generation)
            await self.runtime._delivery.drain()
        self.assertEqual([text for mid, text in self.transport.replies if mid == session], ["done"])

    async def test_triggering_input_resumes_idle_session_with_its_captured_admission(self):
        await self.attach_pair(*page())
        self.replace_executable()
        self.script(*self.resume(), *prompt())
        # A directory read at the new installation still uses the original process.
        await (await self.process.acquire()).client.list_sessions()
        self.assertEqual(self.runtime.number, 1)
        await self.submit(self.a, 2)
        self.assertEqual(len(self.starts()), 2)
        self.assert_exited(self.starts()[0])

    async def test_resume_login_rejection_replaces_only_on_next_idle_input(self):
        await self.channel()
        self.store.assign_native_thread_id(self.binding.id, "s")
        self.script(*self.resume()[:-1], {"reply": "session/resume", "error": LOGIN_ERROR}, *page())
        admission = await self.runtime.capture_submission_admission(self.binding.id)
        with self.assertRaisesRegex(InputRejected, "没有读到有效的 agy 登录"):
            await self.submit(admission, 1)
        process = self.runtime.process
        self.assertEqual(process.generation_to_replace(), 1)
        await (await process.acquire()).client.list_sessions()
        self.assertEqual(self.modes(), [None])
        self.script(*self.resume(), *prompt())
        await self.submit(admission, 2)
        self.assertIsNone(process.generation_to_replace())
        self.assertEqual(self.modes(), [None, None])

    async def test_cold_workspace_login_rejection_waits_for_next_input_to_resume(self):
        await self.channel()
        self.store.assign_native_thread_id(self.binding.id, "s")
        self.script({"expect": "session/list"}, {"reply": "session/list", "error": LOGIN_ERROR}, *page())
        await self.message("denied")
        self.assertEqual(self.transport.replies, [("denied", LOGIN_REQUIRED + "本条消息未发送。")])
        self.assertEqual(self.runtime.process.generation_to_replace(), 1)
        await (await self.runtime.process.acquire()).client.list_sessions()
        self.assertEqual(self.modes(), [None])
        self.script(*self.resume(), *prompt())
        await self.submit(await self.runtime.capture_submission_admission(self.binding.id), 2)
        self.assertEqual(self.modes(), [None, None])

    async def test_prompt_login_rejection_defers_replacement_while_another_binding_is_busy(self):
        await self.attach_pair(expect_prompt("denied"), {"reply": "denied", "error": LOGIN_ERROR}, *prompt(SOURCE))
        await self.message("denied")
        self.assertTrue(await self.runtime.wait_idle(5))
        self.assertIn("Authentication required", str(self.transport.replies))
        self.assertEqual(self.process.generation_to_replace(), 1)
        self.script(*self.resume(), *prompt())
        async with self.runtime.lock(self.a.binding_id):
            await self.submit(self.b, 1)
        self.assertEqual(self.modes(), [None])
        await self.submit(await self.runtime.capture_submission_admission(self.a.binding_id), 2)
        self.assertEqual(self.modes(), [None, None])

    async def test_other_binding_submits_admission_captured_before_switch(self):
        await self.attach_pair()
        self.replace_executable()
        self.script(*self.resume(), *self.resume(SOURCE), *prompt(SOURCE))
        await self.runtime.activate_exact(self.a.binding_id)
        self.assertEqual(self.runtime.number, 2)
        await self.submit(self.b, 2)
        self.assertEqual(len(self.starts()), 2)

    async def during_switch(self, operation, *steps):
        await self.attach_pair({"barrier": "exit"})
        await self.at_barrier()
        self.replace_executable()
        self.steps(INITIALIZE, {"barrier": "ready"}, {"reply": "initialize", "result": handshake()}, *self.login(), *steps)
        old = self.process._current
        started = asyncio.Event()

        async def other_binding():
            started.set()
            return await operation(self.b.binding_id)

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(self.submit(self.a, 2))
            await old.stop.wait()
            reader = tasks.create_task(self.process.acquire())
            await self.until(old.child.stdin.is_closing)
            self.assertIsNone(old.child.returncode)
            other = tasks.create_task(other_binding())
            await started.wait()
            self.assertFalse(other.done())
            (self.directory / "exit").touch()
            await self.until(lambda: len(self.starts()) == 2)
            self.assert_exited(self.starts()[0])
            self.assertTrue(self.runtime.lock(self.a.binding_id).locked())
            self.assertFalse(self.runtime.lock(self.b.binding_id).locked())
            self.assertFalse(other.done())
            (self.directory / "ready").touch()
        self.assertEqual(reader.result().generation, 2)
        self.assertEqual(len(self.starts()), 2)
        self.assertFalse(any(lock.entrants for lock in self.runtime._locks.values()))
        return other.result()

    def concurrent_prompts(self, *, compact=False):
        # Hold both lookups, resumes and prompts in pairs, independent of caller order.
        rows = [{"sessionId": sid, "cwd": str(self.directory)} for sid in ("s", SOURCE)]
        return (
            {"expect": "session/list", "as": "x"}, {"expect": "session/list", "as": "y"},
            {"batch": [{"reply": key, "result": {"sessions": rows}} for key in ("x", "y")]},
            {"expect": "session/resume", "as": "x"}, {"expect": "session/resume", "as": "y"},
            *([COMMANDS] if compact else []),
            {"batch": [{"reply": key, "result": {}} for key in ("x", "y")]},
            {"expect": "session/prompt", "as": "x"}, {"expect": "session/prompt", "as": "y"},
            {"batch": [text_update("done"), text_update("done", SOURCE), response("x"), response("y")]})

    async def test_submission_during_retirement_shares_one_new_process(self):
        await self.during_switch(lambda _: self.submit(self.b, 2), *self.concurrent_prompts())

    async def test_first_entrant_on_a_new_binding_waits_for_the_replacement(self):
        async def enter(_):
            async with self.runtime.lock("new-binding"):
                return self.runtime.number

        generation = await self.during_switch(enter, *self.resume(), *prompt())
        self.assertEqual(generation, 2)

    async def test_stop_during_retirement_finds_no_attached_work(self):
        result = await self.during_switch(lambda bid: self.runtime.stop_exact(bid), *self.resume(), *prompt())
        self.assertEqual(result, StopDisposition.NOT_RUNNING)

    async def test_release_during_retirement_finds_no_subscription(self):
        result = await self.during_switch(lambda bid: self.life.release_exact(bid), *self.resume(), *prompt())
        self.assertEqual(result, ReleaseDisposition.NOT_SUBSCRIBED)

    async def test_cancelled_switch_keeps_the_gate_until_exit_even_if_a_waiter_cancels(self):
        await self.attach_pair({"barrier": "exit"})
        self.replace_executable()
        old = self.process._current
        async with asyncio.timeout(5):
            switching = asyncio.create_task(self.submit(self.a, 2))
            await old.stop.wait()
            switching.cancel()
            await self.until(old.child.stdin.is_closing)
            lock = self.runtime.lock(self.b.binding_id)
            waiter = asyncio.create_task(lock.acquire())
            await self.until(lambda: lock.entrants)
            self.assertFalse(waiter.done())
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertEqual(lock.entrants, 0)
            (self.directory / "exit").touch()
            with self.assertRaises(asyncio.CancelledError):
                await switching
        self.assertIsNone(self.runtime.number)
        self.assertIsNone(self.runtime._switching)
        self.assert_exited(self.starts()[0])

    async def test_delete_during_retirement_closes_on_the_new_connection(self):
        (self.directory / "clean-mode").write_text("ok")
        lookup, found, *resume = self.resume()
        deleted = await self.during_switch(
            lambda bid: self.life.deletions.delete_exact(bid, expected_native_thread_id=SOURCE),
            lookup, *close(), {"reply": "session/close", "result": {}}, found, *resume, *prompt())
        self.assertEqual(deleted.native_thread_id, SOURCE)
        with self.assertRaises(BindingNotFound):
            self.store.get(self.b.binding_id)

    async def test_compaction_during_retirement_resumes_on_the_new_connection(self):
        async def compact(bid):
            submission = await self.runtime.compact(binding=self.store.get(bid), owner_id="ou_user",
                origin=FakeMessage("/compact", message_id="compact", chat_id="other"))
            submission.release_receipt_attempt()

        await self.during_switch(compact, *self.concurrent_prompts(compact=True))
        self.assertTrue(await self.runtime.wait_idle(5))
        self.assertEqual(self.runtime.attached[SOURCE].connection.generation, 2)
        self.assertEqual([text for mid, text in self.transport.replies if mid == "compact"], ["会话上下文压缩已完成。"])

    async def check_deferred(self):
        self.replace_executable()
        self.script(*self.resume(), *prompt())
        await self.submit(self.a, 1)
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.process.generation_to_replace(), 1)

    async def test_other_binding_lock_defers_switch(self):
        await self.attach_pair(*prompt())
        async with self.runtime.lock(self.b.binding_id):
            await self.check_deferred()

    async def test_woken_waiter_still_counts_as_an_entrant_and_defers_switch(self):
        await self.attach_pair(*prompt())
        lock = self.runtime.lock(self.b.binding_id)
        waiting = asyncio.Event()

        async def contender():
            waiting.set()
            async with lock:
                pass

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            async with lock:
                tasks.create_task(contender())
                await waiting.wait()
                self.assertEqual(lock.entrants, 2)
            self.assertFalse(lock.locked())
            self.assertEqual(lock.entrants, 1)
            await self.check_deferred()
        self.assertEqual(lock.entrants, 0)

    async def test_other_open_segment_defers_switch(self):
        await self.attach_pair(*update_batch(text_update("wake", SOURCE)), *prompt())
        await (await self.process.acquire()).client.list_sessions()
        self.assertIsNotNone(self.runtime.active_turn(self.b.binding_id))
        await self.check_deferred()

    async def test_compaction_defers_switch(self):
        await self.attach_pair(*update_batch(COMMANDS), expect_prompt("compact", SOURCE), *prompt(), response("compact"))
        await (await self.process.acquire()).client.list_sessions()
        await self.app.handle_message(FakeMessage("/compact", message_id="compact", chat_id="other"))
        self.assertTrue(self.runtime.is_compacting(self.b.binding_id))
        await self.check_deferred()
        self.assertTrue(await self.runtime.wait_idle(5))

    async def check_close_in_progress(self, *, delete):
        await self.attach_pair(*close(), {"barrier": "closing"}, *prompt(), {"reply": "session/close", "result": {}})
        (self.directory / "clean-mode").write_text("ok")
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            operation = (self.life.deletions.delete_exact(self.b.binding_id, expected_native_thread_id=SOURCE)
                         if delete else self.life.release_exact(self.b.binding_id))
            tasks.create_task(operation)
            await self.at_barrier()
            (self.directory / "closing").touch()
            await self.check_deferred()

    async def test_delete_defers_switch(self):
        await self.check_close_in_progress(delete=True)

    async def test_release_defers_switch(self):
        await self.check_close_in_progress(delete=False)
        await self.message("after-release")
        await self.runtime._delivery.drain()
        self.assertEqual(self.runtime.number, 2)
        self.assertEqual(self.transport.replies[-1], ("after-release", "done"))

    async def test_unadopted_fork_defers_switch(self):
        await self.attach_pair({"expect": "session/fork"}, {"reply": "session/fork", "result": {"sessionId": CHILD}},
                               *page({"sessionId": CHILD, "cwd": str(self.directory)}), *prompt(),
                               *close(CHILD), {"reply": "session/close", "result": {}})
        async with self.life.track_fork_creation("test"):
            child = await self.life.copy_fork(self.store.get(self.b.binding_id),
                expected_project_revision=self.store.get_project("test").revision, title=None)
            await self.check_deferred()
            self.assertTrue(await child.release_unbound())

    async def test_unresolved_fork_claim_defers_switch(self):
        await self.attach_pair(*prompt())
        async with self.life.track_fork_creation("test"):
            with patch.object(self.runtime.resources, "fork", side_effect=ConnectionError), self.assertRaises(ThreadLifecycleError):
                await self.life.copy_fork(self.store.get(self.b.binding_id),
                    expected_project_revision=self.store.get_project("test").revision, title=None)
        self.assertFalse(self.runtime.unadopted)
        self.assertTrue(self.life.unbound_usage(self.directory))
        await self.check_deferred()

    async def check_crash(self):
        a = await self.runtime.capture_submission_admission(self.a.binding_id)
        b = await self.runtime.capture_submission_admission(self.b.binding_id)
        self.assertIsNone(self.runtime.active_turn(b.binding_id))
        (self.directory / "exit").touch()
        await asyncio.wait_for(self.process.wait_for_exit(1), 5)
        self.assertIsNone(self.runtime.number)
        self.assertEqual(await self.runtime.capture_submission_admission(a.binding_id), a)
        self.assertEqual((await self.runtime.capture_submission_admission(b.binding_id)).revision, b.revision + 1)

    async def test_proven_background_work_defers_switch_and_invalidates_only_its_capture_on_crash(self):
        await self.attach_pair(expect_prompt("work", SOURCE), dict(DAEMON, session=SOURCE), response("work"),
                               *prompt(), {"barrier": "exit"}, "exit")
        await self.app.handle_message(FakeMessage("work", message_id="work", chat_id="other"))
        self.assertEqual(self.runtime.attached[SOURCE].background_work, 1)
        await self.check_deferred()
        await self.check_crash()

    async def test_pending_request_defers_switch_and_invalidates_only_its_capture_on_crash(self):
        permission = dict(PERMISSION, params=dict(PERMISSION["params"], sessionId=SOURCE))
        await self.attach_pair(expect_prompt("work", SOURCE), permission, {"barrier": "finish"}, response("work"),
                               *prompt(), {"barrier": "exit"}, "exit")
        self.transport.send_results.append(sent_result("card", chat_id="other", parent_id="work"))
        stream = self.runtime.attached[SOURCE]
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(self.app.handle_message(FakeMessage("work", message_id="work", chat_id="other")))
            await self.until(lambda: stream.has_pending_request)
            (self.directory / "finish").touch()
        self.assertIsNone(stream.segment)
        self.assertTrue(stream.has_pending_request)
        await self.check_deferred()
        await self.check_crash()
        self.assertFalse(stream.has_pending_request)

    async def test_failed_replacement_gate_rejects_before_prompt_and_next_input_recovers(self):
        await self.attach_pair()
        self.replace_executable()
        invalid = handshake()
        invalid["agentInfo"]["version"] = "1.5.25"
        self.script(result=invalid)
        with patch.object(ClientSideConnection, "prompt") as send, self.assertRaises(InputRejected) as refused:
            await self.submit(self.a, 2)
        self.assertIsInstance(refused.exception.__cause__, AgyUnavailable)
        send.assert_not_called()
        self.assertIsNone(self.runtime.number)
        self.assertEqual(len(self.starts()), 2)
        self.assertFalse(self.runtime.lock(self.b.binding_id).locked())
        self.assert_exited(self.starts()[1])
        self.replace_executable()
        self.script(*self.resume(), *prompt())
        await self.submit(await self.runtime.capture_submission_admission(self.a.binding_id), 3)
        self.assertEqual(len(self.starts()), 3)
