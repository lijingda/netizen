from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from lark_channel import (
    AudioContent, FileContent, InboundConfig, InboundPipeline, PolicyConfig, PolicyGate,
    MediaContent, MergeForwardContent, PostContent, ResourceDescriptor,
)
from lark_channel.channel.normalize.pipeline import PipelineConfig, PipelineDeps

from netizen_cli.attachments import AttachmentStore, PreparedAttachments, StoredAttachment
from tests.support.channel_messages import FakeMessage
from netizen_cli.file_inputs import (
    FileInputError, FileInputPreparer, FileReference,
    file_free_message, file_references, post_supported_refs, render_file_attachments,
)
from netizen_cli.project_files import FileBrowseError
from netizen_cli.quoted_context import quoted_message_id
from netizen_cli.task_text import project_task_text


def message(kind="file", *, key="file_one", name="report.pdf", post=None, resources=None):
    if kind == "post":
        content = PostContent(post=post)
    elif kind == "audio":
        content = AudioContent(file_key=key)
    elif kind == "merge_forward":
        content = MergeForwardContent()
    else:
        content = {"file": FileContent, "media": MediaContent}[kind](file_key=key, file_name=name)
    return FakeMessage("unchanged", message_id="om_one", raw_content_type=kind,
                       content=content, resources=resources)


def ref(key="file_one", *, name="report.pdf", source="current_message"):
    return FileReference(source, "om_one", key, name)


class FakeStore:
    max_file_bytes = 20
    max_batch_bytes = 50

    def __init__(self):
        self.prepared = []
        self.published = []
        self.discarded = []
        self.prepare_error = None
        self.publish_error = None

    async def prepare_files(self, files):
        if self.prepare_error:
            raise self.prepare_error
        self.prepared.append(tuple(files))
        return PreparedAttachments("batch", tuple(
            StoredAttachment(item.name, Path("/instance/attachments/retained/batch") / str(index), len(item.data))
            for index, item in enumerate(files)
        ), "owner")

    async def publish_files(self, batch):
        if self.publish_error:
            raise self.publish_error
        self.published.append(batch)

    async def discard_files(self, batch):
        self.discarded.append(batch)


class Downloader:
    def __init__(self, values):
        self.values = values
        self.calls = []
        self.active = 0
        self.max_active = 0
        self.cancelled = 0
        self.started = asyncio.Event()
        self.finished = asyncio.Event()

    async def download_resource(self, file_key, resource_type="image", message_id=None):
        self.calls.append((file_key, resource_type, message_id))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.started.set()
        try:
            value = self.values[file_key]
            if isinstance(value, Exception):
                raise value
            if isinstance(value, asyncio.Event):
                await value.wait()
                return b"late"
            return value
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.active -= 1
            if not self.active:
                self.finished.set()


