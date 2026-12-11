import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from netizen_cli.backends import BackendDeclaration, BackendPolicy, CapabilityItem
from tests.support.channel_cards import elements
from tests.support.channel_results import sent_result
from tests.test_agy_execution import ERROR, USAGE, expect_prompt, response, text_update, update_batch
from tests.support.agy_channel import AgyChannelFixture
from tests.test_agy_process import ScriptedAcpTest
from tests.test_blocking_requests import SCHEMA


PERMISSION = {"id": 70, "request": "session/request_permission", "params": {
    "sessionId": "s", "toolCall": {"toolCallId": "t", "title": "Fixture edit", "kind": "edit",
        "content": [{"type": "diff", "path": "sample", "oldText": "before", "newText": "after"}],
        "locations": [{"path": "sample", "line": 3}], "rawInput": {"field": "sample argument"}},
    "options": [{"kind": k, "optionId": i, "name": n} for k, i, n in (
        ("allow_always", "persist", "Always"), ("allow_once", "once", "Allow"), ("reject_once", "no", "Reject"))]}}
FORM = {"id": 71, "request": "elicitation/create", "params": {
    "message": "Choose", "sessionId": "s", "toolCallId": "t", "mode": "form", "requestedSchema": SCHEMA}}


def answer(request, result):
    return {"id": request["id"], "result": result}


