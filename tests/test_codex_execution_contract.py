"""Exact Codex admission, observation, and resource effects before port extraction."""

import asyncio
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from openai_codex import TransportClosedError
from openai_codex.generated.v2_all import ItemCompletedNotification, ThreadItem
from openai_codex.models import Notification

from netizen_cli.bindings import BindingStore, BindingTurnSettings
from netizen_cli.runtime.codex.runtime import CodexRuntime
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.ordinary_sessions import PreparedPrompt, PromptImage
from netizen_cli.runtime.codex.ordinary import CodexOrdinarySessions
from netizen_cli.runtime.codex.replies import codex_completion_handler
from netizen_cli.runtime.contracts import SteerRace, ThreadActivityChanged, ThreadBackgroundTerminalsActive, ThreadLifecycleError
from netizen_cli.runtime.codex.sdk_gap_adapter import ThreadDeleteRejected
from netizen_cli.turn_activity import project_turn_activity_notification
from tests.support.codex_contract import assert_reference
from tests.test_codex_runtime import (
    FakeBackgroundTerminalInspector, FakeSkillCatalog, FakeTerminalCleanup, FakeThread,
    FakeThreadDeleteControl, FakeThreadSubscriptionControl, completed_file_change, fake_skills,
)
from tests.test_persistent_fork_runtime import ForkCodex
from tests.test_model_settings import Effort, effort, model, tier


