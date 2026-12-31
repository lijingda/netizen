"""Decoded outbound operations at a short Turn's terminal handoff."""
import asyncio
import itertools
import json
import unittest
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

from lark_channel import OutboundPost

from netizen_cli.activity_accumulator import ActivityAccumulator
from netizen_cli.backends import Provider
from netizen_cli.bindings import BindingTaskFeedback
from netizen_cli.runtime.codex.channel import codex_channel_modules
from netizen_cli.runtime.codex.reply_events import CodexReplyEvents
from netizen_cli.channel.process_presentation import ProcessLocation, ProcessPresentation
from netizen_cli.channel.question_inputs import CardAnswerOrigin
from netizen_cli.channel.reply_events import PresentationKey
from netizen_cli.domain import (
    FeishuScope, GoalStatus, NativeCapability, ChatConversation, ScheduledBindingOrigin,
    ScheduledConversation, ScheduledOrigin, ScopeKind, SessionAgentOrigin,
)
from netizen_cli.process_messages import Created, Ok, Unknown
from netizen_cli.partial_answers import PartialAnswer
from netizen_cli.process_activity import ObservedProcessItem, ProcessActivityWindow
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.runtime.contracts import (
    GoalOutcome,
    GoalSubmission,
    SideTurnOutcome,
    Submission,
    SubmitDisposition,
    TerminalStateUnknown,
    TurnObservationUnavailableOutcome,
    TurnOutcome,
)
from netizen_cli.turn_activity import TurnActivityEvent, TurnActivityKind, TurnActivityStatus, TurnPlanStepSnapshot, TurnPlanStepState
from netizen_cli.user_questions import BindingQuestionTarget
from tests.support.channel_cards import _card_button_value, direct_button_event
from tests.support.channel_fixtures import channel_fixture
from tests.support.channel_messages import FakeMessage
from tests.support.channel_results import (
    completed_turn_result, file_change_item, goal_activity_snapshot, native_goal, sent_result,
    side_turn_activity_snapshot, turn_activity_snapshot,
)
from tests.support.presenter_traces import delivery_recorder, delivery_streams
from tests.support.process_transport import ProcessTransport
from tests.support.reply_events import open_card

REFERENCE = Path(__file__).with_name("fixtures") / "short_turn_presenter_15548d5.json"


class ProcessActivityTest(unittest.TestCase):
    def test_immutable_samples_and_eviction_of_finished_items_only(self):
        settings = ProgressCardSettings(operation_limit=1)
        window = ProcessActivityWindow(lambda: 1_900_000_000)
        next_turn = ProcessActivityWindow(lambda: 1_900_000_000)
        started = TurnActivityEvent("private-native-id", TurnActivityKind.TOOL, TurnActivityStatus.IN_PROGRESS, 0)
        window.observe(started, settings)
        next_turn.observe(started, settings)
        row, = window.rows
        self.assertNotIn(started.item_id, row.identity)
        self.assertNotEqual(row.identity, next_turn.rows[0].identity)
        window.observe(TurnActivityEvent(started.item_id, started.kind, TurnActivityStatus.COMPLETED, 0), settings)
        self.assertEqual(window.rows[0].finished_at, 1_900_000_000)
        window.observe(TurnActivityEvent("second", started.kind, TurnActivityStatus.COMPLETED, 0), settings)
        self.assertIsNone(row.finished_at)
        self.assertNotIn(row, window.rows)
        self.assertEqual(len(window.rows), 1)

    def test_step_insertion_duplicate_and_rename(self):
        window = ProcessActivityWindow(lambda: 1_900_000_000)
        def step(name, status=TurnPlanStepState.IN_PROGRESS):
            return TurnPlanStepSnapshot(name, status)
        window.plan((step("check"), step("check", TurnPlanStepState.COMPLETED)))
        original, = window.rows
        self.assertIsNone(original.finished_at)
        window.plan((step("first"), step("check")))
        self.assertIn(original, window.rows)
        window.plan((step("first"), step("new")))
        self.assertIsNone(original.finished_at)
        self.assertNotIn(original, window.rows)
        self.assertEqual({row.text for row in window.rows}, {"first", "new"})


