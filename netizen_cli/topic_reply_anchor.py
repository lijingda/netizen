"""Find and verify a real Feishu message to reply to in an existing topic."""
from __future__ import annotations

import asyncio
from typing import Any, Protocol

from lark_oapi.api.im.v1.model.get_message_request import GetMessageRequest
from lark_oapi.api.im.v1.model.list_message_request import ListMessageRequest

from .domain import FeishuScope, ScopeKind


_GET_TIMEOUT_SECONDS = 10.0
_PAGE_TIMEOUT_SECONDS = 10.0
_TOTAL_TIMEOUT_SECONDS = 60.0
_PAGE_SIZE = 50
_SORT_DESCENDING = "ByCreateTimeDesc"


class MessageHistoryError(RuntimeError):
    """A history failure with a message that is safe to show to the user."""


class MessageHistoryUnavailable(MessageHistoryError):
    """No verified topic reply target was available within the bounded attempt."""


class MessageHistoryContractError(MessageHistoryError):
    """The pinned SDK or platform response violated the expected public shape."""


class TopicReplyAnchorResolver(Protocol):
    async def resolve_topic_reply_anchor(
        self, scope: FeishuScope,
    ) -> str: ...


class FeishuTopicReplyAnchorResolver:
    """Verify a topic reply target with one list page and an exact read."""

    def __init__(
        self,
        client: Any,
        *,
        get_timeout_seconds: float = _GET_TIMEOUT_SECONDS,
        page_timeout_seconds: float = _PAGE_TIMEOUT_SECONDS,
        total_timeout_seconds: float = _TOTAL_TIMEOUT_SECONDS,
        page_size: int = _PAGE_SIZE,
    ) -> None:
        if client is None:
            raise ValueError("message history client is required")
        if min(
            get_timeout_seconds,
            page_timeout_seconds,
            total_timeout_seconds,
        ) <= 0:
            raise ValueError("message history timeouts must be positive")
        if (
            get_timeout_seconds > _GET_TIMEOUT_SECONDS
            or page_timeout_seconds > _PAGE_TIMEOUT_SECONDS
            or total_timeout_seconds > _TOTAL_TIMEOUT_SECONDS
        ):
            raise ValueError("message history timeouts exceed the safe maximum")
        if not 0 < page_size <= _PAGE_SIZE:
            raise ValueError("invalid topic message page size")

        self._client = client
        self._get_timeout_seconds = get_timeout_seconds
        self._page_timeout_seconds = page_timeout_seconds
        self._total_timeout_seconds = total_timeout_seconds
        self._page_size = page_size

    async def resolve_topic_reply_anchor(
        self, scope: FeishuScope,
    ) -> str:
        """Find one verified reply target inside an already identified topic.

        This reads a single metadata page, not a guessed source history or a
        new-topic recovery search. Any verified message in the exact topic is
        a valid reply anchor; the later send must confirm that same topic.
        """
        if scope.kind is not ScopeKind.TOPIC:
            raise ValueError("a topic Scope is required")
        request = (ListMessageRequest.builder()
                   .container_id_type("thread").container_id(scope.topic_id)
                   .sort_type(_SORT_DESCENDING).page_size(self._page_size)
                   .with_sender_name(True).build())
        try:
            async with asyncio.timeout(self._total_timeout_seconds):
                response = await self._list_page(request)
                items = getattr(getattr(response, "data", None), "items", None)
                if not isinstance(items, (list, tuple)):
                    raise MessageHistoryContractError("飞书话题消息列表缺少有效消息。")
                for item in items[:self._page_size]:
                    if getattr(item, "deleted", None) is True:
                        continue
                    message_id = _required_item_string(item, "message_id")
                    listed_time = _verified_create_time(scope, item, expected_id=message_id)
                    exact = await self._get_exact_item(message_id)
                    if getattr(exact, "deleted", None) is True:
                        raise MessageHistoryUnavailable("话题回复锚点已删除，本次未执行。")
                    exact_time = _verified_create_time(scope, exact, expected_id=message_id)
                    if exact_time != listed_time:
                        raise MessageHistoryContractError(
                            "飞书群聊历史端点元数据发生冲突，本条消息未执行。"
                        )
                    return message_id
        except TimeoutError as error:
            raise MessageHistoryUnavailable("读取话题回复锚点超时，本次未执行。") from error
        raise MessageHistoryUnavailable("找不到可验证的话题回复锚点，本次未执行。")

    async def _get_exact_item(self, message_id: str) -> Any:
        request = (
            GetMessageRequest.builder()
            .message_id(message_id)
            .user_id_type("open_id")
            .with_sender_name(True)
            .build()
        )
        try:
            async with asyncio.timeout(self._get_timeout_seconds):
                response = await self._client.im.v1.message.aget(request)
        except TimeoutError as exc:
            raise MessageHistoryUnavailable(
                "读取群聊上下文消息超时，本条消息未执行；请重试。"
            ) from exc
        except Exception as exc:
            raise MessageHistoryUnavailable(
                "无法读取群聊上下文消息，本条消息未执行；请重试。"
            ) from exc

        _require_success(response, operation="读取群聊上下文消息")
        data = getattr(response, "data", None)
        items = getattr(data, "items", None)
        if not isinstance(items, (list, tuple)) or len(items) != 1:
            raise MessageHistoryContractError(
                "飞书没有返回唯一的群聊上下文消息，本条消息未执行。"
            )
        return items[0]

    async def _list_page(self, request: ListMessageRequest) -> Any:
        try:
            async with asyncio.timeout(self._page_timeout_seconds):
                response = await self._client.im.v1.message.alist(request)
        except TimeoutError as exc:
            raise MessageHistoryUnavailable(
                "读取群聊历史分页超时，本条消息未执行；请重试。"
            ) from exc
        except Exception as exc:
            raise MessageHistoryUnavailable(
                "无法读取群聊历史分页，本条消息未执行；请重试。"
            ) from exc
        _require_success(response, operation="读取群聊历史分页")
        if getattr(response, "data", None) is None:
            raise MessageHistoryContractError(
                "飞书没有返回群聊历史分页数据，本条消息未执行。"
            )
        return response