class CodexExecutionContract(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cwd = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = BindingStore(id_factory=iter(("parent", "child")).__next__)
        self.addCleanup(self.store.close)
        self.store.bootstrap_project(alias="project", cwd=str(self.cwd))
        self.scope = FeishuScope("app", "chat", ScopeKind.DIRECT)
        self.binding = self.store.create_channel_binding(scope=self.scope, project_alias="project", creator_id="owner")
        self.codex = ForkCodex()
        self.terminals = FakeBackgroundTerminalInspector()
        self.subscriptions = FakeThreadSubscriptionControl()
        self.delete = FakeThreadDeleteControl()
        self.events = asyncio.Queue()
        self.runtime = CodexRuntime(
            codex=self.codex, bindings=self.store, terminal_cleanup=FakeTerminalCleanup(self.codex.events),
            on_completion=codex_completion_handler(self.events.put, AsyncMock(), AsyncMock()),
            automatic_thread_naming=False, poll_interval_seconds=0,
            background_terminal_inspector=self.terminals, thread_subscription_control=self.subscriptions,
            thread_delete_control=self.delete, skill_catalog=FakeSkillCatalog(fake_skills()),
        )
        self.ordinary = CodexOrdinarySessions(self.runtime)
        self.addAsyncCleanup(self.runtime.cancel_tasks)

    async def submit(self, admission, text, *, images=(), skills=()):
        binding = self.store.get(self.binding.id)
        return await self.ordinary.submit(
            binding=binding, cwd=None if binding.native_thread_id else self.cwd,
            owner_id="owner", origin=text, input=PreparedPrompt(text, images), admission=admission,
            context_commit=None, skill_names=skills,
        )

    async def test_decoded_receipt_and_admission(self):
        self.codex.model_response = SimpleNamespace(data=[model("alpha", default=True, efforts=[effort(Effort.LOW)],
            default_effort=Effort.LOW, tiers=[tier("priority", "Fast")])], next_cursor=None)
        binding = self.binding
        self.store.set_configuration(binding_id=binding.id, expected_settings_revision=binding.settings_revision,
            expected_context_revision=binding.context_revision, expected_feedback_revision=binding.feedback_revision,
            settings=BindingTurnSettings("alpha", "low", "priority"), message_context_mode=binding.message_context_mode,
            task_feedback=binding.task_feedback, context_anchor=None)
        capture = self.ordinary.capture_submission_admission
        idle = await capture(self.binding.id)
        image = PromptImage("attached", "data:image/png;base64,AA==")
        first = await self.submit(idle, "$code-review inspect", images=(image,), skills=("code-review",))
        running = await capture(self.binding.id)
        steer = await self.submit(running, "follow up")
        handle, = self.codex.handles
        handle.complete(response="the answer")
        async with asyncio.timeout(5):
            while self.runtime.active_turn(self.binding.id) is not None:
                await asyncio.sleep(0)
        self.assertTrue(self.events.empty(), "completion must wait for the original receipt attempt")
        first.release_receipt_attempt()
        end = await asyncio.wait_for(self.events.get(), 5)
        with self.assertRaises(SteerRace) as stale:
            await self.submit(idle, "must not start another turn")
        receipts = [[r.disposition, r.binding_id, r.thread_id, r.turn_id, r.feedback_revision,
                     r.release_receipt_attempt is not None] for r in (first, steer)]
        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd), "model": "wire-alpha"}])
        wire = [[thread, [[type(item).__name__, asdict(item)] for item in inputs], options]
                for thread, inputs, options in self.codex.turn_calls]
        assert_reference(self, "admission", {
            "captures": [asdict(idle), asdict(running), asdict(await capture(self.binding.id))],
            "receipts": receipts, "turns": wire, "steers": handle.steers,
            "completion": [end.binding_id, end.thread_id, end.turn_id, end.owner_id, end.origin,
                           end.status, end.final_response], "stale": str(stale.exception),
        })

    async def test_decoded_recheck_and_stop(self):
        self.codex.read_errors.extend(TransportClosedError("lost") for _ in range(3))
        receipt = await self.submit(await self.ordinary.capture_submission_admission(self.binding.id), "inspect")
        receipt.release_receipt_attempt()
        notice = await asyncio.wait_for(self.events.get(), 5)
        snapshot = self.runtime.binding_runtime_snapshot(self.binding.id)
        target = dict(expected_activity_revision=snapshot.activity_revision, expected_turn_id=receipt.turn_id)
        restored = await self.ordinary.recheck_turn_exact(self.binding.id, **target)
        async with asyncio.timeout(5):
            while self.runtime.active_turn(self.binding.id).state.value != "running":
                await asyncio.sleep(0)
        with self.assertRaises(ThreadActivityChanged) as stale:
            await self.ordinary.stop_exact(self.binding.id, **target)
        current = self.runtime.binding_runtime_snapshot(self.binding.id)
        preview = await self.ordinary.preview_stop(self.store.get(self.binding.id))
        ack = AsyncMock()
        stopped = await self.ordinary.stop_exact(self.binding.id, acknowledge=ack,
            expected_activity_revision=current.activity_revision, expected_turn_id=receipt.turn_id)
        end = await asyncio.wait_for(self.events.get(), 10)
        assert_reference(self, "recheck_and_stop", {
            "unavailable": [notice.binding_id, notice.thread_id, notice.turn_id, notice.state,
                            snapshot.activity_revision], "recheck": asdict(restored),
            "restored": [asdict(current.turn), current.activity_revision], "stale": str(stale.exception),
            "preview": preview.acknowledgement, "stop": stopped, "acknowledgements": ack.await_count,
            "nativeEffects": self.codex.events, "conclusion": [end.turn_id, end.status, end.background_cleanup_requested],
        })

    async def test_decoded_fork_release_and_delete(self):
        effects = []

        def observe(method):
            async def recording(*args, **kwargs):
                values = [arg.id if isinstance(arg, FakeThread) else arg for arg in args]
                effects.append([method.__name__, values, kwargs])
                return await method(*args, **kwargs)
            return recording

        for owner, method in ((FakeThread, "read"), (FakeThread, "set_name"), (self.codex, "thread_fork"),
                              (self.terminals, "has_running"), (self.subscriptions, "unsubscribe"), (self.delete, "delete")):
            self.enterContext(patch.object(owner, method, observe(getattr(owner, method))))
        self.store.assign_native_thread_id(self.binding.id, "source")
        source = self.store.get(self.binding.id)
        revision = self.store.get_project("project").revision
        async with self.runtime.track_fork_creation("project"):
            thread = await self.runtime.fork_exact(source, expected_project_revision=revision)
            scope = FeishuScope("app", "chat", ScopeKind.TOPIC, "topic")
            created = self.store.create_fork_binding(scope=scope, source=source, native_thread_id=thread.id,
                root_message_id="root", creator_id="owner", expected_project_revision=revision, target_chat_kind="group")
            child = created.binding
            named = await self.runtime.adopt_fork(child, thread, name=" branch ")
        before = self.runtime.thread_subscription_snapshot(child.id)
        self.terminals.results.append(True)
        with self.assertRaises(ThreadBackgroundTerminalsActive) as busy:
            await self.runtime.release_exact(child.id)
        released = await self.runtime.release_exact(child.id)
        after = self.runtime.thread_subscription_snapshot(child.id)
        repeated = await self.runtime.release_exact(child.id)
        self.delete.errors.append(ThreadDeleteRejected("fork references history"))
        with self.assertRaises(ThreadLifecycleError) as refused:
            await self.runtime.delete_exact(child.id, expected_native_thread_id=thread.id)
        retained = self.store.get(child.id).native_thread_id
        deleted = await self.runtime.delete_exact(child.id, expected_native_thread_id=thread.id)

        def trace():
            return {
                "child": [child.id, child.native_thread_id, named], "subscription": [before.state, released, after.state, repeated],
                "deleted": [deleted.id, deleted.native_thread_id], "currentParent": self.store.active_binding(self.scope.key).id,
                "currentChild": self.store.active_binding(scope.key), "effects": effects,
                "busyRelease": str(busy.exception), "rejectedDelete": [str(refused.exception), retained],
                "list": self.codex.thread_list_calls, "resume": self.codex.resume_calls,
                "turns": self.codex.turn_calls, "interruptOrCleanup": self.codex.events,
            }

        assert_reference(self, "lifecycle", trace())
        # A surplus native access still returns valid data. The reference must distinguish it.
        await self.codex.read(source.native_thread_id, include_turns=False)
        with self.assertRaises(self.failureException):
            assert_reference(self, "lifecycle", trace())

    async def test_decoded_activity_partial_files_and_failure(self):
        items = [ThreadItem.model_validate(value) for value in (
            {"type": "mcpToolCall", "id": "lookup", "server": "fixture", "tool": "lookup",
             "arguments": {"internal": "private argument"}, "status": "completed"},
            {"type": "agentMessage", "id": "p1", "text": "first\npart", "phase": "partial_answer"},
            {"type": "agentMessage", "id": "a1", "text": "final answer", "phase": "final_answer"},
        )]
        items.append(completed_file_change("result"))
        rows = {}
        for status in ("completed", "failed"):
            receipt = await self.submit(await self.ordinary.capture_submission_admission(self.binding.id), status)
            handle = self.codex.handles[-1]
            projections = []
            for idx, item in enumerate(items):
                event = Notification("item/completed", ItemCompletedNotification(
                    item=item, threadId=handle.thread_id, turnId=handle.id, completedAtMs=100 + idx))
                decoded = project_turn_activity_notification(event, expected_thread_id=receipt.thread_id,
                                                            expected_turn_id=receipt.turn_id)
                projections.append(asdict(decoded))
            if status == "failed":
                handle.fail("fixture failure", "contextWindowExceeded")
            else:
                handle.complete()
            handle.record.items = items
            receipt.release_receipt_attempt()
            end = await asyncio.wait_for(self.events.get(), 5)
            rows[status] = {"notifications": projections, "status": end.status, "final": end.final_response,
                "partials": [asdict(a) for a in end.partial_answers], "files": asdict(end.file_evidence()),
                "unknown": end.execution_unknown, "error": end.error_detail, "nativeError": end.native_failure_detail}
        assert_reference(self, "reply_decode", rows)
