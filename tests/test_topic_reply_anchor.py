from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from typing import Any

from lark_oapi.api.im.v1.model.get_message_request import GetMessageRequest
from lark_oapi.api.im.v1.model.list_message_request import ListMessageRequest

from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.topic_reply_anchor import (
    FeishuTopicReplyAnchorResolver,
    MessageHistoryContractError,
    MessageHistoryUnavailable,
)


class _MetadataMessage:
    def __init__(
        self,
        message_id: str,
        create_time: int | str,
        *,
        chat_id: str = "oc_group",
        thread_id: str | None = None,
        msg_type: str | None = "text",
        deleted: bool | None = False,
        sender_type: str | None = "user",
        sender_id: str | None = "ou_alice",
        sender_name: str | None = "Alice",
        sender_id_type: str | None = "open_id",
    ) -> None:
        self.message_id = message_id
        self.create_time = create_time
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.msg_type = msg_type
        self.deleted = deleted
        self.sender = SimpleNamespace(
            sender_type=sender_type,
            id=sender_id,
            sender_name=sender_name,
            id_type=sender_id_type,
        )

    @property
    def body(self) -> object:
        raise AssertionError("history reader must not inspect message bodies")

    @property
    def message_position(self) -> object:
        raise AssertionError("history reader must not depend on position")

    @property
    def thread_message_position(self) -> object:
        raise AssertionError("history reader must not depend on thread position")


class _Response:
    def __init__(
        self,
        *,
        items: list[Any] | None = None,
        has_more: bool | None = None,
        page_token: str | None = None,
        successful: bool = True,
        data_present: bool = True,
    ) -> None:
        self._successful = successful
        self.data = (
            SimpleNamespace(
                items=items,
                has_more=has_more,
                page_token=page_token,
            )
            if data_present
            else None
        )

    def success(self) -> bool:
        return self._successful


class _FakeMessageApi:
    def __init__(
        self,
        exact: dict[str, Any],
        pages: list[Any] | None = None,
        *,
        get_delay: float = 0.0,
        page_delay: float = 0.0,
    ) -> None:
        self.exact = exact
        self.pages = list(pages or [])
        self.get_delay = get_delay
        self.page_delay = page_delay
        self.get_requests: list[GetMessageRequest] = []
        self.list_requests: list[ListMessageRequest] = []

    async def aget(self, request: GetMessageRequest) -> _Response:
        self.get_requests.append(request)
        if self.get_delay:
            await asyncio.sleep(self.get_delay)
        result = self.exact[request.message_id]
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, _Response):
            return result
        return _Response(items=[result])

    async def alist(self, request: ListMessageRequest) -> _Response:
        self.list_requests.append(request)
        if self.page_delay:
            await asyncio.sleep(self.page_delay)
        if not self.pages:
            raise AssertionError("unexpected list request")
        result = self.pages.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def _client(api: _FakeMessageApi) -> Any:
    return SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=api)),
    )


class FeishuTopicReplyAnchorResolverTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.topic = FeishuScope(
            "cli_test",
            "oc_group",
            ScopeKind.TOPIC,
            "omt_topic",
        )

    async def test_constructor_cannot_expand_safety_budgets(self) -> None:
        api = _FakeMessageApi({})
        for kwargs in (
            {"get_timeout_seconds": 10.1},
            {"page_timeout_seconds": 10.1},
            {"total_timeout_seconds": 60.1},
            {"page_size": 51},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                FeishuTopicReplyAnchorResolver(_client(api), **kwargs)

    async def test_topic_reply_anchor_reads_one_page_and_verifies_exact_message(self) -> None:
        selected = _MetadataMessage(
            "om_reply", 2_000, thread_id=self.topic.topic_id,
            sender_type="bot", sender_name=None,
        )
        api = _FakeMessageApi(
            {"om_reply": selected},
            [_Response(items=[selected], has_more=True, page_token="unused-next-page")],
        )

        anchor = await FeishuTopicReplyAnchorResolver(_client(api)).resolve_topic_reply_anchor(
            self.topic,
        )

        self.assertEqual(anchor, "om_reply")
        self.assertEqual(len(api.list_requests), 1)
        request = api.list_requests[0]
        self.assertIsInstance(request, ListMessageRequest)
        self.assertEqual(request.container_id_type, "thread")
        self.assertEqual(request.container_id, self.topic.topic_id)
        self.assertEqual(request.sort_type, "ByCreateTimeDesc")
        self.assertEqual(request.page_size, 50)
        self.assertIsNone(request.start_time)
        self.assertIsNone(request.end_time)
        self.assertIsNone(request.page_token)
        self.assertEqual([request.message_id for request in api.get_requests], ["om_reply"])
        request = api.get_requests[0]
        self.assertIsInstance(request, GetMessageRequest)
        self.assertEqual(request.user_id_type, "open_id")
        self.assertTrue(request.with_sender_name)

    async def test_topic_reply_anchor_skips_deleted_list_items_and_rejects_deleted_exact(self):
        deleted = _MetadataMessage(
            "om_deleted", 3_000, thread_id=self.topic.topic_id, deleted=True,
        )
        valid = _MetadataMessage("om_reply", 2_000, thread_id=self.topic.topic_id)
        for case in ("skip", "all_deleted", "deleted_during_get"):
            with self.subTest(case=case):
                exact = _MetadataMessage(
                    "om_reply", 2_000, thread_id=self.topic.topic_id,
                    deleted=case == "deleted_during_get",
                )
                items = [deleted] if case == "all_deleted" else [deleted, valid]
                api = _FakeMessageApi(
                    {"om_reply": exact},
                    [_Response(items=items, has_more=True, page_token="unused-next-page")],
                )
                reader = FeishuTopicReplyAnchorResolver(_client(api))
                if case == "skip":
                    self.assertEqual(
                        await reader.resolve_topic_reply_anchor(self.topic),
                        "om_reply",
                    )
                else:
                    with self.assertRaises(MessageHistoryUnavailable):
                        await reader.resolve_topic_reply_anchor(self.topic)
                self.assertEqual(len(api.list_requests), 1)
                self.assertEqual(
                    [request.message_id for request in api.get_requests],
                    [] if case == "all_deleted" else ["om_reply"],
                )

    async def test_topic_reply_anchor_requires_exact_chat_and_topic_in_list_and_get(self):
        for source in ("list", "get"):
            for wrong_scope in ({"chat_id": "oc_other"}, {"thread_id": "omt_other"}):
                with self.subTest(source=source, wrong_scope=wrong_scope):
                    listed = _MetadataMessage("om_reply", 2_000, thread_id=self.topic.topic_id)
                    exact = _MetadataMessage("om_reply", 2_000, thread_id=self.topic.topic_id)
                    invalid = listed if source == "list" else exact
                    for key, value in wrong_scope.items():
                        setattr(invalid, key, value)
                    api = _FakeMessageApi(
                        {"om_reply": exact}, [_Response(items=[listed], has_more=False)],
                    )
                    with self.assertRaises(MessageHistoryUnavailable):
                        await FeishuTopicReplyAnchorResolver(_client(api)).resolve_topic_reply_anchor(
                            self.topic,
                        )
                    self.assertEqual(len(api.get_requests), int(source == "get"))
                    self.assertEqual(len(api.list_requests), 1)

    async def test_topic_reply_anchor_rejects_corrupt_shapes_and_exact_identity(self):
        for case in (
            "missing_items", "bad_items", "missing_id", "bad_time",
            "wrong_exact_id", "conflicting_exact_time",
        ):
            with self.subTest(case=case):
                listed = _MetadataMessage("om_reply", 2_000, thread_id=self.topic.topic_id)
                exact = _MetadataMessage("om_reply", 2_000, thread_id=self.topic.topic_id)
                items = [listed]
                if case == "missing_items":
                    items = None
                elif case == "bad_items":
                    items = {"message_id": "om_reply"}
                elif case == "missing_id":
                    listed.message_id = ""
                elif case == "bad_time":
                    listed.create_time = True
                elif case == "wrong_exact_id":
                    exact.message_id = "om_other"
                elif case == "conflicting_exact_time":
                    exact.create_time = 2_001
                api = _FakeMessageApi(
                    {"om_reply": exact}, [_Response(items=items, has_more=False)],
                )
                with self.assertRaises(MessageHistoryContractError):
                    await FeishuTopicReplyAnchorResolver(_client(api)).resolve_topic_reply_anchor(
                        self.topic,
                    )
                self.assertEqual(len(api.list_requests), 1)
                self.assertEqual(
                    len(api.get_requests),
                    int(case in {"wrong_exact_id", "conflicting_exact_time"}),
                )

    async def test_non_topic_never_calls_openapi(self) -> None:
        api = _FakeMessageApi({})
        for kind in (ScopeKind.DIRECT, ScopeKind.GROUP):
            with self.assertRaises(ValueError):
                await FeishuTopicReplyAnchorResolver(_client(api)).resolve_topic_reply_anchor(
                    FeishuScope("cli_test", "oc_group", kind)
                )
        self.assertEqual(api.get_requests, [])
        self.assertEqual(api.list_requests, [])

    async def test_sdk_failure_and_timeouts_are_safe_errors(self) -> None:
        item = _MetadataMessage("om_reply", 2_000, thread_id=self.topic.topic_id)
        for kwargs, delays, result, reason in (
            ({}, {}, _Response(items=[], successful=False), "读取群聊上下文消息失败"),
            ({"get_timeout_seconds": 0.001}, {"get_delay": 0.02}, item, "读取群聊上下文消息超时"),
            ({"page_timeout_seconds": 0.001}, {"page_delay": 0.02}, item, "读取群聊历史分页超时"),
            ({"total_timeout_seconds": 0.001}, {"get_delay": 0.02}, item, "读取话题回复锚点超时"),
        ):
            api = _FakeMessageApi({"om_reply": result}, [_Response(items=[item])], **delays)
            with self.subTest(reason=reason), self.assertRaisesRegex(MessageHistoryUnavailable, reason):
                await FeishuTopicReplyAnchorResolver(_client(api), **kwargs).resolve_topic_reply_anchor(self.topic)
