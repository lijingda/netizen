import asyncio
import json
import re
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from netizen_cli.backends import BackendDeclaration, BackendPolicy, CapabilityItem, OperationId, Provider
from netizen_cli.blocking_requests import Approval, Decision, PermissionOption, RequestForm, RequestTarget
from netizen_cli.cards.reply import TURN_FILE_CARD_JSON_LIMIT_BYTES
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.group_access import GroupAccessRule, GroupAccessService
from netizen_cli.runtime.turn_start import StartedTurn
from tests.support.channel_cards import elements
from tests.support.channel_fixtures import channel_fixture
from tests.support.channel_messages import FakeMessage
from tests.support.channel_results import sent_result


APPROVAL = Approval("修改文件", "edit", [{"diff": "-before\n+after"}], [{"path": "/example"}],
                    {"note": "<at id=all></at>"}, (
                        PermissionOption("allow_always", "always", "永久允许"),
                        PermissionOption("allow_once", "native-yes", "继续"),
                        PermissionOption("reject_once", "native-no", "拒绝")))
CHOICE = {"type": "string", "title": "颜色", "oneOf": [{"const": "red", "title": "红色"}, {"const": "blue", "title": "蓝色"}]}
SCHEMA = {"type": "object", "properties": {"color": CHOICE, "color_other": {"type": "string"}, "second": CHOICE},
          "required": ["second"]}


class BlockingRequestsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        declaration = BackendDeclaration("example", "Example", frozenset({CapabilityItem.BLOCKING_REQUESTS}))
        self.f = await self.enterAsyncContext(channel_fixture(policy=BackendPolicy("example", declaration=declaration)))
        self.module = self.f.app.blocking_requests
        self.scope = FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)
        self.source = FakeMessage("task", message_id="om_original")
        self.f.channel.chat_types["oc_direct"] = "p2p"
        self.generation = object()
        self.target = self.new_target(self.scope)
        self.posts = asyncio.Queue()
        self.send_error = None

        async def send(chat, card, opts):
            mid = f"card-{len(self.f.channel.fetched_messages)}"
            topic = "topic" if opts.reply_in_thread else None
            self.f.channel.fetched_messages[mid] = {"code": 0, "data": {"items": [{
                "message_id": mid, "chat_id": chat, "thread_id": topic}]}}
            self.posts.put_nowait((mid, card, opts))
            if self.send_error:
                raise self.send_error
            return sent_result(mid, chat_id=chat, thread_id=topic, parent_id=opts.reply_to, root_id=opts.reply_to)

        self.f.channel.send = send

    def new_target(self, scope, *, binding=None, execution="opening"):
        if binding is None:
            binding = self.f.store.create_channel_binding(scope=scope, creator_id="ou_owner", project_alias="test")
            self.f.runtime.materialize(binding.id, binding.id, cwd=self.f.project)
        turn = StartedTurn(binding.id, binding.id, execution)
        return RequestTarget(scope, turn, self.generation, asyncio.get_running_loop().create_future())

    async def ask(self, request=APPROVAL, *, target=None, origin="human"):
        origin = self.source if origin == "human" else origin
        task = asyncio.create_task(self.module.ask(target or self.target, request, origin=origin, owner_id="ou_user"))
        self.addAsyncCleanup(self.stop_task, task)
        async with asyncio.timeout(3):
            mid, card, opts = await self.posts.get()
        return task, mid, card, opts

    async def stop_task(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def event(self, mid, card, *, button=0, form=None, chat="oc_direct"):
        value = elements(card.card, "button")[button]["behaviors"][0]["value"].copy()
        return SimpleNamespace(message_id=mid, chat_id=chat, operator=SimpleNamespace(open_id="ou_clicker", display_name="Clicker"),
                               action=SimpleNamespace(value=value, form_value=form))

    async def test_direct_request_retries_chat_lookup_on_post_and_click(self):
        self.f.app._group_access = GroupAccessService(GroupAccessRule("only"))
        self.f.channel.get_chat_mode = AsyncMock(side_effect=[None, "p2p", None, "p2p"])
        task, mid, card, _ = await self.ask()
        await self.f.app.handle_card_action(self.event(mid, card))
        self.assertEqual(self.f.channel.get_chat_mode.await_count, 4)
        async with asyncio.timeout(3):
            self.assertEqual(await task, Decision("selected", option_id="native-yes"))

    async def test_approval_and_repost_keep_one_decision_without_new_input(self):
        with patch.object(type(self.f.management), "question_mention_enabled", True):
            self.send_error = TimeoutError()
            task, mid, card, opts = await self.ask()
            self.assertEqual(opts.reply_to, "om_original")
            self.send_error = None
            rejected = FakeMessage("another input", message_id="om_rejected", sender_id="ou_someone")
            await self.module.repost(asyncio.get_running_loop().create_future(), rejected)
            self.assertTrue(self.posts.empty())
            await self.module.repost(self.target.ended, rejected)
            copy_id, repost, opts = self.posts.get_nowait()
            self.assertEqual(opts.reply_to, "om_rejected")
        self.assertIn("/stop", str(repost.card))
        self.assertIn("<at id=ou_user>", str(repost.card))
        self.assertNotIn("ou_someone", str(repost.card))
        event = self.event(copy_id, repost, button=1)
        payload = event.action.value
        self.assertEqual(payload, self.event(mid, card, button=1).action.value)
        self.assertGreaterEqual(len(payload["token"]), 32)
        raw = str(card.card)
        for text in ("修改文件", "edit", "-before", "/example", "原始参数", "note"):
            self.assertIn(text, raw)
        for text in ("always", "native-yes", "永久允许"):
            self.assertNotIn(text, raw)
        self.assertFalse(any("id=all" in row["content"] for row in elements(card.card, "markdown")))
        await asyncio.gather(self.f.app.handle_card_action(event), self.f.app.handle_card_action(self.event(mid, card)))
        self.assertEqual(await task, Decision("selected", option_id="native-no"))
        self.assertEqual([i for i, _ in self.f.channel.updates], [copy_id])
        receipt = self.f.channel.updates[0][1]
        self.assertEqual(receipt["header"]["template"], "green")
        self.assertIn("Clicker", str(receipt["header"]))
        self.assertIn(APPROVAL.once[1].label, str(receipt["body"]))
        self.assertEqual(elements(receipt, "button"), [])
        self.assertIn("已失效", str(self.f.channel.replies))
        self.assertFalse(self.f.runtime.submit_calls or self.f.channel.reactions)

    async def test_forms_validate_every_answer_then_submit_once(self):
        form = RequestForm.from_schema("两个问题", SCHEMA)
        task, mid, card, _ = await self.ask(form)
        self.assertEqual(len(elements(card.card, "form")), 1)
        self.assertEqual(len(elements(card.card, "button")), 1)
        choice, required = elements(card.card, "select_static")
        self.assertEqual(choice["initial_option"], "free")
        self.assertNotIn("free", [option["value"] for option in required["options"]])
        self.assertEqual(card.card["config"]["width_mode"], "default")
        for bad in ({"choice0": "0"}, {"choice0": "0", "text0": "冲突", "choice1": "0"},
                    {"choice0": "42", "choice1": "0"}, {"choice1": "0", "forged": "value"}):
            await self.f.app.handle_card_action(self.event(mid, card, form=bad))
            self.assertFalse(task.done())
        await self.f.app.handle_card_action(self.event(mid, card, form={"text0": "紫色", "choice1": "1"}))
        self.assertEqual(await task, Decision("accept", answers={"color_other": "紫色", "second": "blue"}))
        receipt = self.f.channel.updates[-1][1]
        self.assertEqual(receipt["config"]["width_mode"], "default")
        self.assertEqual(elements(receipt, "form"), [])
        for text in ("Clicker", "紫色", "蓝色"):
            self.assertIn(text, str(receipt))

    async def test_unconfirmed_edit_acknowledges_one_submission_at_the_clicked_card(self):
        self.f.channel.card_update_success = False
        for request, form, expected in (
            (APPROVAL, None, Decision("selected", option_id="native-yes")),
            (RequestForm.from_schema("问题", SCHEMA), {"choice0": "free", "choice1": "0"}, Decision("accept", answers={"second": "red"})),
        ):
            task, mid, card, _ = await self.ask(request)
            event = self.event(mid, card, form=form)
            before = len(self.f.channel.replies)
            await self.f.app.handle_card_action(event)
            self.assertEqual(await task, expected)
            self.assertEqual([anchor for anchor, _ in self.f.channel.replies[before:]], [mid])
            await self.f.app.handle_card_action(event)
            self.assertNotEqual(self.f.channel.replies[-1], self.f.channel.replies[before])
            self.assertEqual([m for m, _ in self.f.channel.updates].count(mid), 1)

    async def test_unrenderable_requests_settle_without_a_post(self):
        for schema in ({"type": "array"}, dict(SCHEMA, required=["missing"]), dict(SCHEMA, anyOf=[]),
                       {"type": "object", "properties": {"lonely_other": {"type": "string"}}},
                       {"type": "object", "properties": {"single": dict(CHOICE, pattern="foo")}}):
            self.assertIsNone(RequestForm.from_schema("question", schema))
        for request, expected in ((None, "decline"), (RequestForm.from_schema("界" * 30000, SCHEMA), "decline"),
                                  (replace(APPROVAL, options=APPROVAL.options[:1]), "cancelled")):
            async with asyncio.timeout(2):
                self.assertEqual((await self.module.ask(self.target, request, origin=None)).action, expected)
        self.assertTrue(self.posts.empty())

    async def test_full_approval_body_or_exact_character_count(self):
        for repeat in (200, 25000):
            body = '界"\\' * repeat
            task, mid, card, _ = await self.ask(replace(APPROVAL, raw_input={"text": body}))
            size = len(json.dumps(card.card, ensure_ascii=False).encode())
            self.assertLessEqual(size, TURN_FILE_CARD_JSON_LIMIT_BYTES)
            detail = next(row["text"]["content"] for row in elements(card.card, "div") if "原始参数" in row["text"]["content"])
            expected_raw = json.dumps({"text": body}, ensure_ascii=False, indent=2)
            if repeat == 200:
                self.assertIn(expected_raw, detail)
                self.assertNotIn("已省略", detail)
                prefix, suffix = detail.split(expected_raw)
            else:
                shown, count = re.fullmatch(r"(.*)\n…（已省略 (\d+) 个字符）", detail, re.S).groups()
                full = prefix + expected_raw + suffix
                self.assertEqual(shown, full[:len(shown)])
                self.assertEqual(len(shown) + int(count), len(full))
                self.assertLess(TURN_FILE_CARD_JSON_LIMIT_BYTES - size, 8)
            await self.f.app.handle_card_action(self.event(mid, card))
            self.assertEqual(await task, Decision("selected", option_id="native-yes"))

    async def test_open_id_alone_can_submit_an_approval_or_form(self):
        member = SimpleNamespace(id="ou_clicker", name="成员甲")
        lookups = (
            ([SimpleNamespace(id="ou_other", name="旁人"), member], "成员甲"),
            ([], None),
            ([SimpleNamespace(id="ou_clicker", name=" ")], None),
            ([SimpleNamespace(id="ou_clicker", name=" ou_clicker ")], None),
            (RuntimeError("member lookup unavailable"), None),
        )
        for request, form, expected in (
            (APPROVAL, None, Decision("selected", option_id="native-yes")),
            (RequestForm.from_schema("问题", SCHEMA), {"choice1": "0"}, Decision("accept", answers={"second": "red"})),
        ):
            for result, name in lookups:
                with self.subTest(request=type(request).__name__, result=result):
                    self.f.channel.get_chat_members = AsyncMock(side_effect=[result])
                    task, mid, card, _ = await self.ask(request)
                    event = self.event(mid, card, form=form)
                    event.operator = SimpleNamespace(open_id="ou_clicker")
                    await self.f.app.handle_card_action(event)
                    self.assertEqual(await asyncio.wait_for(task, 2), expected)
                    self.f.channel.get_chat_members.assert_awaited_once_with("oc_direct", id_type="open_id")
                    header = self.f.channel.updates[-1][1]["header"]
                    self.assertEqual(header.get("subtitle", {}).get("content") or None, f"提交人：{name}" if name else None)
                    self.assertNotIn("ou_clicker", str(self.f.channel.updates[-1][1]))

    async def test_member_lookup_can_exhaust_the_remaining_callback_budget(self):
        task, mid, card, _ = await self.ask()
        event = self.event(mid, card)
        event.operator = SimpleNamespace(open_id="ou_clicker")
        async def members(chat, *, id_type):
            await asyncio.Future()
        self.f.channel.get_chat_members = AsyncMock(side_effect=members)
        async with asyncio.timeout(2):
            with patch("netizen_cli.channel.blocking_requests.asyncio.timeout", return_value=asyncio.timeout(0)):
                await self.f.app.handle_card_action(event)
            self.assertEqual(await task, Decision("selected", option_id="native-yes"))
        self.f.channel.get_chat_members.assert_awaited_once()
        self.assertNotIn("ou_clicker", str(self.f.channel.updates[-1][1]))

    async def test_location_operator_pointer_and_cancellation_after_lookup(self):
        task, mid, card, _ = await self.ask()
        event = self.event(mid, card)
        row = self.f.channel.fetched_messages[mid]["data"]["items"][0]
        for attr, wrong in (("message_id", "copied"), ("thread_id", "other"), ("chat_id", "other")):
            with patch.dict(row, {attr: wrong}):
                await self.f.app.handle_card_action(event)
        with patch.object(event.operator, "open_id", None):
            await self.f.app.handle_card_action(event)
        with patch.object(event, "app_id", "other", create=True):
            await self.f.app.handle_card_action(event)
        self.assertFalse(task.done())
        checked, proceed = asyncio.Event(), asyncio.Event()

        async def members(chat, *, id_type):
            checked.set()
            await proceed.wait()
            return []
        event.operator = SimpleNamespace(open_id="ou_clicker")
        self.f.channel.get_chat_members = members
        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            click = tasks.create_task(self.f.app.handle_card_action(event))
            await checked.wait()
            self.new_target(self.scope)
            proceed.set()
            await click
        self.assertFalse(task.done())
        self.assertIn("切回", str(self.f.channel.replies[-1]))
        self.module.cancel(self.target.ended)
        self.assertEqual(await task, Decision("cancelled"))

    async def test_stop_during_topic_click_invalidates_every_request_for_that_execution(self):
        scope = FeishuScope("cli_test", "oc_group", ScopeKind.TOPIC, "topic")
        self.f.channel.chat_types[scope.chat_id] = "group"
        target = self.new_target(scope)
        original = FakeMessage("task", message_id="input", chat_type="group", chat_id=scope.chat_id, thread_id="topic")
        task, mid, card, opts = await self.ask(target=target, origin=original)
        other, _, _, _ = await self.ask(target=target, origin=original)
        self.assertEqual((opts.reply_to, opts.reply_in_thread), ("input", True))
        entered, release = asyncio.Event(), asyncio.Event()
        event = self.event(mid, card, chat=scope.chat_id)
        event.operator = SimpleNamespace(open_id="ou_clicker")

        async def members(chat, *, id_type):
            entered.set()
            await release.wait()
            return []
        self.f.channel.get_chat_members = members
        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            click = tasks.create_task(self.f.app.handle_card_action(event))
            await entered.wait()
            self.module.cancel(target.ended)
            self.assertEqual(await task, Decision("cancelled"))
            self.assertEqual(await other, Decision("cancelled"))
            release.set()
            await click
        self.assertFalse(self.f.channel.updates)
        self.assertIn("已失效", str(self.f.channel.replies[-1]))

    async def test_cancel_only_ends_requests_for_the_matching_session(self):
        other = self.new_target(FeishuScope("cli_test", "oc_other", ScopeKind.GROUP))
        task, mid, card, _ = await self.ask()
        sibling, _, _, _ = await self.ask(target=other, origin=None)
        self.module.cancel(self.target.ended)
        self.assertEqual(await task, Decision("cancelled"))
        await self.f.app.handle_card_action(self.event(mid, card))
        self.assertIn("已失效", str(self.f.channel.replies[-1]))
        self.assertFalse(sibling.done())
        self.module.close()
        self.assertEqual(await sibling, Decision("cancelled"))

    async def test_runless_and_nonhuman_openers_and_sparse_declaration(self):
        with patch.object(type(self.f.management), "question_mention_enabled", True):
            for origin in (None, FakeMessage("bot", message_id="bot", sender_type="app")):
                task, _, card, _ = await self.ask(origin=origin)
                self.assertNotIn("<at id=ou_", str(card.card))
                self.module.cancel(self.target.ended)
                await task
        settings = self.f.app._policy.bind(lambda p: p is Provider.HOST)
        self.assertTrue(settings.allows(OperationId.QUESTIONS, "api"))
        async with channel_fixture() as codex:
            self.assertIsNone(codex.app.blocking_requests)
            with patch.object(codex.channel, "fetch_message", new_callable=AsyncMock) as fetch:
                await codex.app.handle_card_action(self.event("old", card))
                fetch.assert_not_awaited()
            self.assertFalse(codex.runtime.submit_calls)

