from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openai_codex import AsyncCodex, CodexConfig, ImageInput, InternalRpcError, InvalidRequestError, TextInput

from netizen_cli.worktrees.policy import WorkspacePolicy
from netizen_cli.bindings import BindingNotFound, BindingStore, ProjectDisabled
from netizen_cli.runtime.codex.runtime import (
    InputTooLarge, ModelProviderRejected, ActiveState, CodexRuntime, RuntimeClosed, ScheduledInitialStartConflict,
    ScheduledTurnReadError, SkillReferenceError, SubmitDisposition, ThreadLifecycleState,
    ThreadLifecycleStateUnknown, TurnObservationUnavailable, TurnStartFailed,
)
from netizen_cli.domain import FeishuScope, MentionContextMode, MessageContextAnchor, ScopeKind
from netizen_cli.model_settings import ModelCatalogError
from netizen_cli.ordinary_sessions import PreparedPrompt, PromptImage
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.runtime.contracts import ContextCursorCommit
from netizen_cli.schedules.models import ScheduleConflict, ScheduleRule
from netizen_cli.session_settings import BindingTaskFeedback, BindingTurnSettings, SessionSettings
from tests.test_codex_runtime import (
    FakeCodex, FakeSkillCatalog, FakeTerminalCleanup, FakeThread,
    FakeThreadDeleteControl, FakeGoalControl, FakeSideThreadControl, GoalStatus, goal_snapshot, fake_skills, oversized_error,
)
from tests.test_sdk_gap_adapter import _close_probe_pipes


class ScheduledRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cwd = Path(self.directory.name)
        self.store = BindingStore()
        self.store.register_project(alias="p", cwd=str(self.cwd))
        self.codex = FakeCodex()
        # Behavioral fixtures replace the public handle constructor, rather
        # than inventing a Thread-read method on the high-level Codex facade.
        reader = patch(
            "netizen_cli.runtime.codex.state.AsyncThread",
            side_effect=lambda codex, thread_id: FakeThread(thread_id, codex),
        )
        reader.start()
        self.addCleanup(reader.stop)
        self.cleanup = FakeTerminalCleanup(self.codex.events)
        self.delete = FakeThreadDeleteControl()
        self.outcomes = []
        self.progress_card_defaults = ProgressCardSettings()

        async def capture(outcome):
            self.outcomes.append(outcome)

        self.runtime = CodexRuntime(
            codex=self.codex, bindings=self.store,
            terminal_cleanup=self.cleanup, thread_delete_control=self.delete,
            on_completion=capture, poll_interval_seconds=0,
            progress_card_defaults=lambda: self.progress_card_defaults,
            skill_catalog=FakeSkillCatalog(fake_skills()),
        )
        self.sequence = 0

    async def asyncTearDown(self):
        await self.runtime.cancel_tasks()
        self.store.close()
        self.directory.cleanup()

    def occurrence(self, *, session_settings=SessionSettings(), context_anchor=None, app_id="app"):
        self.sequence += 1
        suffix = str(self.sequence)
        plan = self.store.schedules.create(workspace=WorkspacePolicy(),
            name="Routine " + suffix, instructions="Inspect the project",
            project_alias="p", app_id=app_id, chat_id="chat",
            schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
            request_id="create-" + suffix, now=100,
        )
        claim = self.store.schedules.claim_due(plan.plan_id, app_id=app_id, now=160)
        assert claim is not None
        topic = "topic-" + suffix
        self.store.schedules.set_run(
            claim.run.id, phase="publishing_topic", root_message_id="root-" + suffix,
            topic_id=topic, origin_message_id="seed-" + suffix,
        )
        binding = self.store.create_scheduled_binding(
            run_id=claim.run.id,
            scope=FeishuScope(app_id, "chat", ScopeKind.TOPIC, topic),
            session_settings=session_settings, context_anchor=context_anchor,
        )
        return claim.run.id, binding

    async def start(self, run_id, binding, **extra):
        return await self.runtime.submit_initial(
            run_id=run_id, binding=binding, cwd=self.cwd,
            input="Inspect the project", owner_id="scheduled_plan:plan",
            origin=SimpleNamespace(message_id="seed"), **extra,
        )

    async def until(self, predicate):
        async with asyncio.timeout(1):
            while not predicate():
                await asyncio.sleep(0)

    def enable_outcome_mount(self):
        config = {"mcp_servers.netizen_run_outcome_test": {"enabled_tools": ["report_run_outcome"]}}
        self.runtime._outcome_thread_config = lambda app_id: config if app_id == "app" else None
        return config

    async def test_initial_prepared_prompt_reaches_turn_start_as_native_inputs(self):
        run_id, binding = self.occurrence()
        self.codex.complete_immediately = True
        url = "data:image/png;base64,AA=="
        submission = await self.runtime.submit_initial(
            run_id=run_id, binding=binding, cwd=self.cwd, owner_id="owner", origin=object(),
            input=PreparedPrompt("inspect", (PromptImage("attached image", url),)),
        )
        submission.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertEqual(self.codex.turn_inputs, [
            (submission.thread_id, [TextInput("attached image"), ImageInput(url), TextInput("inspect")]),
        ])

    async def test_outcome_mount_first_followup_skills_and_resource_lifecycle(self):
        config = self.enable_outcome_mount()
        run_id, binding = self.occurrence()
        self.codex.complete_immediately = True
        first = await self.start(run_id, binding)
        first.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd), "config": config}])
        for skills in ((), ("code-review",)):
            second = await self.runtime.submit(binding=self.store.get(binding.id), cwd=self.cwd,
                input="inspect", owner_id="owner", origin=object(), skill_names=skills)
            second.release_receipt_attempt()
            self.assertTrue(await self.runtime.wait_idle(timeout=2))
        compact = await self.runtime.compact(binding=self.store.get(binding.id), owner_id="owner", origin=object())
        compact.release_receipt_attempt()
        self.codex.finish_compaction()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        await self.runtime.restore_exact(binding.id)
        self.assertEqual(self.codex.resume_calls, [(first.thread_id, {"include_turns": False, "config": config})] * 4)
        self.store.schedules.set_run(run_id, binding_removed=True)
        await self.runtime.restore_exact(binding.id)
        self.assertEqual(self.codex.resume_calls[-1], (first.thread_id, {"include_turns": False}))
        with self.store._transaction():
            self.store._connection.execute("DELETE FROM schedule_runs WHERE run_id=?", (run_id,))
        await self.runtime.restore_exact(binding.id)
        self.assertEqual(self.codex.resume_calls[-1], (first.thread_id, {"include_turns": False}))

    async def test_outcome_lookup_errors_leave_native_submission_open(self):
        self.enable_outcome_mount()
        run_id, binding = self.occurrence()
        self.codex.complete_immediately = True
        error = sqlite3.OperationalError("private query detail")
        with patch.object(self.store.schedules, "new_topic_run_for_binding", side_effect=error), \
                self.assertLogs("netizen_cli.codex_runtime", "WARNING") as logs:
            first = await self.start(run_id, binding)
        first.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd)}])
        self.assertEqual(logs.records[0].binding_id, binding.id)
        self.assertEqual(logs.records[0].error_type, "OperationalError")
        self.assertTrue(self.runtime._accepting)
        for store, lookup in ((self.store, "find_by_native_thread_id"), (self.store.schedules, "new_topic_run_for_binding")):
            with self.subTest(lookup=lookup), patch.object(store, lookup, side_effect=error), \
                    self.assertLogs("netizen_cli.codex_runtime", "WARNING") as logs:
                next_turn = await self.runtime.submit(binding=self.store.get(binding.id), cwd=self.cwd,
                    input="continue", owner_id="owner", origin=object())
            next_turn.release_receipt_attempt()
            self.assertTrue(await self.runtime.wait_idle(timeout=2))
            self.assertTrue(self.runtime._accepting)
            self.assertEqual(logs.records[0].error_type, "OperationalError")
            self.assertNotIn("private query detail", logs.output[0])
        self.assertEqual(self.codex.resume_calls, [(first.thread_id, {"include_turns": False})] * 2)

    async def test_other_app_run_starts_and_resumes_without_outcome_mount(self):
        self.enable_outcome_mount()
        run_id, binding = self.occurrence(app_id="other")
        self.codex.complete_immediately = True
        first = await self.start(run_id, binding)
        first.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        await self.runtime.restore_exact(binding.id)
        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd)}])
        self.assertEqual(self.codex.resume_calls, [(first.thread_id, {"include_turns": False})])

    async def test_ordinary_binding_and_binding_target_never_get_outcome_mount(self):
        self.enable_outcome_mount()
        self.codex.complete_immediately = True
        scope = FeishuScope("app", "chat", ScopeKind.GROUP)
        binding = self.store.create_channel_binding(scope=scope, project_alias="p", creator_id="owner")
        for scheduled in (False, True):
            if scheduled:
                plan = self.store.schedules.create(name="existing", instructions="inspect", project_alias="p",
                    app_id="app", chat_id="chat", target_kind="binding", target_binding_id=binding.id,
                    schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
                    session_settings=None, workspace=None, request_id="original-target", now=100)
                self.assertIsNotNone(self.store.schedules.claim_due(plan.plan_id, app_id="app", now=160))
            submission = await self.runtime.submit(binding=self.store.get(binding.id), cwd=self.cwd,
                input="inspect", owner_id="owner", origin=object())
            submission.release_receipt_attempt()
            self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd)}])
        self.assertEqual(self.codex.resume_calls, [(submission.thread_id, {"include_turns": False})])

    async def test_outcome_mount_lazy_goal_start_and_resume(self):
        config = self.enable_outcome_mount()
        run_id, binding = self.occurrence()
        self.store.schedules.release(run_id, error_code="input_rejected")
        control = self.runtime._goal_control = FakeGoalControl(self.codex)
        first = await self.runtime.start_goal(binding=binding, cwd=self.cwd, objective="work", owner_id="owner", origin=object())
        first.release_receipt_attempt()
        control.handles[0].finish()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd), "config": config}])
        control.persisted = goal_snapshot(GoalStatus.PAUSED)
        second = await self.runtime.resume_goal(binding=self.store.get(binding.id), owner_id="owner", origin=object())
        second.release_receipt_attempt()
        control.handles[-1].finish()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertEqual(self.codex.resume_calls, [(first.thread_id, {"include_turns": False, "config": config})])

    async def test_outcome_mount_observation_recovery(self):
        config = self.enable_outcome_mount()
        run_id, binding = self.occurrence()
        self.codex.read_errors.append(InternalRpcError(-32603, "metadata unavailable"))
        self.codex.read_statuses.append("notLoaded")
        native_resume = self.codex.thread_resume

        async def resume(thread_id, **kwargs):
            thread = await native_resume(thread_id, **kwargs)
            self.codex.handles[0].complete()
            return thread

        with patch.object(self.codex, "thread_resume", resume):
            first = await self.start(run_id, binding)
            first.release_receipt_attempt()
            self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertEqual(self.codex.resume_calls, [(first.thread_id, {"include_turns": False, "config": config})])

    async def test_outcome_mount_resumes_side_parent_and_excludes_forks(self):
        config = self.enable_outcome_mount()
        run_id, binding = self.occurrence()
        self.codex.complete_immediately = True
        initial = await self.start(run_id, binding)
        initial.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        source = self.store.get(binding.id)
        async with self.runtime.track_fork_creation("p"):
            await self.runtime.fork_exact(source, expected_project_revision=self.store.get_project("p").revision)
        side_control = FakeSideThreadControl()
        self.runtime._side_boundary_control = side_control
        self.runtime._thread_subscription_control = side_control
        record = self.store.create_side_topic(app_id="app", chat_id="chat", source_message_id="side",
            parent_binding_id=source.id, creator_id="owner", requires_mention=False)
        await self.runtime.create_side(side_id=record.id, binding=source, cwd=self.cwd, creator_id="owner")
        self.assertEqual(self.codex.resume_calls, [(source.native_thread_id, {"include_turns": False, "config": config})])
        self.assertEqual(self.codex.fork_calls, [(source.native_thread_id, {"ephemeral": ephemeral, "include_turns": False})
                                                for ephemeral in (False, True)])

    async def test_native_rejection_releases_initial_as_input_rejected(self):
        missing_provider = InvalidRequestError(-32600, "provider rejected", data={
            "type": "modelProviderNotConfigured", "modelProvider": "missing",
        })
        for error, expected in ((missing_provider, ModelProviderRejected), (oversized_error(), InputTooLarge)):
            with self.subTest(rejection=expected):
                run_id, binding = self.occurrence()
                with patch.object(FakeThread, "turn", side_effect=error) as turn:
                    with self.assertRaises(expected):
                        await self.start(run_id, binding)
                turn.assert_awaited_once()
                run = self.store.schedules.get_run(run_id)
                self.assertEqual(run.barrier, "released")
                self.assertEqual(run.error_code, "input_rejected")
                self.assertIsNone(run.initial_turn_id)
                self.assertIsNotNone(self.store.get(binding.id).native_thread_id)
                self.assertNotIn(binding.id, self.runtime._active)
                self.assertEqual(self.codex.handles, [])
                self.assertTrue(self.runtime._accepting)
        self.codex.complete_immediately = True
        other = await self.start(*self.occurrence())
        other.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_immediate_terminal_releases_before_receipt_delivery(self):
        run_id, binding = self.occurrence()
        self.codex.complete_immediately = True
        submission = await self.start(run_id, binding)
        self.assertEqual(submission.disposition, SubmitDisposition.STARTED)
        self.assertEqual(self.store.schedules.get_run(run_id).initial_turn_id, submission.turn_id)
        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd)}])
        self.assertEqual(self.codex.resume_calls, [])
        await self.until(lambda: self.store.schedules.get_run(run_id).barrier == "released")
        self.assertEqual(self.outcomes, [])
        submission.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertEqual(len(self.outcomes), 1)
        self.assertEqual(self.outcomes[0].turn_id, submission.turn_id)

    async def test_catch_up_initial_preserves_new_topic_anchor_and_followup_requires_cursor(self):
        anchor = MessageContextAnchor("seed-1", 100_000)
        run_id, binding = self.occurrence(
            session_settings=SessionSettings(message_context_mode=MentionContextMode.CATCH_UP),
            context_anchor=anchor,
        )
        initial = await self.start(run_id, binding)
        initial.release_receipt_attempt()
        self.assertEqual(self.codex.turn_inputs[0][1], "Inspect the project")
        self.assertEqual(self.store.get(binding.id).context_anchor, anchor)
        self.assertEqual(self.store.get(binding.id).context_revision, binding.context_revision)
        self.codex.handles[0].complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

        with self.assertRaisesRegex(ValueError, "catch-up submission requires"):
            await self.runtime.submit(binding=binding, cwd=self.cwd, input="Follow-up",
                owner_id="person", origin=object())
        admission = await self.runtime.capture_submission_admission(binding.id)
        with self.assertRaisesRegex(ValueError, "catch-up submission requires"):
            await self.runtime.submit(binding=binding, cwd=self.cwd, input="Follow-up",
                owner_id="person", origin=object(), admission=admission)
        self.assertEqual(len(self.codex.turn_inputs), 1)
        upper = MessageContextAnchor("human-followup", 101_000)
        followup = await self.runtime.submit(binding=binding, cwd=self.cwd, input="Follow-up",
            owner_id="person", origin=object(), admission=admission,
            context_commit=ContextCursorCommit(admission.context_revision, upper))
        followup.release_receipt_attempt()
        self.assertEqual(self.store.get(binding.id).context_anchor, upper)
        self.assertEqual(self.store.schedules.get_run(run_id).initial_turn_id, initial.turn_id)
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "released")
        self.assertEqual(self.codex.resume_calls, [(initial.thread_id, {"include_turns": False})])

    async def test_initial_model_and_feedback_settings_apply_and_followup_uses_ordinary_configuration(self):
        effort = SimpleNamespace(value="dynamic-effort")
        self.codex.model_response = SimpleNamespace(data=[SimpleNamespace(
            id="catalog-model", model="wire-model", display_name="Model", description="",
            is_default=True, default_reasoning_effort=effort, default_service_tier=None,
            supported_reasoning_efforts=[SimpleNamespace(reasoning_effort=effort, description="")],
            service_tiers=[SimpleNamespace(id="priority-v2", name="Fast", description="")],
        )], next_cursor=None)
        settings = BindingTurnSettings("catalog-model", "dynamic-effort", "priority-v2")
        feedback = BindingTaskFeedback(reaction_pulse_enabled=True, progress_card_enabled=True)
        self.progress_card_defaults = ProgressCardSettings(organization="time")
        captured_feedback = BindingTaskFeedback(True, True, True, self.progress_card_defaults)
        run_id, binding = self.occurrence(session_settings=SessionSettings(settings, feedback))
        initial = await self.start(run_id, binding)
        initial.release_receipt_attempt()
        native_settings = {"model": "wire-model", "effort": effort, "service_tier": "priority-v2"}
        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd), "model": "wire-model"}])
        self.assertEqual(self.codex.turn_calls[-1][2], native_settings)
        self.assertEqual(initial.task_feedback, captured_feedback)
        self.assertIsNone(self.store.get(binding.id).task_feedback.progress_card_settings)
        # The running Turn owns its feedback snapshot, even if the persistent
        # Binding is subsequently configured for ordinary follow-up Turns.
        current = self.store.set_configuration(binding_id=binding.id,
            expected_settings_revision=binding.settings_revision,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision, settings=settings,
            task_feedback=BindingTaskFeedback(), message_context_mode=MentionContextMode.CURRENT_ONLY,
            context_anchor=None)
        self.codex.handles[0].complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertEqual(self.outcomes[0].task_feedback, captured_feedback)
        self.assertIsNotNone(self.outcomes[0].activity)
        self.progress_card_defaults = ProgressCardSettings(operation_limit=16)
        followup = await self.runtime.submit(binding=current, cwd=self.cwd, input="Follow-up",
            owner_id="person", origin=object())
        followup.release_receipt_attempt()
        self.assertEqual(self.codex.turn_calls[-1][2], native_settings)
        self.assertEqual(followup.task_feedback, BindingTaskFeedback(
            progress_card_settings=self.progress_card_defaults,
        ))
        self.assertEqual(self.codex.model_calls, 2)
        self.assertEqual(self.codex.resume_calls, [(initial.thread_id, {"include_turns": False})])
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "released")

    async def test_model_unavailable_at_trigger_releases_without_native_start(self):
        run_id, binding = self.occurrence(session_settings=SessionSettings(
            turn_settings=BindingTurnSettings("removed-model", "high", "default"),
        ))
        with self.assertRaises(ModelCatalogError):
            await self.start(run_id, binding)
        self.assertEqual(self.codex.start_kwargs, [])
        self.assertEqual(self.codex.turn_inputs, [])
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "released")
        await self.runtime.capture_submission_admission(binding.id)

    async def test_reserved_initial_rejects_ordinary_input_without_waiting(self):
        run_id, binding = self.occurrence()
        entered, gate = asyncio.Event(), asyncio.Event()
        self.codex.turn_entered["native-1"] = entered
        self.codex.turn_gates["native-1"] = gate
        pending = asyncio.create_task(self.start(run_id, binding))
        await entered.wait()
        try:
            async with asyncio.timeout(0.1):
                with self.assertRaises(ScheduledInitialStartConflict):
                    await self.runtime.capture_submission_admission(binding.id)
                with self.assertRaises(ScheduledInitialStartConflict):
                    await self.runtime.submit(
                        binding=binding, cwd=self.cwd, input="Manual message",
                        owner_id="person", origin=object(),
                    )
            with self.assertRaises(ScheduleConflict):
                await self.start(run_id, binding)
            self.assertEqual(self.store.schedules.get_run(run_id).barrier, "held")
        finally:
            gate.set()
            submission = await pending
            submission.release_receipt_attempt()
        self.assertEqual(len(self.codex.start_kwargs), 1)
        self.assertEqual(self.codex.handles[0].steers, [])

    async def test_initial_never_resumes_an_already_materialized_binding(self):
        run_id, binding = self.occurrence()
        self.store.assign_native_thread_id(binding.id, "existing-thread")
        with self.assertRaises((ScheduleConflict, ScheduledInitialStartConflict)):
            await self.start(run_id, binding)
        self.assertEqual(self.codex.start_kwargs, [])
        self.assertEqual(self.codex.resume_calls, [])
        self.assertEqual(self.codex.turn_inputs, [])

    async def test_failed_initial_releases_and_preserves_failure_status(self):
        run_id, binding = self.occurrence()
        submission = await self.start(run_id, binding)
        submission.release_receipt_attempt()
        self.codex.handles[0].fail("business failure")
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "released")
        self.assertIsNotNone(self.outcomes[0].error)
        self.assertEqual(self.outcomes[0].status, "failed")
        self.assertIn("business failure", str(self.outcomes[0].error))

    async def test_initial_uses_ordinary_steer_stop_and_later_turns(self):
        run_id, binding = self.occurrence()
        first = await self.start(run_id, binding)
        first.release_receipt_attempt()
        manual = await self.runtime.submit(
            binding=binding, cwd=self.cwd, input="Adjustment",
            owner_id="person", origin=object(),
        )
        self.assertEqual(manual.disposition, SubmitDisposition.STEERED)
        self.assertEqual(manual.turn_id, first.turn_id)
        await self.runtime.stop_exact(binding.id)
        self.assertTrue(await self.runtime.wait_idle(timeout=3))
        self.assertEqual(self.codex.handles[0].interrupt_count, 1)
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "released")
        later = await self.runtime.submit(
            binding=binding, cwd=self.cwd, input="Follow-up",
            owner_id="person", origin=object(),
        )
        later.release_receipt_attempt()
        self.assertNotEqual(later.turn_id, first.turn_id)
        self.assertEqual(self.store.schedules.get_run(run_id).initial_turn_id, first.turn_id)
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "released")
        self.assertEqual(await self.runtime.read_scheduled_turn(binding.id, first.turn_id), "interrupted")

    async def test_same_cwd_bindings_start_concurrently(self):
        run_id, binding = self.occurrence()
        second_id, second_binding = self.occurrence()
        entered, gate = asyncio.Event(), asyncio.Event()
        self.codex.turn_entered["native-1"] = entered
        self.codex.turn_gates["native-1"] = gate
        first = asyncio.create_task(self.start(run_id, binding))
        await entered.wait()
        try:
            async with asyncio.timeout(0.1):
                second = await self.start(second_id, second_binding)
            second.release_receipt_attempt()
            self.assertFalse(first.done())
        finally:
            gate.set()
            (await first).release_receipt_attempt()
        self.assertEqual(len(self.codex.start_kwargs), 2)

    async def test_skills_compile_without_redeeming_ordinary_reservation(self):
        run_id, binding = self.occurrence()
        submission = await self.start(run_id, binding, skill_names=("code-review",))
        submission.release_receipt_attempt()
        inputs = self.codex.turn_inputs[0][1]
        self.assertEqual(inputs[-1].name, "code-review")
        self.assertEqual(inputs[0].text, "Inspect the project")

    async def test_native_start_unknown_closes_global_admission(self):
        run_id, binding = self.occurrence()
        other = self.store.create_channel_binding(
            scope=FeishuScope("app", "another", ScopeKind.GROUP),
            project_alias="p", creator_id="person",
        )
        self.codex.turn_errors_after_start.append(ConnectionError("lost response"))
        with self.assertRaises(TurnStartFailed):
            await self.start(run_id, binding)
        run = self.store.schedules.get_run(run_id)
        self.assertIsNone(run.initial_turn_id)
        self.assertEqual(run.barrier, "unknown")
        with self.assertRaises(RuntimeClosed):
            await self.runtime.submit(
                binding=other, cwd=self.cwd, input="Unrelated",
                owner_id="person", origin=object(),
            )
        self.assertEqual(len(self.codex.handles), 1)

    async def test_invalid_skill_releases_claim_without_native_start(self):
        run_id, binding = self.occurrence()
        with self.assertRaises(SkillReferenceError):
            await self.start(run_id, binding, skill_names=("not-installed",))
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "released")
        self.assertEqual(self.codex.start_kwargs, [])

    async def test_cancelled_native_start_stays_unknown(self):
        run_id, binding = self.occurrence()
        entered = asyncio.Event()
        self.codex.turn_entered["native-1"] = entered
        self.codex.turn_gates["native-1"] = asyncio.Event()
        pending = asyncio.create_task(self.start(run_id, binding))
        await entered.wait()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "unknown")
        with self.assertRaises(RuntimeClosed):
            await self.runtime.capture_submission_admission(binding.id)

    async def test_initial_reference_commit_failure_keeps_the_native_consumer(self):
        run_id, binding = self.occurrence()
        with patch.object(self.store, "mark_scheduled_turn_started", side_effect=OSError("disk")):
            with self.assertRaises(TurnStartFailed):
                await self.start(run_id, binding)
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "unknown")
        self.assertIsNotNone(self.runtime.active_turn(binding.id))
        self.codex.handles[0].complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertEqual(len(self.outcomes), 1)
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "released")

    async def test_project_freeze_after_thread_start_prevents_initial_turn(self):
        run_id, binding = self.occurrence()
        start_native = self.codex.thread_start

        async def start_and_disable(**kwargs):
            thread = await start_native(**kwargs)
            project = self.store.get_project("p")
            self.store.set_project_enabled(
                alias="p", enabled=False, expected_revision=project.revision,
            )
            return thread

        with patch.object(self.codex, "thread_start", side_effect=start_and_disable):
            with self.assertRaises(ProjectDisabled):
                await self.start(run_id, binding)
        self.assertEqual(self.codex.turn_inputs, [])
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "released")

    async def test_archive_and_delete_release_without_local_stop(self):
        for operation in ("archive", "delete"):
            with self.subTest(operation=operation):
                run_id, binding = self.occurrence()
                submission = await self.start(run_id, binding)
                submission.release_receipt_attempt()
                if operation == "archive":
                    await self.runtime.archive_exact(binding.id)
                    self.assertFalse(self.store.get(binding.id).active)
                else:
                    await self.runtime.delete_exact(
                        binding.id, expected_native_thread_id=submission.thread_id,
                    )
                    with self.assertRaises(BindingNotFound):
                        self.store.get(binding.id)
                run = self.store.schedules.get_run(run_id)
                self.assertEqual(run.barrier, "released")
                self.assertEqual(run.binding_removed, operation == "delete")
                self.assertEqual(run.initial_turn_id, submission.turn_id)
                self.assertEqual(self.codex.handles[-1].interrupt_count, 0)
        self.assertEqual(self.cleanup.calls, [])

    async def test_read_after_restart_is_exact_read_only_and_bounded(self):
        run_id, binding = self.occurrence()
        submission = await self.start(run_id, binding)
        submission.release_receipt_attempt()
        await self.runtime.cancel_tasks()
        self.codex.read_calls.clear()
        self.assertEqual(await self.runtime.read_scheduled_turn(binding.id, submission.turn_id), "inProgress")
        self.assertEqual(self.codex.read_calls, [(submission.thread_id, True)])
        self.assertEqual(self.codex.resume_calls, [])
        with self.assertRaises(ScheduledTurnReadError) as caught:
            await self.runtime.read_scheduled_turn(binding.id, "another-turn")
        self.assertEqual(caught.exception.code, "turn_unavailable")
        self.codex.read_gate = asyncio.Event()
        with self.assertRaises(ScheduledTurnReadError) as caught:
            await self.runtime.read_scheduled_turn(
                binding.id, submission.turn_id,
                deadline=asyncio.get_running_loop().time() + 0.01,
            )
        self.assertEqual(caught.exception.code, "read_timeout")
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "held")

    async def test_read_respects_ordinary_observation_and_lifecycle_unknown(self):
        run_id, binding = self.occurrence()
        submission = await self.start(run_id, binding)
        submission.release_receipt_attempt()
        active = self.runtime._active[binding.id]
        active.state = ActiveState.OBSERVATION_UNAVAILABLE
        before = len(self.codex.read_calls)
        with self.assertRaises(TurnObservationUnavailable):
            await self.runtime.read_scheduled_turn(binding.id, submission.turn_id)
        self.assertEqual(len(self.codex.read_calls), before)
        await self.runtime.cancel_tasks()
        self.runtime._lifecycles[binding.id] = SimpleNamespace(state=ThreadLifecycleState.UNKNOWN)
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.read_scheduled_turn(binding.id, submission.turn_id)
        self.assertEqual(len(self.codex.read_calls), before)

    async def test_read_rejects_wrong_identity_and_inconsistent_state(self):
        run_id, binding = self.occurrence()
        submission = await self.start(run_id, binding)
        submission.release_receipt_attempt()
        await self.runtime.cancel_tasks()
        for identity, state, code in (
            ("another-thread", "active", "identity_mismatch"),
            (submission.thread_id, "idle", "status_conflict"),
            (submission.thread_id, "notLoaded", "status_conflict"),
        ):
            with self.subTest(code=code, state=state):
                result = SimpleNamespace(thread=SimpleNamespace(
                    id=identity,
                    status=SimpleNamespace(root=SimpleNamespace(type=state)),
                    turns=[self.codex.handles[0].record],
                ))
                with patch.object(FakeThread, "read", return_value=result):
                    with self.assertRaises(ScheduledTurnReadError) as caught:
                        await self.runtime.read_scheduled_turn(binding.id, submission.turn_id)
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.store.schedules.get_run(run_id).barrier, "held")


