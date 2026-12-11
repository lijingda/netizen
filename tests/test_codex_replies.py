import unittest
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from openai_codex.types import TurnError

from netizen_cli.bindings import BindingTaskFeedback
from netizen_cli.channel.reply_events import PresentationKey, ReplyTarget, TurnResult
from netizen_cli.file_evidence import DiffPath, OutputPath
from netizen_cli.partial_answers import PartialAnswer
from netizen_cli.runtime.codex_contracts import GoalOutcome
from netizen_cli.runtime.codex_files import completed_file_evidence
from netizen_cli.runtime.codex_replies import codex_completion_handler, ordinary_conclusion
from netizen_cli.runtime.contracts import (
    CompactionOutcome, GoalFinalizationStatus, SideTurnOutcome, TerminalStateUnknown, TurnObservationUnavailableOutcome, TurnOutcome,
)

from netizen_cli.turn_patch_children import TaskPatchChildren
from tests.support.channel_results import (
    completed_turn_result, file_change_item, goal_activity_snapshot, side_turn_activity_snapshot, turn_activity_snapshot,
)
from tests.support.reply_events import codex_result


class OrdinaryProjectionTests(unittest.TestCase):
    def test_every_outcome_field_is_accounted_for(self):
        carried = dict(
            binding_id="binding", thread_id="thread", turn_id="turn", owner_id="owner", origin=object(),
            cwd=Path("/project"), background_cleanup_requested=True, feedback_revision=3,
            task_feedback=BindingTaskFeedback(progress_card_enabled=True),
            activity=turn_activity_snapshot(binding_id="binding", thread_id="thread", turn_id="turn"),
            partial_answers=(PartialAnswer("thread", "turn", "item", "partial"),),
        )
        derived = {"result", "turn_diff", "patch_children", "error"}
        excluded: dict[str, str] = {}  # Each intentional omission needs a reason.
        self.assertEqual({field.name for field in fields(TurnOutcome)}, carried.keys() | derived | excluded.keys())
        self.assertTrue(all(reason.strip() for reason in excluded.values()))

        turn = TurnOutcome(
            **carried, result=completed_turn_result(file_change_item("written"), final_response="answer"),
            turn_diff="diff --git a/aggregate b/aggregate", patch_children=TaskPatchChildren(complete=False),
        )
        conclusion = ordinary_conclusion(turn)
        for name, value in carried.items():
            with self.subTest(field=name):
                self.assertEqual(getattr(conclusion, name), value)
        self.assertEqual((conclusion.status, conclusion.final_response), ("completed", "answer"))
        files = conclusion.file_evidence()
        self.assertIs(conclusion.file_evidence(), files)
        self.assertEqual(files.outputs, (OutputPath("written"),))
        self.assertEqual(files.aggregate_paths, (DiffPath("aggregate", False),))
        self.assertFalse(files.patch_counts_complete)
        failed = ordinary_conclusion(replace(turn, error=RuntimeError("delivery failed")))
        self.assertEqual(failed.error_detail, "delivery failed")


class CompletionDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_goal_and_side_reach_feature_sink_as_exact_results(self):
        ordinary, feature, failed = AsyncMock(), AsyncMock(), AsyncMock()
        dispatch = codex_completion_handler(ordinary, feature, failed)
        origin = object()
        goal = GoalOutcome("binding", "thread", "logical", "owner", origin, final_physical_turn_id="final",
                           final_turn_status="completed", final_response="answer")
        side = SideTurnOutcome("side", "binding", "thread", "turn", "owner", origin, Path("/cwd"),
                               result=completed_turn_result(final_response="answer"))
        for native, key, physical_id in (
            (goal, PresentationKey("binding", "thread", "logical"), "final"),
            (side, PresentationKey("side", "thread", "turn", side=True), "turn"),
        ):
            with self.subTest(key=key):
                await dispatch(native)
                event = feature.await_args.args[0]
                self.assertIsInstance(event, TurnResult)
                self.assertEqual(event.target, ReplyTarget(key, origin))
                self.assertEqual((event.physical_turn_id, event.file_binding_id, event.content),
                                 (physical_id, "binding", "answer"))
        self.assertEqual(feature.await_count, 2)
        ordinary.assert_not_awaited()
        failed.assert_not_awaited()

    async def test_ordinary_sink_receives_only_projected_result_and_exact_notice(self):
        ordinary = AsyncMock()
        feature = AsyncMock()
        dispatch = codex_completion_handler(ordinary, feature, AsyncMock())
        origin = object()
        turn = TurnOutcome(
            "binding", "thread", "turn", "owner", origin,
            result=SimpleNamespace(status="failed", final_response=None,
                                   error=TurnError(message="provider reason")),
            error=RuntimeError("delivery reason"),
        )
        await dispatch(turn)
        ordinary.assert_awaited_once()
        conclusion = ordinary.await_args.args[0]
        self.assertIs(conclusion.origin, origin)
        self.assertEqual((conclusion.binding_id, conclusion.thread_id, conclusion.turn_id),
                         ("binding", "thread", "turn"))
        self.assertEqual(conclusion.status, "failed")
        self.assertEqual(conclusion.error_detail, "delivery reason")
        self.assertEqual(conclusion.native_failure_detail, "provider reason")
        self.assertFalse(hasattr(conclusion, "result"))
        notice = TurnObservationUnavailableOutcome(
            "binding", "thread", "turn", "owner", origin, TerminalStateUnknown("unavailable"),
        )
        await dispatch(notice)
        self.assertIs(ordinary.await_args.args[0], notice)
        feature.assert_not_awaited()
        compaction = CompactionOutcome(
            binding_id="binding", thread_id="thread", compact_turn_id="turn", owner_id="owner", origin=origin,
        )
        await dispatch(compaction)
        feature.assert_awaited_once_with(compaction)
        self.assertEqual(ordinary.await_count, 2)


