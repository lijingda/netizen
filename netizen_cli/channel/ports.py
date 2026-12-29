"""Channel transport operations used by the application and presenters."""

from __future__ import annotations

from typing import Any, Literal, Protocol

from lark_channel import MediaSource, SendResult


class ReplyChannel(Protocol):
    @property
    def bot_identity(self) -> Any: ...

    async def reply(self, message: Any, content: Any, opts: Any = None) -> SendResult: ...

    async def send(self, to: str, content: Any, opts: Any = None) -> SendResult: ...

    async def add_reaction(self, message_id: str, emoji_type: str) -> SendResult: ...

    async def remove_reaction(
        self,
        message_id: str,
        reaction_id: str,
    ) -> SendResult: ...

    async def update_card(self, message_id: str, card: dict[str, Any]) -> SendResult: ...

    async def upload_media(
        self,
        source: MediaSource,
        *,
        kind: Literal["image", "file"],
        file_name: str | None = None,
        file_type: str | None = None,
    ) -> str: ...

    async def fetch_message(self, message_id: str) -> dict[str, Any]: ...

    async def fetch_inbound_message(self, message_id: str) -> Any: ...

    async def fetch_quoted_context(self, message_id: str) -> Any: ...

    async def download_resource(
        self,
        file_key: str,
        resource_type: str = "image",
        message_id: str | None = None,
    ) -> bytes | None: ...

    async def get_chat_info(self, chat_id: str) -> Any: ...

    async def get_chat_mode(self, chat_id: str) -> str | None: ...

    async def get_chat_members(self, chat_id: str, *, id_type: str = "open_id") -> Any: ...