_READ_ONLY_SERVER = r'''
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    with open(sys.argv[1], "a", encoding="utf-8") as log:
        log.write(json.dumps(request) + "\n")
    if "id" not in request:
        continue
    if request["method"] == "initialize":
        result = {"userAgent": "netizen-schedule-read-test/1", "serverInfo": {"name": "fake", "version": "1"}}
    elif request["method"] == "thread/read":
        result = {"thread": {
            "id": request["params"]["threadId"], "preview": "scheduled test",
            "ephemeral": False, "modelProvider": "openai",
            "createdAt": 0, "updatedAt": 2, "status": {"type": "active", "activeFlags": []},
            "cwd": "/tmp/project", "path": "/tmp/scheduled-test.jsonl",
            "cliVersion": "0.147.0", "source": "appServer", "sessionId": "session",
            "turns": [
                {"id": "initial-turn", "items": [], "status": "completed"},
                {"id": "manual-turn", "items": [], "status": "inProgress"},
            ],
        }}
    else:
        sys.stdout.write(json.dumps({"id": request["id"], "error": {"code": -32601, "message": "Unexpected mutation or subscription"}}) + "\n")
        sys.stdout.flush()
        continue
    sys.stdout.write(json.dumps({"id": request["id"], "result": result}) + "\n")
    sys.stdout.flush()
'''


