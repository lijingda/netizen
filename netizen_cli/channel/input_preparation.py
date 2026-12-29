"""Prepare the current Feishu input and its optional one-level quote."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from lark_channel import InboundMessage

from ..card_content import PreparedCardContent, request_locale
from ..domain import ScheduledBindingOrigin
from .question_inputs import CardAnswerOrigin
from ..attachments import AttachmentStore, PreparedAttachments
from ..file_inputs import FileInputError, FileInputPreparer, file_references, render_file_attachments
from ..prompt_inputs import PreparedPrompt
from ..image_inputs import (
    ImageDownloadChannel,
    ImageInputError,
    ImageInputUnavailable,
    ImagePromptReferences,
    ImageReference,
    PreparedImage,
    compose_multimodal_input,
    image_prompt_references,
    image_references,
    localize_image_markers,
    prepare_images,
)
from ..message_preparation import MessagePreparationError, QuotedContextReader, prepare_message_content
from ..message_projection import (
    HistoricalMessageError,
)
from ..prompt_projection import (
    CardAnswerProjection,
    CurrentMessageProjection,
    MessageInputProjection,
    PromptProjectionError,
    ScheduledInputProjection,
    project_current_content,
    render_plain_prompt,
)
from ..quoted_context import (
    QuotedMessageUnavailable,
    compose_quoted_prompt,
    validate_quoted_message,
)


logger = logging.getLogger(__name__)

_QUOTE_FETCH_TIMEOUT_SECONDS = 10.0


InputSource = InboundMessage | ScheduledBindingOrigin | CardAnswerOrigin


class MessageInputChannel(ImageDownloadChannel, QuotedContextReader, Protocol):
    """Only the public read operations required to prepare a prompt."""

    async def fetch_inbound_message(self, message_id: str) -> InboundMessage | None: ...


@dataclass(frozen=True, slots=True)
class PreparedInput:
    """Transient prompt and any local input attachments."""

    prompt: PreparedPrompt
    attachments: PreparedAttachments | None = None


class MessageInputPreparer:
    """Own message preparation while callers retain operation identity and locks."""

    def __init__(self, *, channel: MessageInputChannel,
                 attachment_store: AttachmentStore | None = None) -> None:
        self._channel = channel
        self._attachment_store = attachment_store
        self._files = (FileInputPreparer(channel=channel, store=attachment_store)
                       if attachment_store is not None else None)

    @property
    def supports_files(self) -> bool:
        return self._files is not None

    async def close(self) -> None:
        if self._files is not None:
            await self._files.close()

    async def discard_attachments(self, attachments: PreparedAttachments | None) -> None:
        if attachments is not None and self._attachment_store is not None:
            await self._attachment_store.discard_files(attachments)

    async def _attach_files(self, prepared: PreparedInput, *, source_message: InputSource,
                            current: MessageInputProjection, quoted: InboundMessage | None = None) -> PreparedInput:
        # Scheduled/card messages are feedback anchors, never attachment sources.
        if self._files is None or self._attachment_store is None or not isinstance(current, CurrentMessageProjection):
            return prepared
        assert isinstance(source_message, InboundMessage)
        references = ((file_references(quoted, source="quoted_message") if quoted is not None else ())
                      + file_references(source_message, source="current_message"))
        batch = await self._files.prepare(references)
        if batch is None:
            return prepared
        try:
            annotation = render_file_attachments(batch, references)
            prompt = replace(prepared.prompt, text=prepared.prompt.text + "\n\n" + annotation)
            return replace(prepared, prompt=prompt, attachments=batch)
        except BaseException:
            await self._attachment_store.discard_files(batch)
            raise

    async def prepare(
        self,
        *,
        source_message: InputSource,
        quoted_target_id: str | None,
        current: MessageInputProjection,
        current_images: tuple[ImageReference, ...] = (),
    ) -> PreparedInput:
        """Prepare the current input, including its optional explicit quote."""

        self._validate_anchor_material(current, quoted_target_id, current_images)
        if isinstance(current, (ScheduledInputProjection, CardAnswerProjection)):
            return PreparedInput(prompt=PreparedPrompt(render_plain_prompt(current)))
        assert isinstance(source_message, InboundMessage)
        locale = request_locale(source_message)

        try:
            current_card = await self._prepare_message_content(
                source_message, source="current", preferred_locale=locale,
            )
            quoted = None
            prepared_card = None
            quoted_images: tuple[ImageReference, ...] = ()
            if quoted_target_id is not None:
                async with asyncio.timeout(_QUOTE_FETCH_TIMEOUT_SECONDS):
                    quoted = await self._channel.fetch_inbound_message(
                        quoted_target_id
                    )
                if quoted is None:
                    raise QuotedMessageUnavailable(
                        "无法读取被引用的消息；它可能已撤回，"
                        "或应用缺少消息读取权限。本条消息未执行。"
                    )
                validate_quoted_message(
                    quoted,
                    expected_message_id=quoted_target_id,
                    expected_chat_id=str(source_message.conversation.chat_id),
                )
                quoted_images = image_references(
                    quoted,
                    source="quoted_message",
                )

                prepared_card = await self._prepare_message_content(
                    quoted, source="quoted", preferred_locale=locale,
                )

            image_references_to_prepare = quoted_images + current_images
            prepared_images = await prepare_images(
                self._channel,
                image_references_to_prepare,
            )
            quoted_read_keys = tuple(
                image.reference.file_key
                for image in prepared_images
                if image.reference.source == "quoted_message"
            )
            prompt_image_refs = image_prompt_references(prepared_images)
            rendered_current = self._render_current_content(
                source_message,
                current,
                prepared_card=current_card,
                preferred_locale=locale,
                images=prepared_images,
                image_prompt_refs=prompt_image_refs,
            )
            prompt_text = render_plain_prompt(rendered_current)
            if quoted is not None:
                assert isinstance(rendered_current, CurrentMessageProjection)
                prompt_text = compose_quoted_prompt(
                    quoted,
                    rendered_current,
                    prepared_card=prepared_card,
                    preferred_locale=locale,
                    read_image_keys=quoted_read_keys,
                    image_prompt_refs=prompt_image_refs,
                )

            return await self._attach_files(PreparedInput(
                prompt=compose_multimodal_input(
                    prompt_text,
                    images=prepared_images,
                    image_prompt_refs=prompt_image_refs,
                ),
            ), source_message=source_message, current=current, quoted=quoted)
        except (HistoricalMessageError, ImageInputError, PromptProjectionError, FileInputError):
            raise
        except TimeoutError as error:
            raise QuotedMessageUnavailable(
                "读取被引用消息超时，本条消息未执行；"
                "请重新发送。"
            ) from error
        except Exception as error:
            logger.warning(
                "prompt context preparation failed",
                extra={"error_type": type(error).__name__},
            )
            if quoted_target_id is not None:
                raise QuotedMessageUnavailable(
                    "无法读取被引用的消息；它可能已撤回，"
                    "或应用缺少消息读取权限。本条消息未执行。"
                ) from error
            raise ImageInputUnavailable(
                "无法处理消息中的图片，本条消息未执行；请重新发送。"
            ) from error

    async def _prepare_message_content(
        self,
        message: InboundMessage,
        *,
        source: Literal["current", "quoted"],
        preferred_locale: str | None = None,
    ) -> PreparedCardContent | None:
        """One preparation path; only user-facing failure attribution varies."""

        try:
            return await prepare_message_content(
                self._channel,
                message,
                preferred_locale=preferred_locale,
                timeout_seconds=_QUOTE_FETCH_TIMEOUT_SECONDS,
            )
        except MessagePreparationError as error:
            if source == "quoted":
                if error.reason == "identity":
                    raise QuotedMessageUnavailable(
                        "被引用的应用消息没有可验证的可见内容，"
                        "请复制内容后重试。本条消息未执行。"
                    ) from error
                if error.reason == "timeout":
                    raise QuotedMessageUnavailable(
                        "读取被引用消息超时，本条消息未执行；请重新发送。"
                    ) from error
                raise QuotedMessageUnavailable(
                    "无法读取被引用的消息；它可能已撤回，"
                    "或应用缺少消息读取权限。本条消息未执行。"
                ) from error
            raise PromptProjectionError(
                "无法读取当前卡片的可见内容，本条消息未执行；"
                "请复制内容或重新发送。"
            ) from error

    def _render_current_content(
        self,
        message: InputSource,
        current: MessageInputProjection,
        *,
        prepared_card: PreparedCardContent | None,
        preferred_locale: str | None,
        images: Sequence[PreparedImage],
        image_prompt_refs: ImagePromptReferences,
    ) -> MessageInputProjection:
        if isinstance(current, (ScheduledInputProjection, CardAnswerProjection)):
            return current
        assert isinstance(message, InboundMessage)
        current = project_current_content(
            message,
            current,
            prepared_card=prepared_card,
            preferred_locale=preferred_locale,
            read_image_keys=self._prepared_image_keys(
                images,
                source="current_message",
                message_id=current.message_id,
            ),
        )
        return replace(
            current,
            request_text=localize_image_markers(
                current.request_text,
                source="current_message",
                message_id=current.message_id,
                image_prompt_refs=image_prompt_refs,
            ),
        )

    @staticmethod
    def _validate_anchor_material(
        current: MessageInputProjection,
        quoted_target_id: str | None,
        current_images: tuple[ImageReference, ...],
    ) -> None:
        if isinstance(current, (ScheduledInputProjection, CardAnswerProjection)) and (
            quoted_target_id is not None or current_images
        ):
            raise PromptProjectionError(
                "本次输入不能把反馈消息的引用或图片当作任务材料，本条消息未执行。"
            )

    @staticmethod
    def _prepared_image_keys(
        images: Sequence[PreparedImage],
        *,
        source: str,
        message_id: str,
    ) -> tuple[str, ...]:
        return tuple(
            image.reference.file_key
            for image in images
            if image.reference.source == source
            and image.reference.message_id == message_id
        )
