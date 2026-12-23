from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from lark_channel import CardActionPayload, ChatQueueConfig, OutboundCard, PolicyConfig, SafetyPipeline, TextBatchConfig
from lark_channel.channel.channel import _card_action_identity

from tests.support.prompt_wrappers import decode_trailer

from netizen_cli.cards.questions import render_question_card
from netizen_cli.channel.question_inputs import CardAnswerOrigin
from netizen_cli.domain import FeishuScope, MentionContextMode, MessageContextAnchor, ScopeKind
from netizen_cli.message_history import MessageHistoryStats, MessageHistoryWindow
from netizen_cli.runtime.contracts import (
    ContextBoundaryCommitFailed,
    GoalControlError,
    SteerRace,
    Submission,
    SubmitDisposition,
    TurnStartFailed,
)
from netizen_cli.question_notifications import QuestionNotificationConfigService, QuestionNotificationSettings
from netizen_cli.user_questions import BindingQuestionTarget, QuestionRequest, UserQuestion
from tests.support.channel_cards import callback, elements, form_values
from tests.support.channel_fixtures import channel_fixture
from tests.support.channel_messages import FakeMessage
from tests.support.channel_results import sent_result
from tests.support.presenter_traces import expect_presenter_trace


class QuestionChannelTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = await self.enterAsyncContext(channel_fixture())
        self.app, self.runtime, self.channel = self.fx.app, self.fx.runtime, self.fx.channel
        self.scope = FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)
        self.binding = self.fx.store.create_channel_binding(
            scope=self.scope, project_alias="test", creator_id="ou_creator",
        )
        self.channel.chat_types[self.scope.chat_id] = "p2p"
        self.channel.get_chat_members = AsyncMock(return_value=[
            SimpleNamespace(id="ou_answerer", name="Answering Person"),
        ])
        self.request = QuestionRequest("native-question", (
            UserQuestion("Should we use $unselected?", ("Yes", "No")),
            UserQuestion("Another question?"),
        ))
        self.released = []
        self.runtime.submission = Submission(
            SubmitDisposition.STARTED, self.binding.id, "native-thread", "new-turn",
            lambda: self.released.append(True),
        )

    def event(self, *, card=None, text="Use the smaller change", scope=None):
        scope = scope or self.scope
        card = card or render_question_card(BindingQuestionTarget(self.binding.id), self.request, 0)
        form = form_values(card)
        if text is not None:
            field = elements(card.card, "input")[0]["name"]
            form[field] = text
        self.channel.fetched_messages["om_question"] = {"code": 0, "data": {"items": [{
            "message_id": "om_question", "chat_id": scope.chat_id, "thread_id": scope.topic_id,
        }]}}
        return SimpleNamespace(
            message_id="om_question", chat_id=scope.chat_id,
            operator=SimpleNamespace(open_id="ou_answerer"),
            action=CardActionPayload(tag="button", value=callback(card, "提交回答"), form_value=form),
        )

    def queue_anchor(self, *, scope=None):
        scope = scope or self.scope
        self.channel.send_results.append(sent_result(
            "om_answer", chat_id=scope.chat_id, thread_id=scope.topic_id,
            parent_id="om_question", root_id="om_root",
        ))

    def updated_card(self):
        return OutboundCard(card=self.channel.updates[-1][1])

    def assert_submission_summary(self, *, accepted):
        self.assertEqual(self.channel.updates[-1][0], "om_question")
        card = self.updated_card().card
        self.assertEqual(card["header"]["title"]["content"],
                         "回答已提交" if accepted else "回答提交异常")
        self.assertEqual(elements(card, "form"), [])
        self.assertEqual(elements(card, "button"), [])

    async def test_late_answer_starts_ordinary_input_with_real_operator_and_new_anchor(self):
        def markdown_questions(trace):
            receipt = trace[3][1][1]["card"]
            submission = trace[5][1][1]
            submission["config"]["width_mode"] = "default"
            for card in (receipt, submission):
                card["body"]["elements"][0] = {"tag": "markdown", "content": "问题\n\nShould we use $unselected?"}

        expect_presenter_trace(self, self.fx, "question_answer", expected_edits=markdown_questions)
        self.enterContext(patch("netizen_cli.cards.questions.uuid4", return_value=UUID(int=1)))
        self.queue_anchor()
        await self.app.handle_card_action(self.event())
        self.assertEqual(self.runtime.capture_calls, [self.binding.id])
        submit, = self.runtime.submit_calls
        self.assertEqual(submit["owner_id"], "ou_answerer")
        self.assertEqual(submit["binding"].id, self.binding.id)
        self.assertIsInstance(submit["origin"], CardAnswerOrigin)
        self.assertEqual(submit["origin"].message_id, "om_answer")
        self.assertEqual(submit["origin"].source_card_id, "om_question")
        self.assertEqual(submit["skill_names"], ())
        prompt = submit["input"]
        self.assertTrue(prompt.startswith("<send_user_message_question_reply>\n"))
        reply = json.loads(prompt.split("\n", 1)[1].split("\n</send_user_message_question_reply>")[0])[0]
        self.assertEqual(reply["questionItemId"], '["request_user_input_async","native-question",0]')
        self.assertEqual(reply["answer"], "Use the smaller change")
        metadata = decode_trailer(prompt, "feishu_card_answer_context")[1]
        self.assertEqual(metadata["sender"]["display_name"], "Answering Person")
        self.assertEqual(metadata["message_id"], "om_answer")
        self.assertNotIn("source_card_id", metadata)
        self.assertEqual(self.channel.fetch_inbound_calls, [])
        self.assertEqual(self.released, [True])
        self.assert_submission_summary(accepted=True)
        receipt = self.channel.send_calls[0][1].card
        plain = [item["content"] for item in elements(receipt, "plain_text")]
        question, = elements(receipt, "markdown")
        self.assertEqual(question["content"], "问题\n\nShould we use $unselected?")
        self.assertIn("Answering Person 的回答\nUse the smaller change", plain)

    async def test_answer_uses_normal_steer_feedback_and_literal_slash_text(self):
        self.runtime.submission = Submission(SubmitDisposition.STEERED, self.binding.id, "thread", "running-turn")
        self.queue_anchor()
        await self.app.handle_card_action(self.event(text="/new"))
        self.assertEqual(len(self.runtime.submit_calls), 1)
        self.assertIn('"answer":"/new"', self.runtime.submit_calls[0]["input"])
        self.assertEqual(self.fx.store.active_binding(self.scope.key).id, self.binding.id)
        self.assertEqual(self.channel.reactions[0][0], "om_answer")
        self.assertEqual(self.released, [])
        self.assert_submission_summary(accepted=True)

    async def test_answer_receipt_does_not_claim_acceptance_before_native_submit_returns(self):
        entered, complete = asyncio.Event(), asyncio.Event()

        async def submit(**kwargs):
            entered.set()
            await complete.wait()
            return self.runtime.submission

        self.runtime.submit = AsyncMock(side_effect=submit)
        self.queue_anchor()
        task = asyncio.create_task(self.app.handle_card_action(self.event()))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertEqual(len(self.channel.send_calls), 1)
            self.assertEqual(self.channel.updates, [])
        finally:
            complete.set()
            await asyncio.wait_for(task, 1)
        self.runtime.submit.assert_awaited_once()
        self.assert_submission_summary(accepted=True)

    async def test_inactive_binding_rejected_without_admission_or_input(self):
        event = self.event()
        self.fx.store.create_channel_binding(scope=self.scope, project_alias="test", creator_id="ou_other")
        await self.app.handle_card_action(event)
        self.assertEqual(self.runtime.capture_calls, [])
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertEqual(self.channel.send_calls, [])
        self.assertIn("切回", str(self.updated_card().card))
        self.assertIn("/sessions", str(self.updated_card().card))
        self.assertIn("无需修改答案", str(self.updated_card().card))
        self.assertNotEqual(callback(self.updated_card(), "提交回答"), event.action.value)

    async def test_callback_cannot_move_question_to_another_scope(self):
        other = FeishuScope("cli_test", "oc_other", ScopeKind.GROUP)
        await self.app.handle_card_action(self.event(scope=other))
        self.assertEqual(self.runtime.capture_calls, [])
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertIn("位置不一致", str(self.updated_card().card))
        self.assertIn("原提问所在聊天或话题", str(self.updated_card().card))

    async def test_switch_during_answer_preparation_keeps_captured_binding_and_rejects(self):
        self.queue_anchor()
        self.runtime.enforce_active_submission = True
        async def members(*args, **kwargs):
            self.assertEqual(self.runtime.capture_calls, [self.binding.id])
            self.fx.store.create_channel_binding(scope=self.scope, project_alias="test", creator_id="ou_other")
            return [SimpleNamespace(id="ou_answerer", name="Answering Person")]
        self.channel.get_chat_members = members
        await self.app.handle_card_action(self.event())
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertEqual(self.channel.replies[-1][0], "om_answer")
        self.assertIn("会话已切换", self.channel.replies[-1][1])
        self.assert_submission_summary(accepted=False)

    async def test_turn_race_does_not_start_or_retry(self):
        self.queue_anchor()
        self.runtime.submit = AsyncMock(side_effect=SteerRace("原 Turn 已结束，请重发。"))
        await self.app.handle_card_action(self.event())
        self.runtime.submit.assert_awaited_once()
        self.assertEqual(self.channel.replies[-1], ("om_answer", "原 Turn 已结束，请重发。"))
        self.assert_submission_summary(accepted=False)

    async def test_native_errors_keep_shared_guidance_and_confirmed_acceptance_on_original_card(self):
        errors = (
            GoalControlError("无法确认当前 Thread 是否存在 active Goal；本条消息未执行。"),
            TurnStartFailed("Codex Turn 启动结果未确认；服务已停止接收新任务，请重启服务。"),
            ContextBoundaryCommitFailed("输入已被 Codex 接受，但上下文边界未持久化；请重启后对账。"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.queue_anchor()
                self.runtime.submit = AsyncMock(side_effect=error)
                await self.app.handle_card_action(self.event())
                self.runtime.submit.assert_awaited_once()
                self.assertEqual(self.channel.replies[-1], ("om_answer", str(error)))
                self.assert_submission_summary(accepted=isinstance(error, ContextBoundaryCommitFailed))
                self.assertIn(str(error), str(self.updated_card().card))

    async def test_unconfirmed_native_submit_uses_shared_error_feedback(self):
        self.queue_anchor()
        self.runtime.submit = AsyncMock(side_effect=OSError("lost response"))
        with self.assertLogs("netizen_cli.channel_app", level="ERROR"):
            await self.app.handle_card_action(self.event())
        self.runtime.submit.assert_awaited_once()
        self.assertEqual(self.channel.replies[-1][0], "om_answer")
        self.assertIn("lost response", self.channel.replies[-1][1])
        self.assertNotIn("未执行", self.channel.replies[-1][1])
        self.assert_submission_summary(accepted=False)

    async def test_feedback_failure_after_acceptance_does_not_claim_rejection(self):
        self.queue_anchor()
        self.app._present_receipt = AsyncMock(side_effect=OSError("feedback failed"))
        with self.assertLogs("netizen_cli.channel_app", level="ERROR"):
            await self.app.handle_card_action(self.event())
        self.assertEqual(len(self.runtime.submit_calls), 1)
        self.assertEqual(self.channel.replies[-1][0], "om_answer")
        self.assertIn("feedback failed", self.channel.replies[-1][1])
        self.assertNotIn("未执行", self.channel.replies[-1][1])
        self.assert_submission_summary(accepted=True)

    async def test_failed_error_reply_still_updates_original_question_without_resubmitting(self):
        self.queue_anchor()
        self.runtime.submit = AsyncMock(side_effect=OSError("lost native response"))
        self.channel.reply = AsyncMock(side_effect=OSError("feedback failed"))
        with self.assertLogs("netizen_cli.channel_app", level="ERROR"):
            with self.assertRaisesRegex(OSError, "feedback failed"):
                await self.app.handle_card_action(self.event())
        self.runtime.submit.assert_awaited_once()
        self.assert_submission_summary(accepted=False)
        self.assertIn("lost native response", str(self.updated_card().card))

    async def test_preparation_rejection_replies_if_card_update_fails(self):
        self.runtime.capture_error = SteerRace("原 Turn 已结束，请重发。")
        self.app._safe_update_card = AsyncMock(return_value=False)
        await self.app.handle_card_action(self.event())
        self.assertEqual(self.runtime.submit_calls, [])
        message_id, notice = self.channel.replies[-1]
        self.assertEqual(message_id, "om_question")
        self.assertIn("原 Turn 已结束，请重发。", notice)
        self.assertIn("尚未交给 Codex", notice)
        self.assertIn("无需修改答案", notice)

    async def test_card_verification_failure_preserves_answer_and_explains_recovery(self):
        event = self.event()
        self.channel.fetch_message = AsyncMock(side_effect=TimeoutError())
        await self.app.handle_card_action(event)
        self.assertEqual(self.runtime.capture_calls, [])
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertEqual(self.channel.send_calls, [])
        card = self.updated_card()
        self.assertEqual(form_values(card)["netizen_question_text"], "Use the smaller change")
        content = str(card.card)
        for expected in ("请求超时", "尚未交给 Codex", "无需修改答案", "检查或恢复", "重新提交"):
            self.assertIn(expected, content)

    async def test_scope_verification_errors_preserve_valid_answer_and_explain_recovery(self):
        for failure in ("unknown-chat-type", "message-chat-mismatch"):
            with self.subTest(failure=failure):
                event = self.event()
                self.channel.chat_types[self.scope.chat_id] = "p2p"
                if failure == "unknown-chat-type":
                    self.channel.chat_types[self.scope.chat_id] = "unsupported"
                    reason = "无法判断卡片来自单聊还是群聊"
                else:
                    self.channel.fetched_messages["om_question"]["data"]["items"][0]["chat_id"] = "oc_other"
                    reason = "卡片原消息与回调聊天不一致"
                await self.app.handle_card_action(event)
                self.assertEqual(self.runtime.capture_calls, [])
                self.assertEqual(self.runtime.submit_calls, [])
                self.assertEqual(self.channel.send_calls, [])
                card = self.updated_card()
                self.assertEqual(form_values(card)["netizen_question_text"], "Use the smaller change")
                self.assertNotEqual(callback(card, "提交回答"), event.action.value)
                for expected in (reason, "尚未交给 Codex", "无需修改答案", "稍后重试", "原会话直接发送", "消息读取权限"):
                    self.assertIn(expected, str(card.card))

    async def test_missing_callback_identity_explains_manual_answer_fallback(self):
        event = self.event()
        event.operator = None
        await self.app.handle_card_action(event)
        self.assertEqual(self.runtime.capture_calls, [])
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertEqual(self.channel.send_calls, [])
        content = str(self.updated_card().card)
        for expected in ("回答者身份", "尚未交给 Codex", "无需修改答案", "原会话直接发送", "卡片回调配置"):
            self.assertIn(expected, content)

    async def test_unknown_topic_chat_type_explains_recovery_without_publishing_anchor(self):
        topic = FeishuScope("cli_test", "oc_group", ScopeKind.TOPIC, "omt_topic")
        self.binding = self.fx.store.create_channel_binding(scope=topic, project_alias="test", creator_id="ou_creator")
        self.channel.chat_types[topic.chat_id] = "unsupported"
        await self.app.handle_card_action(self.event(scope=topic))
        self.assertEqual(self.runtime.capture_calls, [self.binding.id])
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertEqual(self.channel.send_calls, [])
        content = str(self.updated_card().card)
        for expected in ("无法确认原会话类型", "尚未交给 Codex", "无需修改答案", "稍后重试", "原会话直接发送", "聊天信息读取权限"):
            self.assertIn(expected, content)

    async def test_missing_binding_explains_old_card_is_unusable_without_retargeting(self):
        card = render_question_card(BindingQuestionTarget("missing-binding"), self.request, 0)
        await self.app.handle_card_action(self.event(card=card))
        self.assertEqual(self.runtime.capture_calls, [])
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertEqual(self.channel.send_calls, [])
        content = str(self.updated_card().card)
        self.assertIn("会话已不存在", content)
        self.assertIn("/sessions", content)
        self.assertIn("直接发送问题和回答", content)

    async def test_wrong_anchor_identity_never_reaches_native(self):
        self.channel.send_results.append(sent_result("om_answer", chat_id=self.scope.chat_id, thread_id="wrong-topic"))
        await self.app.handle_card_action(self.event())
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertTrue(elements(self.updated_card().card, "form"))

    async def test_missing_operator_name_does_not_use_bot_author(self):
        self.channel.get_chat_members.return_value = []
        await self.app.handle_card_action(self.event())
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertEqual(self.channel.send_calls, [])
        self.assertIn("姓名", str(self.updated_card().card))

    async def test_catch_up_uses_answer_anchor_and_keeps_native_reply_unescaped(self):
        group = FeishuScope("cli_test", "oc_group", ScopeKind.GROUP)
        lower = MessageContextAnchor("om_lower", 1000)
        upper = MessageContextAnchor("om_answer", 9000)
        self.binding = self.fx.store.create_channel_binding(
            scope=group, project_alias="test", creator_id="ou_creator",
            message_context_mode=MentionContextMode.CATCH_UP, context_anchor=lower,
        )
        self.fx.message_history.window = MessageHistoryWindow(
            lower, upper, (), MessageHistoryStats(1, 2, 0, 0, 0, False, False),
        )
        self.runtime.submission = Submission(SubmitDisposition.STEERED, self.binding.id, "thread", "turn")
        self.queue_anchor(scope=group)
        await self.app.handle_card_action(self.event(scope=group))
        self.assertEqual(self.fx.message_history.read_calls, [(group, lower, "om_answer")])
        submit, = self.runtime.submit_calls
        self.assertEqual(submit["context_commit"].anchor, upper)
        prompt = submit["input"]
        self.assertTrue(prompt.startswith("<send_user_message_question_reply>\n"))
        fragment = prompt.split("\n", 1)[1].split("\n</send_user_message_question_reply>")[0]
        self.assertEqual(json.loads(fragment)[0]["answer"], "Use the smaller change")
        metadata = decode_trailer(prompt, "feishu_card_answer_context")[1]
        self.assertEqual(metadata["sender"]["open_id"], "ou_answerer")
        self.assertNotIn("current_message", metadata)
        self.assertNotIn("request_text", metadata)
        self.assertEqual(self.channel.fetch_inbound_calls, [])

    async def test_topic_question_and_answer_stay_in_original_topic(self):
        topic = FeishuScope("cli_test", "oc_group", ScopeKind.TOPIC, "omt_topic")
        self.binding = self.fx.store.create_channel_binding(scope=topic, project_alias="test", creator_id="ou_creator")
        self.channel.send_results.append(sent_result(
            "om_answer", chat_id=topic.chat_id, thread_id=topic.topic_id,
            root_id="om_root", parent_id="om_root",
        ))
        await self.app.handle_card_action(self.event(scope=topic))
        self.assertTrue(self.channel.send_calls[0][2].reply_in_thread)
        self.assertEqual(self.channel.send_calls[0][2].reply_target_gone, "fail")
        self.assertEqual(self.runtime.submit_calls[0]["origin"].conversation.thread_id, "omt_topic")

    async def test_display_sends_each_question_using_binding_scope(self):
        def markdown_questions(trace):
            for _, args, _ in trace:
                args[1]["card"]["config"]["width_mode"] = "default"
            first, second = (args[1]["card"]["body"]["elements"] for _, args, _ in trace)
            first[0] = {"tag": "markdown", "content": "Should we use $unselected?"}
            first[1]["elements"][:2] = [{"tag": "markdown", "content": "1. Yes\n2. No"}]
            second[0] = {"tag": "markdown", "content": "Another question?"}

        expect_presenter_trace(self, self.fx, "question_cards", expected_edits=markdown_questions)
        self.enterContext(patch("netizen_cli.cards.questions.uuid4", side_effect=(UUID(int=1), UUID(int=2))))
        self.channel.send_results.extend([
            sent_result("om_q1", chat_id=self.scope.chat_id),
            sent_result("om_q2", chat_id=self.scope.chat_id),
        ])
        await self.app.handle_questions(
            BindingQuestionTarget(self.binding.id), FakeMessage("go", message_id="om_start"),
            self.request, cwd=self.fx.project,
        )
        self.assertEqual(len(self.channel.send_calls), 2)
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertNotEqual(self.channel.send_calls[0][2].uuid, self.channel.send_calls[1][2].uuid)

    async def test_initial_questions_preview_images_concurrently_and_callbacks_never_reupload(self):
        cwd = self.fx.project / "turn"
        cwd.mkdir()
        png = b"\x89PNG\r\n\x1a\n"
        for name in ("title", "option", "next"):
            (cwd / f"{name}.png").write_bytes(png + name.encode())
        uploads = asyncio.Barrier(3)

        async def upload(source, *, kind):
            await uploads.wait()
            return "img_" + source.buffer.removeprefix(png).decode()

        self.channel.upload_media = AsyncMock(side_effect=upload)
        first = UserQuestion("![题图](title.png)", (
            "![选项](option.png)", "![远程](https://example.com/chart.png)", "![](missing.png)",
        ))
        request = QuestionRequest("images", (first, UserQuestion("![下题](next.png)")))
        self.channel.send_results.extend([
            sent_result("om_question", chat_id=self.scope.chat_id),
            sent_result("om_next", chat_id=self.scope.chat_id),
        ])
        async with asyncio.timeout(3):
            await self.app.handle_questions(
                BindingQuestionTarget(self.binding.id), FakeMessage("go", message_id="om_start"), request, cwd=cwd,
            )
        card, next_card = [sent[1] for sent in self.channel.send_calls]
        title, suggestions = elements(card.card, "markdown")
        self.assertEqual(title["content"], "![题图](img_title)")
        self.assertIn("1. ![选项](img_option)", suggestions["content"])
        self.assertIn("〔图片：[远程](https://example.com/chart.png)；预览暂不可用：不下载网络图片〕", suggestions["content"])
        self.assertIn("〔图片：missing.png；预览暂不可用", suggestions["content"])
        self.assertNotIn("![远程]", suggestions["content"])
        self.assertEqual(elements(next_card.card, "markdown")[0]["content"], "![下题](img_next)")
        self.assertEqual(callback(next_card, "提交回答")["images"], {"next.png": "img_next"})
        value = callback(card, "提交回答")
        self.assertEqual(value["images"], {"title.png": "img_title", "option.png": "img_option"})
        self.assertEqual(value["title"], first.title)
        self.assertEqual(value["options"], list(first.options))
        self.assertEqual(self.channel.upload_media.await_count, 3)

        self.channel.upload_media = AsyncMock(return_value="img_unexpected")
        await self.app.handle_card_action(self.event(card=card, text=""))
        retry = self.updated_card()
        suggestions = elements(retry.card, "markdown")[1]["content"]
        self.assertIn("1. ![选项](img_option)", suggestions)
        self.assertIn("〔图片：[远程](https://example.com/chart.png)；此卡片不显示图片〕", suggestions)
        self.assertIn("〔图片：missing.png；此卡片不显示图片〕", suggestions)
        self.queue_anchor()
        await self.app.handle_card_action(self.event(card=retry))
        self.assert_submission_summary(accepted=True)
        for result in (retry, self.channel.send_calls[-1][1], self.updated_card()):
            self.assertIn("![题图](img_title)", elements(result.card, "markdown")[0]["content"])
        submit, = self.runtime.submit_calls
        self.assertEqual(json.loads(submit["input"].splitlines()[1])[0]["question"], first.title)
        self.assertNotIn("img_title", submit["input"])
        self.channel.upload_media.assert_not_called()

    async def test_question_preview_failure_uses_placeholders_and_cancellation_stops_delivery(self):
        request = QuestionRequest("images", (UserQuestion("![图](chart.png)", ("No image",)),))
        args = (BindingQuestionTarget(self.binding.id), FakeMessage("go", message_id="om_start"), request)
        self.channel.send_results.append(sent_result("om_question", chat_id=self.scope.chat_id))
        with (
            patch("netizen_cli.channel.presentation.prepare_result_images", side_effect=RuntimeError("failed")) as prepare,
            self.assertLogs("netizen_cli.channel_app", level="ERROR") as logs,
        ):
            await self.app.handle_questions(*args)
        prepare.assert_awaited_once()
        self.assertEqual(len(logs.records), 1)
        card = self.channel.send_calls[0][1]
        self.assertEqual(elements(card.card, "markdown")[0]["content"], "〔图片：图；预览暂不可用〕")
        with (
            patch("netizen_cli.channel.presentation.prepare_result_images", side_effect=asyncio.CancelledError),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.app.handle_questions(*args)
        self.assertEqual(len(self.channel.send_calls), 1)

    async def test_mentions_use_captured_owner_per_new_card_and_independent_global_switch(self):
        from netizen_cli.bindings import BindingTaskFeedback
        self.binding = self.fx.store.create_channel_binding(
            scope=self.scope, project_alias="test", creator_id="ou_creator",
            task_feedback=BindingTaskFeedback(progress_card_enabled=False, completion_mention_enabled=False),
        )
        for enabled, owner, expected in (
            (False, "ou_owner", None), (True, "ou_owner", "ou_owner"),
            (True, "feishu_non_user:ou_owner", None),
            (True, "", None), (True, "scheduled:plan", None), (True, "all", None),
        ):
            with self.subTest(enabled=enabled, owner=owner):
                self.fx.management._question_notification_config = QuestionNotificationConfigService(
                    QuestionNotificationSettings(mention_initiator=enabled),
                )
                self.channel.send_calls.clear()
                self.channel.send_results.extend([
                    sent_result("om_q1", chat_id=self.scope.chat_id),
                    sent_result("om_q2", chat_id=self.scope.chat_id),
                ])
                await self.app.handle_questions(
                    BindingQuestionTarget(self.binding.id),
                    FakeMessage("go", message_id="om_start", sender_id="ou_not_owner"),
                    self.request, owner, self.fx.project,
                )
                self.assertEqual(len(self.channel.send_calls), 2)
                for _, card, _ in self.channel.send_calls:
                    mentions = [item["content"] for item in elements(card.card, "markdown") if "<at " in item["content"]]
                    self.assertEqual(mentions, [f"<at id={expected}></at>"] if expected else [])

    async def test_goal_question_uses_original_prompt_independently_of_management_card(self):
        self.channel.send_results.append(sent_result("om_q", chat_id=self.scope.chat_id))
        origin = FakeMessage("/goal finish", message_id="om_goal_input")
        await self.app.handle_questions(BindingQuestionTarget(self.binding.id), origin,
            QuestionRequest("question", (UserQuestion("Which one?"),)), cwd=self.fx.project)
        self.assertEqual(self.channel.send_calls[0][2].reply_to, "om_goal_input")
        self.assertEqual(self.channel.updates, [])

    async def test_sdk_redelivery_is_deduplicated_and_rejected_card_can_retry(self):
        event = self.event()
        self.runtime.capture_error = SteerRace("稍后重试")
        pipeline = SafetyPipeline(
            loop=asyncio.get_running_loop(), on_message=lambda _: None,
            policy=PolicyConfig(group_policy="open", require_mention=False),
            batch_config=TextBatchConfig(delay_ms=0, long_delay_ms=0),
            queue_config=ChatQueueConfig(enabled=False, merge_while_busy=False),
        )
        try:
            done = asyncio.Event()
            async def dispatch(event):
                await self.app.handle_card_action(event)
                done.set()
            def identity(event):
                return f"card:om_question:ou_answerer:{_card_action_identity(event.action)}"
            await pipeline.push_action(identity(event), self.scope.chat_id, lambda: dispatch(event))
            await asyncio.wait_for(done.wait(), 1)
            await pipeline.push_action(identity(event), self.scope.chat_id, lambda: dispatch(event))
            await asyncio.sleep(0.01)
            self.assertEqual(len(self.runtime.capture_calls), 1)
            retry = self.event(card=self.updated_card())
            self.assertNotEqual(identity(event), identity(retry))
            self.runtime.capture_error = None
            self.queue_anchor()
            done.clear()
            await pipeline.push_action(identity(retry), self.scope.chat_id, lambda: dispatch(retry))
            await asyncio.wait_for(done.wait(), 1)
            self.assertEqual(len(self.runtime.submit_calls), 1)
            update_count = len(self.channel.updates)
            await pipeline.push_action(identity(retry), self.scope.chat_id, lambda: dispatch(retry))
            await asyncio.sleep(0.01)
            self.assertEqual(len(self.runtime.submit_calls), 1)
            self.assertEqual(len(self.channel.updates), update_count)
        finally:
            await pipeline.dispose()

    async def test_native_failure_does_not_refresh_nonce_or_resubmit_on_redelivery(self):
        self.queue_anchor()
        event = self.event()
        self.runtime.submit = AsyncMock(side_effect=TurnStartFailed("结果未确认，请重启服务。"))
        pipeline = SafetyPipeline(
            loop=asyncio.get_running_loop(), on_message=lambda _: None,
            policy=PolicyConfig(group_policy="open", require_mention=False),
            batch_config=TextBatchConfig(delay_ms=0, long_delay_ms=0),
            queue_config=ChatQueueConfig(enabled=False, merge_while_busy=False),
        )
        try:
            done = asyncio.Event()
            async def dispatch():
                try:
                    await self.app.handle_card_action(event)
                finally:
                    done.set()
            identity = f"card:om_question:ou_answerer:{_card_action_identity(event.action)}"
            await pipeline.push_action(identity, self.scope.chat_id, dispatch)
            await asyncio.wait_for(done.wait(), 1)
            await pipeline.push_action(identity, self.scope.chat_id, dispatch)
            await asyncio.sleep(0.01)
            self.runtime.submit.assert_awaited_once()
            self.assert_submission_summary(accepted=False)
            self.assertEqual(self.channel.replies[-1], ("om_answer", "结果未确认，请重启服务。"))
        finally:
            await pipeline.dispose()
