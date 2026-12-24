import asyncio
from dataclasses import replace
import json
from unittest.mock import patch

from netizen_cli.bindings import BindingNotFound
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.runtime import limits
from netizen_cli.runtime.contracts import (
    InputRejected, ReleaseDisposition, SteerRace, ThreadDeleteRejected, ThreadDeleteTargetChanged, ThreadLifecycleError,
    ThreadLifecycleStateUnknown, ThreadReleaseError, ThreadReleaseStateUnknown, ThreadSubscriptionState,
)
from netizen_cli.worktrees.models import WorktreeConflict
from tests.support.agy_channel import AgyChannelFixture
from tests.test_agy_catalog import page
from tests.test_agy_execution import ERROR
from tests.test_agy_process import ScriptedAcpTest
from tests.test_agy_session_resources import configs


SOURCE = "31000000-0000-4000-8000-000000000001"
CHILD = "31000000-0000-4000-8000-000000000002"


def close(session_id=SOURCE):
    return [{"expect": method, "params": {"sessionId": session_id}} for method in ("session/cancel", "session/close")]


class AgyLifecycleTests(AgyChannelFixture, ScriptedAcpTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.channel()
        self.life = self.runtime.lifecycle
        self.bid = self.binding.id
        self.row = {"sessionId": SOURCE, "cwd": str(self.directory)}
        self.revision = self.store.get_project("test").revision

    def source(self):
        self.store.assign_native_thread_id(self.bid, SOURCE)
        return replace(self.store.get(self.bid), working_cwd=str(self.directory))

    def fork_steps(self, child=CHILD):
        return [*page(self.row), {"expect": "session/fork", "params": {
            **self.row, "mcpServers": [], "additionalDirectories": [str(self.skill_root)]}},
            {"reply": "session/fork", "result": {"sessionId": child, "configOptions": configs()}}]

    async def test_copy_only_cold_fork_proves_exact_child_then_adopts_without_resume(self):
        source = self.source()
        self.script(*self.fork_steps(), *page(self.row, following="next"), *page({
            "sessionId": CHILD, "title": "Native copy", "cwd": str(self.directory)}, cursor="next"))
        async with self.life.track_fork_creation("test"):
            self.assertTrue(self.life.handoffs.has_publication("test"))
            with self.assertRaises(ThreadLifecycleError):
                await self.life.copy_fork(source, expected_project_revision=self.revision, title="forged")
            with self.assertRaises(SteerRace):
                await self.life.copy_fork(source, expected_project_revision=self.revision + 1, title=None)
            child = await self.life.copy_fork(source, expected_project_revision=self.revision, title=None)
            self.assertEqual((child.child_id, child.cwd, child.native_title), (CHILD, self.directory, "Native copy"))
            with self.assertRaises(SteerRace):
                await child.adopt(source)
            bound = self.store.create_fork_binding(scope=FeishuScope("cli_test", "other", ScopeKind.DIRECT),
                source=source, native_thread_id=CHILD, root_message_id="root", creator_id="owner",
                expected_project_revision=self.revision, target_chat_kind="p2p").binding
            self.assertEqual(await self.life.worktree_usage(bound.id), {"cwd": str(self.directory), "status": "unknown"})
            with self.assertRaisesRegex(InputRejected, "交接"):
                async with self.runtime.lock(bound.id):
                    await self.runtime.attach_locked(bound.id, self.directory)
            self.assertTrue(await child.adopt(bound))
            stream = self.runtime.attached[CHILD]
            self.assertTrue(await child.adopt(bound))
            self.assertIs(self.runtime.attached[CHILD], stream)
            self.assertEqual((await self.runtime.model_status(bound)).effort.value, "Small")
            self.assertFalse(await child.release_unbound())
        self.assertFalse(self.life.handoffs.has_publication("test"))
        self.assertEqual(await self.life.worktree_usage(bound.id), {"cwd": str(self.directory), "status": "unknown"})

    async def test_ambiguous_fork_protects_exact_directory_until_confirmed_exit(self):
        source = self.source()
        self.script(*self.fork_steps()[:-1], {"barrier": "cancelled"}, {"expect": "$/cancel_request"},
                    {"reply": "session/fork", "result": {"sessionId": CHILD}},
                    *self.fork_steps()[:-1], {"reply": "session/fork", "error": ERROR},
                    *self.fork_steps()[:-1], {"reply": "session/fork",
                                              "error": {"code": -32000, "message": "Authentication required"}},
                    *page(self.row), {"barrier": "exit"}, "exit")

        async def copy():
            async with self.life.track_fork_creation("test"):
                return await self.life.copy_fork(source, expected_project_revision=self.revision, title=None)

        fork = asyncio.create_task(copy())
        await self.at_barrier()
        self.assertTrue(self.life.unbound_usage(self.directory))
        fork.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await fork
        (self.directory / "cancelled").touch()
        with self.assertRaisesRegex(ThreadLifecycleError, "未接受"):
            await copy()
        self.assertIsNone(self.runtime.process.generation_to_replace())
        with self.assertRaisesRegex(ThreadLifecycleError, "没有读到有效的 agy 登录"):
            await copy()
        self.assertEqual(self.runtime.process.generation_to_replace(), 1)
        self.assertEqual(self.runtime.unadopted, {})
        self.assertTrue(self.life.unbound_usage(self.directory))
        self.assertFalse(self.life.unbound_usage(self.directory.with_suffix(".other")))
        self.assertEqual((await self.life.worktree_usage(source.id))["status"], "unknown")
        (self.directory / "exit").touch()
        await self.until(lambda: self.runtime.number is None)
        self.assertFalse(self.life.unbound_usage(self.directory))

    async def test_wrong_child_cwd_releases_only_the_verified_orphan_and_duplicate_id_is_never_closed(self):
        source = self.source()
        self.script(*page(), *self.fork_steps(SOURCE), *self.fork_steps(),
            *page({"sessionId": CHILD, "cwd": "/elsewhere"}), *close(CHILD), {"reply": "session/close", "result": {}},
            *self.fork_steps(), *page(dict(self.row, sessionId=CHILD)), *close(CHILD), {"reply": "session/close", "result": {}})
        async with self.life.track_fork_creation("test"):
            async def copy():
                return await self.life.copy_fork(source, expected_project_revision=self.revision, title=None)
            with self.assertRaisesRegex(InputRejected, "无法核实工作目录"):
                await copy()
            with self.assertRaisesRegex(ThreadLifecycleError, "新的会话"):
                await copy()
            with self.assertRaisesRegex(ThreadLifecycleError, "工作目录"):
                await copy()
            orphan = await copy()
            self.assertIsNone(orphan.native_title)
            self.assertTrue(await orphan.release_unbound())
            self.assertFalse(await orphan.release_unbound())

    async def attach(self):
        async with self.runtime.lock(self.bid):
            await self.runtime.attach_locked(self.bid, self.directory)

    def new_source(self):
        return [{"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": SOURCE}}]

    async def test_resume_during_worktree_reservation_keeps_the_live_attachment(self):
        store = self.store.worktrees
        cwd = str(self.directory / "worktree")
        record = store.register(project_alias="test", expected_project_revision=self.revision,
            root=cwd, cwd=cwd, common_dir=str(self.directory / ".git"))
        store.mark_ready(record.id, git_dir=str(self.directory / ".worktree"), identity_token=record.id)
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "other", ScopeKind.DIRECT),
            project_alias="test", creator_id="owner", working_cwd=cwd, worktree_id=record.id)
        self.store.assign_native_thread_id(binding.id, SOURCE)
        self.script(*page({"sessionId": SOURCE, "cwd": cwd}), {"expect": "session/resume"},
                    {"session": SOURCE, "update": {"sessionUpdate": "available_commands_update",
                        "availableCommands": [{"name": "compact", "description": "Compact"}]}},
                    {"barrier": "resume"}, {"reply": "session/resume", "result": {}},
                    *close(), {"reply": "session/close", "result": {}})
        removal = self.life.handoffs.removal(self.store, self.life)
        activation = asyncio.create_task(self.runtime.activate_exact(binding.id))
        await self.at_barrier()
        snapshot = store.reserve_delete(record.id, expected_fingerprint=store.preview_delete(record.id).fingerprint)
        try:
            checking = asyncio.create_task(removal.reasons(snapshot, (), delete_sessions=False))
            (self.directory / "resume").touch()
            with self.assertRaises(WorktreeConflict):
                await activation
            self.assertTrue(await checking)
            self.assertEqual(await self.life.worktree_usage(binding.id), {"cwd": cwd, "status": "unknown"})
        finally:
            store.release_delete(record.id)
        stream = self.runtime.attached[SOURCE]
        self.assertEqual(stream.metadata.commands, {"compact"})
        self.assertFalse(self.runtime.pending_metadata)
        await self.runtime.activate_exact(binding.id)
        self.assertIs(self.runtime.attached[SOURCE], stream)
        self.assertEqual(await self.life.release_exact(binding.id), ReleaseDisposition.RELEASED)

    async def test_only_explicit_release_reserves_then_cancels_then_closes(self):
        release = self.life.handoffs.release.release_exact
        self.assertIsNone(self.life.handoffs.pointer_changed)
        self.assertEqual(await release(self.bid), ReleaseDisposition.NOT_MATERIALIZED)
        self.script(*self.new_source(), *close(), {"reply": "session/close", "error": ERROR},
                    *close(), {"barrier": "finish-close"}, {"reply": "session/close", "result": {}}, *page(self.row))
        record = self.store.worktrees.register(project_alias="test", expected_project_revision=self.revision,
            root=str(self.directory), cwd=str(self.directory), common_dir=str(self.directory / ".git"))
        self.store.worktrees.mark_ready(record.id, git_dir=str(self.directory / ".worktree"), identity_token=record.id)
        await self.attach()
        self.assertEqual(self.store.get(self.bid).worktree_id, record.id)
        with self.assertRaises(ThreadReleaseError):
            await release(self.bid)
        self.assertEqual(self.life.snapshot(self.bid).subscription.state, ThreadSubscriptionState.SUBSCRIBED)
        captured = await self.runtime.capture_submission_admission(self.bid)
        closing = asyncio.create_task(release(self.bid))
        await self.at_barrier()
        async with self.runtime.lock(self.bid):
            self.assertEqual(self.life.snapshot(self.bid).subscription.state, ThreadSubscriptionState.RELEASING)
            with self.assertRaises(InputRejected):
                await self.runtime.capture_submission_admission(self.bid)
        self.assertEqual(await self.life.worktree_usage(self.bid), {"cwd": str(self.directory), "status": "unknown"})
        (self.directory / "finish-close").touch()
        self.assertEqual(await closing, ReleaseDisposition.RELEASED)
        self.assertEqual(await release(self.bid), ReleaseDisposition.NOT_SUBSCRIBED)
        self.assertEqual(self.life.snapshot(self.bid).subscription.state, ThreadSubscriptionState.RELEASED)
        self.assertNotEqual(captured, await self.runtime.capture_submission_admission(self.bid))
        self.assertEqual(await self.life.worktree_usage(self.bid), {"cwd": str(self.directory), "status": "idle"})

    async def test_lost_close_response_blocks_repeat_release_while_process_alive(self):
        self.script(*self.new_source(), *close(), "disconnect", {"barrier": "exit"}, "exit")
        await self.attach()
        with self.assertRaises(ThreadReleaseStateUnknown):
            await self.life.release_exact(self.bid)
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.life.release_exact(self.bid)
        self.assertEqual(self.life.snapshot(self.bid).subscription.state, ThreadSubscriptionState.RELEASE_UNKNOWN)
        (self.directory / "exit").touch()
        await self.until(lambda: self.runtime.number is None)
        self.assertEqual(await self.life.release_exact(self.bid), ReleaseDisposition.NOT_SUBSCRIBED)

    async def delete(self, session_id=SOURCE, binding=None):
        return await self.life.deletions.delete_exact(binding or self.bid, expected_native_thread_id=session_id)

    async def test_cli_delete_requires_exact_id_and_close_and_rejects_a_listed_target(self):
        self.store.assign_native_thread_id(self.bid, "--not-a-session")
        with self.assertRaisesRegex(ThreadLifecycleError, "标识无效"):
            await self.delete("--not-a-session")
        with self.assertRaises(ThreadDeleteTargetChanged):
            await self.delete()
        self.assertFalse(self.starts())
        target = self.store.create_channel_binding(scope=FeishuScope("cli_test", "another", ScopeKind.DIRECT),
            project_alias="test", creator_id="owner")
        self.store.assign_native_thread_id(target.id, SOURCE)
        self.script(*close(), {"reply": "session/close", "error": ERROR}, *close(), {"reply": "session/close", "result": {}},
                    *page(following="second"), *page(self.row, cursor="second"),
                    *close(), {"barrier": "close-confirmed"}, {"reply": "session/close", "result": {}})
        calls = self.directory / "clean-calls"
        with self.assertRaises(ThreadLifecycleError):
            await self.delete(binding=target.id)
        self.assertFalse(calls.exists())
        mode = self.directory / "clean-mode"
        mode.write_text("failure")
        with self.assertRaisesRegex(ThreadLifecycleError, "已保留"):
            await self.delete(binding=target.id)
        self.assertIsNone(self.life.snapshot(target.id).lifecycle)
        mode.write_text("ok")
        removal = asyncio.create_task(self.delete(binding=target.id))
        await self.at_barrier()
        self.assertEqual(len(calls.read_text().splitlines()), 1)
        (self.directory / "close-confirmed").touch()
        self.assertEqual((await removal).native_thread_id, SOURCE)
        with self.assertRaises(BindingNotFound):
            self.store.get(target.id)
        for call in calls.read_text().splitlines():
            argv, pid = json.loads(call)
            self.assertEqual(argv, [str(self.executable), "conversations", "clean", "--yes", SOURCE])
            self.assert_exited(pid)
        self.assertEqual(len(calls.read_text().splitlines()), 2)

    async def test_nonzero_clean_with_absent_id_needs_complete_catalogue(self):
        self.source()
        row = {"sessionId": CHILD, "cwd": str(self.directory)}
        self.script(*close(), {"reply": "session/close", "result": {}},
                    *page(row, following="next"), *page(cursor="next"))
        (self.directory / "clean-mode").write_text("failure")
        self.assertEqual((await self.delete()).native_thread_id, SOURCE)
        with self.assertRaises(BindingNotFound):
            self.store.get(self.bid)
        self.assertEqual(len((self.directory / "clean-calls").read_text().splitlines()), 1)

    async def test_nonzero_clean_rejects_a_listed_target_without_following_its_cursor(self):
        self.source()
        self.script(*close(), {"reply": "session/close", "result": {}}, *page(self.row, following="more"))
        (self.directory / "clean-mode").write_text("failure")
        with patch.object(limits, "THREAD_CATALOG_MAX_PAGES", 1), self.assertRaisesRegex(ThreadLifecycleError, "已保留") as rejected:
            await self.delete()
        self.assertIsInstance(rejected.exception.__cause__, ThreadDeleteRejected)
        self.assertEqual(self.store.get(self.bid).native_thread_id, SOURCE)
        self.assertEqual(len((self.directory / "clean-calls").read_text().splitlines()), 1)

    async def test_nonzero_clean_with_incomplete_catalogue_retains_unknown_without_retry(self):
        self.source()
        self.script(*close(), {"reply": "session/close", "result": {}}, *page({"sessionId": CHILD, "cwd": "/other"}, following="next"),
                    *page(cursor="next", following="next"))
        (self.directory / "clean-mode").write_text("failure")
        for _ in range(2):
            with self.assertRaises(ThreadLifecycleStateUnknown):
                await self.delete()
        self.assertEqual(self.store.get(self.bid).native_thread_id, SOURCE)
        self.assertEqual(len((self.directory / "clean-calls").read_text().splitlines()), 1)

    async def test_signal_and_timeout_of_cleaner_fence_only_their_own_binding_and_never_retry(self):
        self.source()
        second = self.store.create_channel_binding(scope=FeishuScope("cli_test", "another", ScopeKind.DIRECT),
            project_alias="test", creator_id="owner")
        self.store.assign_native_thread_id(second.id, CHILD)
        self.script(*close(), {"reply": "session/close", "result": {}}, *close(CHILD), {"reply": "session/close", "result": {}})
        for mode, binding, session in (("signal", self.bid, SOURCE), ("wait", second.id, CHILD)):
            (self.directory / "clean-mode").write_text(mode)
            with patch("netizen_cli.runtime.agy.process.CLEAN_TIMEOUT_SECONDS", 0.8):
                with self.assertRaises(ThreadLifecycleStateUnknown):
                    await self.delete(session, binding)
            self.assertEqual(self.store.get(binding).native_thread_id, session)
            with self.assertRaises(ThreadLifecycleStateUnknown):
                await self.delete(session, binding)
        calls = [json.loads(line) for line in (self.directory / "clean-calls").read_text().splitlines()]
        self.assertEqual([args[-1] for args, _ in calls], [SOURCE, CHILD])
        for _, pid in calls:
            self.assert_exited(pid)

    async def test_lost_close_never_starts_cleaner(self):
        self.source()
        self.script(*close(), "disconnect", {"barrier": "exit"}, "exit")
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.delete()
        (self.directory / "exit").touch()
        await self.until(lambda: self.runtime.number is None)
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.delete()
        self.assertFalse((self.directory / "clean-calls").exists())

    async def test_shutdown_reaps_running_cleaner_and_retains_binding(self):
        self.source()
        self.script(*close(), {"reply": "session/close", "result": {}})
        (self.directory / "clean-mode").write_text("wait")
        removal = asyncio.create_task(self.delete())
        calls = self.directory / "clean-calls"
        await self.until(lambda: calls.exists() and calls.read_text().endswith("\n"))
        await self.runtime.close()
        with self.assertRaises(asyncio.CancelledError):
            await removal
        self.assertEqual(self.store.get(self.bid).native_thread_id, SOURCE)
        self.assertTrue(self.life.blocked(self.bid))
        self.assert_exited(json.loads(calls.read_text())[1])
