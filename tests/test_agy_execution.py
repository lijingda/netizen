import asyncio
from itertools import permutations
from unittest import TestCase
from unittest.mock import Mock, patch

from acp import schema

from netizen_cli.bindings import BindingConflict, BindingStore, BindingTaskFeedback
from netizen_cli.domain import ActiveState, FeishuScope, ScopeKind
from netizen_cli.ordinary_sessions import BackgroundActivity
from netizen_cli.progress_card_settings import MAX_OPERATION_ROWS, ProgressCardSettings
from netizen_cli.projects import ProjectRegistry
from netizen_cli.prompt_inputs import PreparedPrompt, PromptImage
from netizen_cli.runtime.admission import OrdinaryAdmission, PendingInput
from netizen_cli.runtime.agy.activity import SegmentActivity
from netizen_cli.runtime.agy.sessions import AgySessions
from netizen_cli.runtime.contracts import (
    InputRejected, InputResultUnknown, StopDisposition, Submission, SubmitDisposition, ThreadStopping, TurnObservationUnavailable,
)
from netizen_cli.runtime.execution_host import HostedExecutions
from netizen_cli.runtime.turn_start import StartedTurn
from netizen_cli.turn_activity import ACTIVITY_TEXT_HARD_LIMIT
from tests.test_agy_process import ScriptedAcpTest


def expect_prompt(name, session="s"):
    return {"expect": "session/prompt", "as": name, "params": {"sessionId": session}}


def text_update(text, session="s", kind="agent_message_chunk"):
    return {"session": session, "update": {"sessionUpdate": kind, "content": {"type": "text", "text": text}}}


def response(name, reason="end_turn"):
    return {"reply": name, "result": {"stopReason": reason}}


def start_tool(tool_id, status="in_progress"):
    return {"update": {"sessionUpdate": "tool_call", "toolCallId": tool_id, "title": "tool", "status": status}}


ERROR = {"code": -32603, "message": "synthetic rejection"}
DAEMON = start_tool("daemon")
UNFINISHED_NOTE = "> 后台还有 {} 项工作在运行。"
USAGE = {"update": {"sessionUpdate": "usage_update", "used": 1, "size": 2}}


def update_batch(*updates):
    return ({"expect": "session/list"},
            {"batch": [*updates, {"reply": "session/list", "result": {"sessions": []}}]})


class ToolActivityTests(TestCase):
    def setUp(self):
        self.settings = ProgressCardSettings(operation_max_chars=24)
        self.activity = SegmentActivity(BindingTaskFeedback(progress_card_settings=self.settings), background=False)

    def observe(self, event):
        self.activity.update(event)
        row = self.activity.snapshot_window().operations(self.settings)[-1]
        return row.kind.value, row.text

    def test_title_patches_are_independent_per_call(self):
        cases = (
            ("execute", "ls -la", "command", "执行命令 · ls -la"),
            ("edit", "File a.py", "fileChange", "修改文件 · File a.py"),
            ("read", "File b.py", "tool", "File b.py"),
            (None, "Lookup", "tool", "Lookup"),
        )
        for i, (kind, title, expected_kind, text) in enumerate(cases):
            start = schema.ToolCallStart(tool_call_id=str(i), kind=kind, title=title)
            self.assertEqual(self.observe(start), (expected_kind, text))
        for i, (_, _, expected_kind, text) in enumerate(cases):
            patch = schema.ToolCallProgress(tool_call_id=str(i), status="completed")
            self.assertEqual(self.observe(patch), (expected_kind, text))
        self.assertEqual(self.observe(schema.ToolCallProgress(tool_call_id="0", title="pwd")),
                         ("command", "执行命令 · pwd"))
        self.assertEqual(self.observe(schema.ToolCallProgress(tool_call_id="0", kind="read")), ("tool", "pwd"))
        self.assertEqual(self.observe(schema.ToolCallProgress(tool_call_id="0", title="")), ("tool", None))

    def test_title_preview_filters_before_truncation_and_omits_blank_details(self):
        limit = self.settings.operation_max_chars
        for kind, prefix in (("execute", "执行命令 · "), ("edit", "修改文件 · "), ("search", "")):
            with self.subTest(kind=kind):
                def preview(title):
                    return self.observe(schema.ToolCallStart(tool_call_id=kind, kind=kind, title=title))[1]

                self.assertIsNone(preview(" \t\n"))
                self.assertEqual(preview("x" * limit + " --token abc123"), prefix + "[敏感内容已隐藏]")
                self.assertEqual(preview("x" * (limit + 1)), prefix + "x" * (limit - len(prefix) - 1) + "…")