class NativeBlockingTests(AgyChannelFixture, ScriptedAcpTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        declaration = BackendDeclaration("example", "Example", frozenset({CapabilityItem.BLOCKING_REQUESTS, CapabilityItem.STEER}))
        await self.channel(policy=BackendPolicy("example", declaration=declaration))
        self.posts = asyncio.Queue()
        self.transport.chat_types["oc_direct"] = "p2p"

        async def send(chat, card, opts):
            mid = f"card-{len(self.transport.fetched_messages)}"
            self.transport.fetched_messages[mid] = {"code": 0, "data": {"items": [{"message_id": mid, "chat_id": chat}]}}
            self.posts.put_nowait((mid, card, opts.reply_to))
            return sent_result(mid, chat_id=chat, parent_id=opts.reply_to)

        self.transport.send = send

    def start(self, *steps):
        self.script(*self.new_session(), expect_prompt("open"), *steps)
        return asyncio.create_task(self.message("opener"))

    async def posted(self):
        return await asyncio.wait_for(self.posts.get(), 4)

    async def click(self, post, index=0, form=None):
        mid, card, _ = post
        value = elements(card.card, "button")[index]["behaviors"][0]["value"]
        await self.app.handle_card_action(SimpleNamespace(message_id=mid, chat_id="oc_direct",
            operator=SimpleNamespace(open_id="ou_user", display_name="Fixture"), action=SimpleNamespace(value=value, form_value=form)))
        return value["token"]

    async def test_native_rejection_reposts_same_approval_and_only_one_click_answers(self):
        owner = self.start(PERMISSION, expect_prompt("join"), {"reply": "join", "error": ERROR},
                           {"receive": [answer(PERMISSION, {"outcome": {"outcome": "selected", "optionId": "no"}})]},
                           response("open"))
        first = await self.posted()
        self.assertEqual(first[2], "opener")
        for text in ("Fixture edit", "before", "after", "sample argument", "sample"):
            self.assertIn(text, str(first[1].card))
        self.assertNotIn("Always", str(first[1].card))
        await asyncio.wait_for(self.message("steer"), 4)
        again = await self.posted()
        self.assertEqual(again[2], "steer")
        self.assertIn(("steer", "synthetic rejection"), self.transport.replies)
        self.assertEqual(await self.click(again, 1), await self.click(first))
        await asyncio.wait_for(owner, 4)
        self.assertIn(("opener", "Typing"), self.transport.reactions)

    async def test_form_answers_and_unsupported_schema_through_unstable_router(self):
        unsupported = dict(FORM, id=72, params=dict(FORM["params"], requestedSchema={
            "type": "object", "properties": {"number": {"type": "integer"}}}))
        owner = self.start(FORM, {"receive": [answer(FORM, {"action": "accept",
            "content": {"color_other": "custom", "second": "blue"}})]}, unsupported,
            {"receive": [answer(unsupported, {"action": "decline"})]}, PERMISSION,
            {"receive": [answer(PERMISSION, {"outcome": {"outcome": "selected", "optionId": "once"}})]}, response("open"))
        await self.click(await self.posted(), form={"choice0": "free", "text0": "custom", "choice1": "1"})
        await self.click(await self.posted())
        await asyncio.wait_for(owner, 4)
        self.assertTrue(self.posts.empty())
        self.assertIn(("opener", "Typing"), self.transport.reactions)

    async def test_wake_request_survives_idle_check_and_rejected_opener_then_stops(self):
        cancelled = {"outcome": {"outcome": "cancelled"}}
        owner = self.start(response("open"), *update_batch(text_update("wake"), USAGE),
            *update_batch(PERMISSION, USAGE), expect_prompt("next"), {"reply": "next", "error": ERROR},
            {"receive": [answer(PERMISSION, cancelled), {"method": "session/cancel", "params": {"sessionId": "s"}}]},
            {"barrier": "done"})
        await owner
        stream = self.runtime.attached["s"]
        with patch("netizen_cli.runtime.agy.execution.BACKGROUND_IDLE_GRACE_SECONDS", 60):
            await stream.connection.client.list_sessions()
            timer = stream.segment.idle_check
            await stream.connection.client.list_sessions()
            first = await self.posted()
            self.assertTrue(timer.cancelled())
            self.assertIsNone(stream.segment.idle_check)
        self.assertIsNone(first[2])
        await self.message("next")
        again = await self.posted()
        self.assertEqual(again[2], "next")
        tokens = [elements(post[1].card, "button")[0]["behaviors"][0]["value"]["token"] for post in (first, again)]
        self.assertEqual(tokens[0], tokens[1])
        self.assertIsNotNone(self.app.blocking_requests.lookup(tokens[0]))
        await self.runtime._delivery.drain()
        self.assertEqual(len([text for mid, text in self.transport.replies if mid == "next" and "synthetic rejection" in str(text)]), 1)
        await self.message("stop", "/stop")
        await self.at_barrier()  # Peer received both the exact cancel and the native answer.
        (self.directory / "done").touch()
        self.assertIsNone(self.app.blocking_requests.lookup(tokens[0]))

    async def test_native_request_can_be_answered_from_the_card_of_a_superseded_display(self):
        owner = self.start(response("open"), text_update("wake"), PERMISSION, expect_prompt("next"),
                           {"receive": [answer(PERMISSION, {"outcome": {"outcome": "selected", "optionId": "once"}})]},
                           response("next"))
        await owner
        card = await self.posted()
        wake = self.runtime.attached["s"].segment
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(self.message("next"))
            await self.until(lambda: self.runtime.attached["s"].segment is not wake)
            await self.click(card)
        self.assertEqual([mid for mid, _ in self.transport.updates if mid == card[0]], [card[0]])

    async def test_process_exit_expires_pending_background_form_after_display_supersession(self):
        owner = self.start(response("open"), text_update("wake"), FORM, expect_prompt("next"),
                           {"reply": "next", "error": ERROR}, {"barrier": "exit"}, "exit")
        await owner
        await self.posted()
        await self.message("next")
        again = await self.posted()
        token = elements(again[1].card, "button")[0]["behaviors"][0]["value"]["token"]
        item = self.app.blocking_requests.lookup(token)
        self.assertIsNotNone(item)
        (self.directory / "exit").touch()
        await self.until(lambda: not self.runtime.attached)
        self.assertTrue(item.target.ended.done())
        self.assertIsNone(self.app.blocking_requests.lookup(token))
        await self.click(again)
        self.assertIn("失效", str(self.transport.replies[-1]))

    async def test_native_withdrawal_invalidates_click_and_stop_answers_both_pending_requests(self):
        withdrawn = dict(FORM, id=72)
        owner = self.start(withdrawn, {"barrier": "withdraw"}, {"request": "$/cancel_request", "params": {"requestId": 72}},
            {"receive": [{"id": 72, "error": {"code": -32800, "message": "Request cancelled", "data": None}}]},
            {"batch": [PERMISSION, FORM]}, {"receive": [
                {"method": "session/cancel", "params": {"sessionId": "s"}},
                answer(PERMISSION, {"outcome": {"outcome": "cancelled"}}), answer(FORM, {"action": "cancel"})]},
            response("open", "cancelled"))
        old = await self.posted()
        (self.directory / "withdraw").touch()
        await self.posted()
        await self.posted()
        await self.click(old)
        self.assertIn("失效", str(self.transport.replies[-1]))
        await asyncio.wait_for(self.message("stop", "/stop"), 4)
        await asyncio.wait_for(owner, 4)
        await self.runtime._delivery.drain()
        self.assertEqual(self.transport.replies[-1], ("opener", "任务已中断。"))

    async def test_delete_cancels_requests_and_ignores_prompt_response_after_confirmed_close(self):
        session = "a0000000-0000-4000-8000-000000000001"
        permission = dict(PERMISSION, params=dict(PERMISSION["params"], sessionId=session))
        no_once = dict(permission, id=68, params=dict(permission["params"], options=permission["params"]["options"][:1]))
        foreign = dict(PERMISSION, id=69, params=dict(PERMISSION["params"], sessionId="other"))
        late = dict(FORM, params=dict(FORM["params"], sessionId=session))
        cancelled = {"outcome": {"outcome": "cancelled"}}
        self.script({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": session}},
            expect_prompt("open", session), {"batch": [no_once, foreign]},
            {"receive": [answer(no_once, cancelled), answer(foreign, cancelled)]}, permission,
            {"receive": [answer(permission, cancelled), {"method": "session/cancel", "params": {"sessionId": session}},
                         {"method": "session/close", "params": {"sessionId": session}}]},
            late, {"receive": [answer(late, {"action": "cancel"})]}, {"reply": "session/close", "result": {}},
            {"barrier": "late-prompt"}, response("open"), {"barrier": "done"})
        (self.directory / "clean-mode").write_text("ok")
        owner = asyncio.create_task(self.message("opener"))
        old = await self.posted()
        await asyncio.wait_for(self.runtime.lifecycle.deletions.delete_exact(
            self.binding.id, expected_native_thread_id=session), 5)
        await asyncio.wait_for(owner, 4)
        self.assertTrue(any(mid == "opener" and "无法确认" in str(text) for mid, text in self.transport.replies))
        (self.directory / "late-prompt").touch()
        await self.until(lambda: not self.runtime._feeds)
        (self.directory / "done").touch()
        await self.click(old)
        self.assertIn("失效", str(self.transport.replies[-1]))
        self.assertIn(("opener", "Typing"), self.transport.reactions)
        self.assertEqual([mid for mid, _ in self.transport.reaction_removals], ["opener"])
        self.assertTrue(self.posts.empty())
