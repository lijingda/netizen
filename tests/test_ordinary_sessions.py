import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from netizen_cli.runtime.codex.status import codex_read_providers
from netizen_cli.backends import BackendPolicy
from netizen_cli.bindings import BindingStore, ThreadBinding
from netizen_cli.runtime.codex.runtime import CodexRuntime
from netizen_cli.domain import ActiveState, FeishuScope, MentionContextMode, MessageContextAnchor, ScopeKind
from netizen_cli.management import (
    ExactBindingTarget, InstanceManagementService, ManagementRuntimePort, RuntimePrecondition, ScopeCoordinator,
)
from netizen_cli.ordinary_sessions import (
    OrdinaryCompletionHandler, OrdinaryConclusion, PreparedPrompt, StopPreview,
)
from netizen_cli.projects import ProjectRegistry
from netizen_cli.runtime.codex.ordinary import CodexOrdinarySessions
from netizen_cli.runtime.admission import PendingInput
from netizen_cli.runtime.codex.replies import codex_completion_handler
from netizen_cli.runtime.turn_start import StartedTurn
from netizen_cli.runtime.contracts import (
    ActiveTurnSnapshot, ContextBoundaryCommitFailed, ContextCursorCommit, RuntimeClosed, SteerRace, StopAcknowledger,
    InputRejected, InputResultUnknown,
    StopDisposition, Submission, SubmitDisposition, ThreadActivityChanged,
    ThreadStopping, TurnActivitySnapshot,
)
from tests.support.channel_fixtures import channel_fixture
from tests.support.channel_messages import FakeMessage
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.runtime.agy.models import AgyStoredModels
from netizen_cli.runtime.agy.ordinary import AgyOrdinarySessions
from netizen_cli.session_providers import StatusSource
from tests.test_agy_process import ScriptedAcpTest
from tests.test_codex_runtime import FakeCodex, FakeTerminalCleanup


class StartOnlySessions:
    """An ordinary backend with one active execution and no busy-input operation."""

    def __init__(self):
        self.activity: TurnActivitySnapshot | None = None
        self.receipt: Submission | None = None
        self.inputs: list[PreparedPrompt] = []
        self.receipt_released = asyncio.Event()
        self.sink: OrdinaryCompletionHandler
        self.revision = 0
        self.previewed = asyncio.Event()
        self.interrupts: list[str] = []

    async def preview_stop(self, binding: ThreadBinding) -> StopPreview | None:
        self.previewed.set()
        return StopPreview("正在停止任务。") if self.activity is not None else None

    def _require_current(self, binding_id: str, revision: int, turn_id: str | None) -> TurnActivitySnapshot:
        current = self.activity
        if current is None or (current.binding_id, current.revision, current.turn_id) != (binding_id, revision, turn_id):
            raise ThreadActivityChanged("stale activity")
        return current

    async def stop_exact(
        self, binding_id: str, *, acknowledge: StopAcknowledger | None = None,
        expected_activity_revision: int | None = None, expected_turn_id: str | None = None,
        start: StartedTurn | None = None,
    ) -> StopDisposition:
        assert start is None
        if expected_activity_revision is not None:
            self._require_current(binding_id, expected_activity_revision, expected_turn_id)
        current = self.activity
        if current is None or current.binding_id != binding_id:
            return StopDisposition.NOT_RUNNING
        self.activity = replace(current, state=ActiveState.STOPPING)
        self.interrupts.append(current.turn_id)
        if acknowledge is not None:
            await acknowledge()
        return StopDisposition.REQUESTED

    async def recheck_turn_exact(
        self, binding_id: str, *, expected_activity_revision: int, expected_turn_id: str,
    ) -> ActiveTurnSnapshot:
        current = self._require_current(binding_id, expected_activity_revision, expected_turn_id)
        return ActiveTurnSnapshot(binding_id, current.thread_id, current.turn_id, "ou_user", current.state)


