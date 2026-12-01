"""Identity and Feishu location shared by local session references."""
from __future__ import annotations

from ..feishu_links import chat_open_url, topic_open_url


def session_location(binding_id: str, native_id: str | None, project: str, chat_id: str,
                     topic_id: str | None, active_binding_id: str | None) -> dict[str, object]:
    url = topic_open_url(chat_id, topic_id) if topic_id else chat_open_url(chat_id)
    return {"bindingId": binding_id, "chatId": chat_id, "topicId": topic_id, "topicUrl": url,
            "projectAlias": project, "isCurrent": active_binding_id == binding_id,
            "materialized": native_id is not None}