class ScheduledSdkReadShapeTest(unittest.IsolatedAsyncioTestCase):
    async def test_installed_public_sdk_reads_exact_history_without_resume_or_stream(self):
        """Exercise the actual exported facade/handle and generated wire schema."""
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "requests.jsonl"
            with closing(BindingStore()) as store:
                store.register_project(alias="p", cwd="/tmp/project")
                binding = store.create_channel_binding(
                    scope=FeishuScope("app", "chat", ScopeKind.TOPIC, "topic"),
                    project_alias="p", creator_id="scheduled_plan:test",
                )
                store.assign_native_thread_id(binding.id, "exact-native-thread")
                config = CodexConfig(
                    launch_args_override=(sys.executable, "-u", "-c", _READ_ONLY_SERVER, str(log_path)),
                    experimental_api=False,
                )
                process = None
                try:
                    async with AsyncCodex(config) as codex:
                        process = codex._client._sync._proc
                        runtime = CodexRuntime(
                            codex=codex, bindings=store,
                            terminal_cleanup=FakeTerminalCleanup([]),
                        )
                        self.assertEqual(
                            await runtime.read_scheduled_turn(binding.id, "initial-turn"),
                            "completed",
                        )
                        self.assertEqual(
                            await runtime.read_scheduled_turn(binding.id, "manual-turn"),
                            "inProgress",
                        )
                        self.assertIsNone(runtime.active_turn(binding.id))
                        await runtime.cancel_tasks()
                finally:
                    if process is not None:
                        _close_probe_pipes(process)
            requests = [json.loads(line) for line in log_path.read_text().splitlines()]
        methods = [request["method"] for request in requests if "id" in request]
        self.assertEqual(methods, ["initialize", "thread/read", "thread/read"])
        reads = [request["params"] for request in requests if request["method"] == "thread/read"]
        self.assertEqual(reads, [
            {"threadId": "exact-native-thread", "includeTurns": True},
            {"threadId": "exact-native-thread", "includeTurns": True},
        ])


if __name__ == "__main__":
    unittest.main()