class OrdinaryChannelTests(unittest.IsolatedAsyncioTestCase):

    async def test_bare_stop_selects_current_execution_and_card_controls_keep_exact_target(self):
        backend = StartOnlySessions()
        async with channel_fixture(ordinary=backend) as fixture:
            await fixture.new()
            message = FakeMessage("/stop", message_id="om_stop")
            scope = fixture.app._scope(message)
            binding = fixture.store.active_binding(scope.key)
            target = ExactBindingTarget(scope.key, binding.id, binding.id)
            backend.activity = TurnActivitySnapshot(
                binding.id, "thread", "first", 1, ActiveState.RUNNING, 0, False, False, False, (),
            )
            async with asyncio.TaskGroup() as tasks:
                async with fixture.management.scope_coordinator.hold(scope.key):
                    tasks.create_task(fixture.app.handle_message(message))
                    await asyncio.wait_for(backend.previewed.wait(), timeout=2)
                    backend.activity = replace(backend.activity, turn_id="second", revision=2)
            self.assertEqual(backend.interrupts, ["second"])
            self.assertIn((message.id, "正在停止任务。"), fixture.channel.replies)

            stale = RuntimePrecondition(1, "first")
            with self.assertRaises(ThreadActivityChanged):
                await fixture.management.stop_exact_binding(target=target, runtime_precondition=stale)
            with self.assertRaises(ThreadActivityChanged):
                await fixture.management.recheck_exact_turn(target=target, runtime_precondition=stale)
            self.assertEqual(backend.interrupts, ["second"])
            current = await fixture.management.recheck_exact_turn(
                target=target, runtime_precondition=RuntimePrecondition(2, "second"),
            )
            self.assertEqual((current.thread_id, current.turn_id, current.state),
                             ("thread", "second", ActiveState.STOPPING))
            self.assertEqual(fixture.runtime.stop_calls, [])


class OrdinaryInputContract:
    """Run the same ordinary operations against each production runtime and its SDK double."""

    async def asyncSetUp(self):
        self.cwd = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = BindingStore()
        self.addCleanup(self.store.close)
        self.projects = ProjectRegistry(store=self.store, project_root=self.cwd, projects={"test": self.cwd})
        self.binding = self.new_binding()
        self.outcomes = asyncio.Queue()

        await self.start_backend()

    def new_binding(self, chat="chat", *, kind=ScopeKind.DIRECT, **settings):
        return self.store.create_channel_binding(
            scope=FeishuScope("app", chat, kind), project_alias="test", creator_id="owner", **settings,
        )

    async def submit(self, binding, *, admission=None, origin="origin", context_commit=None):
        current = self.store.get(binding.id)
        if admission is None:
            admission = await self.ordinary.capture_submission_admission(current.id)
        return await self.ordinary.submit(
            binding=current, cwd=None if current.native_thread_id else self.cwd, input=PreparedPrompt("input"),
            owner_id="owner", origin=origin, admission=admission, context_commit=context_commit, skill_names=(),
        )

    async def conclusion(self):
        # Interrupted Codex Turns take a second native read after a two-second confirmation interval.
        event = await asyncio.wait_for(self.outcomes.get(), 10)
        self.assertIsInstance(event, OrdinaryConclusion)
        return event

    async def finish(self, write, binding=None, answer="answer", status="completed"):
        binding = binding or self.binding
        target = self.ordinary.active_turn(binding.id)
        await self.terminal(target, answer, status)
        receipt = await asyncio.wait_for(write.wait_accepted(), 5)
        receipt.release_receipt_attempt()
        event = await self.conclusion()
        self.assertEqual((receipt.disposition, event.turn_id, event.status),
                         (SubmitDisposition.STARTED, receipt.turn_id, status))
        self.assertEqual((event.binding_id, event.thread_id, event.turn_id), (binding.id, target.thread_id, target.turn_id))
        self.assertIsNone(self.ordinary.active_turn(binding.id))
        self.assertTrue(self.outcomes.empty())
        return event

    async def test_start_busy_policy_completion_and_stale_admission(self):
        binding = self.binding
        admission = await self.ordinary.capture_submission_admission(binding.id)
        first = await self.submit(binding, admission=admission)
        current = self.ordinary.active_turn(binding.id)
        self.assertEqual(self.store.get(binding.id).native_thread_id, current.thread_id)
        follow = await self.submit(binding)
        event = await self.finish(first)
        proof = await follow.wait_accepted()
        self.assertEqual((proof.disposition, proof.turn_id), (SubmitDisposition.STEERED, current.turn_id))
        self.assertEqual((event.owner_id, event.origin, event.final_response), ("owner", "origin", "answer"))
        with self.assertRaises(SteerRace):
            await self.submit(binding, admission=admission)
        self.assertEqual(await self.native_counts(), (1, 1, 0))


