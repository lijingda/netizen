from __future__ import annotations

import asyncio
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from lark_channel import FeishuChannelError, FeishuChannelErrorCode

from netizen_cli import result_images
from netizen_cli.markdown_images import image_tokens, parse_markdown
from netizen_cli.result_images import image_placeholders, images_as_text, prepare_result_images


PNG = b"\x89PNG\r\n\x1a\n" + b"fixture"


class ImagesAsTextTest(unittest.TestCase):
    def test_replaces_only_images_without_feishu_keys(self):
        source = (
            "![架构图](/tmp/a.png) ![](assets/b.png) "
            "![远程](https://example.com/c.png) ![](file:///tmp/d%20e.png) "
            "![已有](img_v3_existing) `![示例](chart.png)`\n\n"
            "```md\n![示例](fenced.png)\n```"
        )
        self.assertEqual(images_as_text(source, "不显示图片"), (
            "〔图片：架构图；不显示图片〕 〔图片：b.png；不显示图片〕 "
            "〔图片：[远程](https://example.com/c.png)；不显示图片〕 〔图片：d e.png；不显示图片〕 "
            "![已有](img_v3_existing) `![示例](chart.png)`\n\n"
            "```md\n![示例](fenced.png)\n```"
        ))

    def test_no_replacement_preserves_original_text(self):
        for source in ("plain text\n", "![已有](img_v3_existing)\n", "`![示例](a.png)`\n"):
            with self.subTest(source=source):
                self.assertIs(images_as_text(source, "不显示图片"), source)


class ResultImagesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.channel = SimpleNamespace(upload_media=AsyncMock(return_value="img_v3_preview"))

    def image(self, name: str = "chart.png", body: bytes = PNG) -> Path:
        path = self.root / name
        path.write_bytes(body)
        return path

    async def prepare(self, text: str) -> str:
        return await prepare_result_images(self.channel, text, cwd=self.root)

    async def test_local_path_with_question_mark_or_hash_is_a_literal_file_name(self) -> None:
        for name in ("截图#1.png", "chart?v=2.png"):
            with self.subTest(name=name):
                self.channel.upload_media.reset_mock()
                self.image(name)
                self.assertEqual(await self.prepare(f"![图]({name})"), "![图](img_v3_preview)")
                self.channel.upload_media.assert_awaited_once()

    async def test_reads_referenced_local_image_once_without_any_files_manifest(self) -> None:
        chart = self.image("chart (1).png")
        self.image("unused.png")
        text = (
            "# Report\n\nBefore ![图](<chart (1).png>) after.\n"
            f"![再看]({chart.as_uri()})\n"
            "`![example](unused.png)`\n[download](chart.png)\n"
        )
        answer = await self.prepare(text)
        self.assertEqual(answer, (
            "# Report\n\nBefore ![图](img_v3_preview) after.\n"
            "![再看](img_v3_preview)\n"
            "`![example](unused.png)`\n[download](chart.png)\n"
        ))
        self.channel.upload_media.assert_awaited_once()
        call = self.channel.upload_media.await_args
        self.assertEqual(call.kwargs, {"kind": "image"})
        self.assertEqual((call.args[0].kind, call.args[0].buffer), ("buffer", PNG))

    async def test_absolute_path_does_not_require_a_cwd_and_relative_path_does(self) -> None:
        chart = self.image()
        answer = await prepare_result_images(
            self.channel, f"![图]({chart}) ![relative](chart.png)", cwd=None,
        )
        self.assertIn("![图](img_v3_preview)", answer)
        self.assertIn("relative", answer)
        self.assertIn("目录", answer)
        self.channel.upload_media.assert_awaited_once()

    async def test_uploaded_keys_replay_only_successful_parsed_targets_in_both_renderers(self):
        self.image("my chart.png")
        for first in ("![图](<my chart.png>)", "![图][r]"):
            with self.subTest(first=first):
                self.channel.upload_media.reset_mock()
                source = (f"{first} ![同图](my%20chart.png) ![别名](./my%20chart.png) "
                          "![已有](img_old) ![缺失](missing.png) ![远程](https://example.org/a.png)")
                if first.endswith("[r]"):
                    source += "\n\n[r]: <my chart.png>"
                uploaded = {}
                prepared = await prepare_result_images(self.channel, source, cwd=self.root, uploaded=uploaded)
                self.channel.upload_media.assert_awaited_once()
                self.assertEqual(uploaded, {"my%20chart.png": "img_v3_preview", "./my%20chart.png": "img_v3_preview"})
                expected = ("![图](img_v3_preview) ![同图](img_v3_preview) ![别名](img_v3_preview) "
                            "![已有](img_old) 〔图片：缺失；略〕 〔图片：[远程](https://example.org/a.png)；略〕")
                self.assertEqual(images_as_text(source, "略", keys=uploaded), expected)
                self.assertEqual(image_placeholders(source, "略", keys=uploaded), expected)
                self.assertEqual(prepared.count("img_v3_preview"), 3)

    async def test_existing_keys_and_code_are_not_read_or_rewritten(self) -> None:
        for text in (
            "![已有](img_v3_existing)\n",
            "![已有](<img_v3_existing>)\n",
            "![已有][image]\n\n[image]: img_v3_existing\n",
            "`![示例](chart.png)`\n",
            "plain text\n\n[download](chart.png)\n",
        ):
            with self.subTest(text=text), patch.object(
                result_images, "_read_image", side_effect=AssertionError("unexpected read"),
            ):
                self.assertEqual(await self.prepare(text), text)
        self.channel.upload_media.assert_not_awaited()

    async def test_unsupported_images_are_replaced_without_reading_or_uploading(self) -> None:
        for target in (
            "data:image/png;base64,AAAA", "data:text/html,example", "file://host/tmp/a.png",
            "file:///tmp/a.png?query", "ftp://host/b.png", "//host/c.png",
            "javascript:alert(1)", "vbscript:example", "custom+image://host/image",
        ):
            with self.subTest(target=target), patch.object(result_images, "_local_path") as local:
                source = f"![图片说明]({target})"
                self.assertEqual(images_as_text(source, "不显示图片"), "〔图片：图片说明；不显示图片〕")
                self.assertEqual(await self.prepare(source), "〔图片：图片说明；预览暂不可用：不支持此图片地址〕")
                local.assert_not_called()
        self.channel.upload_media.assert_not_awaited()

    async def test_image_references_are_replaced_without_leaving_the_definition(self) -> None:
        for target in (
            "javascript:alert(1)", "vbscript:example", "file://host/a.png", "data:text/html,example",
            "https://example.org/a.png?x=1&y=2",
        ):
            network = target.startswith("https:")
            label = f"[r]({target})" if network else "r"
            reason = "不下载网络图片" if network else "不支持此图片地址"
            for reference in ("![r][r]", "![r][]", "![r]"):
                with self.subTest(target=target, reference=reference):
                    source = f"{reference}\n\n[r]: <{target}>"
                    self.assertEqual(images_as_text(source, "不显示图片"), f"〔图片：{label}；不显示图片〕")
                    self.assertEqual(await self.prepare(source), f"〔图片：{label}；预览暂不可用：{reason}〕")
        self.channel.upload_media.assert_not_awaited()

    async def test_local_image_references_upload_once_and_keep_shared_links(self) -> None:
        chart = self.image()
        source = f"![图][r] ![r] [查看][r]\n\n[r]: <{chart.as_uri()}>"
        self.assertEqual(await self.prepare(source), (
            f"![图](img_v3_preview) ![r](img_v3_preview) [查看]({chart.as_uri()})"
        ))
        self.channel.upload_media.assert_awaited_once()

    async def test_uploaded_image_keeps_literal_query_strings_in_surrounding_links(self) -> None:
        self.image()
        answer = await self.prepare(
            "[报告](https://example.com/report?x=1&y=2) ![图](chart.png) "
            "[下载](<https://example.com/a (1).png?x=1&y=2>)"
        )
        self.assertEqual(answer, (
            "[报告](https://example.com/report?x=1&y=2) ![图](img_v3_preview) "
            "[下载](<https://example.com/a (1).png?x=1&y=2>)"
        ))
        self.channel.upload_media.assert_awaited_once()

    async def test_network_placeholders_preserve_destinations_without_nested_links(self) -> None:
        url = "https://example.com/a%20b(2).png?x=1&y=2#figure"
        source = (
            f"![]({url}) ![**标题**](http://host/chart.png) "
            "[![badge](https://img/x.svg)](https://site) ![](https://example.com)"
        )
        answer = await self.prepare(source)
        detail = "预览暂不可用：不下载网络图片"
        self.assertEqual(answer, (
            f"〔图片：[a b(2).png]({url})；{detail}〕 "
            f"〔图片：[**标题**](http://host/chart.png)；{detail}〕 "
            f"[〔图片：badge；{detail}〕](https://site) "
            f"〔图片：[图片](https://example.com)；{detail}〕"
        ))
        self.assertIn(f"[a b(2).png]({url})", images_as_text(source, "不显示图片"))
        self.channel.upload_media.assert_not_awaited()

    async def test_only_image_syntax_changes_in_a_mixed_document(self) -> None:
        self.image()
        url = "<https://example.org/a (1).png?x=1&y=2>"
        remote = f'![远程](  {url} "drop title" )'
        local = '![本地](chart.png "drop title")'
        missing = "![缺失](missing.png)"
        source = (
            "标题\n====\n\n第一行  \n第二行 &lt;b&gt; &nbsp;\n"
            '<text_tag color="blue">标签</text_tag> <font color="green">文字</font> '
            '<at id="ou_example"></at>\n\n'
            f"* *强调* {remote}\n\n+ {local}\n\n"
            "| 列一   |列二|\n| --- |---|\n|  x |![已有](<img_v3_existing> 'key title')|\n\n"
            "[报告](https://host/a(1)?x=1&y=2) <https://host/?x=1&y=2>\n\n"
            f"    {remote}\n\n~~~md\n{local}\n~~~\n\n"
            f"结尾 {missing}  \n\n"
        )
        a, b, c = source.index(remote), source.index(local), source.index(missing)

        def expected(first, second, third):
            return (
                source[:a] + first + source[a + len(remote):b] + second
                + source[b + len(local):c] + third + source[c + len(missing):]
            )

        self.assertEqual(images_as_text(source, "略"), expected(
            f"〔图片：[远程]({url})；略〕", "〔图片：本地；略〕", "〔图片：缺失；略〕",
        ))
        self.assertEqual(await self.prepare(source), expected(
            f"〔图片：[远程]({url})；预览暂不可用：不下载网络图片〕",
            "![本地](img_v3_preview)", "〔图片：缺失；预览暂不可用：图片文件不存在〕",
        ))
        self.channel.upload_media.assert_awaited_once()

    async def test_identical_images_are_distinguished_from_code_and_each_other(self) -> None:
        self.image()
        image = "![图](chart.png)"
        source = f"> `{image}` {image}  {image} `{image}`\n"
        for actual, replacement in (
            (images_as_text(source, "略"), "〔图片：图；略〕"),
            (await self.prepare(source), "![图](img_v3_preview)"),
        ):
            self.assertEqual(actual, f"> `{image}` {replacement}  {replacement} `{image}`\n")
        self.channel.upload_media.assert_awaited_once()

    async def test_labels_use_inert_characters_in_alt_and_filename(self) -> None:
        self.image()
        alt = "  a [b](c)   <d>|`e`  "
        label = "a ［b］(c) ＜d＞｜ˋeˋ"
        url = "https://host/%5Bb%5D%3Cd%3E%7C%60.png"
        source = f"![{alt}](chart.png) ![{alt}]({url}) ![]({url})"
        for actual, first, detail in (
            (images_as_text(source, "略"), f"〔图片：{label}；略〕", "略"),
            (await self.prepare(source), f"![{label}](img_v3_preview)", "预览暂不可用：不下载网络图片"),
        ):
            self.assertEqual(actual, (
                f"{first} 〔图片：[{label}]({url})；{detail}〕 "
                f"〔图片：[［b］＜d＞｜ˋ.png]({url})；{detail}〕"
            ))

    async def test_unmappable_images_use_whole_document_rendering(self) -> None:
        image = "![r](https://host/x.png)"
        for source, expected in (
            ("> before ![multi\n> line](https://host/x.png) after\n", "> before {multi} after"),
            ("![r][r]\n\n[r]: https://host/x.png", "{r}"),
            ("![r]\n\n[r]: https://host/x.png", "{r}"),
            (f"before  \r\n{image}\r\n", "before\\\n{r}"),
            (f"a\0 {image}\n", "a� {r}"),
        ):
            with self.subTest(source=source):
                for actual, detail in (
                    (images_as_text(source, "略"), "略"),
                    (await self.prepare(source), "预览暂不可用：不下载网络图片"),
                ):
                    self.assertEqual(actual, expected.format(
                        r=f"〔图片：[r](https://host/x.png)；{detail}〕",
                        multi=f"〔图片：[multi line](https://host/x.png)；{detail}〕",
                    ))
                    self.assertFalse(list(image_tokens(parse_markdown(actual)[0])))

    async def test_inline_image_replacements_in_context(self) -> None:
        self.image()
        for target in (
            "chart.png", "missing.png", "img_v3_existing", "javascript:alert(1)",
            "<https://host/a (1).png?x=1&y=2>", r"http://host/a\(1\)?x=1&amp;y=2",
        ):
            for alt in ("", "a  b", "[link](ref)", "outer ![inner](x.png)"):
                image = f'![{alt}]({target} "title")'
                for prefix, suffix in (
                    ("| A | B |\n|---|---|\n|  one |", "  |\n"),
                    ("+ first\n  * nested ", "\n"), ("* item ", "  \n"),
                    ("> quote ", "  \n"), ("before **", "** after\n"),
                    ("[", "](https://outer/x?a=1&b=2)\n"),
                ):
                    with self.subTest(target=target, alt=alt, prefix=prefix):
                        source = prefix + image + suffix
                        for actual, upload in ((images_as_text(source, "略"), False), (await self.prepare(source), True)):
                            self.assertTrue(actual.startswith(prefix) and actual.endswith(suffix), actual)
                            body = actual[len(prefix):-len(suffix)]
                            keys = [t.attrGet("src") for t in image_tokens(parse_markdown(actual)[0])]
                            if target == "img_v3_existing":
                                self.assertEqual(body, image)
                                self.assertEqual(keys, [target])
                            elif upload and target == "chart.png":
                                self.assertEqual(keys, ["img_v3_preview"])
                            else:
                                self.assertEqual(keys, [])
                                self.assertTrue(body.startswith("〔图片：") and body.endswith("〕"), body)
                                if target.startswith(("<https:", "http:")):
                                    self.assertEqual(f"]({target})" in body, prefix != "[", body)

    async def test_ambiguous_or_transformed_gfm_source_rewrites_every_image_once(self) -> None:
        self.image()
        for source in (
            "| A | B |\n|---|---|\n| ![a](chart.png) | ![a](chart.png) |",
            "| A | B |\n|---|---|\n| ![a\\|b](chart.png) | ![b](chart.png) |",
            "- [x] task ![a](chart.png) and ![b](chart.png)\n",
        ):
            with self.subTest(source=source):
                self.channel.upload_media.reset_mock()
                text = images_as_text(source, "略")
                self.assertEqual(text.count("〔图片："), 2)
                self.assertFalse(list(image_tokens(parse_markdown(text)[0])))
                result = await self.prepare(source)
                self.assertEqual(
                    [t.attrGet("src") for t in image_tokens(parse_markdown(result)[0])],
                    ["img_v3_preview", "img_v3_preview"],
                )
                self.channel.upload_media.assert_awaited_once()

    async def test_mixed_result_keeps_only_uploaded_and_existing_keys(self) -> None:
        self.image()
        answer = await self.prepare(
            "![本地](chart.png) ![远程](https://example.com/image.png) ![已有](img_v3_existing) "
            "`![示例](source.png)`\n\n```md\n![示例](fenced.png)\n```"
        )
        tokens, _ = parse_markdown(answer)
        self.assertEqual([token.attrGet("src") for token in image_tokens(tokens)],
                         ["img_v3_preview", "img_v3_existing"])
        self.assertIn("〔图片：[远程](https://example.com/image.png)；预览暂不可用：不下载网络图片〕", answer)
        self.assertIn("`![示例](source.png)`", answer)
        self.assertIn("```md\n![示例](fenced.png)\n```", answer)
        self.channel.upload_media.assert_awaited_once()

    async def test_file_problems_have_distinct_reasons_without_uploading(self) -> None:
        self.image("bad.png", b"not image bytes")
        self.image("empty.png", b"")
        with self.image("large.png").open("ab") as oversized:
            oversized.truncate(12 * 1024 * 1024)
        answer = await self.prepare(
            "before ![A](bad.png) ![B](.) ![C](missing.png) ![D](empty.png) ![E](large.png) after",
        )
        self.assertTrue(answer.startswith("before "))
        self.assertTrue(answer.endswith(" after"))
        for label, reason in [
            ("A", "格式"), ("B", "普通文件|目录"), ("C", "不存在"), ("D", "空"), ("E", "10 MiB"),
        ]:
            with self.subTest(label=label):
                self.assertRegex(answer, rf"{label}[^〕]*(?:{reason})[^〕]*〕")
        self.assertIn(str(12 * 1024 * 1024), answer.replace(",", ""))
        self.assertNotIn(str(self.root), answer)
        self.channel.upload_media.assert_not_awaited()

    async def test_permission_failure_uses_safe_local_reason(self) -> None:
        with patch.object(result_images, "_read_image", side_effect=PermissionError("private path")):
            answer = await self.prepare("![A](denied.png)")
        self.assertRegex(answer, "权限|无权")
        self.assertNotIn("private path", answer)
        self.channel.upload_media.assert_not_awaited()

    async def test_upload_failure_is_shared_by_duplicates_and_isolated_from_other_images(self) -> None:
        self.image("first.png")
        self.image("second.png", PNG + b"second")

        async def upload(source, *, kind):
            if source.buffer == PNG:
                raise FeishuChannelError(
                    FeishuChannelErrorCode.UPLOAD_FAILED, "private upload details",
                    context={"raw_code": 99991400, "raw_msg": "private server details"},
                )
            return "img_v3_second"

        self.channel.upload_media.side_effect = upload
        answer = await self.prepare("Before ![A](first.png) ![B](./first.png) ![C](second.png) after")
        for label in ("A", "B"):
            self.assertRegex(answer, rf"{label}[^〕]*限流[^〕]*〕")
        self.assertIn("![C](img_v3_second)", answer)
        self.assertNotIn("private", answer)
        self.assertEqual(self.channel.upload_media.await_count, 2)

    async def test_feishu_rejection_preserves_numeric_business_code(self) -> None:
        self.image()
        self.channel.upload_media.side_effect = FeishuChannelError(
            FeishuChannelErrorCode.UPLOAD_FAILED, "private diagnostic",
            context={"raw_code": 234039, "raw_msg": "private server details"},
        )
        answer = await self.prepare("![A](chart.png)")
        self.assertIn("分辨率", answer)
        self.assertIn("234039", answer)
        self.assertNotIn("private", answer)

    async def test_unknown_upload_error_exposes_only_upload_failure(self) -> None:
        self.image()
        self.channel.upload_media.side_effect = RuntimeError("private transport details")
        answer = await self.prepare("![A](chart.png)")
        self.assertIn("上传", answer)
        self.assertNotIn("不存在", answer)
        self.assertNotIn("private", answer)

    async def test_reports_known_transport_failures_without_the_sdk_error_message(self) -> None:
        self.image()
        for cause, reason in [(ConnectionError("private URL"), "连接"), (TimeoutError("private URL"), "请求超时")]:
            with self.subTest(reason=reason):
                self.channel.upload_media.side_effect = FeishuChannelError(
                    FeishuChannelErrorCode.UPLOAD_FAILED, "private SDK details", cause=cause,
                )
                answer = await self.prepare("![图](chart.png)")
                self.assertIn(reason, answer)
                self.assertNotIn("private", answer)

    async def test_empty_labels_fall_back_to_each_reference_basename(self) -> None:
        first = self.image("source.png")
        alias = self.root / "alias [draft](review).png"
        alias.symlink_to(first)
        self.channel.upload_media.side_effect = RuntimeError("upload error")
        named_alias = self.root / "figure#1?final.png"
        named_alias.symlink_to(first)
        answer = await self.prepare(
            f"![]({first.as_uri()}) ![  ]({alias.as_uri()}) ![]({named_alias.name}) "
            f"![👨‍💻]({first.as_uri()})"
        )
        tokens, _ = parse_markdown(answer)
        children = next(token.children for token in tokens if token.type == "inline")
        self.assertEqual([child.type for child in children], ["text"])
        self.assertIn("图片：source.png", children[0].content)
        self.assertIn("图片：alias ［draft］(review).png", children[0].content)
        self.assertIn(f"图片：{named_alias.name}", children[0].content)
        self.assertIn("图片：👨‍💻", children[0].content)
        self.assertNotIn(str(self.root), answer)
        self.channel.upload_media.assert_awaited_once()

    async def test_long_filename_placeholders_preserve_the_distinguishing_suffix(self) -> None:
        prefix = "a" * 220
        first = f"{prefix}-raw.png"
        second = f"{prefix}-json.png"
        oversized = "x" * 1000 + "-end.png"
        answer = await self.prepare(f"![]({first}) ![ ]({second}) ![]({oversized})")
        self.assertIn(first, answer)
        self.assertIn(second, answer)
        self.assertIn("-end.png", answer)
        self.assertLess(len(answer), len(oversized))
        self.channel.upload_media.assert_not_awaited()

    async def test_only_first_twenty_distinct_paths_are_attempted(self) -> None:
        for index in range(21):
            self.image(f"{index}.png")
        refs = [f"![{index}]({index}.png)" for index in range(21)]
        refs.append("![repeat](./0.png)")
        answer = await self.prepare(" ".join(refs))
        self.assertEqual(answer.count("(img_v3_preview)"), 21)
        self.assertIn("![repeat](img_v3_preview)", answer)
        self.assertRegex(answer, r"图片：20[^〕]*20 张")
        self.assertEqual(self.channel.upload_media.await_count, 20)

    async def test_per_image_limit_remains_available_after_fifty_mib(self) -> None:
        body = PNG.ljust(10 * 1024 * 1024, b"0")
        with patch.object(result_images, "_read_image", return_value=body):
            answer = await self.prepare(" ".join(f"![{i}]({i}.png)" for i in range(6)))
        self.assertEqual(answer.count("(img_v3_preview)"), 6)
        self.assertEqual(self.channel.upload_media.await_count, 6)

    async def test_three_uploads_in_flight_and_reverse_completions_keep_markdown_order(self) -> None:
        started = [asyncio.Event() for _ in range(4)]
        release = [asyncio.Event() for _ in range(4)]
        active = peak = 0
        for i in range(4):
            self.image(f"{i}.png", PNG + bytes([i]))

        async def upload(source, *, kind):
            nonlocal active, peak
            i = source.buffer[-1]
            active += 1
            peak = max(peak, active)
            started[i].set()
            try:
                await release[i].wait()
                return f"img_key_{i}"
            finally:
                active -= 1

        self.channel.upload_media.side_effect = upload
        answer_task = asyncio.create_task(self.prepare(" ".join(f"![{i}]({i}.png)" for i in range(4))))
        try:
            async with asyncio.timeout(3):
                await asyncio.gather(*(event.wait() for event in started[:3]))
                self.assertFalse(started[3].is_set())
                release[2].set()
                await started[3].wait()
        finally:
            for event in reversed(release):
                event.set()
            answer = await answer_task
        self.assertEqual(peak, 3)
        self.assertEqual(answer, " ".join(f"![{i}](img_key_{i})" for i in range(4)))

    async def test_deadlines_distinguish_upload_read_and_queue_and_keep_success(self) -> None:
        for batch in (True, False):
            with self.subTest(batch=batch):
                # Move the event-loop clock only after all three slots reach the chosen stage.
                reading, uploading, occupied = (asyncio.Event() for _ in range(3))
                never = asyncio.Event()
                loop = asyncio.get_running_loop()
                clock = loop.time
                shift = 0

                async def read(fn, *args):
                    if fn is not result_images._read_image:
                        return fn(*args)
                    path, _limit = args
                    if path.stem == "r":
                        reading.set()
                        await never.wait()
                    return PNG + path.stem.encode()

                async def upload(source, *, kind):
                    stem = source.buffer[len(PNG):].decode()
                    if stem == "cancelled":
                        raise asyncio.CancelledError
                    if stem in ("u", "v"):
                        (uploading if stem == "u" else occupied).set()
                        await never.wait()
                    return f"img_key_{stem}"

                self.channel.upload_media.side_effect = upload
                with (
                    patch.object(loop, "time", new=lambda: clock() + shift),
                    patch.object(asyncio, "to_thread", new=read),
                    patch.object(result_images, "_UPLOAD_TIMEOUT_SECONDS", 30.0 if batch else 4.0),
                ):
                    refs = " ".join(f"![{i}]({i}.png)" for i in ("cancelled", "ok", "r", "u", "v", "q"))
                    task = asyncio.create_task(self.prepare(refs))
                    try:
                        async with asyncio.timeout(3):
                            await asyncio.gather(reading.wait(), uploading.wait(), occupied.wait())
                        shift = 11 if batch else 5
                        answer = await asyncio.wait_for(task, 2)
                    finally:
                        never.set()
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                self.assertIn("![ok](img_key_ok)", answer)
                self.assertRegex(answer, r"图片：cancelled[^〕]*取消[^〕]*〕")
                self.assertRegex(answer, r"图片：r[^〕]*读[^〕]*〕")
                self.assertRegex(answer, r"图片：u[^〕]*上传[^〕]*〕")
                if batch:
                    self.assertRegex(answer, r"图片：q[^〕]*(未开始|排队)")
                    self.assertIn("10 秒", answer)
                else:
                    self.assertIn("![q](img_key_q)", answer)
                    self.assertIn("4 秒", answer)

    async def test_timed_out_disk_reads_keep_their_slots_until_the_workers_return(self) -> None:
        loop = asyncio.get_running_loop()
        clock = loop.time
        shift = active = peak = 0
        lock = threading.Lock()
        release = threading.Event()
        all_reading = asyncio.Event()

        def read(path, limit):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(active, peak)
                if active == 3:
                    loop.call_soon_threadsafe(all_reading.set)
            try:
                if path.stem != "fourth":
                    release.wait(10)
                return PNG
            finally:
                with lock:
                    active -= 1

        with (
            patch.object(loop, "time", new=lambda: clock() + shift),
            patch.object(result_images, "_read_image", side_effect=read),
        ):
            refs = " ".join(f"![{s}]({s}.png)" for s in ("a", "b", "c", "fourth"))
            task = asyncio.create_task(self.prepare(refs))
            try:
                await asyncio.wait_for(all_reading.wait(), 3)
                shift = 5  # The 4s per-image deadline has passed while all three reads still block.
                # Give the loop a chance to dispatch work unblocked by those timeouts.
                dispatched = asyncio.Event()
                loop.call_later(0.05, dispatched.set)
                await asyncio.wait_for(dispatched.wait(), 2)
            finally:
                release.set()
                answer = await asyncio.wait_for(task, 3)
        self.assertEqual(peak, 3)
        self.assertIn("![fourth](img_v3_preview)", answer)
        self.assertEqual(answer.count("4 秒"), 3)
        self.channel.upload_media.assert_awaited_once()

    async def test_external_cancellation_propagates_and_cleans_up_active_uploads(self) -> None:
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def stall(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.image()
        self.channel.upload_media.side_effect = stall
        task = asyncio.create_task(self.prepare("![A](chart.png)"))
        try:
            await asyncio.wait_for(started.wait(), 2)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(cancelled.is_set())

    async def test_upload_cancellation_is_shared_by_duplicates_and_isolated_from_siblings(self) -> None:
        self.image("cancelled.png")
        self.image("ok.png", PNG + b"ok")
        for self_cancel in (False, True):
            with self.subTest(self_cancel=self_cancel):
                cancelled = asyncio.Event()

                async def upload(source, *, kind):
                    if source.buffer == PNG:
                        try:
                            if self_cancel:
                                asyncio.current_task().cancel()
                                await asyncio.Event().wait()
                            raise asyncio.CancelledError
                        finally:
                            cancelled.set()
                    await cancelled.wait()
                    return "img_v3_ok"

                self.channel.upload_media.reset_mock()
                self.channel.upload_media.side_effect = upload
                answer = await self.prepare("![A](cancelled.png) ![B](./cancelled.png) ![C](ok.png)")
                self.assertRegex(answer, r"图片：A[^〕]*取消[^〕]*〕")
                self.assertRegex(answer, r"图片：B[^〕]*取消[^〕]*〕")
                self.assertIn("![C](img_v3_ok)", answer)
                self.assertEqual(self.channel.upload_media.await_count, 2)

    async def test_invalid_uploaded_key_cannot_inject_markdown(self) -> None:
        self.image()
        self.channel.upload_media.return_value = "img_key) <at id=all></at>"
        answer = await self.prepare("![图](chart.png)")
        self.assertRegex(answer, "标识|凭证")
        self.assertNotIn("<at", answer)
        self.channel.upload_media.side_effect = FeishuChannelError(
            FeishuChannelErrorCode.UPLOAD_FAILED, "private response details",
            context={"kind": "image", "data_keys": []},
        )
        answer = await self.prepare("![图](chart.png)")
        self.assertIn("标识", answer)
        self.assertNotIn("private", answer)

    def test_snapshot_read_rejects_symlink_fifo_and_oversized_image(self) -> None:
        chart = self.image()
        with self.assertRaises(ValueError):
            result_images._read_image(chart, len(PNG) - 1)
        link = self.root / "link.png"
        link.symlink_to(chart)
        with self.assertRaises(OSError):
            result_images._read_image(link, 1024)
        fifo = self.root / "fifo.png"
        os.mkfifo(fifo)
        with self.assertRaises(ValueError):
            result_images._read_image(fifo, 1024)

if __name__ == "__main__":
    unittest.main()