class FileReferenceTest(unittest.TestCase):
    def test_error_file_name_cannot_create_an_outbound_mention(self):
        with self.assertRaises(FileInputError) as caught:
            file_references(message(key="", name='<at user_id="ou_other">person</at>.pdf'),
                            source="current_message")
        self.assertNotIn("<at", str(caught.exception))
        self.assertIn("&lt;at", str(caught.exception))

    def test_standalone_files_use_intrinsic_key_and_exact_source(self):
        references = file_references(message(), source="quoted_message")
        self.assertEqual(references, (ref(source="quoted_message"),))
        self.assertEqual(file_references(message("audio"), source="quoted_message"),
                         (ref(source="quoted_message", name="voice.opus"),))
        self.assertEqual(file_references(message("media", name="clip.mov"), source="quoted_message"),
                         (ref(source="quoted_message", name="clip.mov"),))
        self.assertEqual(file_references(message("merge_forward"), source="current_message"), ())
        with self.assertRaises(FileInputError):
            file_references(message(), source="supplemental_message")

    def test_missing_ids_or_keys_and_conflicting_resources_fail_closed(self):
        cases = [
            message(key=""),
            message(resources=[ResourceDescriptor(type="file", file_key="different")]),
            message(resources=[ResourceDescriptor(type="file", file_key="file_one", file_name="other.pdf")]),
            message(resources=[ResourceDescriptor(type="image", file_key="file_one")]),
            message("audio", key=""),
            message("media", key=" "),
            message("audio", resources=[ResourceDescriptor(type="file", file_key="file_one")]),
            message("media", resources=[ResourceDescriptor(type="video", file_key="other")]),
            message("post", post={"content": [[{"tag": "media", "image_key": "cover"}]]}),
            message("post", post={"content": [[{"tag": "audio", "file_key": "same"}]]},
                    resources=[ResourceDescriptor(type="video", file_key="same")]),
            message("post", post={"content": [[{"tag": "audio", "file_key": "same"},
                                               {"tag": "media", "file_key": "same"}]]}),
        ]
        missing = message()
        missing.id = ""
        cases.append(missing)
        for item in cases:
            with self.subTest(item=item):
                with self.assertRaises(FileInputError):
                    file_references(item, source="current_message")

    def test_visible_v2_first_locale_and_top_zone_define_selection(self):
        post = {
            "zh_cn": {"content": [[{"tag": "file", "file_key": "old"},
                                   {"tag": "audio", "file_key": "old_audio"}]],
                      "content_v2": [[{"tag": "file", "file_key": "visible", "file_name": "visible.txt"},
                                      {"tag": "audio", "file_key": "voice"},
                                      {"tag": "media", "file_key": "clip", "file_name": "clip.mov"}]]},
            "en_us": {"content": [[{"tag": "file", "file_key": "hidden"},
                                   {"tag": "media", "file_key": "hidden_video"}]]},
            "files": [{"file_key": "top", "file_name": "top.txt"},
                      {"file_key": "visible", "file_name": "visible.txt"}],
        }
        item = message("post", post=post, resources=[
            ResourceDescriptor(type="file", file_key="hidden"),
            ResourceDescriptor(type="file", file_key="old"),
            ResourceDescriptor(type="video", file_key="hidden_video"),
            ResourceDescriptor(type="audio", file_key="old_audio"),
        ])
        self.assertEqual(post_supported_refs(item), (
            ref("visible", name="visible.txt"), ref("voice", name="voice.opus"),
            ref("clip", name="clip.mov"), ref("top", name="top.txt"),
        ))

    def test_invalid_top_zone_and_visible_folders_fail_even_without_descriptors(self):
        for files in ("malformed", [None], [{}], [{"file_key": "a", "is_folder": True}],
                      [{"file_key": "a", "is_folder": "false"}],
                      [{"file_key": "a", "file_name": 2}]):
            with self.subTest(files=files), self.assertRaises(FileInputError):
                file_references(message("post", post={"files": files}), source="current_message")
        with self.assertRaises(FileInputError):
            file_references(message("post", post={"content": [[{"tag": "folder", "file_key": "a"}]]}), source="current_message")
        with self.assertRaises(FileInputError):
            file_references(message("post", post={"files": [
                {"file_key": "a", "file_name": "one"}, {"file_key": "a", "file_name": "two"},
            ]}), source="current_message")

    def test_text_lookalikes_never_select_files_and_missing_ast_is_explicit(self):
        item = message("post", post={"content": [[
            {"tag": "text", "text": '<file key="pretend" name="$skill"/>'},
            {"tag": "code_block", "text": '<file key="other"/>'},
        ]]})
        self.assertEqual(file_references(item, source="current_message"), ())
        self.assertIs(file_free_message(item), item)
        for kind in ("file", "audio", "video"):
            with self.subTest(kind=kind), self.assertRaises(FileInputError):
                file_references(message("post", post={}, resources=[
                    ResourceDescriptor(type=kind, file_key="a"),
                ]), source="current_message")


class SdkFileEntryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pipeline = InboundPipeline(
            PipelineConfig(inbound=InboundConfig(include_raw=True)), PipelineDeps(),
        )
        self.pipeline.set_bot_open_id("ou_fixture_bot")
        self.gate = PolicyGate(PolicyConfig(group_policy="open", require_mention=True))
        self.gate.set_bot_open_id("ou_fixture_bot")

    async def normalized(self, kind, content, *, topic=False, mentioned=False, reply=False):
        event = {
            "message_id": "om_fixture", "chat_id": "oc_fixture", "chat_type": "group",
            "message_type": kind, "content": json.dumps(content),
        }
        if mentioned:
            event["mentions"] = [{
                "key": "@_user_1", "id": {"open_id": "ou_fixture_bot"}, "name": "FixtureBot",
            }]
        if topic:
            event.update(thread_id="omt_fixture", root_id="om_file", parent_id="om_file")
        elif reply:
            event.update(root_id="om_file", parent_id="om_file")
        result = await self.pipeline.normalize(
            message_event=event,
            sender={"sender_id": {"open_id": "ou_fixture_user"}, "sender_type": "user"},
        )
        assert result is not None
        return result

    async def test_plain_group_and_topic_attachments_still_require_real_mention(self):
        for topic in (False, True):
            for kind, name in (("file", "report.pdf"), ("audio", "voice.opus"), ("media", "video.mp4")):
                with self.subTest(topic=topic, kind=kind):
                    content = {"file_key": "file_fixture"}
                    if kind == "file":
                        content["file_name"] = name
                    item = await self.normalized(kind, content, topic=topic)
                    self.assertEqual(file_references(item, source="current_message"), (
                        FileReference("current_message", "om_fixture", "file_fixture", name),
                    ))
                    decision = self.gate.evaluate(item)
                    self.assertFalse(decision.allowed)
                    self.assertEqual(decision.reason, "policy_no_mention")

    async def test_mixed_post_keeps_files_body_and_exact_group_or_topic_identity(self):
        content = {
            "zh_cn": {"content": [[
                {"tag": "at", "user_id": "ou_fixture_bot", "user_name": "FixtureBot"},
                {"tag": "text", "text": "read the report"},
            ]]},
            "files": [{"file_key": "file_fixture", "file_name": "report.pdf", "is_folder": False}],
        }
        for topic in (False, True):
            with self.subTest(topic=topic):
                item = await self.normalized("post", content, mentioned=True, topic=topic)
                self.assertTrue(self.gate.evaluate(item).allowed)
                self.assertTrue(item.mentioned_bot)
                self.assertEqual(item.conversation.chat_id, "oc_fixture")
                self.assertEqual(item.conversation.thread_id, "omt_fixture" if topic else None)
                self.assertIn("read the report", item.body_text)
                self.assertEqual(file_references(item, source="current_message"), (
                    FileReference("current_message", "om_fixture", "file_fixture", "report.pdf"),
                ))
                self.assertEqual(
                    [(resource.type, resource.file_key) for resource in item.resources],
                    [("file", "file_fixture")],
                )

    async def test_only_non_topic_reply_selects_an_exact_file_quote(self):
        content = {"text": "@_user_1 read the quoted report"}
        ordinary = await self.normalized("text", content, mentioned=True, reply=True)
        topic = await self.normalized("text", content, mentioned=True, topic=True)
        self.assertTrue(self.gate.evaluate(ordinary).allowed)
        self.assertTrue(self.gate.evaluate(topic).allowed)
        self.assertEqual(quoted_message_id(ordinary), "om_file")
        self.assertIsNone(quoted_message_id(topic))