class CatchUpContract:
    async def test_pending_steer_commits_only_its_confirmed_cursor(self):
        old = MessageContextAnchor("old", 100)
        binding = self.new_binding("group", kind=ScopeKind.GROUP,
                                   message_context_mode=MentionContextMode.CATCH_UP, context_anchor=old)
        first = await self.submit(binding, context_commit=ContextCursorCommit(binding.context_revision, old))
        first.release_receipt_attempt()
        captured = await self.ordinary.capture_submission_admission(binding.id)
        cursor = ContextCursorCommit(captured.context_revision, MessageContextAnchor("next", 200))
        entered, release = asyncio.Event(), asyncio.Event()
        handle = self.codex.handles[0]
        native_steer = handle.steer

        async def hold(*args, **kwargs):
            entered.set()
            await release.wait()
            return await native_steer(*args, **kwargs)

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            with patch.object(handle, "steer", hold):
                steer = tasks.create_task(self.submit(binding, admission=captured, context_commit=cursor))
                await entered.wait()
                try:
                    other = await self.submit(self.binding)
                    other.release_receipt_attempt()
                    self.complete(other.turn_id)
                    self.assertEqual((await self.conclusion()).binding_id, self.binding.id)
                    self.assertEqual(self.store.get(binding.id).context_anchor, old)
                finally:
                    release.set()
                receipt = await steer
        self.assertEqual(receipt.turn_id, first.turn_id)
        self.assertEqual(self.store.get(binding.id).context_anchor, cursor.anchor)
        self.complete(first.turn_id)
        self.assertEqual((await self.conclusion()).turn_id, first.turn_id)
        with self.assertRaises(SteerRace):
            await self.submit(binding, admission=captured, context_commit=cursor)
        self.assert_native_starts(2)

    async def test_failed_catch_up_commit_keeps_exact_result_and_closes_instance_admission(self):
        old = MessageContextAnchor("previous", 100)
        binding = self.new_binding("group", kind=ScopeKind.GROUP,
                                   message_context_mode=MentionContextMode.CATCH_UP, context_anchor=old)
        cursor = ContextCursorCommit(binding.context_revision, MessageContextAnchor("upper", 200))
        other = await self.ordinary.capture_submission_admission(self.binding.id)
        with patch.object(self.store, "commit_context_anchor", side_effect=OSError("CAS failed")) as save:
            with self.assertRaisesRegex(ContextBoundaryCommitFailed, "上下文边界未能持久化"):
                await self.submit(binding, context_commit=cursor)
            rejected = RuntimeClosed
            active = self.snapshot(binding.id).turn
            self.assertIsNotNone(active)
            for target in (binding, self.binding):
                with self.assertRaises(rejected):
                    await self.ordinary.capture_submission_admission(target.id)
            with self.assertRaises(rejected):
                await self.submit(self.binding, admission=other)
            self.complete(active.turn_id)
            self.assertTrue(await self.runtime.wait_idle(2))
            save.assert_called_once_with(binding_id=binding.id, expected_context_revision=binding.context_revision,
                                         anchor=cursor.anchor)
        self.assertEqual(self.store.get(binding.id).context_anchor, old)
        event = await self.conclusion()
        self.assertEqual((event.binding_id, event.turn_id, event.status, event.final_response),
                         (binding.id, active.turn_id, "completed", "answer"))
        self.assertTrue(self.outcomes.empty())
        self.assert_native_starts(1)




