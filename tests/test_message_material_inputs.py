from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lark_channel import (
    AudioContent,
    FileContent,
    ImageContent,
    InteractiveContent,
    MediaContent,
    MergeForwardContent,
    MergeForwardItem,
    PostContent,
    QuotedContext,
    TextContent,
    UnknownContent,
    flatten_content,
)

from tests.support.prompt_wrappers import decode_context_prompt

from netizen_cli.runtime.codex.status import codex_read_providers
from netizen_cli.channel import input_preparation
from netizen_cli.attachments import AttachmentStore
from netizen_cli.bindings import BindingStore, SideTopicState
from tests.support.codex_channel import CodexTestChannel
from netizen_cli.runtime.codex.runtime import Submission, SubmitDisposition
from netizen_cli.domain import (
    FeishuScope,
    NativeCapability,
    ScopeKind,
)
from netizen_cli.runtime.codex.ordinary import CodexOrdinarySessions
from netizen_cli.management import (
    InstanceManagementService,
    ManagementRuntimePort,
    ScopeCoordinator,
)
from netizen_cli.projects import ProjectRegistry
from tests.support.channel_messages import (
    FakeChannel,
    FakeMessage,
    plain_prompt_projection,
)
from tests.support.channel_runtime import StubRuntime
from tests.support.codex_policy import CODEX_POLICY


def card_content(text: str) -> InteractiveContent:
    return InteractiveContent(
        card={
            "schema": "2.0",
            "body": {"elements": [{"tag": "markdown", "content": text}]},
        },
        card_version="v2",
    )


def received_card_summary() -> InteractiveContent:
    return InteractiveContent(
        card={
            "title": "Task completed",
            "elements": [[{
                "tag": "text", "text": "请升级至最新版本客户端，以查看内容",
            }]],
        },
        card_version="v1",
    )


def forwarded_content(*children: object, **kwargs) -> MergeForwardContent:
    return MergeForwardContent(
        items=[
            MergeForwardItem(
                message_id=f"om_child_{index}",
                sender_open_id="ou_historical",
                sender_name="Historical Author",
                create_time=1_000 + index,
                content=child,
            )
            for index, child in enumerate(children)
        ],
        **kwargs,
    )


def material_message(content: object, *, message_id: str, **kwargs) -> FakeMessage:
    text, resources = flatten_content(content)
    return FakeMessage(
        text,
        message_id=message_id,
        raw_content_type=content.kind,
        content=content,
        resources=resources,
        **kwargs,
    )


