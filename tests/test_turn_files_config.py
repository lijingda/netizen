from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import yaml
from lark_channel import OutboundCard, OutboundFile, OutboundPost

from netizen_cli.config_file import ConfigFileEditor
from netizen_cli.lark_app import encode_lark_app
from netizen_cli.runtime.contracts import TurnOutcome
from netizen_cli.settings import Settings, SettingsError
from netizen_cli.turn_file_settings import TurnFilesConfigService, TurnFilesSettings
from tests.support.channel_cards import _card_button_value, direct_button_event
from tests.support.channel_fixtures import channel_fixture
from tests.support.channel_results import completed_turn_result, file_change_item, image_generation_item, sent_result
from tests.support.channel_messages import PNG


class TurnFilesConfigTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = await self.enterAsyncContext(channel_fixture())
        self.origin = await self.fx.new()
        self.binding = self.fx.store.active_binding(self.fx.app._scope(self.origin).key)
        self.fx.runtime.materialize(self.binding.id, "native-files", cwd=self.fx.project)

        self.path = self.fx.project_root / "config.yaml"
        self.initial = {"instance": {"projectRoot": "/project", "dataDir": "/state"}}
        self.path.write_text(yaml.safe_dump(self.initial))
        app = self.fx.project_root / "lark-app/config.json"
        app.parent.mkdir()
        app.write_bytes(encode_lark_app("cli_test", "synthetic-secret"))
        app.chmod(0o600)

    def outcome(self, *items, answer="done"):
        return TurnOutcome(
            binding_id=self.binding.id, thread_id="native-files", turn_id="first",
            owner_id="ou_user", origin=self.origin, cwd=self.fx.project,
            result=completed_turn_result(*items, final_response=answer),
        )

    def assert_plain_result(self, expected_count=1):
        self.assertEqual(len(self.fx.channel.replies), expected_count)
        origin, post = self.fx.channel.replies[-1]
        self.assertEqual(origin, self.origin.id)
        self.assertIsInstance(post, OutboundPost)
        self.assertEqual(post.markdown, "done")

    async def test_saved_value_applies_at_delivery_and_existing_card_still_pages_and_sends(self):
        fx = self.fx
        path = self.path
        initial = Settings.from_file(path, environment={})
        self.assertFalse(initial.turn_files.enabled)
        config = TurnFilesConfigService(initial.turn_files, config_editor=ConfigFileEditor(initial.config_snapshot))
        fx.management._turn_files_config = config
        names = [f"output-{i}.txt" for i in range(9)]
        for name in names:
            (fx.project / name).write_text(name)
        first = self.outcome(file_change_item(*names))
        second = replace(first, turn_id="second")
        await fx.management.update_turn_files_settings(TurnFilesSettings(True), expected_revision=config.revision)
        self.assertTrue(Settings.from_file(path, environment={}).turn_files.enabled)
        await fx.app.handle_completion(first)
        card = fx.channel.replies[-1][1]
        self.assertIsInstance(card, OutboundCard)
        await fx.management.update_turn_files_settings(TurnFilesSettings(False), expected_revision=config.revision)
        self.assertFalse(Settings.from_file(path, environment={}).turn_files.enabled)
        await fx.app.handle_completion(second)
        self.assert_plain_result(expected_count=2)

        await fx.app.handle_card_action(direct_button_event(
            _card_button_value(card, "跳转"), message_id="om_card", form_value={"turn_file_page": "1"},
        ))
        (message_id, updated), = fx.channel.updates
        self.assertEqual(message_id, "om_card")
        fx.channel.send_results.append(sent_result(
            "om_file", chat_id="oc_direct", thread_id="omt_files", root_id=message_id, parent_id=message_id,
        ))
        await fx.app.handle_card_action(direct_button_event(
            _card_button_value(OutboundCard(card=updated), "发送"), message_id=message_id,
        ))
        (_, sent, options), = fx.channel.send_calls
        self.assertIsInstance(sent, OutboundFile)
        self.assertEqual(Path(sent.source.path), (fx.project / names[-1]).resolve())
        self.assertEqual(options.reply_to, message_id)

    async def test_generated_image_hidden_by_default_but_body_reference_still_previews(self):
        image = self.fx.project / "chart.png"
        image.write_bytes(PNG)
        item = image_generation_item(image)
        await self.fx.app.handle_completion(self.outcome(item))
        self.assert_plain_result()
        self.assertEqual(self.fx.channel.upload_calls, [])
        await self.fx.app.handle_completion(replace(
            self.outcome(item, answer="![图](chart.png)"), turn_id="second",
        ))
        post = self.fx.channel.replies[-1][1]
        self.assertIsInstance(post, OutboundPost)
        self.assertEqual(post.markdown, "![图](img_uploaded_1)")
        self.assertEqual(len(self.fx.channel.upload_calls), 1)

    async def test_hidden_files_do_not_prepare_an_oversized_list_or_issue_a_limit_notice(self):
        names = [f"output-{i}.txt" for i in range(401)]
        with patch("netizen_cli.runtime.codex.files.project_file_evidence") as project:
            await self.fx.app.handle_completion(self.outcome(file_change_item(*names)))
        project.assert_not_called()
        self.assert_plain_result()

    async def test_invalid_yaml_section_is_rejected(self):
        for value in (None, [], {}, {"enabled": "true"}, {"enabled": 1}, {"enabled": False, "extra": False}):
            with self.subTest(value=value):
                self.path.write_text(yaml.safe_dump({**self.initial, "turnFiles": value}))
                with self.assertRaisesRegex(SettingsError, "turnFiles"):
                    Settings.from_file(self.path, environment={})
