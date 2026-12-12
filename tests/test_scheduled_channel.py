from __future__ import annotations

import asyncio
import itertools
import json
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from lark_channel import (
    SendResult,
    FeishuChannel,
    OutboundCard,
    OutboundFile,
    OutboundImage,
    OutboundPost,
    OutboundSender,
    OutboundConfig,
    RetryConfig,
)

from tests.support.reply_events import open_card
from tests.support.prompt_wrappers import without_runtime_guidance

from netizen_cli.channel.reply_events import PresentationKey
from netizen_cli.worktrees.policy import WorkspacePolicy
from netizen_cli.bindings import BindingTaskFeedback, BindingTurnSettings
from netizen_cli.cards import decode_turn_file_action
from netizen_cli.channel import reply_presenter
from tests.support.codex_channel import CodexTestChannel
from netizen_cli.domain import (
    FeishuScope,
    ScopeKind,
    ChatConversation,
    ScheduledBindingOrigin,
    ScheduledOrigin,
    MentionContextMode,
    MessageContextAnchor,
)
from netizen_cli.runtime.contracts import (
    ActiveState,
    ActiveTurnSnapshot,
    InputRejected, InputRejectedWithResult,
    InputResultUnknown,
    ScheduledInitialStartConflict,
    Submission,
    SubmitDisposition,
    SteerRace,
    TurnOutcome,
)
from netizen_cli.runtime.admission import OrdinaryAdmission, PendingInput
from netizen_cli.runtime.turn_start import StartedTurn
from netizen_cli.group_access import GroupAccessRule, GroupAccessService
from netizen_cli.schedules.deferred import DeferredRunHandoff
from netizen_cli.schedules.models import ScheduleConflict, ScheduleRule
from netizen_cli.session_settings import SessionSettings
from netizen_cli.partial_answers import PartialAnswer
from netizen_cli.activity_accumulator import ActivityAccumulator
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.process_activity import ObservedProcessItem
from netizen_cli.turn_plan_observer import TurnPlanStepSnapshot, TurnPlanStepState

from tests.support.channel_messages import FakeMessage, PNG
from tests.support.channel_cards import (
    _card_button_values,
    _elements,
    callback,
    form_values,
    manager_form,
)
from tests.support.channel_results import (
    completed_turn_result,
    file_change_item,
    image_generation_item,
    sent_result,
    turn_activity_snapshot,
)


from tests.support.channel_fixtures import scheduled_channel_fixture
from tests.support.presenter_traces import expect_presenter_trace
from tests.support.process_transport import ProcessTransport


class ScheduledChannelTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.fixture = await self.enterAsyncContext(scheduled_channel_fixture())
        self.store = self.fixture.store
        self.projects = self.fixture.projects
        self.runtime = self.fixture.runtime
        self.channel = self.fixture.channel
        self.management = self.fixture.management
        self.app = self.fixture.app
        self.submissions = self.fixture.submissions
        self.receipts = self.fixture.receipts
        self.history = self.fixture.message_history


    def claim(self, instructions="检查明确资源", *, session_settings=SessionSettings(), auto_archive=False):
        result = self.store.schedules.create(workspace=WorkspacePolicy(), name="日报", instructions=instructions, project_alias="work", app_id="app", chat_id="oc_group",
            schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100), request_id="create-plan", now=100, session_settings=session_settings, auto_archive=auto_archive)
        claimed = self.store.schedules.claim_due(result.plan_id, app_id="app", now=160)
        self.assertIsNotNone(claimed)
        return claimed

    def queue_topic(self, *, promote=False):
        if promote:
            self.channel.send_results.extend([
                sent_result("om_root", chat_id="oc_group"),
                sent_result("om_seed", chat_id="oc_group", thread_id="omt_fresh", root_id="om_root", parent_id="om_root"),
            ])
        else:
            self.channel.send_results.append(sent_result("om_root", chat_id="oc_group", thread_id="omt_fresh", root_id="om_root"))

    async def test_new_topic_admission_rejection_points_to_saved_plan(self):
        claim = self.claim()
        self.queue_topic()

        async def reject_initial(*, run_id, **kwargs):
            self.store.schedules.release(run_id, error_code="initial_start_rejected")
            raise SteerRace("准备本条消息期间会话配置已变化，本条消息未执行，请重新发送。")

        with patch.object(self.runtime, "submit_initial", reject_initial):
            await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(self.channel.replies, [
            ("om_root", "定时任务本次未执行：准备本条消息期间会话配置已变化。可通过 /cron 查看记录或立即运行。"),
        ])

    async def test_new_topic_failure_with_a_terminal_leaves_its_notice_to_the_terminal(self):
        claim = self.claim()
        self.queue_topic()

        async def reject_initial(*, run_id, **kwargs):
            self.store.schedules.release(run_id, error_code="input_rejected")
            raise InputRejectedWithResult("declined")

        with patch.object(self.runtime, "submit_initial", reject_initial):
            await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(self.store.schedules.get_run(claim.run.id).error_code, "input_rejected")
        self.assertEqual(self.channel.replies, [])

    async def test_new_topic_dispatch_waits_for_first_write_proof(self):
        handoff = DeferredRunHandoff(self.store)
        self.app._modules = replace(self.app._modules, scheduling=replace(self.app._modules.scheduling, handoff=handoff))
        admission = OrdinaryAdmission(self.store, lambda: self.fail("unexpected admission closure"), "native", handoff=handoff)
        for i, failure in enumerate((None, InputRejected("declined"), InputResultUnknown("disconnected"), None)):
            with self.subTest(failure=failure):
                plan_id = self.fixture.manager_plan(f"plan-{i}")
                claim = self.store.schedules.claim_due(plan_id, app_id="app", now=3700)
                root, topic = f"om_{i}", f"omt_{i}"
                self.channel.send_results.append(sent_result(root, chat_id="oc_group", thread_id=topic, root_id=root))
                dispatched = asyncio.get_running_loop().create_future()
                released = asyncio.Event()

                async def start(*, binding, run_id, **kwargs):
                    self.store.begin_scheduled_initial(run_id, binding.id)
                    target = StartedTurn(binding.id, f"session-{i}", "execution")
                    admission.register_target(binding.id, target.thread_id)
                    write = PendingInput(admission, target, initial_run_id=run_id, handoff=handoff)
                    receipt = Submission(SubmitDisposition.STARTED, binding.id, target.thread_id,
                                         target.turn_id, released.set)
                    dispatched.set_result((write, receipt))
                    return write

                with patch.object(self.runtime, "submit_initial", start):
                    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                        task = group.create_task(self.app.dispatch_scheduled_run(claim))
                        write, receipt = await dispatched
                        run = self.store.schedules.get_run(claim.run.id)
                        self.assertEqual((run.phase, run.barrier, run.initial_turn_id), ("starting_turn", "held", None))
                        self.assertFalse(task.done() or released.is_set())
                        # A human may join this opening execution while its own input proof is pending.
                        with self.assertRaises(ScheduledInitialStartConflict):
                            admission.require_scheduled_access(run.binding_id)
                        with self.assertRaises(ScheduledInitialStartConflict):
                            admission.require_scheduled_access(run.binding_id, joining_execution="later")
                        admission.require_scheduled_access(run.binding_id, joining_execution=receipt.turn_id)
                        joined = PendingInput(admission, StartedTurn(run.binding_id, receipt.thread_id, receipt.turn_id))
                        joined.resolve(replace(receipt, disposition=SubmitDisposition.STEERED))
                        self.assertEqual((await joined.wait_accepted()).turn_id, receipt.turn_id)
                        # A terminal without an accepted opening cannot supply the missing receipt.
                        self.store.release_scheduled_initial_turn(run.binding_id, "later")
                        self.store.release_scheduled_initial_turn(run.binding_id, "execution")
                        self.assertEqual(self.store.schedules.get_run(run.id), run)
                        self.app._policy = replace(self.app._policy, declaration=replace(
                            self.app._policy.declaration, opening_only_assessment=True))
                        for execution in ("later", receipt.turn_id):
                            self.runtime.turn_activity_values[run.binding_id] = turn_activity_snapshot(
                                binding_id=run.binding_id, thread_id=receipt.thread_id, turn_id=execution)
                            result = await self.app.report_run_outcome(
                                source_thread_id=receipt.thread_id, source_turn_id=execution, outcome="failed")
                            self.assertEqual(result.get("recorded", False), execution == receipt.turn_id)
                        with self.assertRaises(ScheduleConflict):
                            handoff.mark_started(self.store, run.id, run.binding_id, "later")
                        with self.assertRaises(ValueError):
                            write.resolve(replace(receipt, disposition=SubmitDisposition.STEERED))
                        if i == 3:
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await task
                            self.store.schedules.set_run(run.id, barrier="unknown", error_code="dispatch_timeout")
                            admission.require_scheduled_access(run.binding_id, joining_execution=receipt.turn_id)
                        write.resolve(failure or receipt)
                        run = self.store.schedules.get_run(claim.run.id)
                        if not task.cancelled():
                            await task
                if failure is None:
                    self.assertEqual((run.phase, run.barrier, run.initial_turn_id), ("handed_off", "held", "execution"))
                    self.assertIsNone(run.error_code)
                    self.assertTrue(released.is_set())
                    self.store.release_scheduled_initial_turn(run.binding_id, "execution")
                    self.assertEqual(self.store.schedules.get_run(run.id).barrier, "released")
                else:
                    expected = ("released", "input_rejected") if isinstance(failure, InputRejected) else (
                        "unknown", "initial_start_unknown")
                    self.assertEqual((run.barrier, run.error_code), expected)
                    self.assertIsNone(run.initial_turn_id)
                    if isinstance(failure, InputResultUnknown):
                        with self.assertRaises(ScheduledInitialStartConflict):
                            admission.require_scheduled_access(run.binding_id, joining_execution=receipt.turn_id)
                    self.assertFalse(released.is_set())

    async def test_group_access_rejects_new_topic_run_without_modifying_plan(self):
        claim = self.claim()
        self.app._group_access = GroupAccessService(GroupAccessRule("only"))
        await self.app.dispatch_scheduled_run(claim)
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual(run.error_code, "group_not_enabled")
        self.assertEqual(run.barrier, "released")
        self.assertEqual(self.channel.send_calls, [])
        self.assertEqual(self.submissions, [])
        self.assertEqual(self.store.schedules.get(claim.plan.id).enabled, claim.plan.enabled)
        self.assertEqual(self.store.schedules.get(claim.plan.id).revision, claim.plan.revision)

    async def test_group_access_captures_new_topic_rule_before_awaits(self):
        claim = self.claim()
        self.app._group_access = GroupAccessService(GroupAccessRule("only", ("oc_group",)))
        async def lookup(chat_id):
            self.app._group_access = GroupAccessService(GroupAccessRule("only"))
            return SimpleNamespace(chat_mode="topic")
        self.queue_topic()
        with patch.object(self.channel, "get_chat_info", side_effect=lookup):
            await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(len(self.submissions), 1)

    async def test_group_access_unknown_chat_and_lookup_failure_are_dispatch_rejected(self):
        claim = self.claim()
        self.app._group_access = GroupAccessService(GroupAccessRule("only"))
        for index, failure in enumerate((SimpleNamespace(chat_mode="unknown"), OSError("lookup failed"))):
            if index:
                claim = self.store.schedules.claim_due(claim.plan.id, app_id="app", now=220)
                self.assertIsNotNone(claim)
            lookup = AsyncMock(side_effect=failure) if isinstance(failure, Exception) else AsyncMock(return_value=failure)
            with patch.object(self.channel, "get_chat_info", lookup):
                await self.app.dispatch_scheduled_run(claim)
                lookup.assert_awaited_once_with("oc_group")
            run = self.store.schedules.get_run(claim.run.id)
            self.assertEqual(run.error_code, "dispatch_rejected")
            self.assertEqual(run.barrier, "released")
        self.assertEqual(self.channel.send_calls, [])
        self.assertEqual(self.submissions, [])

    async def test_fresh_topic_has_ordinary_defaults_real_origin_and_keeps_group_selection(self):
        claim = self.claim("$reports 检查资源")
        group = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        previous = self.store.create_channel_binding(scope=group, project_alias="work", creator_id="ou_user")
        self.queue_topic()
        await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(self.store.active_binding(group.key).id, previous.id)
        run = self.store.schedules.get_run(claim.run.id)
        binding = self.store.get(run.binding_id)
        self.assertEqual(binding.message_context_mode.value, "current-only")
        self.assertIsNone(binding.turn_settings)
        self.assertFalse(binding.task_feedback.progress_card_enabled)
        self.assertFalse(binding.task_feedback.reaction_pulse_enabled)
        submission = self.submissions[0]
        self.assertIsInstance(submission["origin"], ScheduledOrigin)
        self.assertEqual(submission["origin"].message_id, "om_root")
        self.assertEqual(submission["skill_names"], ("reports",))
        self.assertTrue(submission["input"].startswith(claim.plan.instructions))
        metadata = json.loads(without_runtime_guidance(submission["input"]).split("<scheduled_plan>\n")[1].split("\n</scheduled_plan>")[0])
        self.assertEqual(metadata["kind"], "scheduled_plan")
        self.assertEqual(metadata["version"], 1)
        self.assertEqual(metadata["execution_host"], "netizen")
        # New-topic metadata has its own flat schema; history preserves the raw native input.
        from netizen_cli.prompt_projection import ConversationInput, project_conversation_input
        for text in (submission["input"], without_runtime_guidance(submission["input"])):
            self.assertEqual(project_conversation_input(text), ConversationInput(text, raw=True))
        self.assertEqual(metadata["trigger_source"], "scheduled")
        self.assertIn("attribution only", metadata["handling"])
        self.assertNotIn("sender_id", metadata)
        self.assertEqual(self.receipts, [run.id])
        self.assertIsNone(self.channel.send_calls[0][2].reply_to)

    async def test_manual_trigger_uses_same_topic_origin_and_saved_request_without_human_attribution(self):
        claim = self.claim("$reports 使用已保存的明确资源\n\n" + "保留完整指令" * 600)
        claim = replace(claim, run=replace(claim.run, trigger_source="manual"))
        group = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        previous = self.store.create_channel_binding(scope=group, project_alias="work", creator_id="ou_user")
        self.queue_topic(promote=True)
        await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(self.store.active_binding(group.key).id, previous.id)
        root, seed = self.channel.send_calls
        self.assertIn("手动触发", str(root[1].card))
        self.assertIn("手动触发", seed[1])
        self.assertNotIn("自动", str(root[1].card) + seed[1])
        body = root[1].card["body"]["elements"]
        self.assertIn("手动触发", body[0]["text"]["content"])
        panel, = _elements(root[1].card, "collapsible_panel")
        self.assertFalse(panel["expanded"])
        self.assertEqual(panel["elements"][0]["text"]["content"], claim.plan.instructions[:3000] + "…")
        self.assertEqual(body[-1]["text"]["content"], "运行中可用 /stop 停止，结束后可在本话题继续交流。")
        submission, = self.submissions
        metadata = json.loads(without_runtime_guidance(submission["input"]).split("<scheduled_plan>\n")[1].split("\n</scheduled_plan>")[0])
        self.assertEqual(metadata["trigger_source"], "manual")
        self.assertEqual(metadata["creation_source"], claim.plan.source)
        self.assertIn("attribution only", metadata["handling"])
        self.assertNotIn("feishu_current_message", submission["input"])
        self.assertNotIn("sender", metadata)
        self.assertNotIn("sender_id", metadata)
        self.assertEqual(submission["skill_names"], ("reports",))
        self.assertTrue(submission["input"].startswith(claim.plan.instructions))
        self.assertEqual(submission["owner_id"], "scheduled_plan:" + claim.plan.id)
        self.assertEqual(submission["origin"].message_id, "om_seed")
        self.assertIsInstance(submission["origin"], ScheduledOrigin)
        self.assertEqual(self.receipts, [claim.run.id])

    async def test_trigger_card_keeps_claimed_content_and_auto_archive_hint_after_plan_edit(self):
        claim = self.claim("首行\n\n第三行\n" + "任务内容" * 800, auto_archive=True)
        self.store.schedules.update(claim.plan.id, expected_revision=claim.plan.revision,
            request_id="edit-after-claim", changes={"instructions": "后续的新内容", "auto_archive": False}, now=160)
        self.queue_topic()

        await self.app.dispatch_scheduled_run(claim)

        card = self.channel.send_calls[0][1].card
        self.assertEqual(card["header"]["title"]["content"], "定时任务 · 日报")
        body = card["body"]["elements"]
        self.assertEqual(body[0]["text"]["content"], "自动触发 · 1970-01-01T00:02+00:00 · UTC")
        self.assertEqual(body[1]["text"]["content"], "内容预览\n首行\n\n第三行…")
        panel, = _elements(card, "collapsible_panel")
        self.assertFalse(panel["expanded"])
        self.assertEqual(panel["elements"][0]["text"]["content"], claim.plan.instructions[:3000] + "…")
        self.assertEqual(body[-1]["text"]["content"], "成功完成且结果送达后自动归档；运行中可用 /stop 停止。")
        self.assertNotIn("后续的新内容", str(card))
        self.assertNotIn("继续交流", str(card))
        self.assertEqual(self.submissions[0]["input"].split("\n\n<scheduled_plan>\n")[0], claim.plan.instructions)

    async def test_promotion_uses_distinct_stable_uuid_and_seed_completion_origin(self):
        claim = self.claim()
        self.queue_topic(promote=True)
        await self.app.dispatch_scheduled_run(claim)
        root, seed = self.channel.send_calls
        self.assertEqual(root[2].uuid, claim.run.root_uuid)
        self.assertEqual(seed[2].uuid, claim.run.seed_uuid)
        self.assertNotEqual(root[2].uuid, seed[2].uuid)
        self.assertEqual(seed[2].reply_to, "om_root")
        self.assertTrue(seed[2].reply_in_thread)
        self.assertEqual(seed[2].reply_target_gone, "fail")
        self.assertEqual(self.submissions[0]["origin"].message_id, "om_seed")

    async def assert_catch_up_snapshot(self, *, promote):
        settings = SessionSettings(turn_settings=BindingTurnSettings("chosen-model", "high", "default"),
            message_context_mode=MentionContextMode.CATCH_UP)
        claim = self.claim(session_settings=settings)
        self.store.schedules.update(claim.plan.id, expected_revision=1, request_id="changed-after-claim",
            changes={"session_settings": SessionSettings()}, now=161)
        message_id = "om_seed" if promote else "om_root"
        anchor = MessageContextAnchor(message_id, 12345)
        self.history.anchors[message_id] = anchor
        self.queue_topic(promote=promote)
        await self.app.dispatch_scheduled_run(claim)
        binding = self.submissions[0]["binding"]
        self.assertEqual(SessionSettings.from_binding(binding), settings)
        self.assertEqual(binding.context_anchor, anchor)
        self.assertEqual(self.history.resolve_calls, [(FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_fresh"), message_id)])
        self.assertEqual(self.history.read_calls, [])
        self.assertNotIn("context_commit", self.submissions[0])

    async def test_claimed_settings_and_new_group_topic_seed_anchor_are_frozen(self):
        await self.assert_catch_up_snapshot(promote=True)

    async def test_topic_group_uses_its_exact_new_root_as_context_boundary(self):
        await self.assert_catch_up_snapshot(promote=False)

    async def test_missing_context_evidence_does_not_start_native_task(self):
        claim = self.claim(session_settings=SessionSettings(message_context_mode=MentionContextMode.CATCH_UP))
        self.queue_topic(promote=True)
        self.app._message_history = None
        await self.app.dispatch_scheduled_run(claim)
        self.assertFalse(self.submissions)
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual(run.barrier, "released")
        self.assertIsNone(run.binding_id)

    async def test_private_target_never_enables_catch_up_even_with_saved_group_settings(self):
        claim = self.claim(session_settings=SessionSettings(message_context_mode=MentionContextMode.CATCH_UP))
        self.channel.chat_types["oc_group"] = "p2p"
        await self.app.dispatch_scheduled_run(claim)
        self.assertFalse(self.channel.send_calls)
        self.assertFalse(self.submissions)

    async def progress_fixture(self):
        settings = SessionSettings(task_feedback=BindingTaskFeedback(True, True))
        claim = self.claim(session_settings=settings)
        self.queue_topic(promote=True)
        original_submit = self.runtime.submit_initial

        async def submit(**kwargs):
            submission = await original_submit(**kwargs)
            self.runtime.turn_activity_values[submission.binding_id] = turn_activity_snapshot(
                binding_id=submission.binding_id, thread_id=submission.thread_id, turn_id=submission.turn_id)
            return submission

        self.runtime.submit_initial = submit
        self.app._reactions.start = AsyncMock(return_value=True)
        self.channel.reply_results.append(sent_result("om_progress", chat_id="oc_group", thread_id="omt_fresh"))
        await self.app.dispatch_scheduled_run(claim)
        request = self.submissions[0]
        self.app._reactions.start.assert_awaited_once_with("turn-initial", "om_seed", pulse_enabled=True)
        self.assertEqual(self.receipts, [claim.run.id])
        self.assertEqual(len(self.app._progress_cards._sessions), 1)
        return claim, request

    async def assert_progress_completion(self, *, topic, retry=False):
        claim, request = await self.progress_fixture()
        if retry:
            self.channel.card_update_results.append(TimeoutError("response lost after patch"))
        self.channel.card_update_results.append(SendResult(success=True, raw={"code": 0}))
        self.channel.fetched_messages["om_progress"] = {"code": 0, "data": {"items": [
            {"message_id": "om_progress", "chat_id": "oc_group", "thread_id": topic}]}}
        self.store.schedules.release(claim.run.id)
        await self.app.handle_completion(TurnOutcome(binding_id=request["binding"].id,
            thread_id="native-" + claim.run.id, turn_id="turn-initial", owner_id=request["owner_id"], origin=request["origin"],
            result=completed_turn_result(final_response="scheduled card result"), task_feedback=BindingTaskFeedback(True, True)))
        self.assertEqual(len(self.channel.replies), 1)
        self.assertEqual(len(self.channel.updates), 2 if retry else 1)
        self.assertEqual(self.channel.updates[-1][0], "om_progress")
        self.assertIn("scheduled card result", str(self.channel.updates[-1][1]))
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual(run.delivery_state, "sent" if topic == "omt_fresh" else "unknown")
        self.assertEqual(run.barrier, "released")

    async def test_progress_card_records_confirmed_delivery_without_extra_reply(self):
        trace = self.record_initial_delivery("scheduled_topic_sent")
        await self.assert_progress_completion(topic="omt_fresh")
        self.record_initial_receipt(trace)

    def record_initial_delivery(self, name):
        ids = itertools.count(1)
        self.enterContext(patch("uuid.uuid4", side_effect=lambda: UUID(int=next(ids))))
        return expect_presenter_trace(self, self.fixture, name)

    def record_initial_receipt(self, trace):
        run = self.store.schedules.get_run(self.submissions[0]["run_id"])
        trace.append(["scheduled_receipt", run.initial_turn_id, run.delivery_state, run.barrier])

    async def test_progress_card_destination_unknown_does_not_duplicate_result(self):
        await self.assert_progress_completion(topic="omt_other")

    async def test_progress_card_retry_confirms_delivery_without_extra_reply(self):
        await self.assert_progress_completion(topic="omt_fresh", retry=True)

    async def assert_uncertain_progress_update(self, response, *, state="unknown", later=None):
        claim, request = await self.progress_fixture()
        self.store.schedules.release(claim.run.id)
        responses = [response] if getattr(response, "success", False) else [response, response, response]
        if later is not None:
            responses[1:] = [later, later]
        self.channel.card_update_results.extend(responses)
        await self.app.handle_completion(TurnOutcome(
            binding_id=request["binding"].id, thread_id="native-" + claim.run.id,
            turn_id="turn-initial", owner_id=request["owner_id"], origin=request["origin"],
            result=completed_turn_result(final_response="only one terminal result"),
            partial_answers=(PartialAnswer("native-" + claim.run.id, "turn-initial", "partial-one", "card partial"),),
            task_feedback=BindingTaskFeedback(True, True)))
        self.assertEqual(len(self.channel.replies), 1)  # initial progress card only
        self.assertEqual(len(self.channel.updates), len(responses))
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual(run.delivery_state, state)
        self.assertEqual(run.barrier, "released")

    async def test_terminal_update_response_lost_does_not_send_another_result(self):
        trace = self.record_initial_delivery("scheduled_topic_unknown")
        await self.assert_uncertain_progress_update(TimeoutError("response lost after patch"))
        self.record_initial_receipt(trace)

    async def test_terminal_update_false_without_receipt_stays_unknown(self):
        await self.assert_uncertain_progress_update(SendResult(success=False))

    async def test_sdk_missing_patch_response_is_not_delivery_confirmation(self):
        peer = SimpleNamespace(_patch_card=AsyncMock(return_value=None))
        result = await FeishuChannel.update_card(peer, "om_progress", {})
        self.assertTrue(result.success)  # SDK permits a missing raw receipt.
        await self.assert_uncertain_progress_update(result)

    async def test_terminal_update_explicit_rejection_does_not_resend_result(self):
        await self.assert_uncertain_progress_update(
            SendResult(success=False, raw={"code": 230017}), state="failed")

    async def test_later_rejection_does_not_disprove_an_earlier_unknown_update(self):
        await self.assert_uncertain_progress_update(
            TimeoutError("response lost after patch"),
            later=SendResult(success=False, raw={"code": 230017}),
        )

    async def test_terminal_render_failure_before_update_can_fall_back(self):
        claim, request = await self.progress_fixture()
        self.store.schedules.release(claim.run.id)
        self.channel.reply_results.extend([
            sent_result("om_partial", chat_id="oc_group", thread_id="omt_fresh"),
            sent_result("om_final", chat_id="oc_group", thread_id="omt_fresh"),
        ])
        with patch("netizen_cli.channel.presentation.turn_progress_card", side_effect=ValueError("cannot render")):
            await self.app.handle_completion(TurnOutcome(
                binding_id=request["binding"].id, thread_id="native-" + claim.run.id,
                turn_id="turn-initial", owner_id=request["owner_id"], origin=request["origin"],
                result=completed_turn_result(final_response="render fallback"),
                partial_answers=(PartialAnswer("native-" + claim.run.id, "turn-initial", "partial-one", "original partial"),),
                task_feedback=BindingTaskFeedback(True, True)))
        self.assertEqual(len(self.channel.replies), 3)
        self.assertEqual(self.channel.replies[-2][1], OutboundPost(markdown="**阶段性答案**\n\noriginal partial"))
        self.assertEqual(self.channel.replies[-1][1], "render fallback")
        self.assertEqual(self.channel.updates, [])
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "sent")

    async def test_old_run_survives_busy_retention_until_final_card_delivery_is_confirmed(self):
        claim, request = await self.progress_fixture()
        self.channel.card_update_results.append(SendResult(success=True, raw={"code": 0}))
        for occurrence in range(1, 102):
            self.assertIsNone(self.store.schedules.claim_due(
                claim.plan.id, app_id="app", now=160 + 60 * occurrence))
        self.store.schedules.release(claim.run.id)
        self.channel.fetched_messages["om_progress"] = {"code": 0, "data": {"items": [
            {"message_id": "om_progress", "chat_id": "oc_group", "thread_id": "omt_fresh"}]}}
        entered = asyncio.Event()
        proceed = asyncio.Event()
        original_fetch = self.channel.fetch_message

        async def blocked_confirmation(message_id):
            self.assertEqual(message_id, "om_progress")
            entered.set()
            await proceed.wait()
            return await original_fetch(message_id)

        self.channel.fetch_message = blocked_confirmation
        completion = asyncio.create_task(self.app.handle_completion(TurnOutcome(
            binding_id=request["binding"].id, thread_id="native-" + claim.run.id,
            turn_id="turn-initial", owner_id=request["owner_id"], origin=request["origin"],
            result=completed_turn_result(final_response="retained result"),
            task_feedback=BindingTaskFeedback(True, True))))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            pending_receipt = self.store.schedules.get_run(claim.run.id)
            self.assertEqual(pending_receipt.barrier, "released")
            self.assertIsNone(pending_receipt.delivery_state)
            retained = self.store.schedules.list_runs(claim.plan.id, limit=1001)
            self.assertEqual(sum(run.error_code == "skipped_busy" for run in retained), 100)
            self.assertIn(claim.run.id, {run.id for run in retained})
        finally:
            proceed.set()
            await asyncio.wait_for(completion, timeout=1)
        retained = self.store.schedules.list_runs(claim.plan.id, limit=1001)
        self.assertEqual(len(retained), 100)
        self.assertNotIn(claim.run.id, {run.id for run in retained})
        self.assertEqual(len(self.channel.replies), 1)
        self.assertEqual(self.channel.updates[-1][0], "om_progress")
        self.assertIn("retained result", str(self.channel.updates[-1][1]))
        self.assertEqual(self.store.get(request["binding"].id).native_thread_id, "native-" + claim.run.id)

    async def test_publication_reconciles_only_same_uuid_and_never_starts_when_unknown(self):
        claim = self.claim()
        self.channel.send_results.extend([RuntimeError("lost"), RuntimeError("lost")])
        await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(len(self.channel.send_calls), 2)
        self.assertIs(self.channel.send_calls[0][2], self.channel.send_calls[1][2])
        self.assertFalse(self.submissions)
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual((run.barrier, run.error_code), ("released", "publishing_unknown"))

    async def test_replay_of_handed_off_claim_never_publishes_or_releases_it(self):
        claim = self.claim()
        self.queue_topic()
        await self.app.dispatch_scheduled_run(claim)
        await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(len(self.channel.send_calls), 1)
        self.assertEqual(len(self.submissions), 1)
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual((run.phase, run.barrier), ("handed_off", "held"))

    async def test_definite_reconciliation_error_does_not_erase_first_unknown_send(self):
        claim = self.claim()
        self.channel.send_results.extend([
            RuntimeError("first response lost"),
            sent_result("", chat_id="oc_group", success=False, code=230071),
        ])
        await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(self.store.schedules.get_run(claim.run.id).error_code, "publishing_unknown")
        self.assertFalse(self.submissions)

    async def test_claimed_deleted_plan_still_dispatches_snapshot(self):
        claim = self.claim()
        self.store.schedules.delete(claim.plan.id, expected_revision=1, request_id="delete-plan", now=161)
        self.queue_topic()
        await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(len(self.submissions), 1)
        self.assertTrue(self.submissions[0]["input"].startswith("检查明确资源"))

    async def test_user_created_topic_binding_is_never_overwritten(self):
        claim = self.claim()
        target = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_fresh")
        user_binding = self.store.create_channel_binding(scope=target, project_alias="work", creator_id="ou_user")
        self.queue_topic()
        await self.app.dispatch_scheduled_run(claim)
        self.assertFalse(self.submissions)
        self.assertEqual(self.store.active_binding(target.key).id, user_binding.id)
        self.assertEqual(self.store.schedules.get_run(claim.run.id).error_code, "scope_conflict")

    async def test_known_root_blocks_input_until_initial_handoff(self):
        claim = self.claim()
        seed_started, finish_seed = asyncio.Event(), asyncio.Event()
        async def send(_to, _content, opts):
            if opts.reply_to is None:
                return sent_result("om_root", chat_id="oc_group")
            seed_started.set()
            await finish_seed.wait()
            return sent_result("om_seed", chat_id="oc_group", thread_id="omt_fresh", root_id="om_root", parent_id="om_root")
        self.channel.send = send
        dispatch = asyncio.create_task(self.app.dispatch_scheduled_run(claim))
        await asyncio.wait_for(seed_started.wait(), timeout=2)
        try:
            await self.app.handle_message(FakeMessage("调整计划", message_id="om_input", chat_id="oc_group", thread_id="omt_fresh", chat_type="group", raw={"root_id": "om_root"}))
            self.assertIn("正在启动", str(self.channel.replies[-1][1]))
            self.assertFalse(self.runtime.submit_calls)
        finally:
            finish_seed.set()
            await dispatch

    async def test_cancelled_send_is_publication_unknown(self):
        claim = self.claim()
        begun = asyncio.Event()
        async def send(*_args):
            begun.set()
            await asyncio.Event().wait()
        self.channel.send = send
        task = asyncio.create_task(self.app.dispatch_scheduled_run(claim))
        await asyncio.wait_for(begun.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.store.schedules.get_run(claim.run.id).error_code, "publishing_unknown")
        self.assertFalse(self.submissions)

    async def test_unknown_target_is_rejected_before_sending(self):
        claim = self.claim()
        self.channel.chat_types["oc_group"] = "unknown"
        await self.app.dispatch_scheduled_run(claim)
        self.assertFalse(self.channel.send_calls)
        self.assertFalse(self.submissions)
        self.assertEqual(self.store.schedules.get_run(claim.run.id).error_code, "dispatch_rejected")

    async def test_private_dispatch_and_stop_preserve_direct_conversation(self):
        source_scope = FeishuScope("app", "oc_group", ScopeKind.DIRECT)
        source = self.store.create_channel_binding(scope=source_scope, project_alias="work", creator_id="ou_user")
        self.channel.chat_types["oc_group"] = "p2p"
        claim = self.claim()
        self.queue_topic(promote=True)
        await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(len(self.submissions), 1)
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual(run.topic_id, "omt_fresh")
        self.assertEqual(self.store.get(run.binding_id).scope_key, FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_fresh").key)
        self.assertEqual(self.submissions[0]["origin"].message_id, "om_seed")
        self.runtime.active[run.binding_id] = ActiveTurnSnapshot(run.binding_id, "native-" + run.id, "turn-initial", "scheduled_plan:" + claim.plan.id, ActiveState.RUNNING)
        await self.app.handle_message(FakeMessage("/stop", message_id="om_stop_private", chat_id="oc_group", thread_id="omt_fresh", chat_type="p2p"))
        self.assertEqual(self.runtime.stop_calls, [run.binding_id])
        self.assertEqual(self.store.active_binding(source_scope.key).id, source.id)

    async def test_topic_group_dispatch_starts_an_independent_topic(self):
        source_scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_source")
        source = self.store.create_channel_binding(scope=source_scope, project_alias="work", creator_id="ou_user")
        self.channel.chat_types["oc_group"] = "topic"
        claim = self.claim()
        self.queue_topic()
        await self.app.dispatch_scheduled_run(claim)
        self.assertEqual(len(self.submissions), 1)
        self.assertEqual(len(self.channel.send_calls), 1)
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual(run.topic_id, "omt_fresh")
        self.assertEqual(self.store.get(run.binding_id).scope_key, FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_fresh").key)
        self.assertEqual(self.store.active_binding(source_scope.key).id, source.id)

    async def test_completion_delivery_records_real_result_without_reopening_barrier(self):
        claim = self.claim()
        self.queue_topic()
        await self.app.dispatch_scheduled_run(claim)
        request = self.submissions[0]
        self.store.schedules.release(claim.run.id)
        self.channel.reply_results.append(SendResult(success=False))
        await self.app.handle_completion(TurnOutcome(binding_id=request["binding"].id, thread_id="native-" + claim.run.id,
            turn_id="turn-initial", owner_id=request["owner_id"], origin=request["origin"], result=SimpleNamespace(status="completed", final_response="报告", items=())))
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual(run.delivery_state, "unknown")
        self.assertEqual(run.barrier, "released")

    async def completion_fixture(self):
        claim = self.claim()
        self.queue_topic(promote=True)
        await self.app.dispatch_scheduled_run(claim)
        self.store.schedules.release(claim.run.id)
        request = self.submissions[0]
        return claim, request

    def use_sdk_reply(self, reply):
        # Exercise the real public reply and sender, including its default
        # target-gone downgrade. Only the HTTP driver is replaced.
        driver = SimpleNamespace(reply_message=AsyncMock(side_effect=reply), create_message=AsyncMock())
        sender = OutboundSender(driver, OutboundConfig(retry=RetryConfig(max_attempts=1)))

        async def send(to, content, opts):
            outbound = OutboundPost(markdown=content) if isinstance(content, str) else content
            return await sender.send(outbound, receive_id=to, receive_id_type=opts.receive_id_type,
                reply_to=opts.reply_to, reply_in_thread=opts.reply_in_thread,
                reply_target_gone=opts.reply_target_gone, uuid_=opts.uuid)

        peer = SimpleNamespace(send=send)

        async def sdk_reply(origin, content, opts=None):
            return await FeishuChannel.reply(peer, origin, content, opts)

        self.channel.reply = sdk_reply
        return driver

    async def test_scheduled_first_turn_captures_process_display_and_preserves_delivery(self):
        for card, enabled in itertools.product((True, False), repeat=2):
            with self.subTest(card=card, enabled=enabled):
                async with scheduled_channel_fixture() as fx, asyncio.timeout(5):
                    feedback = BindingTaskFeedback(progress_card_enabled=card, process_enabled=enabled)
                    plan = fx.store.schedules.create(workspace=WorkspacePolicy(), name="日报", instructions="报告",
                        project_alias="work", app_id="app", chat_id="oc_group", request_id="create", now=100,
                        schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
                        session_settings=SessionSettings(task_feedback=feedback))
                    claim = fx.store.schedules.claim_due(plan.plan_id, app_id="app", now=160)
                    root = "om_root"
                    topic = "omt_fresh"
                    fx.channel.send_results.append(sent_result(root, chat_id="oc_group", thread_id=topic, root_id=root))
                    fx.channel.reply_results.append(sent_result("om_content", chat_id="oc_group", thread_id=topic))
                    wire = ProcessTransport([])
                    fx.app._progress_cards._process_port = wire.port
                    process_mid = "synthetic-process-1"
                    for mid in (process_mid, "om_content"):
                        fx.channel.fetched_messages[mid] = {"code": 0, "data": {"items": [{
                            "message_id": mid, "chat_id": "oc_group", "thread_id": topic, "root_id": root,
                            "parent_id": root, "deleted": False,
                        }]}}
                    async def start(**kwargs):
                        initial = await fx.submit_initial(**kwargs)
                        captured = initial.task_feedback.capture(ProgressCardSettings)
                        activity = ActivityAccumulator()
                        steps = (TurnPlanStepSnapshot("检查清单", TurnPlanStepState.IN_PROGRESS),)
                        activity.apply_plan(steps, captured)
                        snapshot = turn_activity_snapshot(binding_id=initial.binding_id, thread_id=initial.thread_id,
                                                          turn_id=initial.turn_id, steps=steps)
                        fx.runtime.turn_activity_values[initial.binding_id] = replace(snapshot,
                            process_items=activity.process_items, progress_card_settings=captured.progress_card_settings)
                        return replace(initial, task_feedback=captured)
                    fx.runtime.submit_initial = start
                    with patch.object(fx.channel, "fetch_message", wraps=fx.channel.fetch_message) as read:
                        await fx.app.dispatch_scheduled_run(claim)
                        request, = fx.submissions
                        binding = request["binding"]
                        self.assertEqual(binding.task_feedback, feedback)
                        state = next(iter(fx.app._progress_cards._process.values()), None)
                        if enabled and not card:
                            await state.ready.wait()
                        fx.store.schedules.release(claim.run.id)
                        if card:
                            fx.channel.card_update_results.append(SendResult(success=True, raw={"code": 0}))
                        await fx.app.handle_completion(TurnOutcome(binding_id=binding.id, thread_id="native-" + claim.run.id,
                            turn_id="turn-initial", origin=request["origin"], owner_id=request["owner_id"],
                            result=completed_turn_result(final_response="日报正文"), activity=fx.runtime.turn_activity_values[binding.id],
                            task_feedback=feedback.capture(ProgressCardSettings)))
                        if state and state.task:
                            await state.task
                        self.assertEqual([args.args[0] for args in read.await_args_list].count(process_mid), int(enabled and not card))
                    self.assertEqual(bool(wire.created), enabled and not card)
                    self.assertEqual(wire.completed, set(wire.created))
                    self.assertEqual(fx.receipts, [claim.run.id])
                    self.assertEqual(fx.store.schedules.get_run(claim.run.id).delivery_state, "sent")
                    self.assertEqual([mid for mid, _ in fx.channel.replies], [root])
                    self.assertEqual([mid for mid, _ in fx.channel.updates], ["om_content"] if card else [])
                    if card:
                        self.assertEqual("执行过程" in str(fx.channel.replies[0][1]), enabled)
                    self.assertIn("日报正文", str((fx.channel.updates or fx.channel.replies)[-1][1]))
                    self.assertEqual(len(fx.channel.send_calls), 1)  # Only the scheduled topic root.

    async def test_confirmed_process_does_not_confirm_an_unverified_scheduled_answer(self):
        wire = ProcessTransport([])
        self.app._progress_cards._process_port = wire.port
        mid = "synthetic-process-1"
        self.channel.fetched_messages[mid] = {"code": 0, "data": {"items": [{
            "message_id": mid, "chat_id": "oc_group", "thread_id": "omt_fresh",
            "root_id": "om_root", "parent_id": "om_seed", "deleted": False,
        }]}}
        submit = self.runtime.submit_initial
        async def start(**kwargs):
            initial = await submit(**kwargs)
            activity = turn_activity_snapshot(binding_id=initial.binding_id, thread_id=initial.thread_id,
                                              turn_id=initial.turn_id)
            self.runtime.turn_activity_values[initial.binding_id] = replace(activity, process_items=(
                ObservedProcessItem("read", "operation", "Read", 1_800_000_000),
            ))
            return initial
        self.runtime.submit_initial = start
        claim, request = await self.completion_fixture()
        state, = self.app._progress_cards._process.values()
        await state.ready.wait()
        self.channel.reply_results.append(sent_result("answer", chat_id="oc_group", thread_id="other-topic"))
        await self.finish_fixture(claim, request)
        await state.task
        self.assertEqual(wire.completed, {mid})
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "unknown")

    async def finish_fixture(self, claim, request, content="验收成功", *, activity=None):
        await self.app.handle_completion(TurnOutcome(binding_id=request["binding"].id,
            thread_id="native-" + claim.run.id, turn_id="turn-initial",
            owner_id=request["owner_id"], origin=request["origin"],
            cwd=request["cwd"], activity=activity,
            result=completed_turn_result(final_response=content)))

    async def finish_files_fixture(self, claim, request, *, inline_image=False):
        (self.fixture.project_root / "report.pdf").write_bytes(b"pdf")
        items = [file_change_item("report.pdf")]
        response = "report complete"
        if inline_image:
            image = self.fixture.project_root / "preview.png"
            image.write_bytes(PNG)
            items.append(image_generation_item(image))
            response += "\n\n![preview](preview.png)"
        await self.app.handle_completion(TurnOutcome(
            binding_id=request["binding"].id, thread_id="native-" + claim.run.id,
            turn_id="turn-initial", owner_id=request["owner_id"], origin=request["origin"],
            cwd=request["cwd"],
            result=completed_turn_result(*items, final_response=response)))

    async def test_file_card_response_lost_does_not_publish_fallback_text(self):
        claim, request = await self.completion_fixture()
        self.channel.reply_results.append(TimeoutError("response lost after send"))
        await self.finish_files_fixture(claim, request, inline_image=True)
        self.assertEqual(len(self.channel.replies), 1)
        self.assertIsInstance(self.channel.replies[0][1], OutboundCard)
        self.assertIn("![preview](img_uploaded_1)", str(self.channel.replies[0][1].card))
        self.assertEqual(len(self.channel.upload_calls), 1)
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual(run.delivery_state, "unknown")
        self.assertEqual(run.barrier, "released")

    async def test_inline_image_upload_failure_keeps_files_and_confirmed_delivery(self):
        claim, request = await self.completion_fixture()
        self.channel.upload_results.append(TimeoutError("upload response lost"))
        self.channel.reply_results.append(sent_result("om_final", chat_id="oc_group", thread_id="omt_fresh"))
        with self.assertLogs("netizen_cli.result_images", level="WARNING"):
            await self.finish_files_fixture(claim, request, inline_image=True)
        self.assertEqual(len(self.channel.upload_calls), 1)
        self.assertEqual(len(self.channel.replies), 1)
        card = self.channel.replies[0][1]
        self.assertIsInstance(card, OutboundCard)
        visible = "\n".join(element["content"] for element in _elements(card.card, "markdown"))
        self.assertIn("report complete", visible)
        self.assertNotIn("![preview]", visible)
        self.assertIn("preview", visible)
        self.assertEqual(len(_card_button_values(card, "发送")), 2)
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual((run.delivery_state, run.barrier), ("sent", "released"))

    async def test_local_image_without_files_preserves_post_type_and_unknown_send_is_not_retried(self):
        claim, request = await self.completion_fixture()
        (self.fixture.project_root / "existing.png").write_bytes(PNG)
        driver = self.use_sdk_reply(TimeoutError("response lost after send"))

        await self.finish_fixture(claim, request, "existing image\n\n![preview](existing.png)")

        driver.reply_message.assert_awaited_once()
        driver.create_message.assert_not_awaited()
        sent = driver.reply_message.call_args.kwargs
        self.assertEqual(sent["msg_type"], "post")
        self.assertEqual(sent["message_id"], "om_seed")
        self.assertTrue(sent["reply_in_thread"])
        post = json.loads(sent["content"])
        nodes = [node for row in post["zh_cn"]["content"] for node in row]
        self.assertEqual(
            [node["text"] for node in nodes if node["tag"] == "md"],
            ["existing image\n\n![preview](img_uploaded_1)"],
        )
        self.assertEqual(len(self.channel.upload_calls), 1)
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual((run.delivery_state, run.barrier), ("unknown", "released"))

    async def test_sdk_file_card_timeout_is_unknown_without_fallback(self):
        claim, request = await self.completion_fixture()
        driver = self.use_sdk_reply(TimeoutError("response lost after send"))
        await self.finish_files_fixture(claim, request)
        driver.reply_message.assert_awaited_once()
        driver.create_message.assert_not_awaited()
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "unknown")

    async def test_file_card_preparation_failure_can_fall_back_once(self):
        claim, request = await self.completion_fixture()
        self.channel.reply_results.append(sent_result("om_final", chat_id="oc_group", thread_id="omt_fresh"))
        with patch("netizen_cli.channel.presentation.turn_files_card", side_effect=ValueError("cannot render")):
            await self.finish_files_fixture(claim, request)
        self.assertEqual([content for _, content in self.channel.replies], ["report complete"])
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "sent")

    async def test_sdk_partial_text_then_timeout_is_unknown_without_resending(self):
        claim, request = await self.completion_fixture()
        calls = 0

        async def reply(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"code": 0, "data": {"message_id": "om_first", "chat_id": "oc_group", "thread_id": "omt_fresh"}}
            raise TimeoutError("second chunk response lost")

        driver = self.use_sdk_reply(reply)
        await self.finish_fixture(claim, request, "验收结果\n" * 2000)
        self.assertEqual(driver.reply_message.await_count, 2)
        driver.create_message.assert_not_awaited()
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "unknown")

    async def test_sdk_target_gone_never_moves_scheduled_completion_to_main_chat(self):
        claim, request = await self.completion_fixture()

        async def reject(**kwargs):
            return {"code": 230017, "msg": "Bot is NOT the owner of the resource."}

        driver = self.use_sdk_reply(reject)
        await self.finish_fixture(claim, request)
        driver.create_message.assert_not_awaited()
        driver.reply_message.assert_awaited_once()
        sent = driver.reply_message.call_args.kwargs
        self.assertEqual(sent["message_id"], "om_seed")
        self.assertTrue(sent["reply_in_thread"])
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "failed")

    async def test_sdk_every_completion_chunk_stays_in_execution_topic(self):
        claim, request = await self.completion_fixture()
        calls = 0

        async def reply(**kwargs):
            nonlocal calls
            calls += 1
            data = {"message_id": "om_reply_" + str(calls), "chat_id": "oc_group",
                "thread_id": "omt_fresh", "root_id": "om_root", "parent_id": "om_seed"}
            self.channel.fetched_messages[data["message_id"]] = {"code": 0, "data": {"items": [data]}}
            return {"code": 0, "data": data}

        driver = self.use_sdk_reply(reply)
        await self.finish_fixture(claim, request, "验收结果\n" * 2000)
        self.assertGreaterEqual(driver.reply_message.await_count, 2)
        for call in driver.reply_message.call_args_list:
            self.assertEqual(call.kwargs["message_id"], "om_seed")
            self.assertTrue(call.kwargs["reply_in_thread"])
        driver.create_message.assert_not_awaited()
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "sent")

    async def test_correct_last_chunk_does_not_hide_a_wrong_first_chunk(self):
        claim, request = await self.completion_fixture()
        calls = 0

        async def reply(**kwargs):
            nonlocal calls
            calls += 1
            data = {"message_id": "om_chunk_" + str(calls), "chat_id": "oc_group",
                "thread_id": None if calls == 1 else "omt_fresh"}
            self.channel.fetched_messages[data["message_id"]] = {"code": 0, "data": {"items": [data]}}
            return {"code": 0, "data": data}

        driver = self.use_sdk_reply(reply)
        with self.assertLogs("netizen_cli.channel_app", level="WARNING"):
            await self.finish_fixture(claim, request, "验收结果\n" * 2000)
        self.assertGreaterEqual(driver.reply_message.await_count, 2)
        driver.create_message.assert_not_awaited()
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "unknown")

    async def test_partial_only_completion_checks_single_and_all_chunk_destinations(self):
        claim, request = await self.completion_fixture()
        native_id = "native-" + claim.run.id
        cases = (
            (False, "oc_group", "omt_fresh", True),
            (False, "oc_group", None, False),
            (False, "oc_group", "omt_other", False),
            (False, "oc_other", "omt_fresh", False),
            (True, "oc_group", "omt_fresh", True),
            (True, "oc_group", None, False),
        )
        for chunked, first_chat, first_topic, confirmed in cases:
            with self.subTest(chunked=chunked, chat=first_chat, topic=first_topic):
                bodies = []

                async def reply(**kwargs):
                    bodies.append(kwargs["content"])
                    index = len(bodies)
                    data = {
                        "message_id": f"om_partial_{index}",
                        "chat_id": first_chat if index == 1 else "oc_group",
                        "thread_id": first_topic if index == 1 else "omt_fresh",
                    }
                    self.channel.fetched_messages[data["message_id"]] = {
                        "code": 0, "data": {"items": [data]},
                    }
                    return {"code": 0, "data": data}

                driver = self.use_sdk_reply(reply)
                partial = PartialAnswer(native_id, "turn-initial", "partial-one",
                    "验收结果\n" * (2000 if chunked else 1))
                with patch.object(self.channel, "fetch_message", wraps=self.channel.fetch_message) as fetch:
                    await self.app.handle_completion(TurnOutcome(
                        binding_id=request["binding"].id, thread_id=native_id,
                        turn_id="turn-initial", owner_id=request["owner_id"], origin=request["origin"],
                        result=completed_turn_result(final_response=None), partial_answers=(partial,),
                    ))
                self.assertIn("答案见阶段性答案" if confirmed else "投递未确认", bodies[-1])
                self.assertNotIn("验收结果", bodies[-1])
                if not confirmed:
                    self.assertNotIn("答案见阶段性答案", bodies[-1])
                if chunked:
                    self.assertGreater(len(bodies), 2)  # Multiple partial chunks plus one closing.
                    expected_reads = len(bodies) - 1 if confirmed else 1
                    self.assertEqual(fetch.await_count, expected_reads)
                else:
                    self.assertEqual(len(bodies), 2)
                    fetch.assert_not_awaited()
                for call in driver.reply_message.await_args_list:
                    self.assertEqual(call.kwargs["message_id"], "om_seed")
                    self.assertTrue(call.kwargs["reply_in_thread"])
                driver.create_message.assert_not_awaited()
                # A confirmed closing cannot certify an unconfirmed answer batch.
                self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "sent" if confirmed else "unknown")

    async def test_running_partial_with_unknown_destination_is_not_replayed_or_a_completion_receipt(self):
        claim = self.claim()
        self.queue_topic(promote=True)
        native_id = "native-" + claim.run.id
        partial = PartialAnswer(native_id, "turn-initial", "partial-one", "stable answer")
        self.app._progress_cards = reply_presenter._ReplyCardPresenter(self.channel, poll_seconds=0.001)

        async def submit_initial(**kwargs):
            submission = await self.fixture.submit_initial(**kwargs)
            self.runtime.turn_activity_values[submission.binding_id] = replace(
                turn_activity_snapshot(binding_id=submission.binding_id,
                    thread_id=native_id, turn_id="turn-initial"),
                partial_answers=(partial,),
            )
            return submission

        self.runtime.submit_initial = submit_initial
        self.channel.reply_results.append(sent_result("om_partial", chat_id="oc_group", thread_id=None))
        checked = asyncio.Event()
        validate = self.app._scheduled_reply_confirmed

        async def validate_reply(origin, result):
            confirmed = await validate(origin, result)
            checked.set()
            return confirmed

        with patch.object(self.app, "_scheduled_reply_confirmed", side_effect=validate_reply):
            await self.app.dispatch_scheduled_run(claim)
            await asyncio.wait_for(checked.wait(), timeout=1)
        request = self.submissions[0]
        await self.app._progress_cards.park_unavailable(
            binding_id=request["binding"].id, thread_id=native_id, turn_id="turn-initial",
        )
        self.assertIsNone(self.store.schedules.get_run(claim.run.id).delivery_state)
        self.assertEqual(len(self.channel.replies), 1)
        self.assertIsInstance(self.channel.replies[0][1], OutboundPost)
        self.assertEqual(self.channel.replies[0][1].mentions, [])

        self.store.schedules.release(claim.run.id)
        self.channel.reply_results.append(sent_result("om_final", chat_id="oc_group", thread_id="omt_fresh"))
        await self.app.handle_completion(TurnOutcome(
            binding_id=request["binding"].id, thread_id=native_id, turn_id="turn-initial",
            owner_id=request["owner_id"], origin=request["origin"],
            result=completed_turn_result(final_response=None), partial_answers=(partial,),
        ))
        self.assertEqual(len(self.channel.replies), 2)
        self.assertIn("投递未确认", self.channel.replies[-1][1])
        self.assertNotIn("stable answer", self.channel.replies[-1][1])
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "unknown")

    async def test_later_execution_with_same_reply_anchor_cannot_write_delivery_or_archive(self):
        claim, request = await self.completion_fixture()
        outcome = TurnOutcome(
            binding_id=request["binding"].id, thread_id="native-" + claim.run.id, turn_id="later",
            owner_id=request["owner_id"], origin=replace(request["origin"], auto_archive=True),
            result=completed_turn_result(final_response="follow up"),
        )
        with patch.object(self.app._management, "archive_exact_binding", new_callable=AsyncMock) as archive:
            await self.app.handle_completion(outcome)
            archive.assert_not_awaited()
        self.assertIsNone(self.store.schedules.get_run(claim.run.id).delivery_state)
        self.assertIn("follow up", self.channel.replies[-1][1])

    async def test_projection_failure_clears_suppression_and_marks_run_delivery_unknown(self):
        claim, request = await self.completion_fixture()
        outcome = TurnOutcome(
            binding_id=request["binding"].id, thread_id="native-" + claim.run.id, turn_id="turn-initial",
            owner_id=request["owner_id"], origin=request["origin"], error=RuntimeError("turn failed"),
        )
        suppression = self.app._reply_suppression
        suppression.suppress(outcome.thread_id, outcome.turn_id, outcome.turn_id)
        with patch("netizen_cli.runtime.codex_replies.describe_error", side_effect=ValueError("projection")):
            with self.assertRaisesRegex(ValueError, "projection"):
                await self.app.handle_completion(outcome)
        self.assertFalse(suppression.is_suppressed(outcome.thread_id, outcome.turn_id, outcome.turn_id))
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "unknown")

    async def test_failed_partial_then_confirmed_final_keeps_whole_batch_unknown(self):
        claim, request = await self.completion_fixture()
        native_id = "native-" + claim.run.id
        partial = PartialAnswer(native_id, "turn-initial", "partial-one", "partial original<br><br>")
        observed = []

        async def reply(origin, content, opts=None):
            observed.append(content)
            self.assertIsNone(self.store.schedules.get_run(claim.run.id).delivery_state)
            if len(observed) == 1:
                return SendResult(success=False)
            return sent_result("om_final", chat_id="oc_group", thread_id="omt_fresh")

        with patch.object(self.channel, "reply", side_effect=reply):
            await self.app.handle_completion(TurnOutcome(
                binding_id=request["binding"].id, thread_id=native_id, turn_id="turn-initial",
                owner_id=request["owner_id"], origin=request["origin"],
                result=completed_turn_result(final_response="final original"), partial_answers=(partial,),
            ))
        self.assertEqual(observed, [OutboundPost(markdown=f"**阶段性答案**\n\n{partial.text}"), "final original"])
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "unknown")

    async def test_scheduled_binding_origin_uses_ordinary_partial_fallback_after_update_failure(self):
        claim, request = await self.progress_fixture()
        native_id = "native-" + claim.run.id
        run_before = self.store.schedules.get_run(claim.run.id)
        origin = ScheduledBindingOrigin(
            app_id="app", chat_id="oc_group", message_id="om_seed",
            conversation=ChatConversation("oc_group", "group", "omt_fresh"),
            plan_id=claim.plan.id, run_id=claim.run.id, binding_id=request["binding"].id,
        )
        self.channel.card_update_results.extend(SendResult(success=False, raw={"code": 2200}) for _ in range(3))
        self.channel.reply_results.extend(sent_result(f"om_post_{index}", chat_id="oc_group", thread_id="omt_fresh") for index in range(2))
        with patch("netizen_cli.channel.reply_presenter._TERMINAL_CARD_RETRY_SECONDS", 0):
            await self.app.handle_completion(TurnOutcome(
                binding_id=request["binding"].id, thread_id=native_id, turn_id="turn-initial",
                owner_id=request["owner_id"], origin=origin,
                result=completed_turn_result(final_response="ordinary final"),
                partial_answers=(PartialAnswer(native_id, "turn-initial", "partial-one", "ordinary partial"),),
                task_feedback=BindingTaskFeedback(progress_card_enabled=True),
            ))
        self.assertEqual(len(self.channel.updates), 3)
        self.assertEqual([content for _, content in self.channel.replies[1:]], [
            OutboundPost(markdown="**阶段性答案**\n\nordinary partial"), "ordinary final",
        ])
        self.assertEqual(self.store.schedules.get_run(claim.run.id), run_before)

    async def test_success_without_exact_destination_is_not_marked_delivered_or_retried(self):
        claim, request = await self.completion_fixture()
        for chat, topic in (("oc_group", None), ("oc_group", "omt_other"), ("oc_other", "omt_fresh")):
            async def reply(**kwargs):
                return {"code": 0, "data": {"message_id": "om_wrong", "chat_id": chat, "thread_id": topic}}

            driver = self.use_sdk_reply(reply)
            with self.assertLogs("netizen_cli.channel_app", level="WARNING"):
                await self.finish_fixture(claim, request)
            self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "unknown")
            driver.reply_message.assert_awaited_once()
            driver.create_message.assert_not_awaited()

    async def test_scheduled_audit_failure_notice_uses_same_topic_without_fresh_fallback(self):
        claim, request = await self.completion_fixture()
        calls = 0

        async def reply(**kwargs):
            nonlocal calls
            calls += 1
            return {"code": 230028 if calls == 1 else 230017, "msg": "rejected"}

        driver = self.use_sdk_reply(reply)
        with self.assertLogs("netizen_cli.channel_app", level="WARNING"):
            await self.finish_fixture(claim, request)
        self.assertEqual(driver.reply_message.await_count, 2)
        for call in driver.reply_message.call_args_list:
            self.assertEqual(call.kwargs["message_id"], "om_seed")
            self.assertTrue(call.kwargs["reply_in_thread"])
        driver.create_message.assert_not_awaited()
        self.assertEqual(self.store.schedules.get_run(claim.run.id).delivery_state, "failed")

    async def test_scheduled_result_files_use_exact_new_topic_and_callbacks_preserve_run(self):
        group = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        source = self.store.create_channel_binding(scope=group, project_alias="work", creator_id="ou_user")
        self.store.assign_native_thread_id(source.id, "native-source")
        claim = self.claim()
        self.queue_topic(promote=True)
        await self.app.dispatch_scheduled_run(claim)
        request = self.submissions[0]
        binding = self.store.get(request["binding"].id)
        origin = request["origin"]
        self.assertIsInstance(origin, ScheduledOrigin)
        report = self.fixture.project_root / "report.pdf"
        image = self.fixture.project_root / "trend.png"
        report.write_bytes(b"pdf")
        image.write_bytes(PNG)
        (self.fixture.project_root / "unreferenced-source.txt").write_text("source only", encoding="utf-8")
        activity = turn_activity_snapshot(
            binding_id=binding.id, thread_id=binding.native_thread_id, turn_id="turn-initial",
            steps=(TurnPlanStepSnapshot("initial hidden activity", TurnPlanStepState.COMPLETED),),
        )
        # Runtime, rather than any display action, owns the exact terminal release.
        self.store.schedules.release(claim.run.id)
        self.channel.reply_results.append(sent_result("om_result_card", chat_id="oc_group", thread_id="omt_fresh"))
        await self.app.handle_completion(TurnOutcome(
            binding_id=binding.id, thread_id=binding.native_thread_id, turn_id="turn-initial",
            owner_id=request["owner_id"], origin=origin,
            cwd=request["cwd"],
            result=completed_turn_result(file_change_item("report.pdf"), image_generation_item(image), final_response="scheduled report ready\n\n![trend](trend.png)"),
            activity=activity,
        ))

        self.assertEqual(self.channel.replies[-1][0], "om_seed")
        self.assertIs(self.channel.reply_targets[-1], origin)
        self.assertEqual(origin.conversation.thread_id, "omt_fresh")
        card = self.channel.replies[-1][1]
        self.assertIsInstance(card, OutboundCard)
        self.assertIn("scheduled report ready", str(card.card))
        self.assertIn("![trend](img_uploaded_1)", str(card.card))
        self.assertEqual(len(self.channel.upload_calls), 1)
        self.assertNotIn("unreferenced-source.txt", str(card.card))
        self.assertNotIn("initial hidden activity", str(card.card))
        self.assertFalse(_elements(card.card, "collapsible_panel"))
        values = _card_button_values(card, "发送")
        self.assertEqual(len(values), 2)
        paths = set()
        for value in values:
            intent = decode_turn_file_action(app_id="app", message_id="om_result_card", callback_chat_id="oc_group",
                sender_id="ou_user", tag="button", value=value)
            self.assertEqual(intent.scope.key, binding.scope_key)
            self.assertNotEqual(intent.scope.key, group.key)
            self.assertEqual((intent.binding_id, intent.turn_id), (binding.id, "turn-initial"))
            paths.add(Path(intent.path))
        self.assertEqual(paths, {report.resolve(), image.resolve()})
        run_before = self.store.schedules.get_run(claim.run.id)
        self.assertEqual((run_before.delivery_state, run_before.barrier), ("sent", "released"))
        changes_before = self.store._connection.total_changes
        self.channel.send_results.extend([
            sent_result("om_file", chat_id="oc_group", thread_id="omt_fresh", root_id="om_root", parent_id="om_result_card"),
            sent_result("om_image", chat_id="oc_group", thread_id="omt_fresh", root_id="om_root", parent_id="om_result_card"),
        ])
        for value in values:
            await self.app.handle_card_action(SimpleNamespace(message_id="om_result_card", chat_id="oc_group",
                operator=SimpleNamespace(open_id="ou_other"), action=SimpleNamespace(tag="button", value=value, form_value=None)))
        deliveries = self.channel.send_calls[-2:]
        self.assertEqual({type(content) for _, content, _ in deliveries}, {OutboundFile, OutboundImage})
        for chat_id, content, opts in deliveries:
            self.assertEqual(chat_id, "oc_group")
            self.assertIn(Path(content.source.path), paths)
            self.assertEqual(opts.reply_to, "om_result_card")
            self.assertTrue(opts.reply_in_thread)
            self.assertEqual(opts.reply_target_gone, "fail")
        self.assertEqual(self.store.schedules.get_run(claim.run.id), run_before)
        self.assertEqual(self.store._connection.total_changes, changes_before)
        self.assertEqual(self.store.active_binding(group.key).id, source.id)
        self.assertEqual(self.channel.updates, [])
        self.assertEqual(len(self.channel.upload_calls), 1)

    async def test_scheduled_topic_followup_activity_and_files_stay_ordinary_and_exact(self):
        group = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        source = self.store.create_channel_binding(scope=group, project_alias="work", creator_id="ou_user")
        self.store.assign_native_thread_id(source.id, "native-source")
        claim = self.claim()
        self.queue_topic()
        await self.app.dispatch_scheduled_run(claim)
        request = self.submissions[0]
        binding = self.store.get(request["binding"].id)
        self.store.schedules.release(claim.run.id)
        self.channel.reply_results.append(sent_result("om_initial_result", chat_id="oc_group", thread_id="omt_fresh"))
        await self.app.handle_completion(TurnOutcome(
            binding_id=binding.id, thread_id=binding.native_thread_id, turn_id="turn-initial",
            owner_id=request["owner_id"], origin=request["origin"], result=completed_turn_result(final_response="initial done"),
        ))
        run_before = self.store.schedules.get_run(claim.run.id)
        feedback = BindingTaskFeedback(progress_card_enabled=True)
        self.store.set_configuration(binding_id=binding.id, expected_settings_revision=binding.settings_revision,
            expected_context_revision=binding.context_revision, expected_feedback_revision=binding.feedback_revision,
            settings=binding.turn_settings, task_feedback=feedback, message_context_mode=binding.message_context_mode, context_anchor=None)
        self.app._progress_cards = reply_presenter._ReplyCardPresenter(self.channel, poll_seconds=0.01)
        source_activity = turn_activity_snapshot(binding_id=source.id, thread_id="native-source", turn_id="turn-followup",
            steps=(TurnPlanStepSnapshot("source scope activity", TurnPlanStepState.IN_PROGRESS),))
        initial = turn_activity_snapshot(binding_id=binding.id, thread_id=binding.native_thread_id, turn_id="turn-followup")
        self.runtime.turn_activity_values.update({source.id: source_activity, binding.id: initial})
        self.channel.reply_results.extend([
            sent_result("om_source_progress", chat_id="oc_group"),
            sent_result("om_followup_progress", chat_id="oc_group", thread_id="omt_fresh"),
        ])
        self.assertTrue(await open_card(self.app._progress_cards, self.runtime, binding_id=source.id, thread_id="native-source", turn_id="turn-followup",
            origin=FakeMessage("source work", message_id="om_source", chat_id="oc_group", chat_type="group")))
        self.runtime.submission = Submission(SubmitDisposition.STARTED, binding.id, binding.native_thread_id, "turn-followup", lambda: None, task_feedback=feedback)
        prompt = FakeMessage("生成后续报告", message_id="om_followup", chat_id="oc_group", thread_id="omt_fresh", chat_type="group")
        await self.app.handle_message(prompt)
        self.assertEqual(self.runtime.submit_calls[-1]["binding"].id, binding.id)
        self.assertIs(self.channel.reply_targets[-1], prompt)
        self.assertEqual(prompt.conversation.thread_id, "omt_fresh")
        updated = turn_activity_snapshot(binding_id=binding.id, thread_id=binding.native_thread_id, turn_id="turn-followup", revision=2,
            steps=(TurnPlanStepSnapshot("generate scheduled topic files", TurnPlanStepState.COMPLETED),))
        self.runtime.turn_activity_values[binding.id] = updated
        async with asyncio.timeout(1):
            while not self.channel.updates:
                await asyncio.sleep(0.01)
        self.assertEqual(self.channel.updates[-1][0], "om_followup_progress")
        self.assertIn("generate scheduled topic files", str(self.channel.updates[-1][1]))
        self.assertNotIn("source scope activity", str(self.channel.updates[-1][1]))
        self.assertEqual(self.store.schedules.get_run(claim.run.id), run_before)
        paths = tuple(f"followup-{index:02}.txt" for index in range(10))
        for path in paths:
            (self.fixture.project_root / path).write_text(path, encoding="utf-8")
        await self.app.handle_completion(TurnOutcome(binding_id=binding.id, thread_id=binding.native_thread_id, turn_id="turn-followup",
            owner_id="ou_user", origin=prompt, result=completed_turn_result(file_change_item(*paths), final_response="followup files ready"),
            cwd=self.fixture.project_root,
            task_feedback=feedback, activity=updated))
        terminal = self.channel.updates[-1][1]
        self.assertFalse(_elements(terminal, "collapsible_panel")[0]["expanded"])
        self.assertIn("followup files ready", str(terminal))
        page = next(behavior["value"] for button in _elements(terminal, "button") for behavior in button.get("behaviors", ())
            if behavior["value"]["intent"] == "turn-file.page")
        intent = decode_turn_file_action(app_id="app", message_id="om_followup_progress", callback_chat_id="oc_group", sender_id="ou_user",
            tag="button", value=page, form_value={"turn_file_page": "1"})
        self.assertEqual((intent.scope.key, intent.binding_id, intent.turn_id), (binding.scope_key, binding.id, "turn-followup"))
        self.assertIsNone(intent.reply)
        self.assertIsNotNone(intent.progress)
        changes_before = self.store._connection.total_changes
        await self.app.handle_card_action(SimpleNamespace(message_id="om_followup_progress", chat_id="oc_group", operator=SimpleNamespace(open_id="ou_other"),
            action=SimpleNamespace(tag="button", value=page, form_value={"turn_file_page": "1"})))
        paged = self.channel.updates[-1][1]
        self.assertEqual({message_id for message_id, _ in self.channel.updates}, {"om_followup_progress"})
        self.assertFalse(_elements(paged, "collapsible_panel")[0]["expanded"])
        self.assertIn("generate scheduled topic files", str(paged))
        self.assertIn("followup files ready", str(paged))
        self.assertIn("followup-08.txt", str(paged))
        self.assertNotIn("source scope activity", str(paged))
        self.assertEqual(self.store.schedules.get_run(claim.run.id), run_before)
        self.assertEqual(self.store._connection.total_changes, changes_before)
        self.assertEqual(self.store.active_binding(group.key).id, source.id)
        self.assertEqual(set(self.app._progress_cards._sessions), {PresentationKey(source.id, "native-source", "turn-followup")})

    async def card_action(self, *, value=None, form=None, topic_id=None):
        self.channel.fetched_messages["om_card"] = {"code": 0, "data": {"items": [{"message_id": "om_card", "chat_id": "oc_group", **({"thread_id": topic_id} if topic_id else {})}]}}
        event = SimpleNamespace(message_id="om_card", chat_id="oc_group", operator=SimpleNamespace(open_id="ou_user"),
            action=SimpleNamespace(tag="button", value=value, form_value=form))
        await self.app.handle_card_action(event)
        return SimpleNamespace(card=self.channel.updates[-1][1])


    async def test_run_now_card_uses_saved_plan_and_refreshes_live_detail_after_receipt(self):
        plan_id = self.fixture.manager_plan("手动运行已暂停任务", enabled=False)
        before = self.store.schedules.get(plan_id)
        claims = self.fixture.enable_manual_claims()
        scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_current")
        card = await self.app._schedule_manager_card(scope, navigation={"filter": "current_paused", "plan_id": plan_id})
        value = callback(card, "立即运行")
        manage = self.management.schedules.manage
        calls = []

        async def edit_after_receipt(request, **kwargs):
            calls.append((request, kwargs))
            result = await manage(request, **kwargs)
            if request["mode"] == "run_now":
                self.assertTrue(result["accepted"])
                self.assertNotIn("plan", result)
                self.store.schedules.update(plan_id, expected_revision=1, request_id="edit-after-run",
                    changes={"instructions": "触发后更新的计划"}, now=160)
            return result

        self.management.schedules.manage = edit_after_receipt
        rendered = await self.card_action(value=value, topic_id=scope.topic_id)
        self.assertEqual(calls[0], ({"mode": "run_now", "plan_id": plan_id,
            "expected_revision": 1, "request_id": value["request_id"]}, {"scope_key": scope.key, "source": "card"}))
        self.assertEqual([request["mode"] for request, _kwargs in calls], ["run_now", "view", "list", "runs"])
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0].plan.instructions, before.instructions)
        self.assertEqual(claims[0].run.trigger_source, "manual")
        after = self.store.schedules.get(plan_id)
        self.assertEqual((after.enabled, after.next_due_at, after.processed_through),
            (before.enabled, before.next_due_at, before.processed_through))
        self.assertIn("立即运行请求已受理", str(rendered.card))
        self.assertIn("触发后更新的计划", str(rendered.card))
        self.assertIn("来源：手动触发", str(rendered.card))
        edit = callback(rendered, "编辑")
        self.assertEqual(edit["payload"], {"plan_id": plan_id, "expected_revision": 2})
        self.assertEqual(edit["navigation"], {"filter": "current_paused", "plan_id": plan_id})

    async def test_manager_defaults_to_enabled_unfinished_and_refreshes_exact_selection(self):
        active = self.fixture.manager_plan("可执行任务")
        paused = self.fixture.manager_plan("暂停任务", enabled=False)
        ended = self.store.schedules.create(workspace=WorkspacePolicy(), name="已结束任务", instructions="曾经执行",
            project_alias="work", app_id="app", chat_id="oc_group",
            schedule=ScheduleRule("once", "UTC", at="1970-01-01T00:02+00:00"),
            request_id="ended-fixture", now=100)
        ended_claim = self.store.schedules.claim_due(ended.plan_id, app_id="app", now=160)
        self.assertIsNotNone(ended_claim)
        self.store.schedules.release(ended_claim.run.id, error_code="recovery_no_start")
        await self.app.handle_message(FakeMessage("/cron", message_id="om_open", chat_id="oc_group", chat_type="group"))
        card = self.channel.replies[-1][1]
        self.assertEqual(callback(card, "新建独立话题任务")["navigation"], {"filter": "current_enabled"})
        self.assertIn("可执行任务", str(card.card))
        for hidden in ("暂停任务", "已结束任务", "刷新任务"):
            self.assertNotIn(hidden, str(card.card))
        selected = await self.card_action(form=manager_form(card, "cron_manage", plan_id=active))
        refresh = callback(selected, "刷新任务")
        self.assertEqual(refresh["payload"], {"plan_id": active})
        self.store.schedules.update(active, expected_revision=1, request_id="external-edit",
            changes={"instructions": "刷新后的指令"}, now=160)
        selected = await self.card_action(value=refresh)
        self.assertIn("刷新后的指令", str(selected.card))
        self.assertEqual(callback(selected, "编辑")["payload"]["expected_revision"], 2)
        all_plans = await self.card_action(form=manager_form(selected, "cron_filter", option="current"))
        for plan_id in (paused, ended.plan_id):
            selected = await self.card_action(form=manager_form(all_plans, "cron_manage", plan_id=plan_id))
            self.assertEqual(callback(selected, "刷新任务")["payload"]["plan_id"], plan_id)

    async def test_default_selection_retains_last_pending_occurrence_without_next_due(self):
        created = self.store.schedules.create(workspace=WorkspacePolicy(), name="最后一次启动中", instructions="独立执行",
            project_alias="work", app_id="app", chat_id="oc_group",
            schedule=ScheduleRule("once", "UTC", at="1970-01-01T00:02+00:00"),
            request_id="pending-selection", now=100)
        claim = self.store.schedules.claim_due(created.plan_id, app_id="app", now=160)
        self.assertIsNotNone(claim)
        self.assertIsNone(self.store.schedules.get(created.plan_id).next_due_at)
        scope = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        card = await self.app._schedule_manager_card(scope, navigation={"plan_id": created.plan_id})
        self.assertEqual(callback(card, "刷新任务")["payload"]["plan_id"], created.plan_id)
        self.assertNotIn("不符合当前筛选", str(card.card))
        self.store.schedules.release(claim.run.id, error_code="recovery_no_start")
        card = await self.app._schedule_manager_card(scope, navigation={"plan_id": created.plan_id})
        self.assertIn("不符合当前筛选", str(card.card))

    async def test_single_form_can_cancel_change_frequency_and_reject_stale_save(self):
        plan_id = self.fixture.manager_plan("编辑任务")
        scope = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        detail = await self.app._schedule_manager_card(scope, navigation={"plan_id": plan_id})
        editor = await self.card_action(value=callback(detail, "编辑"))
        values = form_values(editor)
        values.update(cron_kind="weekly", cron_weekdays=["1", "4"], cron_at="18:30")
        cancelled = await self.card_action(value=callback(editor, "取消"))
        self.assertEqual(self.store.schedules.get(plan_id).schedule.kind, "interval")
        self.assertEqual(callback(cancelled, "编辑")["payload"]["plan_id"], plan_id)
        saved = await self.card_action(form=values)
        plan = self.store.schedules.get(plan_id)
        self.assertEqual((plan.schedule.kind, plan.schedule.weekdays, plan.schedule.at), ("weekly", (1, 4), "18:30"))
        editor = await self.card_action(value=callback(saved, "编辑"))
        stale = form_values(editor)
        stale[next(key for key in stale if key.startswith("cron_instructions"))] = "陈旧表单内容"
        self.store.schedules.update(plan_id, expected_revision=plan.revision, request_id="concurrent-edit",
            changes={"instructions": "其他人已保存的内容"}, now=160)
        updates = len(self.channel.updates)
        retry = await self.card_action(form=stale)
        self.assertEqual(len(self.channel.updates), updates + 1)
        self.assertIn("修改", str(retry.card))
        restored = form_values(retry)
        self.assertEqual(restored[next(key for key in restored if key.startswith("cron_instructions"))], "陈旧表单内容")
        self.assertEqual(self.store.schedules.get(plan_id).instructions, "其他人已保存的内容")

    async def test_manager_selects_only_one_plan_and_preserves_filter_through_edit(self):
        first = self.fixture.manager_plan("任务甲")
        second = self.fixture.manager_plan("任务乙")
        other = self.fixture.manager_plan("其他会话任务", chat_id="oc_other")
        await self.app.handle_message(FakeMessage("/cron", message_id="om_open", chat_id="oc_group", chat_type="group"))
        card = self.channel.replies[-1][1]
        self.assertNotIn("独立指令", str(card.card))
        self.assertNotIn("其他会话任务", str(card.card))
        for plan_id in (first, second, first):
            card = await self.card_action(form=manager_form(card, "cron_manage", plan_id=plan_id))
            self.assertEqual(callback(card, "编辑")["payload"]["plan_id"], plan_id)
            self.assertEqual(callback(card, "编辑")["navigation"]["plan_id"], plan_id)
        card = await self.card_action(form=manager_form(card, "cron_filter", option="all"))
        self.assertNotIn("plan_id", callback(card, "新建独立话题任务")["navigation"])
        self.assertIn("其他会话任务", str(card.card))
        card = await self.card_action(form=manager_form(card, "cron_manage", plan_id=other))
        editor = await self.card_action(value=callback(card, "编辑"))
        values = form_values(editor)
        values[next(key for key in values if key.startswith("cron_instructions"))] = "修改后的完整指令"
        saved = await self.card_action(form=values)
        self.assertEqual(callback(saved, "编辑")["navigation"], {"filter": "all", "plan_id": other})
        plan = self.store.schedules.get(other)
        self.assertEqual((plan.instructions, plan.chat_id), ("修改后的完整指令", "oc_other"))
        self.assertEqual(self.store.schedules.get(first).revision, 1)

    async def test_topic_card_refresh_does_not_depend_on_an_unrelated_chat_lookup(self):
        plan_id = self.fixture.manager_plan("话题内任务")
        scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_current")
        card = await self.app._schedule_manager_card(scope, navigation={"plan_id": plan_id})
        self.channel.get_chat_info = AsyncMock(side_effect=RuntimeError("chat lookup must not run"))
        refreshed = await self.card_action(value=callback(card, "刷新任务"), topic_id=scope.topic_id)
        self.assertEqual(callback(refreshed, "编辑")["payload"]["plan_id"], plan_id)
        self.channel.get_chat_info.assert_not_awaited()
        # A topic card cannot be reused at a different actual message location.
        updates = len(self.channel.updates)
        await self.card_action(value=callback(refreshed, "刷新任务"), topic_id="omt_other")
        self.assertEqual(len(self.channel.updates), updates)
        self.assertIn("不一致", str(self.channel.replies[-1]))
        self.channel.get_chat_info.assert_not_awaited()

    async def test_manager_pause_and_delete_clear_selection_without_changing_filter(self):
        plan_id = self.fixture.manager_plan("唯一任务")
        scope = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        card = await self.app._schedule_manager_card(scope, navigation={"filter": "current_enabled", "plan_id": plan_id})
        paused = await self.card_action(value=callback(card, "暂停"))
        self.assertEqual(callback(paused, "新建独立话题任务")["navigation"], {"filter": "current_enabled"})
        self.assertFalse(self.store.schedules.get(plan_id).enabled)
        self.assertIn("不符合当前筛选", str(paused.card))
        paused = await self.card_action(form=manager_form(paused, "cron_filter", option="current_paused"))
        paused = await self.card_action(form=manager_form(paused, "cron_manage", plan_id=plan_id))
        deleted = await self.card_action(value=callback(paused, "删除计划"))
        self.assertTrue(self.store.schedules.get(plan_id, include_deleted=True).deleted)
        self.assertEqual(callback(deleted, "新建独立话题任务")["navigation"], {"filter": "current_paused"})
        self.assertNotIn("唯一任务", str(deleted.card))
        # An old read-only selector refreshes the manager after external deletion.
        deleted = await self.card_action(value=callback(paused, "刷新任务"))
        self.assertIn("已删除", str(deleted.card))

    async def test_manager_pagination_and_filter_change_use_independent_navigation(self):
        for index in range(51):
            self.fixture.manager_plan(f"任务{index:02}")
        self.fixture.manager_plan("其他会话", chat_id="oc_other")
        scope = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        card = await self.app._schedule_manager_card(scope)
        page_two = await self.card_action(value=callback(card, "下一页任务"))
        self.assertIn("cursor", callback(page_two, "新建独立话题任务")["navigation"])
        all_plans = await self.card_action(form=manager_form(page_two, "cron_filter", option="all"))
        self.assertEqual(callback(all_plans, "新建独立话题任务")["navigation"], {"filter": "all"})

    async def test_form_save_survives_new_application_without_server_draft(self):
        from netizen_cli.cards.scheduled import decode_schedule_action, schedule_form_card
        scope = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        editor = schedule_form_card(scope, projects=self.projects.list(enabled_only=True),
            default_timezone="UTC", navigation={"filter": "all"})
        values = form_values(editor)
        values[next(key for key in values if key.startswith("cron_name"))] = "无需服务端草稿"
        values["cron_instructions"] = "完整指令在卡片中"
        values["cron_kind"] = "daily"
        saved_settings = decode_schedule_action(scope=scope, value=None, form=values).payload["session_settings"]
        self.assertEqual((await self.store.schedules.list(app_id="app")), ())
        await self.app.close()
        self.app = CodexTestChannel(app_id="app", channel=self.channel, runtime=self.runtime,
            bindings=self.store, projects=self.projects, management=self.management, message_history=self.history)
        self.addAsyncCleanup(self.app.close)
        result = await self.card_action(form=values)
        plans = (await self.store.schedules.list(app_id="app"))
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].instructions, "完整指令在卡片中")
        self.assertEqual(plans[0].session_settings.to_dict(), saved_settings)
        self.assertEqual(callback(result, "编辑")["navigation"]["filter"], "all")
        await self.card_action(form=values)
        self.assertEqual(len((await self.store.schedules.list(app_id="app"))), 1)

    async def test_cron_without_binding_can_create_directly_pause_and_delete(self):
        scope = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        await self.app.handle_message(FakeMessage("/cron", message_id="om_open", chat_id="oc_group", chat_type="group"))
        listed = self.channel.replies[-1][1]
        self.assertIn("新建独立话题任务", str(listed.card))
        form_card = await self.card_action(value=callback(listed, "新建独立话题任务"))
        form = form_values(form_card)
        form[next(key for key in form if key.startswith("cron_name"))] = "日报"
        form["cron_instructions"] = "检查明确资源"
        form["cron_timezone"] = "UTC"
        form["cron_kind"] = "daily"
        self.assertEqual((await self.store.schedules.list(app_id="app")), ())
        detail = await self.card_action(form=form)
        plans = (await self.store.schedules.list(app_id="app"))
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].chat_id, scope.chat_id)
        await self.card_action(form=form)
        self.assertEqual(len((await self.store.schedules.list(app_id="app"))), 1)
        paused = await self.card_action(value=callback(detail, "暂停"))
        self.assertFalse(self.store.schedules.get(plans[0].id).enabled)
        self.assertFalse(self.store.schedules.get(plans[0].id).deleted)
        paused = await self.card_action(form=manager_form(paused, "cron_filter", option="current_paused"))
        paused = await self.card_action(form=manager_form(paused, "cron_manage", plan_id=plans[0].id))
        await self.card_action(value=callback(paused, "删除计划"))
        self.assertTrue(self.store.schedules.get(plans[0].id, include_deleted=True).deleted)
        replay = await self.card_action(form=form)
        self.assertIn("不会重新创建", str(replay.card))
        self.assertEqual((await self.store.schedules.list(app_id="app")), ())
        self.assertIsNone(self.store.active_binding(scope.key))

    async def test_private_cron_direct_save_and_list_default_to_current_chat(self):
        self.channel.chat_types["oc_group"] = "p2p"
        scope = FeishuScope("app", "oc_group", ScopeKind.DIRECT)
        await self.app.handle_message(FakeMessage("/cron", message_id="om_open_private", chat_id="oc_group", chat_type="p2p"))
        listed = self.channel.replies[-1][1]
        form_card = await self.card_action(value=callback(listed, "新建独立话题任务"))
        form = form_values(form_card)
        form[next(key for key in form if key.startswith("cron_name"))] = "私聊计划"
        form["cron_instructions"] = "回复验收成功"
        form["cron_timezone"] = "UTC"
        form["cron_kind"] = "daily"
        await self.card_action(form=form)
        plans = (await self.store.schedules.list(app_id="app"))
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].chat_id, scope.chat_id)
        self.assertEqual(self.app._schedule_default_chat(scope, {"mode": "list"}), {"mode": "list", "chat_id": scope.chat_id})
        self.assertEqual(self.app._schedule_default_chat(scope, {"mode": "list", "all": True}), {"mode": "list", "all": True})
        self.assertIsNone(self.store.active_binding(scope.key))

    def test_invalid_explicit_chat_is_not_replaced_with_current_group(self):
        scope = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        from netizen_cli.schedules.models import ScheduleError
        for invalid in (False, "", 0, []):
            with self.subTest(value=invalid), self.assertRaises(ScheduleError):
                self.app._schedule_default_chat(scope, {"mode": "list", "chat_id": invalid})

    async def test_stale_card_does_not_overwrite_new_plan_revision(self):
        claim = self.claim()
        service = self.management.schedules
        result = await service.manage({"mode": "view", "plan_id": claim.plan.id}, source="card")
        from netizen_cli.cards.scheduled import schedule_manager_card
        detail = schedule_manager_card(FeishuScope("app", "oc_group", ScopeKind.GROUP), {"plans": [result["plan"]]}, selected=result)
        self.store.schedules.update(claim.plan.id, expected_revision=1, request_id="rename", changes={"name": "新名称"}, now=160)
        await self.card_action(value=callback(detail, "暂停"))
        self.assertTrue(self.store.schedules.get(claim.plan.id).enabled)
        self.assertIn("修改", str(self.channel.updates[-1]))

    async def test_rejected_card_patch_shows_refresh_feedback_without_replaying_write(self):
        claim = self.claim()
        result = await self.management.schedules.manage({"mode": "view", "plan_id": claim.plan.id}, source="card")
        from netizen_cli.cards.scheduled import schedule_manager_card
        detail = schedule_manager_card(FeishuScope("app", "oc_group", ScopeKind.GROUP), {"plans": [result["plan"]]}, selected=result)
        self.channel.card_update_results.append(sent_result("om_card", chat_id="oc_group", success=False, code=230099))
        with self.assertLogs("netizen_cli.channel_app", level="ERROR"):
            await self.card_action(value=callback(detail, "暂停"), form={})
        self.assertFalse(self.store.schedules.get(claim.plan.id).enabled)
        self.assertEqual(self.store.schedules.get(claim.plan.id).revision, 2)
        self.assertEqual(len(self.channel.updates), 2)
        self.assertIn("卡片刷新失败", str(self.channel.updates[-1]))

    async def test_invalid_form_redraws_with_inputs_and_validation_error(self):
        from netizen_cli.cards.scheduled import schedule_form_card
        scope = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        card = schedule_form_card(scope, projects=self.projects.list(enabled_only=True), default_timezone="UTC")
        form = form_values(card)
        form[next(key for key in form if key.startswith("cron_name"))] = "保留我的输入"
        form.update(cron_instructions="保留完整任务内容", cron_kind="daily", cron_timezone="invalid/timezone")
        self.channel.fetched_messages["om_card"] = {"code": 0, "data": {"items": [{"message_id": "om_card", "chat_id": "oc_group"}]}}
        await self.app.handle_card_action(SimpleNamespace(message_id="om_card", chat_id="oc_group", operator=SimpleNamespace(open_id="ou_user"),
            action=SimpleNamespace(tag="button", value=None, form_value=form)))
        self.assertEqual(len(self.channel.updates), 1)
        self.assertEqual(self.channel.updates[-1][0], "om_card")
        self.assertIn("时区", str(self.channel.updates[-1][1]))
        self.assertEqual((await self.store.schedules.list(app_id="app")), ())
        # Correct the recovered form, whose transport identity was renewed.
        form = form_values(SimpleNamespace(card=self.channel.updates[-1][1]))
        form["cron_timezone"] = "UTC"
        await self.card_action(form=form)
        plans = (await self.store.schedules.list(app_id="app"))
        self.assertEqual([(plan.name, plan.instructions) for plan in plans], [("保留我的输入", "保留完整任务内容")])

    async def test_topic_group_card_direct_save_defaults_to_current_group(self):
        from netizen_cli.cards.scheduled import schedule_form_card
        self.channel.chat_types["oc_group"] = "topic"
        scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_source")
        form = form_values(schedule_form_card(scope, projects=self.projects.list(enabled_only=True), default_timezone="UTC"))
        form[next(key for key in form if key.startswith("cron_name"))] = "话题群计划"
        form["cron_instructions"] = "检查指定资源"
        form["cron_kind"] = "daily"
        await self.card_action(form=form, topic_id=scope.topic_id)
        self.assertEqual(len((await self.store.schedules.list(app_id="app"))), 1)
        self.assertEqual((await self.store.schedules.list(app_id="app"))[0].chat_id, scope.chat_id)


if __name__ == "__main__":
    unittest.main()
