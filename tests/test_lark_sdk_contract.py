from __future__ import annotations

import asyncio
import importlib.metadata
import inspect
import json
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from lark_channel import (
    BotIdentity,
    CardActionPayload,
    CardActionEvent,
    ChatInfo,
    ChatQueueConfig,
    Conversation,
    DedupStore,
    Events,
    FeishuChannel,
    FeishuChannelError,
    FeishuChannelErrorCode,
    Identity,
    InboundConfig,
    InboundPipeline,
    InboundMessage,
    MediaSource,
    OutboundCard,
    OutboundFile,
    OutboundImage,
    PolicyConfig,
    SafetyPipeline,
    SendOpts,
    SendResult,
    TextBatchConfig,
    TextContent,
    TransportConfig,
)
from lark_channel.channel.channel import _card_action_identity
from lark_channel.channel.normalize.pipeline import PipelineConfig, PipelineDeps
from lark_channel.channel.quote import QuoteResolver
from lark_channel.event.callback.model.p2_card_action_trigger import P2CardActionTrigger
from lark_oapi.api.im.v1 import (
    GetMessageRequest,
    GetMessageResponse,
    ListMessageRequest,
    ListMessageResponse,
)
from openai_codex import ImageInput, TextInput

from netizen_cli import channel_app
from netizen_cli.bindings import BindingStore
from netizen_cli.card_content import extract_card_content, original_card
from netizen_cli.cards import settings_card, turn_files_card, turn_files_card_from_manifest
from netizen_cli.channel.messages import chat_kind_from_mode
from netizen_cli.domain import FeishuScope, ScopeKind, TurnFileManifestItem
from netizen_cli.image_inputs import (
    UnsupportedPromptMedia,
    current_message_image_references,
    image_references,
)
from netizen_cli.main import build_channel
from netizen_cli.quoted_context import (
    quoted_message_id,
)
from netizen_cli.settings import Settings
from netizen_cli.turn_files import TurnFile
from tests.support.codex_policy import CODEX_POLICY


def _elements(value: object, tag: str) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    if isinstance(value, dict):
        if value.get("tag") == tag:
            found.append(value)
        for child in value.values():
            found.extend(_elements(child, tag))
    elif isinstance(value, list):
        for child in value:
            found.extend(_elements(child, tag))
    return found


def _callback_value(card: dict[str, object], intent: str) -> dict[str, object]:
    return next(
        value
        for button in _elements(card, "button")
        for behavior in button.get("behaviors", ())
        if isinstance(behavior, dict)
        and isinstance((value := behavior.get("value")), dict)
        and value.get("intent") == intent
    )


def _project_mode_value(card: dict[str, object], mode: str) -> str:
    labels = {"create": "创建空目录", "existing": "登记已有目录"}
    create_form = next(
        form
        for form in _elements(card, "form")
        if form.get("name") == "project_create_v1"
    )
    mode_field = next(
        element
        for element in create_form["elements"]
        if isinstance(element, dict) and element.get("name") == "project_mode"
    )
    return next(
        option["value"]
        for option in mode_field["options"]
        if option["text"]["content"] == labels[mode]
    )