def _require_success(response: Any, *, operation: str) -> None:
    success = getattr(response, "success", None)
    try:
        succeeded = success() if callable(success) else None
    except Exception as exc:
        raise MessageHistoryContractError(
            f"{operation}的飞书响应无法确认，本条消息未执行。"
        ) from exc
    if succeeded is not True:
        raise MessageHistoryUnavailable(
            f"{operation}失败，本条消息未执行；请重试。"
        )


def _verified_create_time(
    scope: FeishuScope,
    item: Any,
    *,
    expected_id: str,
) -> int:
    message_id = _required_item_string(item, "message_id")
    if message_id != expected_id:
        raise MessageHistoryContractError(
            "飞书返回了错误的群聊上下文消息，本条消息未执行。"
        )
    chat_id = _required_item_string(item, "chat_id")
    if chat_id != scope.chat_id:
        raise MessageHistoryUnavailable(
            "群聊上下文消息不属于当前会话，本条消息未执行。"
        )
    thread_id = _optional_string(getattr(item, "thread_id", None))
    if thread_id != scope.topic_id:
        raise MessageHistoryUnavailable(
            "群聊上下文消息不属于当前话题，本条消息未执行。"
        )
    return _positive_timestamp(getattr(item, "create_time", None))


def _positive_timestamp(value: Any) -> int:
    if isinstance(value, bool):
        raise MessageHistoryContractError(
            "飞书群聊历史缺少有效时间，本条消息未执行。"
        )
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.isdigit():
        result = int(value)
    else:
        raise MessageHistoryContractError(
            "飞书群聊历史缺少有效时间，本条消息未执行。"
        )
    if result <= 0:
        raise MessageHistoryContractError(
            "飞书群聊历史缺少有效时间，本条消息未执行。"
        )
    return result


def _required_item_string(item: Any, field: str) -> str:
    value = _optional_string(getattr(item, field, None))
    if value is None:
        raise MessageHistoryContractError(
            "飞书群聊历史缺少必要标识，本条消息未执行。"
        )
    return value


def _optional_string(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None