class OrdinaryPortContract(OrdinaryInputContract):
    async def test_switch_away_and_back_invalidates_captured_input(self):
        second = self.new_binding()
        management = InstanceManagementService(
            bindings=self.store, projects=self.projects, runtime=self.port, scope_coordinator=ScopeCoordinator(),
            policy=BackendPolicy(self.backend), **self.management_options,
        )
        self.addAsyncCleanup(management.close)

        async def activate(binding, previous):
            target = ExactBindingTarget(binding.scope_key, binding.id, previous.id)
            await management.activate_exact_binding(target=target)

        await activate(self.binding, second)
        captured = await self.ordinary.capture_submission_admission(self.binding.id)
        await activate(second, self.binding)
        await activate(self.binding, second)
        self.assertEqual(self.store.active_binding(self.binding.scope_key).id, self.binding.id)
        with self.assertRaises(SteerRace):
            await self.submit(self.binding, admission=captured)
        self.assertEqual(await self.native_counts(), (0, 0, 0))
        self.assertIsNone(self.store.get(self.binding.id).native_thread_id)
        await self.finish(await self.submit(self.binding))

    async def test_cancelled_feishu_receipt_releases_one_attributed_conclusion(self):
        message = FakeMessage("input", message_id="om_cancelled")
        write = await self.submit(self.binding, origin=message)
        target = self.ordinary.active_turn(self.binding.id)
        started = asyncio.Event()
        presenting = asyncio.Event()

        async def held_reaction(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        async with channel_fixture(ordinary=self.ordinary) as fixture:
            with (patch.object(fixture.app, "_policy", BackendPolicy(self.backend)),
                  patch.object(fixture.app._reactions, "start", side_effect=held_reaction)):
                async def present():
                    presenting.set()
                    await fixture.app._present_receipt(await write.wait_accepted(), message)

                delivery = asyncio.create_task(present())
                try:
                    await asyncio.wait_for(presenting.wait(), 5)
                    async with self.cancel_at_receipt(target, started):
                        self.assertTrue(self.outcomes.empty())
                        delivery.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await delivery
                finally:
                    delivery.cancel()
                    await asyncio.gather(delivery, return_exceptions=True)
        self.assertTrue(await self.runtime.wait_idle(2))
        event = await self.conclusion()
        self.assertEqual((event.origin, event.turn_id, event.final_response), (message, target.turn_id, "answer"))
        self.assertTrue(self.outcomes.empty())
        self.assertEqual(await self.native_counts(), (1, 0, 0))

    async def test_old_exact_stop_cannot_interrupt_successor(self):
        first = await self.submit(self.binding)
        old = self.snapshot(self.binding.id)
        await self.finish(first)
        successor = await self.submit(self.binding)
        current = self.snapshot(self.binding.id)
        self.assertEqual(current.turn.thread_id, old.turn.thread_id)
        self.assertNotEqual(current.turn.turn_id, old.turn.turn_id)
        ack = AsyncMock()
        with self.assertRaises(ThreadActivityChanged):
            await self.ordinary.stop_exact(self.binding.id, acknowledge=ack,
                expected_activity_revision=old.activity_revision, expected_turn_id=old.turn.turn_id)
        ack.assert_not_awaited()
        await self.finish(successor)
        self.assertEqual(await self.native_counts(), (2, 0, 0))

    async def test_late_native_confirmation_allows_an_explicit_successor(self):
        first = await self.submit(self.binding)
        self.defer_stop_confirmation()
        snapshot = self.snapshot(self.binding.id)
        disposition = await self.ordinary.stop_exact(self.binding.id, expected_activity_revision=snapshot.activity_revision,
                                                     expected_turn_id=snapshot.turn.turn_id)
        self.assertEqual(disposition, StopDisposition.REQUESTED)
        with self.assertRaises(ThreadStopping):
            await self.submit(self.binding)
        self.assertTrue(self.outcomes.empty())
        event = await self.finish(first, status="interrupted")
        successor = await self.submit(self.binding)
        next_event = await self.finish(successor)
        self.assertEqual(next_event.thread_id, event.thread_id)
        self.assertNotEqual(next_event.turn_id, event.turn_id)
        self.assertEqual(await self.native_counts(), (2, 0, 1))

    async def test_two_bindings_run_in_the_same_directory_and_finish_independently(self):
        other = self.new_binding("other")
        async with asyncio.timeout(5):
            first, second = await asyncio.gather(self.submit(self.binding, origin="first"), self.submit(other, origin="second"))
        self.assertNotEqual(self.snapshot(self.binding.id).turn.thread_id, self.snapshot(other.id).turn.thread_id)
        for binding, write, label in ((other, second, "second"), (self.binding, first, "first")):
            event = await self.finish(write, binding, label)
            self.assertEqual((event.cwd, event.origin, event.final_response), (self.cwd, label, label))
        self.assertEqual(await self.native_counts(), (2, 0, 0))


class CodexOrdinaryPortContractTests(CatchUpContract, OrdinaryPortContract, unittest.IsolatedAsyncioTestCase):
    backend = "codex"

    async def start_backend(self):
        self.codex = FakeCodex()
        self.runtime = CodexRuntime(
            codex=self.codex, bindings=self.store, terminal_cleanup=FakeTerminalCleanup(self.codex.events),
            automatic_thread_naming=False, poll_interval_seconds=0,
            on_completion=codex_completion_handler(self.outcomes.put, AsyncMock(), AsyncMock()),
        )
        self.ordinary = CodexOrdinarySessions(self.runtime)
        self.port = ManagementRuntimePort(self.runtime, ordinary=self.ordinary)
        self.management_options = codex_read_providers(self.runtime, BackendPolicy(self.backend))

        self.addAsyncCleanup(self.runtime.cancel_tasks)
        self.addCleanup(self.runtime.close_admission)

        self.snapshot = self.runtime.binding_runtime_snapshot

    def complete(self, turn_id, answer="answer"):
        handle = next(handle for handle in self.codex.handles if handle.id == turn_id)
        handle.complete(response=answer)

    def assert_native_starts(self, count):
        self.assertEqual(len(self.codex.handles), count)

    async def native_counts(self):
        return (len(self.codex.handles), sum(len(h.steers) for h in self.codex.handles),
                sum(h.interrupt_count for h in self.codex.handles))

    @asynccontextmanager
    async def cancel_at_receipt(self, target, started):
        await asyncio.wait_for(started.wait(), 5)
        await self.terminal(target, "answer", "completed")
        async with asyncio.timeout(2):
            while self.runtime.active_turn(self.binding.id) is not None:
                await asyncio.sleep(0)
        yield

    def defer_stop_confirmation(self):
        self.codex.handles[0].complete_on_interrupt = False

    async def terminal(self, target, answer, status):
        handle = next(handle for handle in self.codex.handles if handle.id == target.turn_id)
        handle.complete(response=answer, status=status)

    async def test_pending_write_advances_cursor_only_on_its_first_positive_proof(self):
        old, new = MessageContextAnchor("old", 100), MessageContextAnchor("new", 200)
        binding = self.new_binding("group", kind=ScopeKind.GROUP,
                                   message_context_mode=MentionContextMode.CATCH_UP, context_anchor=old)
        target = StartedTurn(binding.id, "session", "execution")
        self.runtime._admission.register_target(binding.id, target.thread_id)
        cursor = ContextCursorCommit(binding.context_revision, new)
        receipt = Submission(SubmitDisposition.STEERED, binding.id, target.thread_id, target.turn_id)
        for proof in (InputRejected("declined"), InputResultUnknown("lost receipt"), receipt):
            write = PendingInput(self.runtime._admission, target, cursor=cursor)
            self.assertEqual(self.store.get(binding.id).context_anchor, old)
            write.resolve(proof)
            if isinstance(proof, Submission):
                self.assertEqual(self.store.get(binding.id).context_anchor, new)
                self.assertIs(await write.wait_accepted(), receipt)
            else:
                self.assertEqual(self.store.get(binding.id).context_anchor, old)
                with self.assertRaises(type(proof)):
                    await write.wait_accepted()
            with self.assertRaises(asyncio.InvalidStateError):
                write.resolve(receipt)

    async def test_stop_exact_rejects_invalid_targets_before_interrupt(self):
        receipt = await self.submit(self.binding)
        binding_id = self.binding.id
        revision = self.snapshot(binding_id).activity_revision
        start = StartedTurn(binding_id, receipt.thread_id, receipt.turn_id)
        with self.assertRaisesRegex(ValueError, "expected_turn_id requires expected_activity_revision"):
            await self.port.stop_exact(binding_id, expected_turn_id=receipt.turn_id)
        with self.assertRaisesRegex(ValueError, "cannot be combined with a captured start"):
            await self.port.stop_exact(binding_id, expected_activity_revision=revision,
                                       expected_turn_id=receipt.turn_id, start=start)
        self.assertEqual(self.codex.handles[0].interrupt_count, 0)
        await self.finish(receipt)


class AgyOrdinaryPortContractTests(OrdinaryPortContract, ScriptedAcpTest):
    backend = "agy"

    async def start_backend(self):
        await ScriptedAcpTest.asyncSetUp(self)
        self.script("ordinary-contract")
        with self.environment():
            self.runtime = self.ordinary = AgyOrdinarySessions(self.store, defaults=ProgressCardSettings,
                resources=self.resources, login_cwd=self.login_cwd)
        sink = Mock(blocking_requests=None, open_dispatched_turn=AsyncMock(), handle_ordinary_completion=self.outcomes.put)
        self.ordinary.attach_channel(sink)
        self.addAsyncCleanup(self.runtime.close)
        self.port = ManagementRuntimePort(None, ordinary=self.ordinary, controls=self.runtime)
        self.snapshot = self.runtime.lifecycle.snapshot
        self.management_options = dict(handoffs=self.runtime.lifecycle.handoffs, directory=self.runtime.directory,
                                       stored_models=AgyStoredModels(self.runtime.process, self.directory / "model-catalog"),
                                       status_source=StatusSource(self.snapshot))

    async def peer(self, **command):
        client = (await self.runtime.acquire_generation()).client
        result = await client.list_sessions(cursor=json.dumps(command))
        return json.loads(result.next_cursor)

    async def terminal(self, target, answer, status):
        await self.peer(session=target.thread_id, answer=answer,
                        reason="cancelled" if status == "interrupted" else "end_turn")

    async def native_counts(self):
        return tuple(await self.peer())

    @asynccontextmanager
    async def cancel_at_receipt(self, target, started):
        # Dispatch already owns the running display. The Feishu submitter is waiting on the native proof.
        self.assertFalse(started.is_set())
        yield
        await self.terminal(target, "answer", "completed")

    def defer_stop_confirmation(self):
        # The ACP peer leaves prompts outstanding until its terminal command.
        pass

    async def test_closed_catch_up_cannot_write_or_advance_cursor(self):
        old = MessageContextAnchor("old", 100)
        binding = self.new_binding("group", kind=ScopeKind.GROUP, message_context_mode=MentionContextMode.CATCH_UP, context_anchor=old)
        with self.assertRaises(InputRejected):
            await self.submit(binding, context_commit=ContextCursorCommit(binding.context_revision, MessageContextAnchor("new", 200)))
        self.assertEqual(self.store.get(binding.id).context_anchor, old)
        self.assertIsNone(self.store.get(binding.id).native_thread_id)
        self.assertEqual(self.starts(), [])