class LarkSdkContractTest(unittest.IsolatedAsyncioTestCase):
    async def _assert_redelivery_dedup_and_redraw_distinct(
        self,
        first_action: CardActionPayload,
        second_action: CardActionPayload,
    ) -> None:
        def identity(action: CardActionPayload) -> str:
            return (
                "card:om_card:ou_user:"
                f"{_card_action_identity(action)}"
            )

        first_identity = identity(first_action)
        second_identity = identity(second_action)
        self.assertNotEqual(first_identity, second_identity)

        pipeline = SafetyPipeline(
            loop=asyncio.get_running_loop(),
            on_message=lambda _message: None,
            policy=PolicyConfig(group_policy="open", require_mention=False),
            batch_config=TextBatchConfig(delay_ms=0, long_delay_ms=0),
            queue_config=ChatQueueConfig(enabled=False, merge_while_busy=False),
        )
        calls: list[str] = []
        called = asyncio.Event()

        async def dispatch(render: str) -> None:
            calls.append(render)
            called.set()

        try:
            await pipeline.push_action(
                first_identity,
                "oc_group",
                lambda: dispatch("first"),
            )
            await asyncio.wait_for(called.wait(), timeout=0.1)
            called.clear()

            await pipeline.push_action(
                first_identity,
                "oc_group",
                lambda: dispatch("duplicate"),
            )
            await asyncio.sleep(0.01)
            self.assertEqual(calls, ["first"])

            await pipeline.push_action(
                second_identity,
                "oc_group",
                lambda: dispatch("second"),
            )
            await asyncio.wait_for(called.wait(), timeout=0.1)
            self.assertEqual(calls, ["first", "second"])
        finally:
            await pipeline.dispose()

    async def test_file_page_nonce_preserves_sdk_redelivery_dedup(self) -> None:
        scope = FeishuScope("cli_test", "oc_group", ScopeKind.GROUP)
        files = tuple(
            TurnFile(
                display_path=f"result-{index:02}.txt",
                resolved_path=Path(f"/srv/work/result-{index:02}.txt"),
                size=index + 1,
                media_kind="file",
            )
            for index in range(9)
        )
        cards = tuple(
            turn_files_card(
                scope=scope,
                binding_id="binding-123",
                turn_id="turn-123",
                final_response="done",
                files=files,
            )
            for _ in range(2)
        )
        first_value, second_value = (
            _callback_value(card.card, "turn-file.page") for card in cards
        )
        self.assertEqual(
            {key: value for key, value in first_value.items() if key != "nonce"},
            {key: value for key, value in second_value.items() if key != "nonce"},
        )
        self.assertNotEqual(first_value["nonce"], second_value["nonce"])
        await self._assert_redelivery_dedup_and_redraw_distinct(
            CardActionPayload(
                tag="button", value=first_value, form_value={"turn_file_page": "1"},
            ),
            CardActionPayload(
                tag="button", value=second_value, form_value={"turn_file_page": "1"},
            ),
        )

    async def test_file_selector_form_survives_sdk_event_and_deduplicates_exact_submission(self) -> None:
        scope = FeishuScope("cli_test", "oc_group", ScopeKind.GROUP)
        manifest = tuple(
            TurnFileManifestItem(f"/srv/work/result-{index:02}.txt", f"result-{index:02}.txt")
            for index in range(17)
        )
        card = turn_files_card_from_manifest(
            scope=scope,
            binding_id="binding-123",
            turn_id="turn-123",
            final_response="done",
            manifest=manifest,
            page=0,
        )
        first_value = _callback_value(card.card, "turn-file.page")
        first_action = CardActionPayload(
            tag="button", value=first_value, form_value={"turn_file_page": "1"},
        )
        await self._assert_redelivery_dedup_and_redraw_distinct(
            first_action,
            CardActionPayload(
                tag="button", value=first_value, form_value={"turn_file_page": "2"},
            ),
        )
        channel = FeishuChannel(app_id="cli_contract", app_secret="test-secret")
        received: list[CardActionEvent] = []
        channel.on(Events.CARD_ACTION, received.append)
        await channel._handle_interaction_event(P2CardActionTrigger({
            "event": {
                "operator": {"open_id": "ou_user"},
                "context": {"open_message_id": "om_card", "open_chat_id": "oc_group"},
                "action": {
                    "tag": "button", "value": first_value,
                    "form_value": {"turn_file_page": "1"},
                },
            },
        }))
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].action.value, first_value)
        self.assertEqual(received[0].action.form_value, {"turn_file_page": "1"})
        self.assertEqual(_card_action_identity(received[0].action), _card_action_identity(first_action))

    async def test_project_form_nonce_participates_in_sdk_identity(self) -> None:
        scope = FeishuScope("cli_test", "oc_group", ScopeKind.GROUP)
        cards = tuple(
            settings_card(scope=scope, projects=(), project_root="/srv/projects", backend_name=CODEX_POLICY.display_name)
            for _ in range(2)
        )
        first_mode, second_mode = (
            _project_mode_value(card.card, "create") for card in cards
        )
        self.assertEqual(
            first_mode.rsplit(":", 1)[0],
            second_mode.rsplit(":", 1)[0],
        )
        self.assertNotEqual(first_mode, second_mode)

        def action(mode: str) -> CardActionPayload:
            return CardActionPayload(
                tag="button",
                value={},
                form_value={
                    "project_alias": "same-input",
                    "project_mode": mode,
                    "project_path": "",
                },
            )

        await self._assert_redelivery_dedup_and_redraw_distinct(
            action(first_mode),
            action(second_mode),
        )

    async def test_lark_oapi_message_history_generated_contract(self) -> None:
        self.assertEqual(importlib.metadata.version("lark-oapi"), "1.7.2")

        exact = (
            GetMessageRequest.builder()
            .message_id("om_exact")
            .user_id_type("open_id")
            .with_sender_name(True)
            .build()
        )
        self.assertEqual(exact.uri, "/open-apis/im/v1/messages/:message_id")
        self.assertEqual(exact.message_id, "om_exact")
        self.assertEqual(exact.user_id_type, "open_id")
        self.assertTrue(exact.with_sender_name)

        history = (
            ListMessageRequest.builder()
            .container_id_type("thread")
            .container_id("omt_topic")
            .sort_type("ByCreateTimeDesc")
            .page_size(50)
            .with_sender_name(True)
            .page_token("next-page")
            .build()
        )
        self.assertEqual(history.uri, "/open-apis/im/v1/messages")
        self.assertEqual(history.container_id_type, "thread")
        self.assertEqual(history.container_id, "omt_topic")
        self.assertEqual(history.sort_type, "ByCreateTimeDesc")
        self.assertEqual(history.page_size, 50)
        self.assertTrue(history.with_sender_name)
        self.assertEqual(history.page_token, "next-page")
        self.assertIsNone(history.start_time)
        self.assertIsNone(history.end_time)

        raw_item = {
            "message_id": "om_exact",
            "chat_id": "oc_group",
            "thread_id": "omt_topic",
            "create_time": "1700000000123",
            "msg_type": "text",
            "deleted": False,
            "sender": {
                "id": "ou_alice",
                "id_type": "open_id",
                "sender_type": "user",
                "sender_name": "Alice",
            },
        }
        exact_response = GetMessageResponse(
            {"code": 0, "msg": "success", "data": {"items": [raw_item]}}
        )
        list_response = ListMessageResponse(
            {
                "code": 0,
                "msg": "success",
                "data": {
                    "items": [raw_item],
                    "has_more": True,
                    "page_token": "next-page",
                },
            }
        )
        self.assertTrue(exact_response.success())
        self.assertEqual(exact_response.data.items[0].message_id, "om_exact")
        self.assertEqual(exact_response.data.items[0].sender.sender_name, "Alice")
        self.assertTrue(list_response.success())
        self.assertTrue(list_response.data.has_more)
        self.assertEqual(list_response.data.page_token, "next-page")

    async def test_public_identity_fields_and_inbound_id_aliases(self) -> None:
        sender = Identity(
            open_id="ou_current",
            union_id="on_current",
            user_id="user_current",
            display_name="Alice",
            is_bot=False,
            sender_type="user",
        )
        message = InboundMessage(
            id="om_current",
            create_time=0,
            conversation=Conversation(chat_id="oc_chat", chat_type="group"),
            sender=sender,
        )

        self.assertEqual(
            {
                name: getattr(message.sender, name)
                for name in (
                    "open_id",
                    "union_id",
                    "user_id",
                    "display_name",
                    "is_bot",
                    "sender_type",
                )
            },
            {
                "open_id": "ou_current",
                "union_id": "on_current",
                "user_id": "user_current",
                "display_name": "Alice",
                "is_bot": False,
                "sender_type": "user",
            },
        )
        self.assertEqual(message.message_id, message.id)
        self.assertEqual(message.sender_id, message.sender.open_id)

    async def test_public_send_exposes_topic_opts_and_result_shape(self) -> None:
        self.assertTrue(inspect.iscoroutinefunction(FeishuChannel.send))
        self.assertEqual(
            tuple(inspect.signature(FeishuChannel.send).parameters),
            ("self", "to", "message", "opts"),
        )
        opts = SendOpts(
            receive_id_type="chat_id",
            reply_to="om_root",
            reply_in_thread=True,
            reply_target_gone="fail",
            uuid="side-seed-contract",
        )
        self.assertEqual(opts.reply_to, "om_root")
        self.assertTrue(opts.reply_in_thread)
        self.assertEqual(opts.reply_target_gone, "fail")
        self.assertEqual(SendOpts().reply_target_gone, "fresh")
        result = SendResult(
            success=True,
            message_id="om_seed",
            raw={
                "code": 0,
                "data": {
                    "message_id": "om_seed",
                    "chat_id": "oc_chat",
                    "thread_id": "omt_side",
                    "root_id": "om_root",
                    "parent_id": "om_root",
                },
            },
        )
        self.assertEqual(result.raw["data"]["thread_id"], "omt_side")

        source = MediaSource(kind="file", path="/project/report.xlsx")
        file_message = OutboundFile(source=source, file_name="report.xlsx")
        image_message = OutboundImage(source=source)
        self.assertIs(file_message.source, source)
        self.assertEqual(file_message.file_name, "report.xlsx")
        self.assertIs(image_message.source, source)

    async def test_card_send_update_resource_download_and_error_contract(
        self,
    ) -> None:
        channel = FeishuChannel(
            app_id="cli_contract",
            app_secret="test-secret",
        )
        sent: list[tuple[object, dict[str, object]]] = []

        class Sender:
            async def send(self, outbound: object, **kwargs: object) -> SendResult:
                sent.append((outbound, kwargs))
                return SendResult.ok(message_id="om_card")

        channel._sender = Sender()
        card = {"schema": "2.0", "body": {"elements": []}}
        send_result = await channel.send(
            "oc_chat",
            OutboundCard(card=card),
            SendOpts(receive_id_type="chat_id", uuid="card-contract"),
        )

        self.assertTrue(send_result.success)
        self.assertEqual(send_result.message_id, "om_card")
        self.assertIsInstance(sent[0][0], OutboundCard)
        self.assertEqual(sent[0][0].card, card)
        self.assertEqual(sent[0][1]["uuid_"], "card-contract")

        patched: list[tuple[str, dict[str, object]]] = []

        async def patch_card(
            message_id: str,
            updated_card: dict[str, object],
        ) -> dict[str, object]:
            patched.append((message_id, updated_card))
            return {"code": 0, "data": {"message_id": message_id}}

        channel._patch_card = patch_card
        update_result = await channel.update_card("om_card", card)
        self.assertTrue(update_result.success)
        self.assertEqual(patched, [("om_card", card)])

        downloader = AsyncMock(return_value=b"image-bytes")
        with patch(
            "lark_channel.channel.channel._api_helpers.download_media",
            new=downloader,
        ):
            downloaded = await channel.download_resource(
                "img_key",
                "image",
                message_id="om_source",
            )
        self.assertEqual(downloaded, b"image-bytes")
        downloader.assert_awaited_once_with(
            channel._client,
            message_id="om_source",
            file_key="img_key",
            resource_type="image",
        )

        for reason, is_lock in (
            ("card action is lock", True),
            ("element exceeds the limit", False),
            ("card table number over limit", False),
        ):
            with self.subTest(reason=reason):
                hint = (
                    "Failed to create card content, ext=ErrCode: 11310; "
                    f"ErrMsg: {reason};"
                )
                patch_result = {"code": 230099, "msg": hint, "data": None}
                with patch.object(channel, "_patch_card", new=AsyncMock(return_value=patch_result)):
                    failure = await channel.update_card("om_card", card)
                self.assertFalse(failure.success)
                self.assertEqual(failure.error.code, FeishuChannelErrorCode.UNKNOWN)
                self.assertFalse(failure.error.retryable)
                self.assertEqual(failure.error.raw_code, 230099)
                self.assertEqual(failure.error.hint, hint)
                self.assertEqual(channel_app._is_feishu_card_action_lock(failure), is_lock)

    async def test_public_upload_media_returns_image_key_without_sending(self) -> None:
        channel = FeishuChannel(app_id="cli_contract", app_secret="test-secret")
        upload = AsyncMock(return_value={"code": 0, "data": {"image_key": "img_v3_inline"}})
        source = MediaSource(kind="buffer", buffer=b"image bytes")
        with patch.object(channel._sender._driver, "upload_image", upload):
            key = await channel.upload_media(source, kind="image")
            self.assertEqual(key, "img_v3_inline")
            upload.assert_awaited_once_with(data=b"image bytes", file_name="upload")
            upload.return_value = {"code": 0, "data": {}}
            with self.assertRaises(FeishuChannelError):
                await channel.upload_media(source, kind="image")

    def test_dedup_store_protocol_remains_frozen(self) -> None:
        self.assertEqual(
            tuple(inspect.signature(DedupStore.seen).parameters),
            ("self", "key"),
        )
        self.assertEqual(
            tuple(inspect.signature(DedupStore.mark).parameters),
            ("self", "key", "ttl_seconds"),
        )

    async def test_p2p_topic_normalization_retains_underlying_chat_type(self) -> None:
        pipeline = InboundPipeline(
            PipelineConfig(inbound=InboundConfig(include_raw=True)),
            PipelineDeps(),
        )
        message = await pipeline.normalize(
            message_event={
                "message_id": "om_p2p_topic",
                "chat_id": "oc_p2p",
                "chat_type": "p2p",
                "thread_id": "omt_p2p",
                "root_id": "om_root",
                "parent_id": "om_root",
                "message_type": "text",
                "content": json.dumps({"text": "hello"}),
            },
            sender={"sender_id": {"open_id": "ou_user"}},
        )
        assert message is not None
        self.assertEqual(message.conversation.chat_type, "p2p")
        self.assertEqual(message.conversation.thread_id, "omt_p2p")
        self.assertEqual(message.raw["root_id"], "om_root")

    async def test_card_action_and_public_scope_recovery_surfaces_are_present(
        self,
    ) -> None:
        self.assertEqual(Events.CARD_ACTION, "cardAction")
        self.assertNotIn("topic_id", CardActionEvent.__dataclass_fields__)
        self.assertTrue(inspect.iscoroutinefunction(FeishuChannel.fetch_message))
        self.assertTrue(
            inspect.iscoroutinefunction(FeishuChannel.fetch_inbound_message)
        )
        self.assertTrue(
            inspect.iscoroutinefunction(FeishuChannel.fetch_quoted_context)
        )
        self.assertTrue(inspect.iscoroutinefunction(FeishuChannel.get_chat_info))
        self.assertTrue(inspect.iscoroutinefunction(FeishuChannel.update_card))
        self.assertTrue(inspect.iscoroutinefunction(FeishuChannel.add_reaction))
        self.assertEqual(
            tuple(inspect.signature(FeishuChannel.add_reaction).parameters),
            ("self", "message_id", "emoji_type"),
        )
        self.assertTrue(inspect.iscoroutinefunction(FeishuChannel.remove_reaction))
        self.assertEqual(
            tuple(inspect.signature(FeishuChannel.remove_reaction).parameters),
            ("self", "message_id", "reaction_id"),
        )
        self.assertTrue(
            inspect.iscoroutinefunction(FeishuChannel.download_resource)
        )
        self.assertEqual(
            tuple(inspect.signature(FeishuChannel.download_resource).parameters),
            ("self", "file_key", "resource_type", "message_id"),
        )
        self.assertEqual(
            ChatInfo("oc_test", raw={"chat_mode": "p2p"}).chat_mode,
            "p2p",
        )

    async def test_chat_mode_caches_success_and_retries_after_failure(self) -> None:
        store = self.enterContext(closing(BindingStore()))
        channel = build_channel(Settings("cli_contract", "test-secret", Path("."), Path(".")), store)
        for mode, expected in (("p2p", "p2p"), ("group", "group"), ("topic", "group")):
            with self.subTest(mode=mode):
                chat_id = f"oc_{mode}"
                info = ChatInfo(chat_id, raw={"chat_mode": mode})
                with patch.object(channel, "get_chat_info", side_effect=[None, info]) as lookup:
                    self.assertIsNone(chat_kind_from_mode(await channel.get_chat_mode(chat_id)))
                    self.assertEqual(lookup.await_count, 1)
                    for _ in range(2):
                        self.assertEqual(chat_kind_from_mode(await channel.get_chat_mode(chat_id)), expected)
                    self.assertEqual(lookup.await_count, 2)
        self.assertIsNone(chat_kind_from_mode("unknown"))

    async def test_public_image_and_post_resources_map_to_native_image_inputs(
        self,
    ) -> None:
        pipeline = InboundPipeline(
            PipelineConfig(inbound=InboundConfig(include_raw=True)),
            PipelineDeps(),
        )

        async def normalize(
            message_id: str,
            message_type: str,
            content: dict[str, object],
        ) -> InboundMessage:
            result = await pipeline.normalize(
                message_event={
                    "message_id": message_id,
                    "chat_id": "oc_chat",
                    "chat_type": "p2p",
                    "message_type": message_type,
                    "content": json.dumps(content),
                },
                sender={"sender_id": {"open_id": "ou_user"}},
            )
            assert result is not None
            return result

        image = await normalize(
            "om_image",
            "image",
            {"image_key": "img_one"},
        )
        post = await normalize(
            "om_post",
            "post",
            {
                "zh_cn": {
                    "title": "Report",
                    "content": [
                        [
                            {"tag": "text", "text": "before "},
                            {"tag": "img", "image_key": "img_one"},
                            {"tag": "text", "text": " after "},
                            {"tag": "img", "image_key": "img_two"},
                        ]
                    ],
                }
            },
        )
        post_v2 = await normalize(
            "om_post_v2",
            "post",
            {
                "zh_cn": {
                    "title": "Report v2",
                    "content_v2": [
                        [
                            {"tag": "text", "text": "before "},
                            {"tag": "img", "image_key": "img_v2_only"},
                        ]
                    ],
                }
            },
        )
        post_file = await normalize(
            "om_post_file",
            "post",
            {
                "files": [
                    {
                        "file_key": "file_report",
                        "file_name": "report.pdf",
                        "is_folder": False,
                    }
                ],
                "zh_cn": {
                    "content_v2": [[
                        {"tag": "text", "text": "body with file"},
                    ]]
                },
            },
        )
        post_folder = await normalize(
            "om_post_folder",
            "post",
            {
                "zh_cn": {
                    "content_v2": [[
                        {"tag": "text", "text": "body with folder"},
                    ]]
                },
                "files": [
                    {
                        "file_key": "folder_specs",
                        "file_name": "Specs",
                        "is_folder": True,
                    }
                ],
            },
        )
        literal_text = await normalize(
            "om_post_literal_text",
            "post",
            {
                "zh_cn": {
                    "content_v2": [[
                        {
                            "tag": "text",
                            "text": "literal ![not an image](img_text)",
                        }
                    ]]
                }
            },
        )
        fenced_markdown = await normalize(
            "om_post_fenced_markdown",
            "post",
            {
                "zh_cn": {
                    "content_v2": [[
                        {
                            "tag": "md",
                            "text": "```md\n![not an image](img_code)\n```",
                        }
                    ]]
                }
            },
        )
        unclosed_fenced_markdown = await normalize(
            "om_post_unclosed_fenced_markdown",
            "post",
            {
                "zh_cn": {
                    "content_v2": [[
                        {
                            "tag": "md",
                            "text": "```md\n![not an image](img_unclosed_code)",
                        }
                    ]]
                }
            },
        )

        self.assertEqual(
            [(resource.type, resource.file_key) for resource in image.resources],
            [("image", "img_one")],
        )
        self.assertEqual(
            [(resource.type, resource.file_key) for resource in post.resources],
            [("image", "img_one"), ("image", "img_two")],
        )
        self.assertIn("![image](img_one)", post.content_text)
        self.assertIn("![image](img_two)", post.content_text)
        # Pinned SDK 1.4.0 renders content_v2's image marker but omits its
        # ResourceDescriptor. Netizen recovers only that public rendered key;
        # remove this assertion when the upstream resources contract is fixed.
        self.assertEqual(post_v2.resources, [])
        self.assertEqual(
            [
                reference.file_key
                for reference in image_references(
                    post_v2,
                    source="current_message",
                )
            ],
            ["img_v2_only"],
        )
        self.assertIn("body with file", post_file.content_text)
        self.assertIn(
            '<file key="file_report" name="report.pdf"/>',
            post_file.content_text,
        )
        self.assertEqual(
            [(resource.type, resource.file_key) for resource in post_file.resources],
            [("file", "file_report")],
        )
        with self.assertRaisesRegex(UnsupportedPromptMedia, "暂不支持的附件"):
            current_message_image_references(post_file)
        self.assertIn("body with folder", post_folder.content_text)
        self.assertIn(
            '<folder key="folder_specs" name="Specs"/>',
            post_folder.content_text,
        )
        self.assertEqual(post_folder.resources, [])
        with self.assertRaisesRegex(UnsupportedPromptMedia, "暂不支持的附件"):
            current_message_image_references(post_folder)
        # Literal Markdown-looking text and fenced code are rendered into
        # content_text but are not downloadable post image nodes.
        self.assertIn("img_text", literal_text.content_text)
        self.assertIn("img_code", fenced_markdown.content_text)
        self.assertEqual(literal_text.resources, [])
        self.assertEqual(fenced_markdown.resources, [])
        self.assertEqual(
            image_references(literal_text, source="current_message"),
            (),
        )
        self.assertEqual(
            image_references(fenced_markdown, source="current_message"),
            (),
        )
        # SDK 1.4.0 treats an unmatched opening fence as ordinary Markdown
        # and emits a descriptor. Netizen follows fenced-code semantics and
        # refuses to turn a code sample into a pixel download.
        self.assertEqual(
            [resource.file_key for resource in unclosed_fenced_markdown.resources],
            ["img_unclosed_code"],
        )
        self.assertEqual(
            image_references(
                unclosed_fenced_markdown,
                source="current_message",
            ),
            (),
        )
        native = [TextInput("context"), ImageInput("data:image/png;base64,AA==")]
        self.assertEqual(native[0].text, "context")
        self.assertTrue(native[1].url.startswith("data:image/png;base64,"))

    async def test_disabled_chat_queue_dispatches_same_chat_topics_concurrently(
        self,
    ) -> None:
        first_entered = asyncio.Event()
        second_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def dispatch(message: InboundMessage) -> None:
            if message.id == "message-first":
                first_entered.set()
                await release_first.wait()
            elif message.id == "message-second":
                second_entered.set()

        pipeline = SafetyPipeline(
            loop=asyncio.get_running_loop(),
            on_message=dispatch,
            policy=PolicyConfig(group_policy="open", require_mention=False),
            batch_config=TextBatchConfig(delay_ms=0, long_delay_ms=0),
            queue_config=ChatQueueConfig(
                enabled=False,
                merge_while_busy=False,
            ),
        )

        def message(message_id: str, thread_id: str) -> InboundMessage:
            return InboundMessage(
                id=message_id,
                create_time=int(time.time()),
                conversation=Conversation(
                    chat_id="oc_same_group",
                    chat_type="topic",
                    thread_id=thread_id,
                ),
                sender=Identity(open_id="ou_user"),
                content=TextContent(text=message_id),
                content_text=message_id,
                body_text=message_id,
            )

        first_task = asyncio.create_task(
            pipeline.push_message(message("message-first", "omt_topic_one"))
        )
        second_task: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(first_entered.wait(), timeout=0.1)
            second_task = asyncio.create_task(
                pipeline.push_message(
                    message("message-second", "omt_topic_two")
                )
            )
            await asyncio.wait_for(second_entered.wait(), timeout=0.1)
        finally:
            release_first.set()
            tasks = [first_task]
            if second_task is not None:
                tasks.append(second_task)
            await asyncio.gather(*tasks, return_exceptions=True)
            await pipeline.dispose()

    async def test_enabled_chat_queue_serializes_same_chat_topics(self) -> None:
        first_entered = asyncio.Event()
        second_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def dispatch(message: InboundMessage) -> None:
            if message.id == "message-first":
                first_entered.set()
                await release_first.wait()
            elif message.id == "message-second":
                second_entered.set()

        pipeline = SafetyPipeline(
            loop=asyncio.get_running_loop(),
            on_message=dispatch,
            policy=PolicyConfig(group_policy="open", require_mention=False),
            batch_config=TextBatchConfig(delay_ms=0, long_delay_ms=0),
            queue_config=ChatQueueConfig(
                enabled=True,
                merge_while_busy=False,
            ),
        )

        def message(message_id: str, thread_id: str) -> InboundMessage:
            return InboundMessage(
                id=message_id,
                create_time=int(time.time()),
                conversation=Conversation(
                    chat_id="oc_same_group",
                    chat_type="topic",
                    thread_id=thread_id,
                ),
                sender=Identity(open_id="ou_user"),
                content=TextContent(text=message_id),
                content_text=message_id,
                body_text=message_id,
            )

        try:
            await pipeline.push_message(
                message("message-first", "omt_topic_one")
            )
            await asyncio.wait_for(first_entered.wait(), timeout=0.1)
            await pipeline.push_message(
                message("message-second", "omt_topic_two")
            )
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(second_entered.wait(), timeout=0.05)
            release_first.set()
            await asyncio.wait_for(second_entered.wait(), timeout=0.1)
        finally:
            release_first.set()
            await pipeline.dispose()

    async def test_version_pinned_reply_relation_gap_and_compatibility_boundary(
        self,
    ) -> None:
        self.assertEqual(importlib.metadata.version("lark-channel-sdk"), "1.4.0")
        pipeline = InboundPipeline(
            PipelineConfig(
                inbound=InboundConfig(
                    expand_merge_forward=False,
                    fetch_interactive_card=False,
                    include_raw=True,
                )
            ),
            PipelineDeps(),
        )

        async def normalize(
            message_id: str,
            *,
            parent_id: str,
            root_id: str,
            thread_id: str | None = None,
        ) -> InboundMessage:
            result = await pipeline.normalize(
                message_event={
                    "message_id": message_id,
                    "parent_id": parent_id,
                    "root_id": root_id,
                    "thread_id": thread_id,
                    "chat_id": "oc_chat",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": json.dumps({"text": "request"}),
                },
                sender={"sender_id": {"open_id": "ou_user"}},
            )
            assert result is not None
            return result

        first_level = await normalize(
            "om_first_level",
            parent_id="om_parent",
            root_id="om_parent",
        )
        nested = await normalize(
            "om_nested",
            parent_id="om_parent",
            root_id="om_root",
        )
        topic = await normalize(
            "om_topic",
            parent_id="om_root",
            root_id="om_root",
            thread_id="omt_topic",
        )

        # Removal trigger: when this becomes non-None in a fixed SDK, delete
        # the 1.4.0 raw relation adapter instead of updating the assertion.
        self.assertIsNone(first_level.reply)
        self.assertEqual(
            quoted_message_id(first_level),
            "om_parent",
        )
        self.assertEqual(nested.reply.message_id, "om_parent")
        self.assertEqual(quoted_message_id(nested), "om_parent")
        self.assertIsNone(topic.reply)
        self.assertIsNone(quoted_message_id(topic))

    async def test_post_bot_mention_gap_and_compatibility_boundary(self) -> None:
        pipeline = InboundPipeline(
            PipelineConfig(inbound=InboundConfig(include_raw=True)),
            PipelineDeps(),
        )
        pipeline.set_bot_open_id("ou_bot")
        message = await pipeline.normalize(
            message_event={
                "message_id": "om_post_mention",
                "chat_id": "oc_chat",
                "chat_type": "group",
                "message_type": "post",
                "content": json.dumps(
                    {
                        "zh_cn": {
                            "content_v2": [[
                                {
                                    "tag": "at",
                                    "user_id": "@_user_1",
                                    "user_name": "Netizen",
                                },
                                {"tag": "text", "text": " /new"},
                            ]]
                        }
                    }
                ),
                "mentions": [
                    {
                        "key": "@_user_1",
                        "id": {"open_id": "ou_bot"},
                        "name": "Netizen",
                    }
                ],
            },
            sender={"sender_id": {"open_id": "ou_user"}},
        )

        assert message is not None
        self.assertTrue(message.mentioned_bot)
        self.assertEqual(message.body_text, "@Netizen /new")
        self.assertEqual(
            channel_app._body_text(message, bot_open_id="ou_bot"),
            "/new",
        )

    async def test_interactive_v1_gap_and_v2_visible_text_contract(self) -> None:
        pipeline = InboundPipeline(
            PipelineConfig(
                inbound=InboundConfig(
                    expand_merge_forward=False,
                    fetch_interactive_card=False,
                )
            ),
            PipelineDeps(),
        )

        async def normalize(message_id: str, card: dict[str, object]) -> InboundMessage:
            result = await pipeline.normalize(
                message_event={
                    "message_id": message_id,
                    "chat_id": "oc_chat",
                    "chat_type": "group",
                    "message_type": "interactive",
                    "content": json.dumps(card),
                },
                sender={"sender_id": {"open_id": "ou_user"}},
            )
            assert result is not None
            return result

        v1 = await normalize(
            "om_v1",
            {
                "elements": [
                    {
                        "tag": "div",
                        "text": {"tag": "plain_text", "content": "Legacy body"},
                    }
                ]
            },
        )
        v2 = await normalize(
            "om_v2",
            {
                "schema": "2.0",
                "header": {
                    "title": {"tag": "plain_text", "content": "Card title"}
                },
                "body": {
                    "elements": [
                        {"tag": "markdown", "content": "Visible body"}
                    ]
                },
            },
        )

        # The public quote-context fallback remains necessary only for this
        # pinned v1/default-card placeholder.
        self.assertEqual(v1.content_text, "[interactive]")
        self.assertEqual(v2.content_text, "Card title\nVisible body")

    async def test_interactive_v1_placeholder_survives_production_refetch(self) -> None:
        v1_card = {
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "plain_text", "content": "Legacy body"},
                }
            ]
        }

        async def fetch_message(message_id: str) -> dict[str, object]:
            self.assertEqual(message_id, "om_v1")
            return {
                "data": {
                    "items": [
                        {"body": {"content": json.dumps(v1_card)}}
                    ]
                }
            }

        pipeline = InboundPipeline(
            PipelineConfig(
                inbound=InboundConfig(
                    expand_merge_forward=False,
                    fetch_interactive_card=True,
                )
            ),
            PipelineDeps(fetch_message=fetch_message),
        )
        result = await pipeline.normalize(
            message_event={
                "message_id": "om_v1",
                "chat_id": "oc_chat",
                "chat_type": "group",
                "message_type": "interactive",
                "content": json.dumps({"elements": []}),
            },
            sender={"sender_id": {"open_id": "ou_user"}},
        )

        assert result is not None
        self.assertEqual(result.content.card_version, "v1")
        self.assertEqual(result.content_text, "[interactive]")

    async def test_quote_flattener_cardkit_v2_gap_and_adapter_boundary(self) -> None:
        card = {
            "schema": "2.0",
            "header": {
                "title": {"tag": "plain_text", "content": "Card title"}
            },
            "body": {
                "elements": [
                    {"tag": "markdown", "content": "Visible body"}
                ]
            },
        }

        async def fetch_message(message_id: str) -> dict[str, object]:
            self.assertEqual(message_id, "om_cardkit_v2")
            return {
                "data": {
                    "items": [
                        {
                            "message_id": message_id,
                            "msg_type": "interactive",
                            "body": {"content": json.dumps(card)},
                        }
                    ]
                }
            }

        context = await QuoteResolver(fetcher=fetch_message).fetch_quoted_context(
            "om_cardkit_v2"
        )

        assert context is not None
        # When the SDK supplies safe, equivalent text for the supported card
        # matrix, requalify it and remove our bounded content adapter.
        self.assertEqual(context.text, "")
        original = original_card(context.raw["body"]["content"])
        self.assertIsNotNone(original)
        projected = extract_card_content(original, message_id=context.message_id)
        self.assertTrue(projected.text.endswith("\nCard title\nVisible body"))
        self.assertIn('"message_id": "om_cardkit_v2"', projected.text)
        self.assertIn("未渲染", projected.text)

    async def test_sender_names_only_use_chat_rosters(self) -> None:
        store = self.enterContext(closing(BindingStore()))
        channel = build_channel(Settings("cli_contract", "test-secret", Path("."), Path(".")), store)
        channel.config.transport.kind = "webhook"
        received, rejected = [], []
        dispatched = threading.Event()

        def record(events):
            def handler(event):
                events.append(event)
                dispatched.set()
            return handler

        async def roster(uri, paths, queries):
            if uri.endswith("/members/bots"):
                return {"items": [{"bot_id": "ou_other_bot", "bot_name": "Other Bot"}]}
            return {"items": [{"member_id": "ou_user", "name": "Roster User"}]}

        channel.on(Events.MESSAGE, record(received))
        channel.on(Events.REJECT, record(rejected))
        identity = BotIdentity(open_id="ou_bot", name="Netizen")
        self.enterContext(patch("lark_channel.channel.channel.fetch_bot_identity", return_value=identity))
        self.enterContext(patch.object(channel, "_raw_tenant_get", roster))
        contact = self.enterContext(patch("lark_channel.api.contact.v3.resource.user.User.abatch", return_value=None))
        self.addAsyncCleanup(channel.disconnect)
        await channel.connect()
        for name, chat_type, sender, mention in (
            ("direct", "p2p", "ou_user", False),
            ("mentioned", "group", "ou_user", True),
            ("ignored", "group", "ou_user", False),
            ("bot", "group", "ou_other_bot", True),
            ("missing", "group", "ou_absent", True),
        ):
            now = str(int(time.time() * 1000))
            payload = {
                "schema": "2.0",
                "header": {"event_id": f"evt_{name}", "event_type": "im.message.receive_v1",
                           "create_time": now, "token": "", "app_id": "cli_contract", "tenant_key": "tenant"},
                "event": {
                    "sender": {"sender_id": {"open_id": sender}, "sender_type": "app" if name == "bot" else "user"},
                    "message": {
                        "message_id": f"om_{name}", "chat_id": f"oc_{chat_type}", "chat_type": chat_type,
                        "message_type": "text", "create_time": now,
                        "content": json.dumps({"text": "@_user_1 hello" if mention else "hello"}),
                        "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "Netizen"}] if mention else [],
                    },
                },
            }
            dispatched.clear()
            status, _ = await channel.handle_webhook_request({}, json.dumps(payload).encode())
            self.assertEqual(status, 200)
            self.assertTrue(await asyncio.to_thread(dispatched.wait, 5), name)
        contact.assert_not_called()
        self.assertEqual([event.message_id for event in rejected], ["om_ignored"])
        self.assertEqual([(msg.id, msg.sender.display_name) for msg in received], [
            ("om_direct", "Roster User"), ("om_mentioned", "Roster User"),
            ("om_bot", "Other Bot"), ("om_missing", None),
        ])

    async def test_webhook_start_and_message_dispatch_ignore_meeting_features(
        self,
    ) -> None:
        delivered = threading.Event()
        received: list[InboundMessage] = []
        channel = FeishuChannel(
            app_id="cli_contract",
            app_secret="test-secret",
            transport=TransportConfig(kind="webhook"),
            name_lookup=lambda open_ids: {
                open_id: "Contract User" for open_id in open_ids
            },
            policy=PolicyConfig(
                dm_policy="open",
                group_policy="open",
                require_mention=False,
            ),
        )

        def on_message(message: InboundMessage) -> None:
            received.append(message)
            delivered.set()

        channel.on(Events.MESSAGE, on_message)
        now_ms = str(int(time.time() * 1000))
        payload = {
            "schema": "2.0",
            "header": {
                "event_id": "evt_contract",
                "event_type": "im.message.receive_v1",
                "create_time": now_ms,
                "token": "",
                "app_id": "cli_contract",
                "tenant_key": "tenant",
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": "ou_user"},
                    "sender_type": "user",
                    "tenant_key": "tenant",
                },
                "message": {
                    "message_id": "om_contract",
                    "chat_id": "oc_contract",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": "hello"}),
                    "create_time": now_ms,
                },
            },
        }
        identity = BotIdentity(open_id="ou_bot", name="Netizen")

        try:
            with patch(
                "lark_channel.channel.channel.fetch_bot_identity",
                new=AsyncMock(return_value=identity),
            ):
                await channel.connect()
            self.assertTrue(channel.is_ready)
            status, _body = await channel.handle_webhook_request(
                {},
                json.dumps(payload).encode(),
            )
            self.assertEqual(status, 200)
            self.assertTrue(await asyncio.to_thread(delivered.wait, 5.0))
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0].content_text, "hello")
            self.assertEqual(received[0].sender.display_name, "Contract User")
        finally:
            await channel.disconnect()


if __name__ == "__main__":
    unittest.main()