class MessageMaterialInputTest(unittest.IsolatedAsyncioTestCase):
    """Exercise the real Channel boundary without inheriting unrelated tests."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.project = root / "project"
        self.project.mkdir()
        self.store = BindingStore()
        self.channel = FakeChannel()
        self.runtime = StubRuntime()
        self.runtime.binding_store = self.store
        self.runtime.available_capabilities = frozenset(
            {NativeCapability.SKILLS, NativeCapability.SIDE}
        )
        self.projects = ProjectRegistry(
            store=self.store,
            project_root=root,
            projects={"test": self.project},
        )
        ordinary = CodexOrdinarySessions(self.runtime)
        self.management = InstanceManagementService(
            **codex_read_providers(self.runtime, CODEX_POLICY),
            bindings=self.store,
            projects=self.projects,
            runtime=ManagementRuntimePort(self.runtime, ordinary=ordinary),
            scope_coordinator=ScopeCoordinator(),
            policy=CODEX_POLICY,
        )
        self.app = CodexTestChannel(
            app_id="cli_test",
            channel=self.channel,
            runtime=self.runtime, ordinary=ordinary,
            bindings=self.store,
            projects=self.projects,
            management=self.management,
            attachment_store=AttachmentStore(root.resolve() / "attachments"),
        )

    async def asyncTearDown(self) -> None:
        try:
            await self.app.close()
        finally:
            await self.management.close()
        self.store.close()
        self.tmp.cleanup()

    async def binding(self, scope: FeishuScope | None = None, **kwargs):
        scope = scope or FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)
        created = await self.management.create_current_binding(
            scope=scope,
            creator_id="ou_user",
            project_alias="test",
            **kwargs,
        )
        binding = created.binding
        self.runtime.submission = Submission(
            SubmitDisposition.STARTED,
            binding.id,
            "native-material",
            "turn-material",
            lambda: None,
        )
        return binding

    def submitted(self) -> dict[str, object]:
        self.assertEqual(
            len(self.runtime.submit_calls),
            1,
            msg=f"Expected one native submission; replies: {self.channel.replies!r}",
        )
        return self.runtime.submit_calls[0]

    async def handle_material_source(
        self, content: object, *, source: str, case: str,
        request_language: str | None = None,
        material_language: str | None = None,
        normalized_text: str | None = None,
    ) -> None:
        """Put the same public SDK content through each real input boundary."""

        self.runtime.submit_calls.clear()
        self.channel.replies.clear()
        self.channel.fetch_quoted_calls.clear()
        request_raw = {"user_agent": f"LarkLocale/{request_language}"} if request_language else {}
        material_raw = {"user_agent": f"LarkLocale/{material_language}"} if material_language else {}
        await self.binding()
        message = material_message(
            content, message_id=f"om_material_{case}",
            raw=request_raw if source == "current" else material_raw,
        )
        if normalized_text is not None:
            message.content_text = message.body_text = normalized_text
        if source == "current":
            await self.app.handle_message(message)
        else:
            self.channel.inbound_messages[message.id] = message
            await self.app.handle_message(
                FakeMessage(
                    "Inspect this material",
                    message_id=f"om_request_{case}",
                    reply_id=message.id,
                    raw=request_raw,
                )
            )

    def submitted_material(self, source: str) -> dict[str, object]:
        call = self.submitted()
        if source == "current":
            request, _ = plain_prompt_projection(call["input"])
            return json.loads(request.split("\n\n", 1)[1])
        envelope = decode_context_prompt(call["input"])
        return envelope["quoted_message"]

    async def test_direct_card_preserves_current_provenance(self) -> None:
        binding = await self.binding()
        message = material_message(
            card_content("Application status: ready"),
            message_id="om_current_card",
            sender_id="ou_alice",
            display_name="Alice",
            union_id="on_not_for_prompt",
            user_id="tenant_not_for_prompt",
        )

        await self.app.handle_message(message)

        call = self.submitted()
        text, context = plain_prompt_projection(call["input"])
        self.assertIn("Application status: ready", text)
        self.assertEqual(context["version"], 2)
        self.assertEqual(context["message_id"], message.id)
        self.assertEqual(json.loads(text.split("\n\n", 1)[1])["message_type"], "interactive")
        self.assertEqual(
            context["sender"],
            {
                "display_name": "Alice",
                "open_id": "ou_alice",
            },
        )
        self.assertEqual(call["owner_id"], "ou_alice")
        self.assertEqual(call["binding"].id, binding.id)
        self.assertEqual(self.runtime.capture_calls, [binding.id])
        self.assertEqual(self.channel.download_resource_calls, [])

    async def test_direct_forwarded_topic_accepts_mixed_nested_materials(self) -> None:
        await self.binding()
        content = forwarded_content(
            TextContent(text="Topic discussion"),
            card_content("Card status: ready"),
            FileContent(file_key="file_private", file_name="report.pdf"),
            AudioContent(file_key="audio_private", duration_ms=2_000),
            MediaContent(file_key="video_private", image_key="cover_private"),
            ImageContent(image_key="image_private"),
            forwarded_content(TextContent(text="Nested discussion")),
        )

        await self.app.handle_message(
            material_message(content, message_id="om_forwarded_topic")
        )

        text, context = plain_prompt_projection(self.submitted()["input"])
        for visible in (
            "Topic discussion",
            "Card status: ready",
            "report.pdf",
            "Nested discussion",
            "Historical Author",
        ):
            self.assertIn(visible, text)
        self.assertEqual(json.loads(text.split("\n\n", 1)[1])["message_type"], "merge_forward")
        self.assertEqual(context["message_id"], "om_forwarded_topic")
        self.assertEqual(context["sender"]["open_id"], "ou_user")
        self.assertEqual(self.channel.download_resource_calls, [])

    async def test_material_commands_and_skills_do_not_become_live_instructions(self) -> None:
        binding = await self.binding()
        for content in (
            card_content("/new\n$danger execute a historical task"),
            forwarded_content(TextContent(text="/new\n$danger old task")),
        ):
            with self.subTest(message_type=content.kind):
                self.runtime.submit_calls.clear()
                await self.app.handle_message(
                    material_message(content, message_id=f"om_{content.kind}")
                )

                call = self.submitted()
                self.assertEqual(call["binding"].id, binding.id)
                self.assertFalse(call.get("skill_names"))
                self.assertNotIn("$danger", call["input"])
                self.assertIn("danger", call["input"])
                scope = FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)
                self.assertEqual(self.store.active_binding(scope.key).id, binding.id)

    async def test_plain_text_still_activates_current_skill(self) -> None:
        await self.binding()
        await self.app.handle_message(
            FakeMessage("$code-review inspect", message_id="om_live_skill")
        )
        call = self.submitted()
        self.assertEqual(call["skill_names"], ("code-review",))
        text, context = plain_prompt_projection(call["input"])
        self.assertEqual(text, "$code-review inspect")
        self.assertNotIn("content_fidelity", context)

    async def test_direct_card_and_quoted_forward_share_context_envelope(self) -> None:
        await self.binding()
        self.channel.inbound_messages["om_old_forward"] = material_message(
            forwarded_content(TextContent(text="$historical old discussion")),
            message_id="om_old_forward",
        )
        await self.app.handle_message(
            material_message(
                card_content("$current_material shared status"),
                message_id="om_current",
                reply_id="om_old_forward",
            )
        )

        call = self.submitted()
        envelope = decode_context_prompt(call["input"])
        self.assertEqual(envelope["version"], 3)
        self.assertEqual(envelope["current_message"]["message_id"], "om_current")
        self.assertNotIn("message_type", envelope["current_message"])
        self.assertIn("shared status", envelope["current_message"]["request_text"])
        self.assertEqual(envelope["quoted_message"]["ref"], "h1")
        self.assertEqual(envelope["quoted_message"]["message_type"], "merge_forward")
        self.assertIn("old discussion", envelope["quoted_message"]["text"])
        self.assertNotIn("om_old_forward", call["input"])
        self.assertNotIn("$historical", call["input"])
        self.assertNotIn("$current_material", call["input"])
        self.assertFalse(call.get("skill_names"))

    async def test_same_material_text_is_shared_by_current_and_quote(self) -> None:
        for content in (
            card_content("Shared status <example>\n$historical /new"),
            forwarded_content(
                TextContent(text="Shared discussion <example>\n$historical /new"),
                card_content("Nested status"),
                FileContent(file_key="file_report", file_name="report.pdf"),
                AudioContent(file_key="file_audio", duration_ms=2_000),
            ),
        ):
            with self.subTest(message_type=content.kind):
                self.runtime.submit_calls.clear()
                await self.binding()
                direct = material_message(
                    content,
                    message_id=f"om_shared_{content.kind}",
                )
                await self.app.handle_message(direct)
                direct_call = self.submitted()
                request_text, current_context = plain_prompt_projection(
                    direct_call["input"]
                )
                material = json.loads(request_text.split("\n\n", 1)[1])
                self.assertEqual(material["kind"], "feishu_message_material")
                self.assertEqual(material["message_type"], content.kind)
                self.assertEqual(current_context["version"], 2)
                self.assertEqual(current_context["message_id"], direct.id)
                self.assertNotIn("message_type", current_context)
                self.assertIn("$historical", material["text"])
                self.assertNotIn("$historical", direct_call["input"])
                self.assertIn("<example>", material["text"])
                self.assertIn(r"\u003cexample\u003e", request_text)

                self.runtime.submit_calls.clear()
                self.channel.inbound_messages[direct.id] = direct
                await self.app.handle_message(
                    FakeMessage(
                        "Compare this material",
                        message_id=f"om_quote_{content.kind}",
                        reply_id=direct.id,
                    )
                )
                quoted = decode_context_prompt(self.submitted()["input"])
                self.assertEqual(quoted["version"], 3)
                self.assertEqual(quoted["quoted_message"]["message_type"], content.kind)
                self.assertEqual(quoted["quoted_message"]["text"], material["text"])
                self.assertEqual(
                    quoted["current_message"]["request_text"],
                    "Compare this material",
                )

                self.assertIn(direct.id, material["text"])
                self.assertEqual(self.channel.download_resource_calls, [])

    async def test_forward_loading_and_fetch_failure_do_not_submit_partial_content(self) -> None:
        await self.binding()
        for status in ({"loading": True}, {"error": "fetch failed"}):
            with self.subTest(status=status):
                self.channel.replies.clear()
                await self.app.handle_message(
                    material_message(
                        forwarded_content(TextContent(text="partial content"), **status),
                        message_id=f"om_failed_{next(iter(status))}",
                    )
                )
                self.assertEqual(self.runtime.submit_calls, [])
                self.assertTrue(self.channel.replies)

    async def test_unknown_forward_child_rejects_entire_input(self) -> None:
        await self.binding()
        await self.app.handle_message(
            material_message(
                forwarded_content(
                    TextContent(text="Readable portion"),
                    UnknownContent(message_type="future_attachment"),
                ),
                message_id="om_unknown_child",
            )
        )

        self.assertEqual(self.runtime.submit_calls, [])
        self.assertIn("不支持的子消息类型", str(self.channel.replies[-1][1]))

    async def test_forward_truncation_submits_retained_content_and_status(self) -> None:
        await self.binding()
        await self.app.handle_message(
            material_message(
                forwarded_content(TextContent(text="retained content"), truncated=True),
                message_id="om_truncated",
            )
        )
        request, _ = plain_prompt_projection(self.submitted()["input"])
        material = json.loads(request.split("\n\n", 1)[1])
        self.assertIn("retained content", material["text"])
        self.assertIs(material["truncated"], True)
        self.assertIn("截断", material["text"])

    async def test_forward_total_budget_submits_bounded_content_and_status(self) -> None:
        await self.binding()
        await self.app.handle_message(
            material_message(
                forwarded_content(
                    *(TextContent(text=f"child {index}") for index in range(1_001))
                ),
                message_id="om_oversize_forward",
            )
        )
        request, _ = plain_prompt_projection(self.submitted()["input"])
        material = json.loads(request.split("\n\n", 1)[1])
        self.assertIn("child 0", material["text"])
        self.assertIn("child 49", material["text"])
        self.assertNotIn("child 50", material["text"])
        self.assertNotIn("child 1000", material["text"])
        self.assertIs(material["truncated"], True)
        self.assertIn("截断", material["text"])

    async def test_many_forwarded_cards_share_budget_without_per_card_fetch(self) -> None:
        await self.binding()
        await self.app.handle_message(material_message(
            forwarded_content(*(card_content(f"Card body {index:03d}") for index in range(80))),
            message_id="om_many_cards",
        ))
        material = self.submitted_material("current")
        self.assertIn("Card body 000", material["text"])
        self.assertIn("Card body 049", material["text"])
        self.assertNotIn("Card body 050", material["text"])
        self.assertNotIn("Card body 079", material["text"])
        self.assertIs(material["truncated"], True)
        self.assertEqual(self.channel.fetch_quoted_calls, [])
        self.assertEqual(self.channel.fetch_inbound_calls, [])

    async def test_forwarded_cards_share_the_forward_text_budget(self) -> None:
        await self.binding()
        await self.app.handle_message(material_message(
            forwarded_content(*(card_content(f"Card {index}: " + "x" * 3_000) for index in range(10))),
            message_id="om_long_cards",
        ))
        material = self.submitted_material("current")
        self.assertIn("Card 0:", material["text"])
        self.assertNotIn("Card 9:", material["text"])
        self.assertLessEqual(len(material["text"]), 17_000)
        self.assertIs(material["truncated"], True)
        self.assertEqual(self.channel.fetch_quoted_calls, [])

    async def test_v2_raw_body_replaces_nonempty_sdk_summary_in_every_source(self) -> None:
        for source in ("current", "quoted"):
            for forwarded in (False, True):
                with self.subTest(source=source, forwarded=forwarded):
                    content = card_content("Fresh original body")
                    if forwarded:
                        content = forwarded_content(content)
                    await self.handle_material_source(
                        content, source=source, case=f"fresh_{source}_{forwarded}",
                        normalized_text="Obsolete nonempty SDK summary",
                    )
                    material = self.submitted_material(source)
                    self.assertIn("Fresh original body", material["text"])
                    self.assertNotIn("Obsolete nonempty SDK summary", material["text"])
                    self.assertEqual(self.channel.fetch_quoted_calls, [])

    async def test_card_language_uses_current_request_including_forwarded_history(self) -> None:
        card = InteractiveContent(card={
            "schema": "2.0", "body": {"elements": [{
                "tag": "markdown", "content": "Default body",
                "i18n_content": {"en_us": "English requested body", "ja_jp": "Historical author's language"},
            }]},
        }, card_version="v2")
        for source in ("current", "quoted"):
            for forwarded in (False, True):
                with self.subTest(source=source, forwarded=forwarded):
                    await self.handle_material_source(
                        forwarded_content(card) if forwarded else card,
                        source=source, case=f"locale_{source}_{forwarded}",
                        request_language="en-US", material_language="ja-JP",
                    )
                    material = self.submitted_material(source)
                    self.assertIn("English requested body", material["text"])
                    self.assertNotIn("Historical author's language", material["text"])
                    self.assertNotIn("Default body", material["text"])
                    self.assertEqual(self.channel.fetch_quoted_calls, [])

    async def test_card_source_and_rendering_limit_are_consistent_in_every_entry(self) -> None:
        image = "\n![status chart](img_v3_card_picture)"
        for selected_has_image in (True, False):
            selected_text = "Requested localized body" + (image if selected_has_image else "")
            unselected_image = "" if selected_has_image else image
            card = InteractiveContent(card={
                "schema": "2.0", "body": {"elements": [{
                    "tag": "markdown", "content": "Unselected default body" + unselected_image,
                    "i18n_content": {
                        "en_us": selected_text,
                        "ja_jp": "Unselected historical body" + unselected_image,
                    },
                }]},
            }, card_version="v2")
            for entry in ("current", "quoted", "forward"):
                with self.subTest(entry=entry, selected_has_image=selected_has_image):
                    source = "current" if entry == "forward" else entry
                    case = f"markdown_image_{entry}_{selected_has_image}"
                    await self.handle_material_source(
                        forwarded_content(card) if entry == "forward" else card,
                        source=source, case=case,
                        request_language="en-US", material_language="ja-JP",
                    )
                    material = self.submitted_material(source)
                    self.assertIn("Requested localized body", material["text"])
                    self.assertNotIn("Unselected", material["text"])
                    self.assertIn("富文本保留源码", material["text"])
                    self.assertIn("未渲染", material["text"])
                    self.assertRegex(material["text"], "图片|媒体")
                    self.assertRegex(material["text"], "未读|未提取")
                    self.assertFalse(material.get("truncated", False))
                    self.assertIn(f"om_material_{case}", material["text"])
                    if entry == "forward":
                        self.assertIn("om_child_0", material["text"])
                    if selected_has_image:
                        self.assertIn(image.strip(), material["text"])
                    else:
                        self.assertNotIn("img_v3_card_picture", material["text"])
                    self.assertEqual(self.channel.fetch_quoted_calls, [])
                    self.assertEqual(self.channel.download_resource_calls, [])

    async def test_received_card_summary_recovers_full_v2_content_in_every_source(self) -> None:
        summary = received_card_summary()
        original = card_content("Unselected default language").card
        original["body"]["elements"][0]["i18n_content"] = {
            "en_us": "Complete answer\nAdditional details",
            "ja_jp": "Unselected historical author's language",
        }
        original["header"] = {
            "title": {"tag": "plain_text", "content": "Original card title"},
        }
        for source in ("current", "quoted"):
            with self.subTest(source=source):
                case = f"summary_v2_{source}"
                message_id = f"om_material_{case}"
                self.channel.quoted_contexts[message_id] = QuotedContext(
                    message_id=message_id,
                    content_type="interactive",
                    text="Obsolete nonempty SDK summary",
                    raw={
                        "message_id": message_id,
                        "msg_type": "interactive",
                        "chat_id": "oc_direct",
                        "body": {"content": json.dumps(original)},
                    },
                )

                await self.handle_material_source(
                    summary, source=source, case=case,
                    request_language="en-US", material_language="ja-JP",
                )

                call = self.submitted()
                material = self.submitted_material(source)
                self.assertTrue(material["text"].endswith(
                    "\nOriginal card title\nComplete answer\nAdditional details",
                ))
                self.assertIn(message_id, material["text"])
                self.assertEqual(material["message_type"], "interactive")
                self.assertNotIn("请升级至最新版本客户端", call["input"])
                self.assertNotIn("Obsolete nonempty SDK summary", call["input"])
                self.assertNotIn("Unselected", call["input"])
                self.assertEqual(self.channel.fetch_quoted_calls, [message_id])
                self.assertEqual(self.channel.download_resource_calls, [])

    async def test_received_card_summary_resolving_to_v1_delivers_body_and_notice(self) -> None:
        summary = received_card_summary()
        original = {
            "elements": [{
                "tag": "div", "text": {"tag": "lark_md", "content": "Legacy body"},
            }],
        }
        for source in ("current", "quoted"):
            with self.subTest(source=source):
                case = f"summary_v1_{source}"
                message_id = f"om_material_{case}"
                self.channel.quoted_contexts[message_id] = QuotedContext(
                    message_id=message_id,
                    content_type="interactive",
                    text="Legacy body",
                    raw={
                        "message_id": message_id,
                        "msg_type": "interactive",
                        "chat_id": "oc_direct",
                        "body": {"content": json.dumps(original)},
                    },
                )

                await self.handle_material_source(summary, source=source, case=case)

                material = self.submitted_material(source)
                self.assertIn("Legacy body", material["text"])
                self.assertIn("1.0", material["text"])
                self.assertIn(message_id, material["text"])
                self.assertRegex(material["text"], "不保证|可能缺|不完整")
                self.assertNotIn("请升级至最新版本客户端", material["text"])
                self.assertEqual(self.channel.fetch_quoted_calls, [message_id])

    async def test_card_v1_delivers_available_body_and_notice_in_every_source(self) -> None:
        body = [{"tag": "div", "text": {"tag": "lark_md", "content": "Old body"}}]
        titled = InteractiveContent(
            card={
                "header": {"title": {"tag": "plain_text", "content": "Old title"}},
                "elements": body,
            },
            card_version="v1",
        )
        untitled = InteractiveContent(card={"elements": body}, card_version="v1")
        for source in ("current", "quoted"):
            for shape, content in (
                ("titled", titled),
                ("untitled", untitled),
                ("forwarded", forwarded_content(titled)),
            ):
                with self.subTest(source=source, shape=shape):
                    case = f"v1_{source}_{shape}"
                    await self.handle_material_source(
                        content, source=source, case=case,
                        normalized_text="Obsolete nonempty SDK summary",
                    )
                    material = self.submitted_material(source)
                    self.assertIn("Old body", material["text"])
                    self.assertIn("1.0", material["text"])
                    self.assertIn(f"om_material_{case}", material["text"])
                    if shape == "forwarded":
                        self.assertIn("om_child_0", material["text"])
                    self.assertRegex(material["text"], "不保证|可能缺|不完整")
                    self.assertNotIn("Obsolete nonempty SDK summary", material["text"])
                    self.assertEqual(self.channel.fetch_quoted_calls, [])

    async def test_empty_v1_card_delivers_notice_in_every_source(self) -> None:
        for source in ("current", "quoted"):
            with self.subTest(source=source):
                case = f"empty_v1_{source}"
                await self.handle_material_source(
                    InteractiveContent(card={"elements": []}, card_version="v1"),
                    source=source, case=case,
                )
                material = self.submitted_material(source)
                self.assertIn("1.0", material["text"])
                self.assertRegex(material["text"], "未提取到.*正文")
                self.assertIn(f"om_material_{case}", material["text"])
                self.assertEqual(self.channel.fetch_quoted_calls, [])

    async def test_forward_depth_limit_rejects_entire_input_in_every_source(self) -> None:
        deep = forwarded_content(TextContent(text="Deepest discussion"))
        sdk_limited = MergeForwardContent(error="max_depth_exceeded")
        for _ in range(4):
            deep = forwarded_content(deep)
            sdk_limited = forwarded_content(sdk_limited)
        for source in ("current", "quoted"):
            for shape, content in (("depth4", deep), ("sdk_error", sdk_limited)):
                with self.subTest(source=source, shape=shape):
                    await self.handle_material_source(
                        content, source=source, case=f"depth_{source}_{shape}"
                    )
                    self.assertEqual(self.runtime.submit_calls, [])
                    self.assertRegex(str(self.channel.replies[-1][1]), r"深度|嵌套")

    async def test_forward_at_maximum_depth_still_submits(self) -> None:
        await self.binding()
        content = forwarded_content(TextContent(text="Deepest allowed discussion"))
        for _ in range(3):
            content = forwarded_content(content)
        await self.app.handle_message(
            material_message(content, message_id="om_depth3_forward")
        )
        request, _ = plain_prompt_projection(self.submitted()["input"])
        material = json.loads(request.split("\n\n", 1)[1])
        self.assertIn("Deepest allowed discussion", material["text"])
        self.assertIs(material["truncated"], False)

    async def test_forwarded_post_attachments_match_visible_body_in_every_source(self) -> None:
        content = forwarded_content(
            PostContent(
                post={
                    "en_us": {
                        "title": "Visible post",
                        "content": [[{
                            "tag": "file",
                            "file_key": "file_old",
                            "file_name": "outdated.pdf",
                        }]],
                        "content_v2": [[
                            {"tag": "text", "text": "Current visible body"},
                            {"tag": "media", "file_key": "file_visible_video"},
                            {
                                "tag": "file",
                                "file_key": "file_visible_report",
                                "file_name": "visible-report.pdf",
                            },
                        ]],
                    },
                    "zh_cn": {
                        "title": "Unselected locale title",
                        "content": [[{
                            "tag": "file",
                            "file_key": "file_hidden",
                            "file_name": "hidden-locale.pdf",
                        }]],
                    },
                    "files": [{
                        "file_key": "file_visible_attachment",
                        "file_name": "visible-attachment.pdf",
                    }],
                },
            )
        )
        for source in ("current", "quoted"):
            with self.subTest(source=source):
                await self.handle_material_source(
                    content, source=source, case=f"visible_post_{source}"
                )
                call = self.submitted()
                if source == "current":
                    request, _ = plain_prompt_projection(call["input"])
                    material = json.loads(request.split("\n\n", 1)[1])
                else:
                    envelope = decode_context_prompt(call["input"])
                    material = envelope["quoted_message"]
                self.assertIn("Current visible body", material["text"])
                self.assertIn("visible-attachment.pdf", material["text"])
                self.assertEqual(
                    [
                        (item["type"], item.get("file_name", item.get("name")))
                        for item in material["attachments"]
                    ],
                    [
                        ("video", None),
                        ("file", "visible-report.pdf"),
                        ("file", "visible-attachment.pdf"),
                    ],
                )
                for hidden in (
                    "outdated.pdf", "hidden-locale.pdf", "Unselected locale title"
                ):
                    self.assertNotIn(hidden, call["input"])
                self.assertEqual(self.channel.download_resource_calls, [])

    async def test_card_audio_and_video_are_never_downloaded(self) -> None:
        await self.binding()
        card = card_content("查看附件")
        card.card["body"]["elements"].extend([
            {"tag": "audio", "file_key": "audio_private"},
            {"tag": "video", "file_key": "video_private"},
        ])
        await self.app.handle_message(material_message(card, message_id="om_media_card"))
        self.assertIn("查看附件", self.submitted()["input"])
        self.assertEqual(self.channel.download_resource_calls, [])

    async def test_direct_files_use_attachments_outside_material_scope(self) -> None:
        await self.binding()
        for content in (
            FileContent(file_key="file_private", file_name="report.pdf"),
            AudioContent(file_key="audio_private", duration_ms=2_000),
            MediaContent(file_key="video_private", image_key="cover_private"),
        ):
            with self.subTest(message_type=content.kind):
                self.runtime.submit_calls.clear()
                self.channel.download_resource_calls.clear()
                message = material_message(content, message_id=f"om_direct_{content.kind}")
                self.channel.resource_bodies[(message.id, content.file_key)] = b"original"
                await self.app.handle_message(message)
                self.assertEqual(self.channel.download_resource_calls, [(content.file_key, "file", message.id)])
                native = self.submitted()["input"]
                self.assertIn("<feishu_file_attachments>", native)
                self.assertNotIn("feishu_message_material", native)

    async def test_missing_current_sender_name_blocks_fallback_and_submission(self) -> None:
        await self.binding()
        await self.app.handle_message(
            material_message(
                InteractiveContent(card={}),
                message_id="om_missing_sender",
                display_name="",
            )
        )
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertEqual(self.channel.fetch_quoted_calls, [])
        self.assertEqual(self.channel.fetch_inbound_calls, [])
        self.assertIn("im:chat.members:read", str(self.channel.replies[-1][1]))

    async def test_material_without_binding_does_not_fetch_placeholder_content(self) -> None:
        for content in (InteractiveContent(card={}), MergeForwardContent(loading=True)):
            with self.subTest(message_type=content.kind):
                await self.app.handle_message(
                    material_message(content, message_id=f"om_unbound_{content.kind}")
                )
                self.assertEqual(self.runtime.capture_calls, [])
                self.assertEqual(self.runtime.submit_calls, [])
                self.assertEqual(self.channel.fetch_quoted_calls, [])
                self.assertEqual(self.channel.fetch_inbound_calls, [])
                self.assertEqual(self.channel.download_resource_calls, [])
                self.assertIn("还没有会话", str(self.channel.replies[-1][1]))

    async def test_current_card_fallback_failure_and_identity_drift_do_not_submit(self) -> None:
        await self.binding()
        original = {"content": json.dumps(card_content("Unverified card body").card)}
        for fallback in (
            None,
            RuntimeError("resource unavailable"),
            QuotedContext(
                message_id="om_different",
                content_type="interactive",
                text="Different card",
            ),
            QuotedContext(
                message_id="om_placeholder",
                content_type="text",
                text="Different content type",
            ),
            QuotedContext(
                message_id="om_placeholder",
                content_type="interactive",
                text="",
            ),
            *(
                QuotedContext(
                    message_id="om_placeholder", content_type="interactive",
                    text="SDK-filled summary", raw=raw,
                )
                for raw in (
                    {"msg_type": "interactive", "chat_id": "oc_direct", "body": original},
                    {"message_id": "om_different", "msg_type": "interactive", "chat_id": "oc_direct", "body": original},
                    {"message_id": "om_placeholder", "msg_type": "interactive", "chat_id": "oc_other", "body": original},
                    {"message_id": "om_placeholder", "msg_type": "interactive", "body": original},
                    {"message_id": "om_placeholder", "msg_type": "text", "chat_id": "oc_direct", "body": original},
                )
            ),
        ):
            with self.subTest(fallback=fallback):
                self.channel.fetch_quoted_calls.clear()
                self.channel.replies.clear()
                self.channel.quoted_contexts["om_placeholder"] = fallback
                await self.app.handle_message(
                    material_message(
                        InteractiveContent(card={}),
                        message_id="om_placeholder",
                    )
                )
                self.assertEqual(self.channel.fetch_quoted_calls, ["om_placeholder"])
                self.assertEqual(self.runtime.submit_calls, [])
                self.assertEqual(self.channel.download_resource_calls, [])
                self.assertTrue(self.channel.replies)

    async def test_current_card_fallback_timeout_does_not_submit(self) -> None:
        binding = await self.binding()
        cancelled = asyncio.Event()

        async def never_returns(message_id: str) -> None:
            self.assertEqual(message_id, "om_slow_placeholder")
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with (
            patch.object(input_preparation, "_QUOTE_FETCH_TIMEOUT_SECONDS", 0.01),
            patch.object(
                self.channel, "fetch_quoted_context", side_effect=never_returns
            ) as fetch,
        ):
            await self.app.handle_message(
                material_message(
                    InteractiveContent(card={}),
                    message_id="om_slow_placeholder",
                )
            )
            fetch.assert_awaited_once_with("om_slow_placeholder")

        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.runtime.capture_calls, [binding.id])
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertEqual(self.channel.download_resource_calls, [])
        self.assertIn("本条消息未执行", str(self.channel.replies[-1][1]))

    async def test_unmentioned_group_material_does_not_prepare_or_submit(self) -> None:
        scope = FeishuScope("cli_test", "oc_group", ScopeKind.GROUP)
        await self.binding(scope)
        await self.app.handle_message(
            material_message(
                InteractiveContent(card={}),
                message_id="om_unmentioned",
                chat_id=scope.chat_id,
                chat_type="group",
                mentioned_bot=False,
            )
        )
        self.assertEqual(self.runtime.capture_calls, [])
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertEqual(self.channel.fetch_quoted_calls, [])
        self.assertEqual(self.channel.replies, [])

    async def test_creating_side_does_not_execute_close_from_material(self) -> None:
        binding = await self.binding()
        record = self.store.create_side_topic(
            app_id="cli_test",
            chat_id="oc_direct",
            source_message_id="om_source",
            parent_binding_id=binding.id,
            creator_id="ou_user",
            requires_mention=False,
        )
        self.store.set_side_topic_root(record.id, "om_side_root")
        await self.app.handle_message(
            material_message(
                card_content("/side close"),
                message_id="om_material_close",
                thread_id="omt_side",
                raw={"root_id": "om_side_root"},
            )
        )
        self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.CREATING)
        self.assertEqual(self.runtime.close_side_calls, [])
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertTrue(self.channel.replies)

    async def test_open_side_accepts_material_without_running_embedded_control(self) -> None:
        binding = await self.binding()
        self.store.assign_native_thread_id(binding.id, "native-parent")
        binding = self.store.get(binding.id)
        record = self.store.create_side_topic(
            app_id="cli_test",
            chat_id="oc_direct",
            source_message_id="om_side_source",
            parent_binding_id=binding.id,
            creator_id="ou_user",
            requires_mention=False,
        )
        self.store.set_side_topic_root(record.id, "om_side_root")
        self.store.open_side_topic(record.id, "omt_side")
        await self.runtime.create_side(
            side_id=record.id,
            binding=binding,
            cwd=self.project,
            creator_id="ou_user",
        )
        await self.runtime.attach_side_topic(
            side_id=record.id,
            topic_id="omt_side",
            root_message_id="om_side_root",
        )
        for content in (
            card_content("/side close\n$historical shared card"),
            forwarded_content(TextContent(text="/side close\n$historical discussion")),
        ):
            with self.subTest(message_type=content.kind):
                self.runtime.submit_side_calls.clear()
                await self.app.handle_message(
                    material_message(
                        content,
                        message_id=f"om_side_material_{content.kind}",
                        thread_id="omt_side",
                        raw={"root_id": "om_side_root"},
                    )
                )

                self.assertEqual(
                    len(self.runtime.submit_side_calls),
                    1,
                    msg=f"Expected one Side submission; replies: {self.channel.replies!r}",
                )
                call = self.runtime.submit_side_calls[0]
                text, context = plain_prompt_projection(call["input"])
                self.assertIn("/side close", text)
                self.assertNotIn("$historical", call["input"])
                self.assertFalse(call.get("skill_names"))
                self.assertEqual(json.loads(text.split("\n\n", 1)[1])["message_type"], content.kind)
                self.assertEqual(call["side_id"], record.id)
                self.assertEqual(call["admission"].thread_id, "native-side-1")
                self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.OPEN)
                self.assertEqual(self.runtime.close_side_calls, [])
                self.assertEqual(self.runtime.submit_calls, [])

    async def test_current_card_fallback_keeps_original_admission_across_binding_switch(self) -> None:
        first = await self.binding()
        self.runtime.enforce_active_submission = True
        started = asyncio.Event()
        finish = asyncio.Event()

        async def delayed_context(message_id: str) -> QuotedContext:
            self.assertEqual(message_id, "om_slow_card")
            started.set()
            await finish.wait()
            return QuotedContext(
                message_id=message_id,
                content_type="interactive",
                text="Visible recovered card",
                raw={
                    "message_id": message_id,
                    "msg_type": "interactive",
                    "chat_id": "oc_direct",
                    "body": {"content": json.dumps(card_content("Visible recovered card").card)},
                },
            )

        with patch.object(self.channel, "fetch_quoted_context", side_effect=delayed_context):
            pending = asyncio.create_task(
                self.app.handle_message(
                    material_message(InteractiveContent(card={}), message_id="om_slow_card")
                )
            )
            try:
                await asyncio.wait_for(started.wait(), timeout=1.0)
                second = await self.binding()
            finally:
                finish.set()
                await asyncio.wait_for(pending, timeout=1.0)

        self.assertNotEqual(first.id, second.id)
        self.assertEqual(self.runtime.capture_calls, [first.id])
        self.assertEqual(self.runtime.submit_calls, [])
        self.assertIn("active 会话已切换", str(self.channel.replies[-1][1]))