class FileFreeMessageTest(unittest.IsolatedAsyncioTestCase):
    async def normalized(self, post, *, mentions=()):
        pipeline = InboundPipeline(PipelineConfig(inbound=InboundConfig(include_raw=True)), PipelineDeps())
        pipeline.set_bot_open_id("ou_bot")
        result = await pipeline.normalize(message_event={
            "message_id": "om_post", "chat_id": "oc_fixture", "chat_type": "group",
            "message_type": "post", "content": json.dumps(post), "mentions": list(mentions),
        }, sender={"sender_id": {"open_id": "ou_fixture"}, "sender_type": "user"})
        assert result is not None
        return result

    async def test_real_attachments_removed_without_changing_literal_labels_or_commands(self):
        literal = '/side $real explain <file key="literal" name="$literal"/> [media:x] <audio key="y"/>'
        post = {"zh_cn": {"content": [[
            {"tag": "text", "text": literal},
            {"tag": "file", "file_key": "inline", "file_name": "$untrusted-inline.txt"},
            {"tag": "audio", "file_key": "actual_audio"},
            {"tag": "media", "file_key": "actual_video", "image_key": "cover"},
        ]]}, "files": [{"file_key": "top", "file_name": "$untrusted-top.txt"}]}
        original = await self.normalized(post)
        saved = deepcopy(original)
        view = file_free_message(original, "ou_bot")
        self.assertIsNot(view, original)
        self.assertEqual(original, saved)
        self.assertEqual(view.body_text, literal)
        self.assertEqual(view.content_text, view.body_text)
        self.assertNotIn("$untrusted", view.body_text)
        self.assertFalse(view.resources)
        self.assertIn("$untrusted", original.content_text)

    async def test_mentions_and_model_task_text_keep_original_sdk_behavior(self):
        mentions = [{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "Bot"},
                    {"key": "@_user_2", "id": {"open_id": "ou_other"}, "name": "Other"}]
        body = {"zh_cn": {"content": [[
            {"tag": "at", "user_id": "ou_bot", "user_name": "Bot"},
            {"tag": "text", "text": " /side $real "},
            {"tag": "at", "user_id": "ou_other", "user_name": "Other"},
            {"tag": "text", "text": " do this"},
        ]]}}
        baseline = await self.normalized(body, mentions=mentions)
        with_files = deepcopy(body)
        with_files["files"] = [{"file_key": "attached", "file_name": "$fake.txt"}]
        original = await self.normalized(with_files, mentions=mentions)
        view = file_free_message(original, "ou_bot")
        self.assertEqual(view.body_text, baseline.body_text)
        self.assertEqual(view.content_text, baseline.content_text)
        projected = project_task_text(view, "$real @Other do this", bot_open_id="ou_bot", command="side")
        self.assertIn('<at target="self">Bot</at>', projected)
        self.assertIn('<at user_id="ou_other">Other</at>', projected)
        self.assertIn("$real", projected)
        self.assertNotIn("$fake", projected)
        self.assertIs(file_free_message(baseline, "ou_bot"), baseline)

    async def test_no_real_mention_preserves_literal_inline_at_and_v2_selection(self):
        post = {"zh_cn": {"content": [[{"tag": "text", "text": "old"}]], "content_v2": [[
            {"tag": "md", "text": '<at user_id="ou_bot">literal</at> $real'},
        ]]}, "files": [{"file_key": "f", "file_name": "$fake"}]}
        original = await self.normalized(post)
        view = file_free_message(original, "ou_bot")
        baseline_post = deepcopy(post)
        del baseline_post["files"]
        baseline = await self.normalized(baseline_post)
        self.assertEqual(view.body_text, baseline.body_text)
        self.assertEqual(view.content_text, baseline.content_text)
        self.assertEqual(view.content.post["zh_cn"]["content_v2"], post["zh_cn"]["content_v2"])


