"""Project a single explicit Feishu quote as inert background."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Literal

from .card_content import PreparedCardContent
from .image_inputs import ImagePromptReferences, localize_image_markers
from .message_content import (
    SUPPORTED_MESSAGE_TYPES,
    HistoricalMessageContractError,
    HistoricalMessageError,  # noqa: F401 - re-exported for input preparation and quotes
    HistoricalMessageUnavailable as HistoricalMessageUnavailable,
    UnsupportedHistoricalMessage,
    normalized_content_type,
    project_message_content,
)
from .prompt_projection import (
    project_identity,
    prompt_sender,
)


_DEFAULT_TEXT_LIMIT = 16_000
_DEFAULT_METADATA_ITEM_LIMIT = 64

_UNSUPPORTED_TYPES = frozenset({"system", "unknown"})


@dataclass(frozen=True, slots=True)
class HistoricalMessageProjection:
    """One inert normalized historical message ready for an envelope."""

    source: Literal["quoted_message"]
    message_id: str | None
    conversation: Mapping[str, Any]
    reply: Mapping[str, Any] | None
    message_type: str
    sender: Mapping[str, Any]
    mentions: tuple[Mapping[str, Any], ...]
    mentions_truncated: bool
    created_at: int | None
    content_fidelity: str
    content_read: bool
    text: str
    content_metadata: Mapping[str, Any]
    resources: tuple[Mapping[str, Any], ...]
    resources_truncated: bool
    truncated: bool

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "conversation",
            MappingProxyType(dict(self.conversation)),
        )
        if self.reply is not None:
            object.__setattr__(self, "reply", MappingProxyType(dict(self.reply)))
        object.__setattr__(self, "sender", MappingProxyType(dict(self.sender)))
        object.__setattr__(
            self,
            "mentions",
            tuple(MappingProxyType(dict(item)) for item in self.mentions),
        )
        object.__setattr__(
            self,
            "content_metadata",
            MappingProxyType(dict(self.content_metadata)),
        )
        object.__setattr__(
            self,
            "resources",
            tuple(MappingProxyType(dict(item)) for item in self.resources),
        )


def project_quoted_message(
    message: Any,
    *,
    prepared_card: PreparedCardContent | None = None,
    preferred_locale: str | None = None,
    read_image_keys: Iterable[str] | None = None,
    text_limit: int = _DEFAULT_TEXT_LIMIT,
) -> HistoricalMessageProjection:
    """Project a user-selected quote through the shared historical matrix."""
    if text_limit <= 0:
        raise ValueError("historical text_limit must be positive")
    message_type = normalized_historical_message_type(message)
    if message_type in _UNSUPPORTED_TYPES or message_type not in SUPPORTED_MESSAGE_TYPES:
        raise UnsupportedHistoricalMessage(
            f"暂不支持这种历史消息类型（{message_type or 'unknown'}），"
            "本条消息未执行。"
        )

    ordered_read_image_keys = tuple(dict.fromkeys(read_image_keys or ()))
    content = project_message_content(
        message,
        message_type=message_type,
        prepared_card=prepared_card,
        preferred_locale=preferred_locale,
        read_image_keys=ordered_read_image_keys,
    )
    text, length_truncated = _truncate(content["text"], text_limit)
    mention_metadata = _mention_metadata(message)
    mentions, mentions_truncated = _truncate_items(
        mention_metadata,
        _DEFAULT_METADATA_ITEM_LIMIT,
    )
    mention_mapping_incomplete = any(
        _nonempty_string(mention.get("key")) is None
        or _nonempty_string(mention.get("name")) is None
        for mention in mentions
    )
    resources, resources_truncated = _truncate_items(
        content["resources"],
        _DEFAULT_METADATA_ITEM_LIMIT,
    )

    return HistoricalMessageProjection(
        source="quoted_message",
        message_id=_nonempty_string(getattr(message, "id", None)),
        conversation=_conversation_metadata(message),
        reply=_reply_metadata(message),
        message_type=message_type,
        sender=project_identity(getattr(message, "sender", None)),
        mentions=tuple(mentions),
        mentions_truncated=mentions_truncated,
        created_at=_positive_timestamp(getattr(message, "create_time", None)),
        content_fidelity=content["content_fidelity"],
        content_read=content["content_read"],
        text=text,
        content_metadata=content["content_metadata"],
        resources=tuple(resources),
        resources_truncated=resources_truncated,
        truncated=bool(
            content["truncated"]
            or length_truncated
            or mentions_truncated
            or mention_mapping_incomplete
            or resources_truncated
        ),
    )


def normalized_historical_message_type(message: Any) -> str:
    return normalized_content_type(message)


def historical_message_deleted(message: Any) -> bool:
    raw = _raw_message_dict(getattr(message, "raw", None))
    for name in ("deleted", "is_deleted"):
        value = raw.get(name)
        if value is True or value == 1:
            return True
        if isinstance(value, str) and value.lower() == "true":
            return True
    return False


def _conversation_metadata(message: Any) -> dict[str, Any]:
    conversation = getattr(message, "conversation", None)
    return {
        "chat_id": _nonempty_string(getattr(conversation, "chat_id", None)),
        "chat_type": _nonempty_string(getattr(conversation, "chat_type", None)),
        "thread_id": _nonempty_string(getattr(conversation, "thread_id", None)),
    }


def _mention_metadata(message: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for mention in getattr(message, "mentions", None) or ():
        item: dict[str, Any] = {"is_bot": bool(getattr(mention, "is_bot", False))}
        for name in (
            "key",
            "name",
            "open_id",
            "union_id",
            "user_id",
            "tenant_key",
        ):
            value = _nonempty_string(getattr(mention, name, None))
            if value is not None:
                item[name] = value
        result.append(item)
    return result


def _reply_metadata(message: Any) -> dict[str, Any] | None:
    reply = getattr(message, "reply", None)
    if reply is None:
        return None
    result: dict[str, Any] = {}
    for source, target in (("message_id", "message_id"), ("sender_id", "sender_id")):
        value = _nonempty_string(getattr(reply, source, None))
        if value is not None:
            result[target] = value
    return result or None


def project_background(
    *,
    quoted: HistoricalMessageProjection,
    image_prompt_refs: ImagePromptReferences | None = None,
) -> dict[str, Any]:
    """Keep the v3 message and participant references for the single quote."""

    return {
        "participants": {"p1": prompt_sender(quoted.sender)},
        "quoted_message": _historical_prompt_object(
            quoted, prompt_ref="h1", sender_ref="p1",
            message_refs={quoted.message_id: "h1"} if quoted.message_id is not None else {},
            image_prompt_refs=image_prompt_refs if image_prompt_refs is not None else {},
        ),
    }


def _historical_prompt_object(
    message: HistoricalMessageProjection,
    *,
    prompt_ref: str,
    sender_ref: str,
    message_refs: Mapping[str, str],
    image_prompt_refs: ImagePromptReferences,
) -> dict[str, Any]:
    text = message.text
    if message.message_id is not None:
        text = localize_image_markers(
            text,
            source=message.source,
            message_id=message.message_id,
            image_prompt_refs=image_prompt_refs,
        )
    result: dict[str, Any] = {"ref": prompt_ref}
    if message.message_type != "text":
        result["message_type"] = message.message_type
    result.update(sender=sender_ref, created_at=_iso8601_utc_timestamp(message.created_at), text=text)

    reply_id = (
        _nonempty_string(message.reply.get("message_id"))
        if message.reply is not None
        else None
    )
    if reply_id is not None and reply_id in message_refs:
        result["reply_to"] = message_refs[reply_id]

    mentions = tuple(
        {
            "key": key,
            "name": name,
        }
        for mention in message.mentions
        if (key := _nonempty_string(mention.get("key"))) is not None
        and (name := _nonempty_string(mention.get("name"))) is not None
    )
    if mentions:
        result["mentions"] = list(mentions)

    attachments = _historical_prompt_attachments(
        message,
        image_prompt_refs=image_prompt_refs,
    )
    if attachments:
        result["attachments"] = list(attachments)
    if message.truncated:
        result["truncated"] = True
    return result


def _historical_prompt_attachments(
    message: HistoricalMessageProjection,
    *,
    image_prompt_refs: ImagePromptReferences,
) -> tuple[dict[str, Any], ...]:
    attachments: list[dict[str, Any]] = []
    seen_image_refs: set[str] = set()
    for resource in message.resources:
        resource_type = _nonempty_string(resource.get("type"))
        if resource_type is None:
            continue
        if resource_type == "image":
            if resource.get("content_read") is not True:
                continue
            file_key = _nonempty_string(resource.get("file_key"))
            if message.message_id is None or file_key is None:
                raise HistoricalMessageContractError(
                    "已读取的历史图片缺少资源标识，"
                    "本条消息未执行。"
                )
            prompt_ref = image_prompt_refs.get(
                (message.source, message.message_id, file_key)
            )
            if prompt_ref is None:
                raise HistoricalMessageContractError(
                    "历史图片缺少对应的本地输入引用，"
                    "本条消息未执行。"
            )
            attachment: dict[str, Any] = {"type": "image", "ref": prompt_ref}
            if prompt_ref not in seen_image_refs:
                seen_image_refs.add(prompt_ref)
                attachments.append(attachment)
            continue

        attachment = {"type": resource_type}
        file_name = _nonempty_string(resource.get("file_name"))
        if file_name is not None:
            attachment["name"] = file_name
        duration_ms = _positive_int(resource.get("duration_ms"))
        if duration_ms is not None:
            attachment["duration_ms"] = duration_ms
        attachments.append(attachment)
    image_attachments = sorted(
        (
            attachment
            for attachment in attachments
            if attachment["type"] == "image"
        ),
        key=_image_attachment_order,
    )
    other_attachments = [
        attachment
        for attachment in attachments
        if attachment["type"] != "image"
    ]
    return tuple((*image_attachments, *other_attachments))


def _image_attachment_order(attachment: Mapping[str, Any]) -> int:
    prompt_ref = _nonempty_string(attachment.get("ref"))
    suffix = prompt_ref[3:] if prompt_ref is not None else ""
    if (
        prompt_ref is None
        or not prompt_ref.startswith("img")
        or not suffix.isdecimal()
        or int(suffix) <= 0
        or prompt_ref != f"img{int(suffix)}"
    ):
        raise HistoricalMessageContractError(
            "历史图片包含无效的本地输入引用，本条消息未执行。"
        )
    return int(suffix)


def _raw_message_dict(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    nested = value.get("message")
    return nested if isinstance(nested, dict) else value


def _truncate(value: str, limit: int) -> tuple[str, bool]:
    if len(value) <= limit:
        return value, False
    return value[:limit], True


def _truncate_items(value: list[Any], limit: int) -> tuple[list[Any], bool]:
    if len(value) <= limit:
        return value, False
    return value[:limit], True


def _positive_int(value: Any) -> int | None:
    return value if isinstance(value, int) and value >= 0 else None


def _positive_timestamp(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def _iso8601_utc_timestamp(value: int | None) -> str | None:
    if value is None:
        return None
    try:
        instant = datetime.fromtimestamp(value // 1_000, tz=UTC)
    except (OverflowError, OSError, ValueError) as error:
        raise HistoricalMessageContractError(
            "历史消息创建时间无法转换为 ISO 8601，本条消息未执行。"
        ) from error
    return instant.isoformat(timespec="seconds").replace("+00:00", "Z")


def _nonempty_string(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None