class ExecutionTests(ScriptedAcpTest):
    def setUp(self):
        super().setUp()
        self.store = BindingStore()
        self.addCleanup(self.store.close)
        ProjectRegistry(store=self.store, project_root=self.directory, projects={"project": self.directory})
        self.binding = self.binding_for("chat")
        self.outcomes = asyncio.Queue()
        self.display_order = []
        self.idle = asyncio.Event()
        self.unknown = asyncio.Queue()
        self.closed = Mock()
        self.admission = OrdinaryAdmission(self.store, self.closed, "agy")
        self.host = HostedExecutions(self.admission, self.gone)
        self.runtime = self.runtime_start()

    def runtime_start(self):
        with self.environment():
            runtime = AgySessions(self.store, self.admission, self.host, self, ProgressCardSettings,
                                  self.resources, blocked_by_lifecycle=lambda _: False, login_cwd=self.login_cwd)
        self.addAsyncCleanup(runtime.process.close)
        return runtime

    def binding_for(self, chat):
        return self.store.create_channel_binding(scope=FeishuScope("app", chat, ScopeKind.DIRECT),
                                                project_alias="project", creator_id="owner")

    def opened(self, segment):
        self.display_order.append(("open", segment.execution.target.turn_id, segment.execution.origin))

    def superseded(self, event):
        self.display_order.append(("supersede", event.key.turn_id))

    def background_idle(self, turn, activity, answer, *, cwd):
        self.display_order.append(("idle", turn.turn_id, answer))
        self.idle.set()

    def completed(self, conclusion, receipt_attempt):
        self.display_order.append(("end", conclusion.turn_id))
        self.outcomes.put_nowait((conclusion, receipt_attempt))

    def unobserved(self, segment):
        self.unknown.put_nowait((segment.execution.target, segment.execution.origin))

    def opening_rejected(self, segment):
        self.display_order.append(("rejected", segment.execution.target.turn_id))

    async def next_outcome(self):
        return await asyncio.wait_for(self.outcomes.get(), 4)

    def gone(self, target, origin):
        self.unknown.put_nowait((target, origin))

    async def attach(self, binding=None):
        bid = (binding or self.binding).id
        async with self.runtime.lock(bid):
            return await self.runtime.attach_locked(bid, self.directory)

    async def dispatch(self, stream, origin):
        posted = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(stream.prompt(PreparedPrompt("fixture"), "owner-" + origin, origin, posted.set_result))
        return await asyncio.wait_for(posted, 4), task

    def new_session(self, session="s"):
        return ({"expect": "session/new", "params": {"cwd": str(self.directory)}},
                {"reply": "session/new", "result": {"sessionId": session}})

    async def test_last_response_and_coalesced_wake(self):
        await self.check_wake_order(split=False)

    async def test_last_response_and_split_wake(self):
        await self.check_wake_order(split=True)

    async def test_only_usage_without_an_outstanding_tool_can_end_a_wake(self):
        tool = {"update": {"sessionUpdate": "tool_call", "toolCallId": "long", "title": "tool",
                           "status": "in_progress"}}
        end_tool = {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "long", "status": "completed"}}
        other_tools = [dict(update={**tool["update"], "toolCallId": str(i), "status": "completed"})
                       for i in range(MAX_OPERATION_ROWS)]
        old_patch = {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "0", "title": "updated"}}
        metadata = {"update": {"sessionUpdate": "session_info_update", "title": "fixture"}}
        self.script(*self.new_session(), expect_prompt("one"), *update_batch(USAGE), response("one"),
                    *update_batch(text_update("wake"), USAGE), *update_batch(tool, *other_tools, USAGE),
                    *update_batch(end_tool, old_patch), *update_batch(USAGE, metadata),
                    *update_batch(text_update("next")))
        stream = await self.attach()
        with patch("netizen_cli.runtime.agy.execution.BACKGROUND_IDLE_GRACE_SECONDS", 60):
            write, task = await self.dispatch(stream, "first")
            await stream.connection.client.list_sessions()
            (await write.wait_accepted()).release_receipt_attempt()
            await task
            outcome, _ = await self.next_outcome()
            self.assertEqual(self.display_order, [("open", outcome.turn_id, "first"), ("end", outcome.turn_id)])
            await stream.connection.client.list_sessions()
            wake = stream.segment
            check = wake.idle_check
            self.assertIsNotNone(check)
            await stream.connection.client.list_sessions()
            self.assertTrue(check.cancelled())
            self.assertIsNone(wake.idle_check)  # An active tool can outlive every visible operation.
            await stream.connection.client.list_sessions()
            self.assertIsNone(wake.idle_check)  # Finishing the tool alone cannot infer idle.
        with patch("netizen_cli.runtime.agy.execution.BACKGROUND_IDLE_GRACE_SECONDS", 0):
            await stream.connection.client.list_sessions()
            await asyncio.wait_for(self.idle.wait(), 4)
        self.assertIsNone(stream.snapshot())
        wake_id = wake.execution.target.turn_id
        self.assertEqual(self.display_order[-2:], [("open", wake_id, None), ("idle", wake_id, "wake")])
        self.assertTrue(self.outcomes.empty())
        await stream.connection.client.list_sessions()
        self.assertNotEqual(stream.snapshot().turn_id, wake_id)

    async def test_text_thought_tool_and_plan_each_cancel_an_armed_check(self):
        changes = [text_update("more"), text_update("thought", kind="agent_thought_chunk"),
                   {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "one", "status": "failed"}},
                   {"update": {"sessionUpdate": "plan", "entries": []}}]
        steps = [step for change in changes for step in (*update_batch(USAGE), *update_batch(change))]
        self.script(*self.new_session(), *update_batch(text_update("wake")), *steps)
        stream = await self.attach()
        await stream.connection.client.list_sessions()
        with patch("netizen_cli.runtime.agy.execution.BACKGROUND_IDLE_GRACE_SECONDS", 60):
            for change in changes:
                with self.subTest(change=change):
                    await stream.connection.client.list_sessions()
                    check = stream.segment.idle_check
                    self.assertIsNotNone(check)
                    await stream.connection.client.list_sessions()
                    self.assertTrue(check.cancelled())
                    self.assertIsNone(stream.segment.idle_check)
        self.assertEqual(self.display_order, [("open", stream.snapshot().turn_id, None)])

    async def test_foreground_text_is_progress_at_a_boundary_or_an_unsuccessful_terminal(self):
        tool = {"update": {"sessionUpdate": "tool_call", "toolCallId": "tool", "title": "tool"}}
        tool_end = {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "tool", "status": "completed"}}
        one = UNFINISHED_NOTE.format(1)
        cases = (
            ([tool], [tool_end], "cancelled", ["first"], ["first"], "first"),
            ([tool], [text_update("final")], "end_turn", ["first"], ["first"], "final\n\n" + one),
            ([tool], [], "end_turn", ["first"], ["first"], "first\n\n" + one),
            ([tool], [tool_end], "end_turn", ["first"], ["first"], "first"),
            ([tool], [], "cancelled", ["first"], ["first"], "first"),
            ([tool], [], "error", ["first"], ["first"], "first"),
            ([], [], "end_turn", [], [], "first"),
            ([], [], "cancelled", [], ["first"], "first"),
            ([], [], "error", [], ["first"], "first"),
        )
        sync = ({"expect": "session/list"}, {"reply": "session/list", "result": {"sessions": []}})
        steps = []
        for updates, following, reason, *_ in cases:
            terminal = {"reply": "run", "error": ERROR} if reason == "error" else response("run", reason)
            steps.extend((expect_prompt("run"), text_update("first"), *updates, *sync, *sync, *following, terminal))
        self.script(*self.new_session(), *steps)
        stream = await self.attach()
        for updates, following, reason, live, final, answer in cases:
            with self.subTest(updates=updates, following=following, reason=reason):
                write, task = await self.dispatch(stream, "owner")
                await stream.connection.client.list_sessions()
                observed = stream.snapshot().commentary
                self.assertEqual([row.text for row in observed], live)
                await stream.connection.client.list_sessions()
                await asyncio.wait_for(task, 4)
                if reason == "error":
                    with self.assertRaises(InputRejected):
                        await write.wait_accepted()
                else:
                    (await write.wait_accepted()).release_receipt_attempt()
                result, _ = await self.next_outcome()
                self.assertEqual(([row.text for row in result.activity.commentary], result.final_response),
                                 (final, answer))
                self.assertEqual(result.activity.commentary[:len(observed)], observed)
                self.assertEqual([row.text for row in result.activity.process_items if row.kind == "commentary"], final)

    async def test_counts_distinct_unfinished_tools_after_activity_eviction_and_stop_suffix(self):
        # The two unfinished tools leave the visible window. A title-only patch and a repeat
        # status patch don't add work. A failed call is already finished.
        steps = [start_tool("one"), start_tool("two"), start_tool("failed"),
                 {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "failed", "status": "failed"}},
                 {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "one", "title": "updated"}},
                 {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "two", "status": "in_progress"}},
                 *(start_tool(str(i), "completed") for i in range(MAX_OPERATION_ROWS))]
        self.script(*self.new_session(), expect_prompt("run"), *steps, response("run"),
                    expect_prompt("limit"), DAEMON, text_update("answer"), response("limit", "max_tokens"))
        stream = await self.attach()
        self.assertEqual(await self.prompt_answer(stream), UNFINISHED_NOTE.format(2))
        self.assertEqual(await self.prompt_answer(stream), "answer\n\n已达到输出长度上限。\n\n" + UNFINISHED_NOTE.format(2))

    async def test_limited_or_refused_tools_do_not_survive_into_the_next_end_turn(self):
        cases = (("max_tokens", "已达到输出长度上限。"), ("max_turn_requests", "已达到本次请求次数上限。"),
                 ("refusal", "agy 拒绝继续执行。"))
        steps = [step for reason, _ in cases for step in (
            expect_prompt("limited"), start_tool(reason), response("limited", reason),
            expect_prompt("next"), response("next"))]
        self.script(*self.new_session(), *steps)
        stream = await self.attach()
        for reason, suffix in cases:
            with self.subTest(reason=reason):
                limited = await self.prompt_answer(stream)
                following = await self.prompt_answer(stream)
                self.assertEqual((limited, following), (suffix, None))

    async def prompt_answer(self, stream, *, rejected=False):
        write, task = await self.dispatch(stream, "owner")
        await asyncio.wait_for(task, 4)
        if rejected:
            with self.assertRaises(InputRejected):
                await write.wait_accepted()
        else:
            (await write.wait_accepted()).release_receipt_attempt()
        result, _ = await self.next_outcome()
        return result.final_response

    async def test_background_count_across_inputs_and_idle_wakes(self):
        def done(tool_id):
            return {"update": {"sessionUpdate": "tool_call_update", "toolCallId": tool_id, "status": "completed"}}

        self.script(*self.new_session(),
                    expect_prompt("a"), start_tool("d1"), response("a"),
                    expect_prompt("b"), start_tool("d2"), response("b"),
                    *update_batch(done("d1"), text_update("first"), USAGE),
                    *update_batch({"update": {"sessionUpdate": "tool_call_update", "toolCallId": "d2",
                                              "title": "updated"}}, USAGE),
                    *update_batch(done("d2"), text_update("second"), USAGE))
        stream = await self.attach()
        for count in (1, 2):
            self.assertEqual(await self.prompt_answer(stream), UNFINISHED_NOTE.format(count))
        with patch("netizen_cli.runtime.agy.execution.BACKGROUND_IDLE_GRACE_SECONDS", 0):
            for expected in ("first\n\n" + UNFINISHED_NOTE.format(1), None, "second"):
                self.idle.clear()
                await stream.connection.client.list_sessions()
                await asyncio.wait_for(self.idle.wait(), 4)
                self.assertEqual(self.display_order[-1][2], expected)

    async def test_only_normal_input_completion_adds_background_tools(self):
        self.script(*self.new_session(), expect_prompt("a"), DAEMON, response("a"),
                    expect_prompt("b"), start_tool("failed"), {"reply": "b", "error": ERROR},
                    expect_prompt("c"), start_tool("interrupted"), response("c", "cancelled"),
                    *update_batch(start_tool("superseded")), expect_prompt("next"), response("next"))
        stream = await self.attach()
        self.assertEqual(await self.prompt_answer(stream), UNFINISHED_NOTE.format(1))
        self.assertIsNone(await self.prompt_answer(stream, rejected=True))
        self.assertIsNone(await self.prompt_answer(stream))
        await stream.connection.client.list_sessions()
        self.assertEqual(await self.prompt_answer(stream), UNFINISHED_NOTE.format(1))

    async def test_stop_clears_background_tools_even_if_prompt_completes_normally(self):
        cancel = {"expect": "session/cancel"}
        carry = (expect_prompt("carry"), DAEMON, response("carry"))
        next_input = (expect_prompt("next"), response("next"))
        self.script(*self.new_session(), *carry, cancel, *next_input,
                    *carry, expect_prompt("running"), start_tool("late"), cancel, response("running"), *next_input,
                    *carry, *next_input)
        stream = await self.attach()
        self.assertEqual(await self.prompt_answer(stream), UNFINISHED_NOTE.format(1))
        self.assertEqual(await stream.stop(), StopDisposition.SENT_UNCONFIRMED)
        self.assertIsNone(await self.prompt_answer(stream))

        self.assertEqual(await self.prompt_answer(stream), UNFINISHED_NOTE.format(1))
        write, task = await self.dispatch(stream, "running")
        self.assertEqual(await stream.stop(), StopDisposition.REQUESTED)
        await asyncio.wait_for(task, 4)
        (await write.wait_accepted()).release_receipt_attempt()
        result, _ = await self.next_outcome()
        self.assertEqual((result.status, result.final_response), ("completed", None))
        self.assertIsNone(await self.prompt_answer(stream))

        self.assertEqual(await self.prompt_answer(stream), UNFINISHED_NOTE.format(1))
        with patch.object(stream.connection.client, "cancel", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                await stream.stop()
        self.assertIsNone(await self.prompt_answer(stream))

    async def test_compaction_still_retires_background_tools_on_terminal_updates(self):
        self.script(*self.new_session(), expect_prompt("a"), DAEMON, response("a"),
                    expect_prompt("b"), response("b"), expect_prompt("c"), response("c"))
        stream = await self.attach()
        self.assertEqual(await self.prompt_answer(stream), UNFINISHED_NOTE.format(1))
        for status in ("pending", "in_progress", None):
            stream.update(schema.ToolCallProgress(tool_call_id="daemon", status=status), compacting=True)
        self.assertEqual(await self.prompt_answer(stream), UNFINISHED_NOTE.format(1))
        stream.update(schema.ToolCallStart(tool_call_id="daemon", title="tool", status="failed"), compacting=True)
        self.assertIsNone(stream.segment)
        self.assertIsNone(await self.prompt_answer(stream))

    async def check_wake_order(self, *, split):
        usage = {"update": {"sessionUpdate": "usage_update", "used": 2, "size": 5}}
        before = [text_update("\n\nfirst"), text_update(" phase"), usage, text_update("\n\nsecond phase  "),
                  text_update("thought-sentinel", kind="agent_thought_chunk"),
                  {"update": {"sessionUpdate": "tool_call", "toolCallId": "tool", "title": "ls -la",
                              "kind": "execute", "rawInput": {"value": "input-sentinel"}}},
                  {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "tool", "status": "completed",
                              "rawOutput": "output-sentinel"}},
                  {"update": {"sessionUpdate": "plan", "entries": [
                      {"content": "plan", "priority": "medium", "status": "completed"}]}},
                  text_update("\n\nfi"), usage, text_update("nal\n\n"), response("one")]
        wake = [text_update("\n" * ACTIVITY_TEXT_HARD_LIMIT), text_update("\n\nwa"), usage, text_update("ke\n")]
        batches = ([{"batch": before}, {"expect": "session/list"}, {"batch": wake},
                    {"reply": "session/list", "result": {"sessions": []}}] if split
                   else [{"batch": before + wake}])
        self.script(*self.new_session(), expect_prompt("one"), *batches,
                    {"expect": "session/cancel", "params": {"sessionId": "s"}},
                    expect_prompt("next"), response("next"))
        stream = await self.attach()
        self.assertEqual(self.store.get(self.binding.id).native_thread_id, "s")
        first, task = await self.dispatch(stream, "opener")
        proof = await asyncio.wait_for(first.wait_accepted(), 4)
        self.assertEqual(proof.disposition, SubmitDisposition.STARTED)
        outcome, receipt = await self.next_outcome()
        self.assertFalse(receipt.is_set())
        proof.release_receipt_attempt()
        self.assertTrue(receipt.is_set())
        self.assertEqual((outcome.turn_id, outcome.origin, outcome.final_response),
                         (proof.turn_id, "opener", "final"))
        self.assertEqual([row.text for row in outcome.activity.commentary], ["first phase\n\nsecond phase"])
        self.assertEqual([s.step for s in outcome.activity.steps], ["plan"])
        self.assertEqual([(r.kind.value, r.status.value, r.text) for r in outcome.activity.operations],
                         [("command", "completed", "执行命令 · ls -la")])
        self.assertNotIn("sentinel", repr(outcome))
        if split:
            await stream.connection.client.list_sessions()
        await task
        background = stream.snapshot()
        self.assertIsInstance(background, BackgroundActivity)
        self.assertEqual([row.text for row in background.commentary], ["wake"])
        self.assertNotEqual(background.turn_id, proof.turn_id)
        self.assertEqual(await stream.stop(), StopDisposition.SENT_UNCONFIRMED)
        second, task = await self.dispatch(stream, "next")
        next_proof = await second.wait_accepted()
        next_proof.release_receipt_attempt()
        await task
        self.assertEqual(self.display_order[-3:], [("supersede", background.turn_id),
                         ("open", next_proof.turn_id, "next"), ("end", next_proof.turn_id)])
        await self.next_outcome()

    async def test_each_wire_position_of_update_and_two_proofs_assigns_it_to_exactly_one_segment(self):
        orders = list(permutations(("open", "steer", "chunk")))
        steps = []
        for order in orders:
            packets = {"open": response("first"), "steer": response("second"), "chunk": text_update("marker")}
            steps.extend((expect_prompt("first"), expect_prompt("second"), {"batch": [packets[key] for key in order]},
                          {"expect": "session/list"}, {"reply": "session/list", "result": {"sessions": []}}))
        self.script(*self.new_session(), *steps)
        stream = await self.attach()
        for order in orders:
            with self.subTest(order=order):
                first, task = await self.dispatch(stream, "first")
                join, joined = await self.dispatch(stream, "second")
                receipt = await first.wait_accepted()
                receipt.release_receipt_attempt()
                self.assertEqual((await join.wait_accepted()).turn_id, receipt.turn_id)
                await asyncio.gather(task, joined)
                await stream.connection.client.list_sessions()
                conclusion, _ = await self.next_outcome()
                self.assertEqual((conclusion.turn_id, conclusion.origin), (receipt.turn_id, "first"))
                if order[-1] == "chunk":
                    self.assertIsNone(conclusion.final_response)
                    wake = stream.snapshot()
                    self.assertIsInstance(wake, BackgroundActivity)
                    self.assertNotEqual(wake.turn_id, receipt.turn_id)
                    self.assertEqual([row.text for row in wake.commentary], ["marker"])
                else:
                    self.assertEqual(conclusion.final_response, "marker")
                    self.assertIsNone(stream.segment)
                self.assertTrue(self.outcomes.empty())

    async def test_steer_receipts_follow_send_order_for_every_wire_reply_order(self):
        names = ("opening", "first", "second")
        orders = list(permutations(range(len(names))))
        steps = []
        for order in orders:
            steps.extend(expect_prompt(name) for name in names)
            for index in order:
                steps.extend(update_batch(response(names[index])))
        self.script(*self.new_session(), *steps)
        stream = await self.attach()
        for order in orders:
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                events, expected = [], []
                settled, received = set(), set()
                writes, replies, waiters = [], [], []
                for i, name in enumerate(names):
                    write, reply = await self.dispatch(stream, name)
                    writes.append(write)
                    replies.append(reply)
                    waiters.append(group.create_task(write.wait_accepted(
                        lambda proof, i=i: events.append(("proof", i)),
                        on_received=lambda i=i: events.append(("received", i)))))
                turn = stream.snapshot().turn_id
                for i in order:
                    await stream.connection.client.list_sessions()
                    await replies[i]
                    proof = await waiters[i]
                    self.assertEqual(proof.turn_id, turn)
                    self.assertEqual(proof.disposition, SubmitDisposition.STEERED if i else SubmitDisposition.STARTED)
                    if i == 0:
                        proof.release_receipt_attempt()
                    settled.add(i)
                    if i + 1 < len(names) and i + 1 not in settled:
                        received.add(i + 1)
                        expected.append(("received", i + 1))
                    expected.append(("proof", i))
                    self.assertEqual(events, expected, order)
                    self.assertEqual({j for j, write in enumerate(writes) if write.received}, received, order)
                    self.assertEqual({j for j, reply in enumerate(replies) if reply.done()}, settled, order)
                    if len(settled) < len(names):
                        self.assertTrue(self.outcomes.empty())
                        activity = stream.snapshot()
                    else:
                        conclusion, receipt = await self.next_outcome()
                        self.assertEqual((conclusion.turn_id, conclusion.origin, conclusion.status),
                                         (turn, names[0], "completed"))
                        self.assertTrue(receipt.is_set())
                        self.assertIsNone(stream.segment)
                        activity = conclusion.activity
                    count = len(received | (settled - {0}))
                    self.assertEqual((activity.steer_count, activity.revision), (count, 1 + count), order)

    async def test_steer_receipt_before_wait_only_for_normal_end_turn(self):
        reasons = ("cancelled", "refusal", "max_tokens", "max_turn_requests", "error", "end_turn")
        steps = []
        for reason in reasons:
            reply = {"reply": "open", "error": ERROR} if reason == "error" else response("open", reason)
            steps.extend((expect_prompt("open"), expect_prompt("join"), reply, *update_batch(response("join"))))
        self.script(*self.new_session(), *steps)
        stream = await self.attach()
        for reason in reasons:
            with self.subTest(reason=reason):
                async with asyncio.timeout(5):
                    first, opening = await self.dispatch(stream, "open")
                    join, joined = await self.dispatch(stream, "join")
                    await opening
                    if reason == "error":
                        with self.assertRaises(InputRejected):
                            await first.wait_accepted()
                    else:
                        (await first.wait_accepted()).release_receipt_attempt()
                    early = reason == "end_turn"
                    self.assertEqual((join.received, stream.snapshot().steer_count), (early, int(early)))
                    reported = Mock()
                    waiter = asyncio.create_task(join.wait_accepted(on_received=reported))
                    await stream.connection.client.list_sessions()
                    await joined
                    self.assertEqual((await waiter).disposition, SubmitDisposition.STEERED)
                    self.assertEqual(reported.call_count, int(early))
                    outcome, _ = await self.next_outcome()
                    self.assertEqual((outcome.status, outcome.activity.steer_count), ("completed", 1))

    async def test_steer_receipt_is_optional_and_cannot_change_proof(self):
        target = StartedTurn(self.binding.id, "s", "turn")
        proof = Submission(SubmitDisposition.STEERED, self.binding.id, "s", "turn")
        for case in ("cancel", "abandon", "settled", "callback_error"):
            with self.subTest(case=case):
                write = PendingInput(self.admission, target)
                record, received = Mock(), Mock()
                started = asyncio.Event()

                async def wait():
                    started.set()
                    return await write.wait_accepted(record, on_received=received)

                if case == "settled":
                    write.mark_received()
                    write.resolve(proof)
                waiter = asyncio.create_task(wait())
                await asyncio.wait_for(started.wait(), 4)
                if case == "cancel":
                    waiter.cancel()
                elif case == "abandon":
                    write.abandon()
                elif case == "callback_error":
                    received.side_effect = RuntimeError("presentation failed")
                    with self.assertLogs("netizen_cli.runtime.admission", level="ERROR"):
                        write.mark_received()
                if case != "settled":
                    write.mark_received()
                    record.assert_not_called()
                    write.resolve(proof)
                write.mark_received()
                if case == "cancel":
                    with self.assertRaises(asyncio.CancelledError):
                        await waiter
                else:
                    self.assertIs(await waiter, proof)
                record.assert_called_once_with(proof)
                self.assertEqual(received.call_count, int(case == "callback_error"))

    async def test_mixed_sessions_out_of_order_replies_rejection_and_stop(self):
        other = self.binding_for("other")
        self.script(*self.new_session(), *self.new_session("b"), expect_prompt("first"), expect_prompt("join"),
                    expect_prompt("rejected"), expect_prompt("other", "b"),
                    {"batch": [text_update("alpha"), text_update("beta", "b"), response("join"),
                               {"reply": "rejected", "error": ERROR}, response("other", "max_turn_requests")]},
                    {"expect": "session/cancel", "params": {"sessionId": "s"}}, {"barrier": "release"},
                    response("first", "cancelled"))
        a, b = await self.attach(), await self.attach(other)
        first, first_task = await self.dispatch(a, "first")
        joined, join_task = await self.dispatch(a, "join")
        rejected, reject_task = await self.dispatch(a, "rejected")
        other_write, other_task = await self.dispatch(b, "other")
        with self.assertRaisesRegex(InputRejected, "synthetic rejection"):
            await asyncio.wait_for(rejected.wait_accepted(), 4)
        steer = await joined.wait_accepted()
        self.assertEqual(steer.disposition, SubmitDisposition.STEERED)
        (await other_write.wait_accepted()).release_receipt_attempt()
        outcome, _ = await self.next_outcome()
        self.assertEqual((outcome.origin, outcome.status, outcome.final_response),
                         ("other", "completed", "beta\n\n已达到本次请求次数上限。"))
        self.assertEqual(await a.stop(), StopDisposition.REQUESTED)
        await self.at_barrier()
        self.assertEqual(a.snapshot().state, ActiveState.STOPPING)
        with self.assertRaises(ThreadStopping):
            await a.prompt(PreparedPrompt("fixture"), "late", "late", self.fail)
        (self.directory / "release").touch()
        receipt = await first.wait_accepted()
        self.assertEqual(receipt.turn_id, steer.turn_id)
        receipt.release_receipt_attempt()
        await asyncio.gather(first_task, join_task, reject_task, other_task)
        outcome, _ = await self.next_outcome()
        self.assertEqual((outcome.origin, outcome.status, outcome.final_response), ("first", "interrupted", "alpha"))
        self.assertIsNone(a.segment)

    async def test_last_reason_including_rejection_and_empty_body(self):
        cases = [("max_tokens", "completed", "已达到输出长度上限。"), ("refusal", "completed", "agy 拒绝继续执行。"),
                 ("end_turn", "completed", None), (None, "failed", None)]
        steps = [step for reason, _, _ in cases for step in (
            expect_prompt("one"), response("one", reason) if reason else {"reply": "one", "error": ERROR})]
        self.script(*self.new_session(), *steps)
        stream = await self.attach()
        for reason, status, text in cases:
            write, task = await self.dispatch(stream, "owner")
            await asyncio.wait_for(task, 4)
            if reason:
                (await write.wait_accepted()).release_receipt_attempt()
            else:
                with self.assertRaises(InputRejected):
                    await write.wait_accepted()
            result, receipt = await self.next_outcome()
            self.assertEqual((result.status, result.final_response, receipt.is_set()), (status, text, True))

    async def test_prompt_idle_stop_and_last_outstanding_prompt_fence(self):
        cancel = {"expect": "session/cancel", "params": {"sessionId": "s"}}
        metadata = [{"update": {"sessionUpdate": "available_commands_update", "availableCommands": []}},
                    {"update": {"sessionUpdate": "usage_update", "used": 1, "size": 2}},
                    {"update": {"sessionUpdate": "session_info_update", "title": "fixture"}}]
        self.script(*self.new_session(), {"expect": "session/list"}, {"batch": [
            *metadata, {"reply": "session/list", "result": {"sessions": []}}]}, cancel,
            expect_prompt("one"), expect_prompt("two"), cancel, response("one"), {"barrier": "settle"},
            {"reply": "two", "error": ERROR})
        stream = await self.attach()
        await stream.connection.client.list_sessions()
        self.assertEqual(self.display_order, [])
        self.assertEqual(await stream.stop(), StopDisposition.SENT_UNCONFIRMED)
        first, first_task = await self.dispatch(stream, "one")
        second, second_task = await self.dispatch(stream, "two")
        self.assertEqual(await stream.stop(), StopDisposition.REQUESTED)
        self.assertEqual(await stream.stop(), StopDisposition.STOPPING)
        (await asyncio.wait_for(first.wait_accepted(), 4)).release_receipt_attempt()
        self.assertEqual(stream.snapshot().state, ActiveState.STOPPING)
        self.assertTrue(self.outcomes.empty())
        with self.assertRaises(ThreadStopping):
            await stream.prompt(PreparedPrompt("late"), "owner", "late", self.fail)
        (self.directory / "settle").touch()
        with self.assertRaises(InputRejected):
            await second.wait_accepted()
        await asyncio.gather(first_task, second_task)
        outcome, _ = await self.next_outcome()
        self.assertEqual((outcome.origin, outcome.status, outcome.error_detail),
                         ("one", "failed", "synthetic rejection"))

    async def test_live_eof_keeps_exact_occupancy_until_exit_then_resume_with_restart_safe_id(self):
        self.script(*self.new_session(), expect_prompt("one"), DAEMON, "disconnect", {"barrier": "release"}, "exit")
        stream = await self.attach()
        write, task = await self.dispatch(stream, "first")
        with self.assertRaises(InputResultUnknown):
            await asyncio.wait_for(write.wait_accepted(), 4)
        await task
        old = self.host.current(self.binding.id)
        self.assertEqual(stream.snapshot().state, ActiveState.OBSERVATION_UNAVAILABLE)
        with self.assertRaises(TurnObservationUnavailable):
            await stream.prompt(PreparedPrompt("second"), "owner", "second", self.fail)
        self.assertTrue(self.unknown.empty())
        (self.directory / "release").touch()
        self.assertEqual(await asyncio.wait_for(self.unknown.get(), 4), (old.target, "first"))
        self.assertTrue(self.outcomes.empty())
        self.assertFalse(self.host.owns(old))
        self.assertIsNone(self.host.current(self.binding.id))
        await self.runtime.process.close()
        self.runtime = self.runtime_start()  # Same persisted Binding, process generation and first segment.
        cwd = self.directory / "verified"
        self.script({"expect": "session/list"}, {"reply": "session/list", "result": {
                    "sessions": [{"sessionId": "s", "cwd": str(cwd)}]}},
                    {"expect": "session/resume", "params": {"cwd": str(cwd), "sessionId": "s"}},
                    {"reply": "session/resume", "result": {}}, expect_prompt("two"), response("two"))
        resumed = await self.attach()
        self.assertEqual(resumed.cwd, cwd)
        write, task = await self.dispatch(resumed, "second")
        proof = await write.wait_accepted()
        proof.release_receipt_attempt()
        self.assertEqual(resumed.connection.generation, stream.connection.generation)
        self.assertNotEqual(proof.turn_id, old.target.turn_id)
        await task

    async def test_cancelled_prompt_propagates_and_settles_only_its_segment_as_unknown(self):
        self.script(*self.new_session(), expect_prompt("one"), {"barrier": "release"},
                    {"expect": "$/cancel_request"}, response("one"),
                    expect_prompt("next"), response("next"))
        stream = await self.attach()
        first, feeding = await self.dispatch(stream, "first")
        target = stream.segment.execution.target
        await self.at_barrier()
        feeding.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await feeding
        with self.assertRaises(InputResultUnknown):
            await first.wait_accepted()
        self.assertEqual(await asyncio.wait_for(self.unknown.get(), 4), (target, "first"))
        self.assertIsNone(stream.segment)
        (self.directory / "release").touch()
        next_write, feed = await self.dispatch(stream, "next")
        (await next_write.wait_accepted()).release_receipt_attempt()
        await feed
        self.assertTrue(self.unknown.empty())

    async def test_late_callback_and_exit_from_previous_child_cannot_touch_resumed_execution(self):
        process = self.runtime.process
        callbacks = []
        factory = process._client

        def capture(number):
            client = factory(number)
            callbacks.append(client)
            return client

        self.script(*self.new_session(), expect_prompt("old"), "exit")
        with patch.object(process, "_client", capture):
            first = await self.attach()
            write, task = await self.dispatch(first, "old")
            with self.assertRaises(InputResultUnknown):
                await write.wait_accepted()
            await task
            await asyncio.wait_for(self.unknown.get(), 4)
        self.script({"expect": "session/list"}, {"reply": "session/list", "result": {
            "sessions": [{"sessionId": "s", "cwd": str(self.directory)}]}},
            {"expect": "session/resume"}, {"reply": "session/resume", "result": {}},
            expect_prompt("current"), {"barrier": "settle"}, text_update("new"), response("current"))
        current = await self.attach()
        write, task = await self.dispatch(current, "current")
        await self.at_barrier()
        await callbacks[0].session_update("s", schema.AgentMessageChunk(content=schema.TextContentBlock(text="stale")))
        await process._on_exit(first.connection.generation)
        self.assertIs(self.runtime.attached["s"], current)
        (self.directory / "settle").touch()
        (await write.wait_accepted()).release_receipt_attempt()
        await task
        end, _ = await self.next_outcome()
        self.assertEqual((end.origin, end.final_response), ("current", "new"))
        self.assertTrue(self.unknown.empty())

    async def test_conflicting_new_id_never_gets_an_input(self):
        self.store.assign_native_thread_id(self.binding_for("conflict").id, "s")
        self.script(*self.new_session())
        with self.assertRaises(BindingConflict):
            await self.attach()
        self.assertIsNone(self.store.get(self.binding.id).native_thread_id)
        self.assertEqual(self.runtime.attached, {})
        self.closed.assert_called_once()

    async def test_shared_prepared_image_uses_typed_acp_blocks(self):
        self.script(*self.new_session(), {"expect": "session/prompt", "params": {"sessionId": "s", "prompt": [
            {"type": "text", "text": "image"}, {"type": "image", "mimeType": "image/png", "data": "AA=="},
            {"type": "text", "text": "fixture"}]}}, response("session/prompt"))
        stream = await self.attach()
        writes = []
        await stream.prompt(PreparedPrompt("fixture", (PromptImage("image", "data:image/png;base64,AA=="),)),
                            "owner", "one", writes.append)
        (await writes[0].wait_accepted()).release_receipt_attempt()