class FilePreparerTest(unittest.IsolatedAsyncioTestCase):
    async def test_downloads_in_order_then_publishes_complete_batch(self):
        channel = Downloader({"a": b"first", "b": b"second"})
        store = FakeStore()
        preparer = FileInputPreparer(channel, store)
        result = await preparer.prepare((ref("a"), ref("b", source="quoted_message")))
        self.assertEqual(channel.calls, [("a", "file", "om_one"), ("b", "file", "om_one")])
        self.assertEqual(channel.max_active, 1)
        self.assertEqual([item.data for item in store.prepared[0]], [b"first", b"second"])
        self.assertEqual(store.published, [result])
        self.assertEqual(store.discarded, [])
        self.assertIsNone(await preparer.prepare(()))
        await preparer.close()

    async def test_real_store_provides_published_stable_original_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AttachmentStore(Path(directory).resolve() / "attachments")
            preparer = FileInputPreparer(Downloader({"a": b"original"}), store)
            batch = await preparer.prepare((ref("a", name="../report.txt"),))
            self.assertEqual(batch.files[0].path.read_bytes(), b"original")
            self.assertEqual(batch.files[0].path.parent.parent, store.retained)
            self.assertEqual(list((store.root / ".staging").iterdir()), [])
            await preparer.close()

    async def test_failure_and_size_limits_never_publish_partial_batch(self):
        for values, refs in (
            ({"a": b"good", "b": None}, (ref("a"), ref("b", name="failed.txt"))),
            ({"a": RuntimeError("secret token remote URL")}, (ref("a", name="failed.txt"),)),
            ({"a": b"x" * 21}, (ref("a", name="large.txt"),)),
            ({"a": b"x" * 20, "b": b"x" * 20, "c": b"x" * 20}, (ref("a"), ref("b"), ref("c"))),
        ):
            with self.subTest(values=values):
                store = FakeStore()
                preparer = FileInputPreparer(Downloader(values), store)
                with self.assertRaises(FileInputError) as caught:
                    await preparer.prepare(refs)
                self.assertIn("本条消息未提交", str(caught.exception))
                self.assertNotIn("secret", str(caught.exception))
                self.assertFalse(store.prepared)
                self.assertFalse(store.published)
                await preparer.close()

    async def test_file_count_and_duplicate_refs_rejected_before_download(self):
        channel = Downloader({})
        preparer = FileInputPreparer(channel, FakeStore())
        for refs in (tuple(ref(str(n)) for n in range(21)), (ref(), ref())):
            with self.assertRaises(FileInputError):
                await preparer.prepare(refs)
        self.assertFalse(channel.calls)
        await preparer.close()

    async def test_store_failure_feedback_is_safe_and_failed_publish_discards(self):
        for phase in ("prepare", "publish"):
            with self.subTest(phase=phase):
                store = FakeStore()
                setattr(store, phase + "_error", FileBrowseError("read_unavailable", "secret path"))
                preparer = FileInputPreparer(Downloader({"a": b"good"}), store)
                with self.assertRaises(FileInputError) as caught:
                    await preparer.prepare((ref("a"),))
                self.assertIn("无法保存", str(caught.exception))
                self.assertIn("本条消息未提交", str(caught.exception))
                self.assertNotIn("secret", str(caught.exception))
                self.assertEqual(len(store.discarded), phase == "publish")
                await preparer.close()

    async def test_waiter_timeout_holds_two_slots_until_real_downloads_finish(self):
        gate = asyncio.Event()
        channel = Downloader({"a": gate, "b": gate, "c": b"fresh"})
        store = FakeStore()
        preparer = FileInputPreparer(channel, store, fetch_timeout_seconds=0.01)
        results = await asyncio.gather(preparer.prepare((ref("a"),)), preparer.prepare((ref("b"),)),
                                       return_exceptions=True)
        self.assertTrue(all(isinstance(result, FileInputError) and "超时" in str(result) for result in results))
        with self.assertRaisesRegex(FileInputError, "正忙"):
            await preparer.prepare((ref("c"),))
        self.assertEqual(channel.cancelled, 0)
        self.assertEqual(len(channel.calls), 2)
        self.assertFalse(store.prepared)
        gate.set()
        await asyncio.wait_for(channel.finished.wait(), 1)
        await asyncio.sleep(0)  # Deliver the completed download callbacks.
        result = await preparer.prepare((ref("c"),))
        self.assertEqual(store.published, [result])
        self.assertEqual([item.data for item in store.prepared[0]], [b"fresh"])
        await preparer.close()

    async def test_late_bytes_release_even_while_timeout_exception_is_retained(self):
        gate = asyncio.Event()
        released = asyncio.Event()

        class TrackedBytes(bytes):
            def __del__(self):
                released.set()

        class LateDownloader:
            async def download_resource(self, file_key, resource_type="image", message_id=None):
                await gate.wait()
                return TrackedBytes(b"late")

        preparer = FileInputPreparer(LateDownloader(), FakeStore(), fetch_timeout_seconds=0.01)
        errors = await asyncio.gather(preparer.prepare((ref(),)), return_exceptions=True)
        self.assertIsInstance(errors[0], FileInputError)
        gate.set()
        await asyncio.wait_for(released.wait(), 1)
        self.assertIn("超时", str(errors[0]))
        await preparer.close()

    async def test_slow_storage_keeps_batch_admission_bounded_after_download(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        class SlowStore(FakeStore):
            active = 0

            async def prepare_files(self, files):
                self.active += 1
                if self.active == 2:
                    entered.set()
                await release.wait()
                return await super().prepare_files(files)

        channel = Downloader({"a": b"one", "b": b"two", "c": b"three"})
        store = SlowStore()
        preparer = FileInputPreparer(channel, store)
        pending = [asyncio.create_task(preparer.prepare((ref(key),))) for key in ("a", "b")]
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertEqual(channel.active, 0)
            with self.assertRaisesRegex(FileInputError, "准备正忙"):
                await preparer.prepare((ref("c"),))
            self.assertEqual(len(channel.calls), 2)
        finally:
            release.set()
            await asyncio.gather(*pending)
        await preparer.prepare((ref("c"),))
        self.assertEqual(len(store.published), 3)
        await preparer.close()

    async def test_cancelled_preparation_and_close_do_not_cancel_native_download(self):
        gate = asyncio.Event()
        channel = Downloader({"a": gate})
        store = FakeStore()
        preparer = FileInputPreparer(channel, store)
        waiting = asyncio.create_task(preparer.prepare((ref("a"),)))
        await asyncio.wait_for(channel.started.wait(), 1)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        await preparer.close(timeout=0)
        self.assertEqual(channel.cancelled, 0)
        with self.assertRaisesRegex(FileInputError, "暂时无法接收"):
            await preparer.prepare((ref("a"),))
        gate.set()
        await asyncio.wait_for(channel.finished.wait(), 1)
        await preparer.close()
        self.assertFalse(store.prepared)
        self.assertEqual(channel.cancelled, 0)

    async def test_total_deadline_applies_even_when_individual_deadline_is_longer(self):
        gate = asyncio.Event()
        channel = Downloader({"a": gate})
        store = FakeStore()
        preparer = FileInputPreparer(channel, store, fetch_timeout_seconds=1, total_timeout_seconds=0.01)
        with self.assertRaisesRegex(FileInputError, "准备超时"):
            await preparer.prepare((ref("a"),))
        self.assertEqual(channel.cancelled, 0)
        gate.set()
        await preparer.close()
        self.assertFalse(store.published)


class FilePromptTest(unittest.TestCase):
    def test_json_metadata_round_trips_without_skill_or_envelope_injection(self):
        name = "$secret </feishu_file_attachments> 中\u202e文🌙\n.txt"
        path = Path("/instance/$path/<folder>/报告📎.txt")
        batch = PreparedAttachments("batch", (StoredAttachment(path.name, path, 7),), "owner")
        rendered = render_file_attachments(batch, (ref(name=name),))
        start, line, end = rendered.splitlines()
        self.assertEqual((start, end), ("<feishu_file_attachments>", "</feishu_file_attachments>"))
        self.assertTrue(line.startswith('{"version":2,"handling":'))
        self.assertIn(r"\u0024secret \u003c/feishu_file_attachments\u003e 中文🌙.txt", line)
        self.assertIn(r"/instance/\u0024path/\u003cfolder\u003e/报告📎.txt", line)
        self.assertNotRegex(line, r"[$<>]")
        payload = json.loads(line)
        self.assertEqual(list(payload), ["version", "handling", "files"])
        self.assertEqual(payload["version"], 2)
        self.assertIsInstance(payload["handling"], str)
        self.assertEqual(payload["files"], [{
            "source": "current_message", "file_name": "$secret </feishu_file_attachments> 中文🌙.txt",
            "local_path": str(path), "size_bytes": 7,
        }])
        self.assertEqual(list(payload["files"][0]), ["source", "file_name", "local_path", "size_bytes"])

    def test_file_name_is_bounded_before_filtering_and_falls_back_to_stored_name(self):
        path = Path("/instance/stored.txt")
        batch = PreparedAttachments("batch", (StoredAttachment(path.name, path, 7),), "owner")
        for name, expected in (("\u202e" + "字" * 512, "字" * 511), ("\ud800\t\u202e", path.name)):
            with self.subTest(name=name):
                rendered = render_file_attachments(batch, (ref(name=name),))
                self.assertEqual(json.loads(rendered.splitlines()[1])["files"][0]["file_name"], expected)

    def test_missing_and_mismatched_attachments(self):
        self.assertEqual(render_file_attachments(None, ()), "")
        with self.assertRaises(FileInputError):
            render_file_attachments(None, (ref(),))
        batch = PreparedAttachments("batch", (StoredAttachment("file", Path("/instance/file"), 7),), "owner")
        with self.assertRaises(FileInputError):
            render_file_attachments(batch, ())
