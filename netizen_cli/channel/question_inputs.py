"""A card submission's real operator and separate, bot-authored reply anchor."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..domain import ChatConversation
from ..prompt_projection import PromptProjectionError, project_identity
from ..user_questions import QuestionTarget
from .ports import ReplyChannel
from .messages import _nonempty_field, _object_field


async def fetch_exact_card(channel: ReplyChannel, message_id: str) -> dict[str, Any] | None:
    fetched = await channel.fetch_message(message_id)
    items = _object_field(_object_field(fetched, "data"), "items")
    if (_object_field(fetched, "code") != 0 or not isinstance(items, list)
            or len(items) != 1 or _nonempty_field(items[0], "message_id") != message_id):
        return None
    return fetched


@dataclass(frozen=True, slots=True)
class CardAnswerOrigin:
    app_id: str
    chat_id: str
    message_id: str
    conversation: ChatConversation
    source_card_id: str
    target: QuestionTarget
    root_id: str | None = None

    @property
    def id(self) -> str:
        return self.message_id


def card_operator_identity(operator: Any) -> dict[str, Any]:
    sender = project_identity(operator)
    if not sender.get("open_id"):
        raise PromptProjectionError("卡片回调缺少回答者身份，本条回答未执行。")
    return sender


async def card_answer_sender(
    channel: ReplyChannel, chat_id: str, operator: Any,
) -> dict[str, Any]:
    """Resolve attribution for the callback operator, never the card's author."""
    sender = card_operator_identity(operator)
    if "display_name" not in sender:
        members = await channel.get_chat_members(chat_id, id_type="open_id")
        member = next((item for item in members if item.id == sender["open_id"]), None)
        name = getattr(member, "name", None)
        if not isinstance(name, str) or not name.strip():
            raise PromptProjectionError(
                "无法获取回答者姓名，本条回答未执行；请检查群成员读取权限后重试。"
            )
        sender["display_name"] = name
    return sender