class TerminalPresentationContract(unittest.TestCase):
    def test_ordinary_and_side_terminal_bodies(self):
        interrupted = "Codex Turn 已中断；本服务未请求清理已登记的后台终端。前台工具进程可能仍在运行。"
        cleaned = "Codex Turn 已中断；已请求清理该 Thread 中已登记的后台终端。前台工具进程不受此接口保证，可能仍在运行。"
        retry = "\n本轮已结束，原会话及上下文仍保留；可发送“继续”或调整 /config 后重试。"
        for side in (False, True):
            for status, answer, error, cleanup, expected, body, reason in (
                ("completed", "", None, False, "completed", "任务已结束，未产生文本回复。", "done"),
                ("interrupted", "ignored", None, False, "interrupted", interrupted, "done"),
                ("interrupted", None, None, True, "interrupted", cleaned, "done"),
                ("failed", "ignored", None, False, "failed", "任务未完成：provider" + ("" if side else retry), "error"),
                ("other", "ignored", TerminalStateUnknown("lost"), False, "failed", "任务未完成：lost", "timeout"),
            ):
                with self.subTest(side=side, status=status, cleanup=cleanup):
                    result = SimpleNamespace(status=status, final_response=answer, error=TurnError(message="provider"))
                    common = dict(thread_id="thread", turn_id="turn", origin=object(), owner_id="ou_owner",
                                  result=result, error=error, background_cleanup_requested=cleanup)
                    outcome = (SideTurnOutcome(side_id="side", parent_binding_id="parent", cwd=Path("/cwd"),
                                               execution_unknown=error is not None, **common)
                               if side else TurnOutcome(binding_id="parent", **common))
                    event = codex_result(outcome)
                    suffix = "\n中断原因：provider" if status == "interrupted" else ""
                    self.assertEqual((event.status, event.content, event.process_reason), (expected, body + suffix, reason))
                    self.assertEqual(event.final_response, answer)
                    self.assertIs(event.origin, common["origin"])
                    self.assertEqual((event.file_binding_id, event.physical_turn_id), ("parent", "turn"))
                    self.assertEqual(event.target.key.side, side)

    def test_goal_final_proof_and_presentation_identity(self):
        origin = object()
        cwd = Path("/captured")
        item = file_change_item("final-path")
        part = PartialAnswer("native-one", "previous-physical", "item", "prior answer")
        activity = goal_activity_snapshot(binding_id="binding", revision=5)
        goal = GoalOutcome("binding", "native-one", "goal-one", "ou_owner", origin,
                           final_physical_turn_id="final", final_turn_status="completed", final_items=(item,),
                           final_response="answer", error=RuntimeError("receipt lost"), cwd=cwd, activity=activity,
                           partial_answers=(part,), finalization=GoalFinalizationStatus.UNKNOWN,
                           finalization_error=RuntimeError("clear lost"))
        event = codex_result(goal)
        self.assertEqual((event.target.key.index, event.physical_turn_id, event.file_binding_id),
                         (("binding", "native-one", "goal-one"), "final", "binding"))
        self.assertEqual((event.status, event.content, event.allow_suppression, event.mention_user_id),
                         ("completed", "answer\n\nGoal 操作结果未确认：receipt lost\n\nGoal 已完成，但自动结束结果未确认：clear lost",
                          False, None))
        self.assertEqual((event.activity.revision, event.activity.physical_turn_id), (5, activity.physical_turn_id))
        self.assertEqual((event.partial_answers, event.cwd, event.file_evidence().outputs), ((part,), cwd, (OutputPath("final-path"),)))
        unproven = codex_result(replace(goal, final_physical_turn_id=None, error=TerminalStateUnknown("lost")))
        self.assertEqual((unproven.process_reason, unproven.final_response, unproven.file_evidence().outputs),
                         ("timeout", None, ()))

    def test_side_ownership_and_stop_intent(self):
        origin = object()
        cwd = Path("/captured")
        item = file_change_item("final-path")
        activity = side_turn_activity_snapshot(side_id="side")
        part = PartialAnswer(activity.thread_id, activity.turn_id, "side-item", "side partial")
        side = SideTurnOutcome("side", "parent", activity.thread_id, activity.turn_id, "ou_owner", origin, cwd,
                               result=completed_turn_result(item), partial_answers=(part,), activity=activity)
        event = codex_result(side)
        self.assertIs(event.activity, activity)
        self.assertEqual((event.target.key.index, event.file_binding_id, event.cwd, event.partial_answers),
                         (("side", activity.thread_id, activity.turn_id), "parent", cwd, (part,)))
        self.assertEqual((event.mention_user_id, event.file_evidence().outputs), ("ou_owner", (OutputPath("final-path"),)))
        self.assertIsNone(codex_result(replace(side, stop_requested=True)).mention_user_id)

    def test_each_result_decodes_its_own_files_on_first_use(self):
        items = (file_change_item("file"),)
        done = completed_turn_result(*items)
        origin = object()
        outcomes = (
            TurnOutcome("binding", "thread", "turn", "owner", origin, result=done),
            SideTurnOutcome("side", "binding", "thread", "turn", "owner", origin, Path("/cwd"), result=done),
            GoalOutcome("binding", "thread", "goal", "owner", origin, final_turn_status="completed",
                        final_physical_turn_id="physical", final_items=items),
        )
        with patch("netizen_cli.runtime.codex_replies.completed_file_evidence", wraps=completed_file_evidence) as decode:
            results = [codex_result(outcome) for outcome in outcomes]
            decode.assert_not_called()
            for count, result in enumerate(results, 1):
                self.assertIs(result.file_evidence(), result.file_evidence())
                self.assertEqual(decode.call_count, count)
