from __future__ import annotations

import unittest

from openai_codex.client import CodexClient, CodexConfig
from openai_codex.errors import InvalidParamsError, InvalidRequestError, InternalRpcError, TransportClosedError
from openai_codex.generated.v2_all import (
    FileIdThreadItem, ImageGenerationThreadItem, ModelProviderError,
    ModelProviderMismatchModelProviderError, ModelProviderNotConfiguredModelProviderError,
    ModelProviderPolicyConflictModelProviderError, ResultThreadItem,
    ThreadItem, ThreadSectionChangedNotification,
)

from netizen_cli.runtime.codex.native_values import _input_too_large_rejection, _model_provider_rejection
from netizen_cli.runtime.codex.runtime import InputTooLarge, ModelProviderRejected

from netizen_cli.turn_activity import (
    TurnActivityNotificationProjection,
    project_turn_activity_notification,
)


class CodexSectionRoutingTest(unittest.TestCase):
    def test_section_does_not_complete_or_consume_a_turn_or_goal(self) -> None:
        # Section metadata has Thread identity but no execution identity.
        for goal_owned, section_id in ((False, None), (False, "section-one"),
                                       (True, None), (True, "section-one")):
            with self.subTest(goal_owned=goal_owned, section_id=section_id):
                client = CodexClient(CodexConfig())
                router = client._router
                with router.pending_turn("thread-one") as cursors:
                    subscription = router.prepare_turn(
                        "turn-active", "thread-one", cursors, for_handle=True,
                    )
                self.assertIsNotNone(subscription)
                self.addCleanup(subscription.close)
                goal = router.register_goal("thread-one") if goal_owned else None
                started = client._coerce_notification("turn/started", {
                    "threadId": "thread-one",
                    "turn": {"id": "turn-active", "status": "inProgress", "items": []},
                })
                router.route_notification(started)
                before = subscription._state.next_event
                goal_count = goal._notifications.qsize() if goal is not None else None

                notification = client._coerce_notification("thread/section/changed", {
                    "threadId": "thread-one",
                    "sectionId": section_id,
                })
                self.assertIsInstance(notification.payload, ThreadSectionChangedNotification)
                router.route_notification(notification)
                self.assertIs(router.next_global_notification(), notification)
                self.assertEqual(subscription._state.next_event, before)
                self.assertFalse(subscription._state.completed)
                if goal is not None:
                    self.assertEqual(goal.current_turn(), "turn-active")
                    self.assertEqual(goal._notifications.qsize(), goal_count)
                    self.assertFalse(goal.is_finished())
                self.assertEqual(
                    project_turn_activity_notification(
                        notification, expected_thread_id="thread-one", expected_turn_id="turn-active",
                    ),
                    TurnActivityNotificationProjection(),
                )

                completed = client._coerce_notification("turn/completed", {
                    "threadId": "thread-one",
                    "turn": {"id": "turn-active", "status": "completed", "items": []},
                })
                router.route_notification(completed)
                if goal is None:
                    self.assertTrue(subscription._state.completed)
                    self.assertIs(subscription.next(), started)
                    self.assertIs(subscription.next(), completed)
                    with self.assertRaises(TransportClosedError):
                        subscription.next()
                else:
                    self.assertEqual(subscription._state.next_event, before)
                    self.assertEqual(goal._notifications.qsize(), goal_count + 1)


