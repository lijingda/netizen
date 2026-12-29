from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from lark_channel import (
    Conversation,
    Identity,
    InboundMessage,
    TextContent,
)


from netizen_cli.channel.input_preparation import MessageInputPreparer
from netizen_cli.image_inputs import ImageReference
from netizen_cli.prompt_projection import (
    PromptProjectionError,
    ScheduledInputProjection,
    project_current_message,
    render_plain_prompt,
)


class FeedbackOnlyAnchor:
    """The scheduler's anchor is not an SDK inbound message or request body."""

    def __getattr__(self, name):
        raise AssertionError(f"scheduled feedback anchor must not be decoded: {name}")


class MessageInputPreparerTest(unittest.IsolatedAsyncioTestCase):
    """The preparation boundary needs readers, not an application or runtime."""

    def setUp(self) -> None:
        self.source = self.message("om_current", 4_000)
        self.current = project_current_message(
            self.source,
            expected_message_id=self.source.id,
            expected_sender_id="ou_user",
            message_type="text",
            content_fidelity="full_text",
            request_text=self.source.content_text,
        )
        self.channel = SimpleNamespace(
            fetch_inbound_message=AsyncMock(),
            fetch_quoted_context=AsyncMock(),
            download_resource=AsyncMock(),
        )
        self.preparer = MessageInputPreparer(channel=self.channel)

    def message(
        self, message_id: str, created_at: int, *, chat_id="oc_group", content=None,
    ) -> InboundMessage:
        content = content or TextContent(text="请总结 $reports")
        text = content.text if isinstance(content, TextContent) else "[interactive]"
        return InboundMessage(
            id=message_id,
            create_time=created_at,
            conversation=Conversation(chat_id=chat_id, chat_type="group"),
            sender=Identity(
                open_id="ou_user", display_name="Participant",
                sender_type="user", is_bot=False,
            ),
            content=content,
            content_text=text,
            body_text=text,
            raw_content_type=content.kind,
            raw={},
        )

    async def test_current_message_prepares_without_additional_reads(self):
        prepared = await self.preparer.prepare(
            source_message=self.source,
            quoted_target_id=None,
            current=self.current,
            current_images=(),
        )

        self.assertEqual(prepared.prompt.text, render_plain_prompt(self.current))
        self.channel.fetch_inbound_message.assert_not_awaited()
        self.channel.fetch_quoted_context.assert_not_awaited()
        self.channel.download_resource.assert_not_awaited()

    def scheduled(self):
        self.source = FeedbackOnlyAnchor()
        self.current = ScheduledInputProjection(
            message_id="om_current",
            request_text="$live-skill 继续检查进度",
            plan={"id": "plan-one", "title": "$metadata-skill"},
        )

    async def test_scheduled_uses_saved_instructions_without_decoding_anchor(self):
        self.scheduled()

        prepared = await self.preparer.prepare(
            source_message=self.source, quoted_target_id=None, current=self.current,
        )

        self.assertEqual(prepared.prompt.text, render_plain_prompt(self.current))
        self.channel.fetch_inbound_message.assert_not_awaited()
        self.channel.fetch_quoted_context.assert_not_awaited()
        self.channel.download_resource.assert_not_awaited()

    async def test_scheduled_quote_and_current_images_are_rejected_before_reads(self):
        self.scheduled()
        for quote, images in (
            ("om_quote", ()),
            (None, (ImageReference("current_message", "om_current", "img_anchor"),)),
        ):
            with self.subTest(quote=quote, images=images):
                arguments = dict(
                    source_message=self.source, quoted_target_id=quote,
                    current=self.current, current_images=images,
                )
                with self.assertRaises(PromptProjectionError):
                    await self.preparer.prepare(**arguments)
        self.channel.fetch_inbound_message.assert_not_awaited()
        self.channel.fetch_quoted_context.assert_not_awaited()
        self.channel.download_resource.assert_not_awaited()