async def short_turn_trace(*, card, files, install=None, wire=None):
    async with channel_fixture() as fx:
        fx.enable_turn_files()
        origin = await fx.new()
        binding = fx.store.active_binding(fx.app._scope(origin).key)
        fx.runtime.materialize(binding.id, "native-one", cwd=fx.project)
        if install is not None:
            install(fx)
        (fx.project / "output.txt").write_text("synthetic")
        activity = turn_activity_snapshot(binding_id=binding.id, steps=(
            TurnPlanStepSnapshot("检查清单", TurnPlanStepState.IN_PROGRESS),
        ))
        window = ProcessActivityWindow(lambda: 1_800_000_000)
        window.plan(activity.steps)
        activity = replace(activity, process_items=window.rows if not card else None)
        partial = PartialAnswer(activity.thread_id, activity.turn_id, "partial-1", "阶段正文")
        items = (file_change_item("output.txt"),) if files else ()
        with ExitStack() as stack:
            numbers = itertools.count(1)
            stack.enter_context(patch("secrets.token_hex", side_effect=lambda n: next(numbers).to_bytes(n, "big").hex()))
            events = delivery_recorder(fx.channel, stack, include_reads=True)
            if wire is not None:
                wire.events = events
                fx.app._progress_cards._process_port = wire.port
            await fx.app.handle_completion(TurnOutcome(binding_id=binding.id, thread_id=activity.thread_id,
                turn_id=activity.turn_id, owner_id="ou_user", origin=origin, activity=activity,
                cwd=fx.project, result=completed_turn_result(*items, final_response="最终正文"),
                task_feedback=BindingTaskFeedback(progress_card_enabled=card), partial_answers=(partial,)))
        return json.loads(json.dumps(wire.content_trace() if wire and not card else events, ensure_ascii=False).replace(str(fx.project_root.resolve()), "<root>"))


class TerminalProcessDifferential(unittest.IsolatedAsyncioTestCase):
    async def test_short_turn_content(self):
        expected = json.loads(REFERENCE.read_text())
        for card in (True, False):
            for files in (True, False):
                with self.subTest(card=card, files=files):
                    wire = ProcessTransport([])
                    actual = await short_turn_trace(card=card, files=files, wire=wire)
                    self.assertEqual(delivery_streams(actual), delivery_streams(expected[f"{card}/{files}"]))
                    names = [op for op, _, _ in wire.events]
                    self.assertFalse(any(name.startswith("process.") for name in names))


def process_snapshot(revision, *, binding="binding"):
    snapshot = turn_activity_snapshot(binding_id=binding, revision=revision)
    rows = tuple(ObservedProcessItem(str(n), "operation", str(n), 1_800_000_000)
                 for n in range(1, revision + 1))
    return replace(snapshot, process_items=rows)


def process_port():
    return SimpleNamespace(create=AsyncMock(return_value=Created("cot", "process-mid")),
                           update=AsyncMock(return_value=Ok()), complete=AsyncMock(return_value=Ok()))


class ProcessDisplayDeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def trace(self, kind, card, enabled, *, shutdown=False, turn_files=True):
        async with channel_fixture() as fx, asyncio.timeout(5):
            if turn_files:
                fx.enable_turn_files()
            origin = await fx.new()
            binding = fx.store.active_binding(fx.app._scope(origin).key)
            fx.runtime.materialize(binding.id, "native-one", cwd=fx.project)
            feedback = BindingTaskFeedback(progress_card_enabled=card, process_enabled=enabled).capture(ProgressCardSettings)
            presenter = fx.app._progress_cards
            presenter._poll_seconds = 0.001
            goal, side = kind == "goal", kind == "side"
            if goal:
                snapshot = goal_activity_snapshot(binding_id=binding.id)
                snapshots = fx.runtime.goal_activity_values
                key = PresentationKey(binding.id, snapshot.thread_id, snapshot.logical_turn_id)
            elif side:
                record = fx.store.create_side_topic(app_id="cli_test", chat_id="oc_direct",
                    source_message_id=origin.id, parent_binding_id=binding.id, creator_id="ou_user", requires_mention=False)
                fx.store.set_side_topic_root(record.id, "om_root")
                fx.store.open_side_topic(record.id, "omt_side")
                origin = FakeMessage("work", message_id="om_input", thread_id="omt_side")
                fx.channel.fetched_messages["synthetic-process-1"] = {"code": 0, "data": {"items": [{
                    "message_id": "synthetic-process-1", "chat_id": "oc_direct", "thread_id": "omt_side",
                    "root_id": "om_root", "parent_id": origin.id, "deleted": False,
                }]}}
                snapshot = side_turn_activity_snapshot(side_id=record.id)
                snapshots = fx.runtime.side_turn_activity_values
                key = PresentationKey(record.id, snapshot.thread_id, snapshot.turn_id, True)
            else:
                snapshot = turn_activity_snapshot(binding_id=binding.id)
                snapshots = fx.runtime.turn_activity_values
                key = PresentationKey(binding.id, snapshot.thread_id, snapshot.turn_id)

            def observe(physical, revision, parts):
                activity = ActivityAccumulator()
                activity.observe((TurnActivityEvent("reading", TurnActivityKind.TOOL,
                    TurnActivityStatus.IN_PROGRESS, 1000, "Read"),), feedback)
                return replace(snapshot, **({"physical_turn_id": physical} if goal else {}),
                    revision=revision, partial_answers=parts,
                    progress_card_settings=feedback.progress_card_settings, process_items=activity.process_items,
                    operations=activity.operations(feedback.progress_card_settings))

            physical = "physical-first" if goal else key.turn_id
            part = PartialAnswer(key.thread_id, physical, "partial", "阶段正文")
            parts = (part,)
            snapshots[key.owner_id] = observe(physical, 1, parts)
            fx.channel.reply_results.append(sent_result("om_content", chat_id="oc_direct"))
            if card:
                fx.channel.send_results.append(sent_result("om_reminder", chat_id="oc_direct",
                    thread_id="omt_side" if side else None, root_id="om_root", parent_id="om_content"))
            (fx.project / "output.txt").write_text("output")
            item = file_change_item("output.txt")
            with ExitStack() as stack:
                events = delivery_recorder(fx.channel, stack, include_reads=True)
                wire = ProcessTransport(events)
                presenter._process_port = wire.port
                reply = lambda content: fx.channel.reply(origin, content)
                event = CodexReplyEvents(codex_channel_modules(fx.runtime), fx.app._ordinary).opened(
                    key, origin, feedback, goal=goal, reply=reply, reply_partial=reply,
                    root_message_id="om_root" if side else None)
                self.assertTrue(await presenter.open(event))
                while not fx.channel.replies:
                    await asyncio.sleep(0.001)
                writer = presenter._process.get(key)
                if not card and enabled:
                    await writer.ready.wait()
                    self.assertTrue(wire.created)
                if shutdown:
                    await fx.app.close()
                    await fx.app.close()
                    notice = "服务正在停止，本次执行的结果未知。"
                    self.assertEqual([message for message in fx.channel.replies if message[1] == notice], [(origin.id, notice)])
                    if card:
                        self.assertEqual(fx.channel.updates[-1][1]["header"]["title"]["content"], "服务正在停止，结果未知")
                    else:
                        process_events = [e for e in events if e[0].startswith("process.")]
                        wire.events = process_events
                        wire.assert_retained_completion(self, "timeout")
                    return
                if goal:
                    physical = "physical-final"
                    parts += (PartialAnswer(key.thread_id, physical, "partial", "换轮后的答案"),)
                    snapshots[key.owner_id] = observe(physical, 2, parts)
                    while "换轮后的答案" not in str((fx.channel.replies, fx.channel.updates)):
                        await asyncio.sleep(0.001)
                common = dict(owner_id="ou_user", origin=origin, cwd=fx.project, activity=snapshots[key.owner_id],
                              task_feedback=feedback, partial_answers=parts, thread_id=key.thread_id)
                if goal:
                    outcome = GoalOutcome(binding_id=binding.id, logical_turn_id=key.turn_id,
                        final_physical_turn_id=physical, final_turn_status="completed", final_response="最终正文",
                        final_items=(item,), **common)
                else:
                    result = completed_turn_result(item, final_response="最终正文")
                    outcome = (SideTurnOutcome(side_id=key.owner_id, parent_binding_id=binding.id,
                        turn_id=key.turn_id, result=result, **common) if side else TurnOutcome(
                        binding_id=binding.id, turn_id=key.turn_id, result=result, **common))
                await fx.app.handle_completion(outcome)
                if writer and writer.task:
                    await writer.task
                if card or not enabled:
                    self.assertFalse(any(name.startswith("process.") or name == "fetch_message" for name, _, _ in events))
                else:
                    self.assertEqual(wire.completed, set(wire.created))
                if card:
                    self.assertEqual(fx.channel.updates[-1][0], "om_content")
                    self.assertEqual(fx.channel.send_calls[-1][2].reply_to, "om_content")
                    self.assertEqual("执行过程" in str(fx.channel.replies[0]), enabled)
                elif turn_files:
                    self.assertIn("<at id=ou_user></at>", str(fx.channel.replies[-1][1]))
                else:
                    post = fx.channel.replies[-1][1]
                    self.assertIsInstance(post, OutboundPost)
                    self.assertEqual(post.markdown, "最终正文")
                    self.assertEqual([mention.open_id for mention in post.mentions], ["ou_user"])
                trace = json.dumps(wire.content_trace(), ensure_ascii=False).replace(str(fx.project_root), "<root>")
                self.assertIn("最终正文", trace)
                if turn_files:
                    self.assertIn("output.txt", trace)
                else:
                    for hidden in ("output.txt", "本轮文件", "累计修改", "turn-file.", "超过上限"):
                        self.assertNotIn(hidden, trace)
                self.assertIn("阶段正文", trace)
                return json.loads(trace)

    async def test_turn_files_default_off_keeps_answers_in_both_reply_types(self):
        for kind, card in itertools.product(("ordinary", "side", "goal"), (False, True)):
            with self.subTest(kind=kind, card=card):
                await self.trace(kind, card, True, turn_files=False)

    async def test_shutdown_delivers_unknown_once_to_each_open_display(self):
        for kind, card in itertools.product(("ordinary", "side", "goal"), (False, True)):
            with self.subTest(kind=kind, card=card):
                await self.trace(kind, card, True, shutdown=True)

    async def test_shutdown_waits_for_inflight_notice_within_budget(self):
        for side, stalled in ((False, False), (True, False), (False, True)):
            with self.subTest(side=side, stalled=stalled):
                async with channel_fixture() as fx, asyncio.timeout(2):
                    origin = await fx.new()
                    binding = fx.store.active_binding(fx.app._scope(origin).key)
                    presenter = fx.app._progress_cards
                    if side:
                        activity = side_turn_activity_snapshot(side_id="side")
                        fx.runtime.side_turn_activity_values[activity.side_id] = activity
                        outcome = SideTurnOutcome(activity.side_id, binding.id, activity.thread_id, activity.turn_id,
                            "ou_user", origin, fx.project, error=TerminalStateUnknown("stream lost"), execution_unknown=True)
                    else:
                        activity = turn_activity_snapshot(binding_id=binding.id)
                        fx.runtime.turn_activity_values[binding.id] = activity
                        outcome = TurnObservationUnavailableOutcome(binding.id, activity.thread_id, activity.turn_id,
                            "ou_user", origin, TerminalStateUnknown("observation lost"))
                    self.assertTrue(await open_card(presenter, fx.runtime, binding_id=binding.id,
                        side_id=activity.side_id if side else None, thread_id=activity.thread_id,
                        turn_id=activity.turn_id, origin=origin, progress_enabled=False))
                    entered, release = asyncio.Event(), asyncio.Event()
                    reply = fx.channel.reply

                    async def blocked_reply(message, content):
                        entered.set()
                        await release.wait()
                        return await reply(message, content)

                    fx.channel.reply = blocked_reply
                    owner = asyncio.create_task(fx.app.handle_completion(outcome))
                    try:
                        await entered.wait()
                        if stalled:
                            presenter._operation_timeout_seconds = 0.01
                            with self.assertLogs("netizen_cli.channel.reply_presenter", level="WARNING"):
                                await fx.app.close()
                            self.assertFalse(owner.done())
                            continue
                        closing = asyncio.create_task(fx.app.close())
                        done, _ = await asyncio.wait({closing}, timeout=0.05)
                        release.set()
                        await closing
                    finally:
                        owner.cancel()
                        await asyncio.gather(owner, return_exceptions=True)
                    self.assertFalse(done)
                    self.assertEqual(len(fx.channel.replies), 1)
                    self.assertIn("任务未完成" if side else "状态无法确认", fx.channel.replies[0][1])

    async def test_only_activity_differs_between_on_and_off(self):
        def content(value):
            if isinstance(value, list):
                return [content(item) for item in value if not (isinstance(item, dict) and (
                    item.get("element_id") == "turnprogressv1"
                    or item.get("tag") == "markdown" and item.get("content") == "正在执行"))]
            if isinstance(value, dict):
                return {key: content(item) for key, item in value.items() if key not in ("progress", "activity", "summary")}
            return value

        for kind, card in itertools.product(("ordinary", "side", "goal"), (False, True)):
            with self.subTest(kind=kind, card=card):
                enabled = await self.trace(kind, card, True)
                disabled = await self.trace(kind, card, False)
                self.assertEqual(delivery_streams(content(enabled)), delivery_streams(content(disabled)))