class ModelProviderContractTest(unittest.TestCase):
    def test_generated_provider_variants_classify_with_specific_explanations(self) -> None:
        variants = (
            (ModelProviderMismatchModelProviderError(type="modelProviderMismatch",
                model_provider="saved", current_model_provider="current"),
                ("saved", "current", "切回")),
            (ModelProviderNotConfiguredModelProviderError(type="modelProviderNotConfigured",
                model_provider="missing"), ("missing", "不存在", "恢复")),
            (ModelProviderPolicyConflictModelProviderError(type="modelProviderPolicyConflict",
                model_provider="saved", required_model_provider="required"),
                ("Codex 组织策略要求模型提供方 required，与 saved 不符", "请调整 Codex 配置后重试")),
            (ModelProviderPolicyConflictModelProviderError(type="modelProviderPolicyConflict",
                model_provider="saved", required_model_provider="saved"),
                ("Codex 组织策略已变更模型提供方 saved 的定义或路由", "请调整 Codex 配置后重试")),
        )
        for variant, expected in variants:
            with self.subTest(variant=variant):
                data = ModelProviderError(variant).model_dump(mode="json", by_alias=True)
                rejection = _model_provider_rejection(InvalidRequestError(
                    -32600, "opaque native message", data=data,
                ))
                self.assertIsInstance(rejection, ModelProviderRejected)
                for text in (*expected, "未发送给模型", "其他会话不受影响"):
                    self.assertIn(text, str(rejection))

    def test_only_structured_invalid_request_proves_rejection(self) -> None:
        valid = {"type": "modelProviderNotConfigured", "modelProvider": "missing"}
        for error in (
            InvalidRequestError(-32601, "provider rejected", data=valid),
            InternalRpcError(-32600, "provider rejected", data=valid),
            RuntimeError("modelProviderNotConfigured"),
            *(InvalidRequestError(-32600, "provider rejected", data=data) for data in (
                None, [], "modelProviderMismatch", {},
                {"type": "modelProviderMismatch", "modelProvider": "saved"},
                {"type": "unknown", "modelProvider": "saved"},
                {"type": "modelProviderNotConfigured", "modelProvider": 12},
            )),
        ):
            with self.subTest(error=error):
                self.assertIsNone(_model_provider_rejection(error))

    def test_provider_ids_are_bounded_without_control_characters(self) -> None:
        rejection = _model_provider_rejection(InvalidRequestError(-32600, "unused", data={
            "type": "modelProviderMismatch", "modelProvider": "\n\x00\u202e" + "x" * 100,
            "currentModelProvider": "\r\t",
        }))
        text = str(rejection)
        self.assertIn("x" * 79 + "…", text)
        self.assertNotIn("x" * 80, text)
        self.assertIn("（未命名）", text)
        self.assertTrue(all(character.isprintable() for character in text))


class InputTooLargeContractTest(unittest.TestCase):
    def test_native_counts_are_preserved_and_formatted(self) -> None:
        for actual, limit in ((12345, 6789), (1, 0)):
            with self.subTest(actual=actual, limit=limit):
                rejection = _input_too_large_rejection(InvalidParamsError(-32602, "opaque", data={
                    "input_error_code": "input_too_large", "actual_chars": actual, "max_chars": limit,
                }))
                self.assertIsInstance(rejection, InputTooLarge)
                self.assertEqual((rejection.actual_chars, rejection.max_chars), (actual, limit))
                self.assertIn(f"{actual:,}", str(rejection))
                self.assertIn(f"{limit:,}", str(rejection))

    def test_only_direct_structured_invalid_params_proves_oversize(self) -> None:
        valid = {"input_error_code": "input_too_large", "actual_chars": 32, "max_chars": 16}
        wrapped = RuntimeError("input_too_large")
        wrapped.__cause__ = InvalidParamsError(-32602, "opaque", data=valid)
        for error in (
            wrapped, RuntimeError("input_too_large"),
            InvalidRequestError(-32602, "input_too_large", data=valid),
            InvalidParamsError(-32600, "input_too_large", data=valid),
            InvalidParamsError(-32602, "input_too_large"),
            *(InvalidParamsError(-32602, "input_too_large", data=data) for data in (
                [], "input_too_large", {}, {**valid, "input_error_code": "other"},
                *({k: v for k, v in valid.items() if k != missing} for missing in valid),
                *({**valid, field: bad} for field in ("actual_chars", "max_chars")
                  for bad in (True, False, "4", -1, 1.0)),
            )),
        ):
            with self.subTest(error=type(error).__name__, data=getattr(error, "data", None)):
                self.assertIsNone(_input_too_large_rejection(error))


class ImageGenerationContractTest(unittest.TestCase):
    def test_inline_alias_and_attachment_discriminator(self) -> None:
        self.assertIs(ImageGenerationThreadItem, ResultThreadItem)
        for fields, expected in (
            ({"result": "inline"}, ResultThreadItem),
            ({"fileId": "file-private"}, FileIdThreadItem),
            ({"fileId": "file-private", "result": "inline"}, FileIdThreadItem),
        ):
            with self.subTest(fields=fields):
                item = ThreadItem.model_validate({"type": "imageGeneration", "id": "image",
                    "status": "completed", "savedPath": "/tmp/probe.png", **fields}).root
                self.assertIs(type(item), expected)
                self.assertEqual(item.saved_path.root, "/tmp/probe.png")


if __name__ == "__main__":
    unittest.main()