class OrdinaryProcessTest(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_removes_reactions_while_process_completion_is_stalled(self):
        async with channel_fixture() as fx, asyncio.timeout(5):
            origin = await fx.new()
            binding = fx.store.active_binding(fx.app._scope(origin).key)
            activity = process_snapshot(1, binding=binding.id)
            fx.runtime.turn_activity_values[binding.id] = activity
            feedback = BindingTaskFeedback(reaction_pulse_enabled=True, progress_card_enabled=False)
            fx.runtime.submission = Submission(SubmitDisposition.STARTED, binding.id, activity.thread_id,
                                               activity.turn_id, Mock(), task_feedback=feedback)
            port = process_port()
            fx.app._progress_cards._process_port = port
            entered, release = asyncio.Event(), asyncio.Event()

            async def complete(cot, message, reason):
                entered.set()
                await release.wait()
                return Ok()

            port.complete.side_effect = complete
            await fx.app.handle_message(FakeMessage("work", message_id="source"))
            while not port.update.await_count:
                await asyncio.sleep(0)
            self.assertEqual(fx.channel.reactions, [("source", "Typing"), ("source", "THINKING")])
            closing = asyncio.create_task(fx.app.close())
            try:
                await entered.wait()
                await asyncio.wait_for(fx.channel.reaction_remove_attempted.wait(), 1)
                self.assertCountEqual(fx.channel.reaction_removals, [("source", "reaction-1"), ("source", "reaction-2")])
                self.assertFalse(closing.done())
            finally:
                release.set()
                await closing
            port.complete.assert_awaited_once_with("cot", "process-mid", "timeout")

    async def test_ordinary_receipt_publishes_partial_and_permitted_process_activity(self):
        for available, card, process_writes in ((False, False, 0), (False, True, 0), (True, False, 1)):
            with self.subTest(available=available, card=card):
                async with channel_fixture() as fx:
                    origin = await fx.new()
                    binding = fx.store.active_binding(fx.app._scope(origin).key)
                    activity = process_snapshot(1, binding=binding.id)
                    partial = PartialAnswer(activity.thread_id, activity.turn_id, "partial-1", "阶段正文")
                    fx.runtime.turn_activity_values[binding.id] = replace(activity, partial_answers=(partial,))
                    released = Mock()
                    fx.runtime.submission = Submission(
                        SubmitDisposition.STARTED, binding.id, activity.thread_id, activity.turn_id, released,
                        task_feedback=BindingTaskFeedback(progress_card_enabled=card),
                    )
                    port = process_port()
                    fx.app._progress_cards._process_port = port
                    fx.app._progress_cards._poll_seconds = 0.001
                    fx.channel.reply_results.append(sent_result("om_partial", chat_id="oc_direct"))
                    management = fx.management
                    policy = management.policy.bind(
                        lambda provider: (available or provider != Provider.REPLY_PROGRESS)
                        and management.has_provider(provider)
                    )
                    with patch.object(management, "policy", policy):
                        fx.app._policy, fx.app._session_form = policy, management.session_form
                        await fx.app.handle_message(FakeMessage("work", message_id="om_source"))
                        async with asyncio.timeout(2):
                            while not fx.channel.replies or (process_writes and not port.update.await_count):
                                await asyncio.sleep(0.001)
                    self.assertEqual(fx.channel.replies, [("om_source", OutboundPost(markdown="**阶段性答案**\n\n阶段正文"))])
                    self.assertEqual(port.create.await_count, process_writes)
                    self.assertEqual(port.update.await_count, process_writes)
                    released.assert_called_once_with()

    async def test_each_changed_version_attempted_once_when_confirmed_write_rereads(self):
        port = process_port()
        first, second, third, release = (asyncio.Event() for _ in range(4))
        calls = []
        async def update(cot, mid, payload):
            calls.append(len(payload))
            if len(calls) == 1:
                first.set()
                await release.wait()
                return Ok()
            if len(calls) == 2:
                second.set()
                return Unknown()
            third.set()
            return Ok()
        port.update.side_effect = update
        key = PresentationKey("binding", "native-one", "turn-one")
        scope = FeishuScope("app", "chat", ScopeKind.DIRECT)
        message = ProcessPresentation(key, port, None,
            lambda: ProcessLocation(scope, "input", None),
            lambda: 1_800_000_001, 1)
        try:
            async with asyncio.timeout(2):
                message.sample(process_snapshot(1))
                await first.wait()
                message.sample(process_snapshot(2))
                release.set()
                await second.wait()
                message.sample(process_snapshot(2))
                await asyncio.sleep(0)
                self.assertEqual(calls, [1, 2])
                message.sample(process_snapshot(3))
                await third.wait()
                self.assertEqual(calls, [1, 2, 3])
        finally:
            message.revoke()
            if message.task:
                await asyncio.gather(message.task, return_exceptions=True)

    async def test_terminal_only_codex_activity_keeps_the_short_turn_baseline(self):
        port = process_port()
        actual = await short_turn_trace(card=False, files=False,
            install=lambda fx: setattr(fx.app._progress_cards, "_process_port", port))
        self.assertEqual(delivery_streams(actual), delivery_streams(json.loads(REFERENCE.read_text())["False/False"]))
        port.create.assert_not_awaited()


    async def test_topic_requires_one_exact_placement_read_before_writes(self):
        key = PresentationKey("binding", "native-one", "turn-one")
        scope = FeishuScope("app", "chat", ScopeKind.TOPIC, "topic")
        exact = dict(message_id="process-mid", chat_id="chat", thread_id="topic", root_id="root", parent_id="input", deleted=False)
        for variant in ("exact", "missing", "wrong", "deleted"):
            with self.subTest(variant=variant):
                row = dict(exact)
                if variant == "missing":
                    del row["root_id"]
                elif variant == "wrong":
                    row["parent_id"] = "another-parent"
                elif variant == "deleted":
                    row["deleted"] = True
                channel = SimpleNamespace(fetch_message=AsyncMock(return_value={"code":0,"data":{"items":[row]}}))
                port = process_port()
                message = ProcessPresentation(key, port, channel,
                    lambda: ProcessLocation(scope, "input", "root"), lambda: 1_800_000_001, 1)
                message.sample(process_snapshot(1))
                await message.ready.wait()
                message.finish("done")
                async with asyncio.timeout(1):
                    await message.task
                port.create.assert_awaited_once_with("chat", "input", True)
                channel.fetch_message.assert_awaited_once_with("process-mid")
                self.assertEqual(port.update.await_count, 2 if variant == "exact" else 0)
                self.assertEqual(port.complete.await_count, int(variant == "exact"))


class GoalSideProcessTest(unittest.IsolatedAsyncioTestCase):
    async def test_topic_goal_resume_process_placement_and_answer(self):
        chat, topic, source = "oc_group", "omt_topic", "om_origin"
        ids = dict(message_id=source, chat_id=chat, thread_id=topic)
        cases = (
            ("button", dict(root_id="om_root", parent_id="older"), "om_root"),
            ("button", {}, source),
            ("button", dict(thread_id="other", root_id="om_root"), None),
            ("button", dict(message_id="other", root_id="om_root"), None),
            ("button", dict(chat_id="other", root_id="om_root"), None),
            ("button", dict(deleted=True, root_id="om_root"), None),
            ("button", dict(parent_id="older"), None),
            ("button", dict(root_id=source, parent_id="older"), None),
            ("button", None, None),  # fetch failure
            ("slash", dict(root_id="om_root", parent_id="older"), "om_root"),
            ("slash", {}, source),
            ("slash", dict(parent_id="older"), None),
            ("slash", dict(thread_id="other"), None),
            ("slash", dict(message_id="other", root_id="om_root"), None),
        )
        for route, fields, root in cases:
            with self.subTest(route=route, fields=fields):
                async with channel_fixture() as fx, asyncio.timeout(2):
                    scope = FeishuScope("cli_test", chat, ScopeKind.TOPIC, topic)
                    binding = (await fx.create_binding(scope)).binding
                    fx.runtime.materialize(binding.id, "native-one", cwd=fx.project)
                    binding = fx.store.get(binding.id)
                    fx.runtime.available_capabilities = frozenset({NativeCapability.GOAL})
                    fx.runtime.goal_snapshot_value = native_goal(GoalStatus.PAUSED)
                    activity = replace(goal_activity_snapshot(binding_id=binding.id), process_items=process_snapshot(1).process_items)
                    fx.runtime.goal_activity_values[binding.id] = activity
                    feedback = BindingTaskFeedback(progress_card_enabled=False)
                    fx.runtime.goal_submission = GoalSubmission(binding.id, "native-one", "goal-one", lambda: None, task_feedback=feedback)
                    port = process_port()
                    fx.app._progress_cards._process_port = port
                    if fields is not None:
                        fx.channel.fetched_messages[source] = {"code": 0, "data": {"items": [dict(ids, deleted=False) | fields]}}
                    fx.channel.fetched_messages["process-mid"] = {"code": 0, "data": {"items": [
                        dict(ids, message_id="process-mid", deleted=False, root_id=root, parent_id=source),
                    ]}}
                    with patch.object(fx.channel, "fetch_message", wraps=fx.channel.fetch_message) as read:
                        if route == "button":
                            card = await fx.register_goal_card(scope=scope, binding=binding, goal=fx.runtime.goal_snapshot_value,
                                                               message_id=source, runtime_state="idle")
                            event = direct_button_event(_card_button_value(card, "恢复 Goal"), message_id=source)
                            event.chat_id = chat
                            await fx.app.handle_card_action(event)
                        else:
                            await fx.app.handle_message(FakeMessage("/goal resume", message_id=source, chat_id=chat,
                                chat_type="group", thread_id=topic, raw=ids | fields))
                        resumed, = fx.runtime.resume_goal_calls
                        key = PresentationKey(binding.id, "native-one", "goal-one")
                        if state := fx.app._progress_cards._process.get(key):
                            await state.ready.wait()
                        await fx.app.handle_completion(GoalOutcome(binding.id, "native-one", "goal-one", "owner",
                            resumed["origin"], final_physical_turn_id="physical-final", final_turn_status="completed",
                            final_response="goal result", activity=activity, task_feedback=feedback))
                        if state and state.task:
                            await state.task
                    expected_reads = [call(source)] if route == "button" else []
                    if root:
                        expected_reads.append(call("process-mid"))
                        port.create.assert_awaited_once_with(chat, source, True)
                        self.assertGreaterEqual(port.update.await_count, 1)
                    else:
                        port.create.assert_not_awaited()
                        port.update.assert_not_awaited()
                    self.assertEqual(read.await_args_list, expected_reads)
                    self.assertIn((source, "goal result"), [(mid, getattr(content, "markdown", content)) for mid, content in fx.channel.replies])

    async def test_known_roots_need_only_post_create_read(self):
        app, chat, mid, topic, root = "cli_test", "oc_group", "om_source", "omt_topic", "om_root"
        origins = (
            ScheduledOrigin(app, chat, mid, ScheduledConversation(topic), "plan", "run", root_id=root),
            ScheduledBindingOrigin(app, chat, mid, ChatConversation(chat, "group", topic), "plan", "run", "binding", root),
            CardAnswerOrigin(app, chat, mid, ChatConversation(chat, "group", topic), "card", BindingQuestionTarget("binding"), root),
            SessionAgentOrigin(app, chat, mid, ChatConversation(chat, "group", topic), "binding", "thread", "target", "call", root_id=root),
        )
        async with channel_fixture() as fx:
            for origin in origins:
                with self.subTest(origin=type(origin).__name__):
                    row = dict(message_id="process-mid", chat_id=chat, thread_id=topic, root_id=root, parent_id=mid, deleted=False)
                    read = AsyncMock(return_value={"code": 0, "data": {"items": [row]}})
                    port = process_port()
                    state = ProcessPresentation(PresentationKey("binding", "native-one", "turn-one"), port, fx.channel,
                        lambda: fx.app._process_reply_location(origin, None), lambda: 1_800_000_001, 1)
                    with patch.object(fx.channel, "fetch_message", read):
                        self.assertTrue(await state._create())
                    port.create.assert_awaited_once_with(chat, mid, True)
                    read.assert_awaited_once_with("process-mid")

    async def test_source_read_in_flight_at_terminal_never_dispatches_create(self):
        scope = FeishuScope("app", "chat", ScopeKind.TOPIC, "topic")
        entered, release = asyncio.Event(), asyncio.Event()

        async def fetch(message_id):
            entered.set()
            await release.wait()
            return {"code": 0, "data": {"items": [dict(message_id=message_id, chat_id="chat", thread_id="topic",
                                                       deleted=False, root_id="root", parent_id="older")]}}

        read, port = AsyncMock(side_effect=fetch), process_port()
        state = ProcessPresentation(PresentationKey("binding", "native-one", "turn-one"), port,
            SimpleNamespace(fetch_message=read), lambda: ProcessLocation(scope, "card", None),
            lambda: 1_800_000_001, 1)
        async with asyncio.timeout(2):
            state.sample(process_snapshot(1))
            await entered.wait()
            state.sample(process_snapshot(2))
            state.sample(process_snapshot(3), terminal=True)
            release.set()
            await state.task
        read.assert_awaited_once_with("card")
        port.create.assert_not_awaited()

    async def test_rollover_reuses_one_process_and_finishes_the_previous_physical_item(self):
        async with channel_fixture() as fx:
            origin = await fx.new()
            binding = fx.store.active_binding(fx.app._scope(origin).key)
            port = process_port()
            fx.app._progress_cards._process_port = port
            fx.app._progress_cards._poll_seconds = 0.001
            written = asyncio.Queue()
            async def update(cot, mid, payload):
                written.put_nowait(payload)
                return Ok()
            port.update.side_effect = update
            def sample(n):
                window = ProcessActivityWindow(lambda: 1_800_000_000 + n)
                window.observe(TurnActivityEvent("same-native-id", TurnActivityKind.TOOL, TurnActivityStatus.IN_PROGRESS, 0),
                               ProgressCardSettings())
                return replace(goal_activity_snapshot(binding_id=binding.id, revision=n),
                               physical_turn_id=f"physical-{n}", process_items=window.rows)
            first, last = sample(1), sample(2)
            fx.runtime.goal_activity_values[binding.id] = first
            submission = GoalSubmission(binding.id, "native-one", "goal-one", lambda: None)
            async with asyncio.timeout(2):
                await fx.app._present_running_goal(binding=binding, origin=origin, submission=submission)
                initial, = await written.get()
                await fx.app._present_running_goal(binding=binding, origin=origin, submission=replace(submission, continued=True))
                fx.runtime.goal_activity_values[binding.id] = last
                rollover = await written.get()
                self.assertEqual([(r.item_id, r.finished_at is None) for r in rollover],
                                 [(initial.item_id, False), (last.process_items[0].identity, True)])
                state, = fx.app._progress_cards._process.values()
                await fx.app.handle_completion(GoalOutcome(binding.id, "native-one", "goal-one", "user", origin,
                    final_physical_turn_id="physical-2", final_turn_status="completed", final_response="done", activity=last))
            await state.task
            port.create.assert_awaited_once()
            port.complete.assert_awaited_once_with("cot", "process-mid", "done")
            self.assertFalse(fx.app._progress_cards._process)

    async def test_side_placement_contradiction_leaves_parent_binding_usable(self):
        async with channel_fixture() as fx:
            port = process_port()
            presenter = fx.app._progress_cards
            presenter._process_port = port
            origin = FakeMessage("round", message_id="input", chat_id="chat", thread_id="topic")
            activity = replace(side_turn_activity_snapshot(side_id="side"),
                               process_items=process_snapshot(1).process_items)
            with patch.object(fx.channel, "fetch_message", AsyncMock(return_value={"code":0,"data":{"items":[{
                "message_id":"process-mid","chat_id":"chat","thread_id":"topic","root_id":"wrong","parent_id":"input","deleted":False
            }]}})) as read:
                key = PresentationKey("side", activity.thread_id, activity.turn_id, True)
                event = CodexReplyEvents(codex_channel_modules(fx.runtime), fx.app._ordinary).opened(
                    key, origin, BindingTaskFeedback(), reply=AsyncMock(), reply_partial=AsyncMock(),
                    root_message_id="root")
                fx.runtime.side_turn_activity_values["side"] = activity
                await presenter.open(event)
                state = presenter._process[key]
                await state.task
                await fx.app.handle_completion(SideTurnOutcome("side", "parent", activity.thread_id, activity.turn_id,
                    "owner", origin, fx.project, result=completed_turn_result(final_response="side result"),
                    activity=activity, root_message_id="root"))
            port.create.assert_awaited_once_with("chat", "input", True)
            read.assert_awaited_once_with("process-mid")
            parent = FakeMessage("parent input", message_id="parent-input")
            await fx.app.handle_completion(TurnOutcome(
                binding_id="parent", thread_id="parent-thread", turn_id="parent-turn",
                owner_id="owner", origin=parent, cwd=fx.project,
                result=completed_turn_result(final_response="parent result"),
            ))
            self.assertEqual(
                [mid for mid, content in fx.channel.replies if "parent result" in str(content)],
                ["parent-input"],
            )
            port.update.assert_not_awaited()
            port.complete.assert_not_awaited()
            self.assertIn("side result", str(fx.channel.replies))
