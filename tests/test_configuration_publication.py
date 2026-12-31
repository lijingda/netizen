from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import yaml

from netizen_cli.config_file import ConfigConflict, ConfigFileEditor, ConfigFileSnapshot, write_configuration
from netizen_cli.group_access import GroupAccessRule, GroupAccessService
from netizen_cli.question_notifications import QuestionNotificationSettings, QuestionNotificationConfigService
from netizen_cli.progress_card_config import ProgressCardConfigService
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.sessions.policy import SessionAccessPolicy, SessionAccessRule, SessionPolicyService
from netizen_cli.turn_file_settings import TurnFilesConfigService, TurnFilesSettings
from netizen_cli.worktrees.settings import WorktreeSettings, WorktreeSettingsService

# Condition waits return as soon as the event or result is ready; the bound only
# stops a broken test, so it is generous for slow CI runners.
WAIT_SECONDS = 30


class ConfigurationPublicationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "config.yaml"
        self.path.write_text(yaml.safe_dump({"instance": {"dataDir": "/state"}}))
        self.editor = ConfigFileEditor(ConfigFileSnapshot.read(self.path))

    def cases(self):
        progress = ProgressCardConfigService(config_editor=self.editor)
        worktrees = WorktreeSettingsService(default_root=self.root / "worktrees", config_editor=self.editor)
        policy = SessionPolicyService(config_editor=self.editor)
        questions = QuestionNotificationConfigService(config_editor=self.editor)
        files = TurnFilesConfigService(config_editor=self.editor)
        groups = GroupAccessService(config_editor=self.editor)
        return (
            ("questionNotifications", questions, QuestionNotificationSettings(True),
             ConfigConflict, lambda: (questions.current, questions.view())),
            ("turnFiles", files, TurnFilesSettings(True),
             ConfigConflict, lambda: (files.current, files.view())),
            ("groupAccess", groups, GroupAccessRule("only", ("chosen",)),
             ConfigConflict, lambda: (groups.current, groups.view(), groups.snapshot())),
            ("progressCard", progress, ProgressCardSettings(organization="time", show_plan=False),
             ConfigConflict, lambda: (progress.current, progress.view())),
            ("worktrees", worktrees, WorktreeSettings(self.root / "updated", True),
             ConfigConflict, lambda: (worktrees.snapshot()[0], worktrees.view(),
                 worktrees.snapshot(), worktrees.root, worktrees.revision, worktrees.editable)),
            ("sessionTools", policy, SessionAccessPolicy(
                SessionAccessRule("disabled"), SessionAccessRule("exclude", ("chosen",)), enabled=False),
             ConfigConflict, lambda: (policy.snapshot()[0], policy.view(), policy.snapshot(),
                 policy.revision, policy.current.discovery.allows("chosen"), policy.current.read_send.allows("chosen"),
                 policy.editable)),
        )

    def test_reads_keep_the_published_state_while_a_save_is_pending(self):
        for section, service, settings, _, read in self.cases():
            for fail_write in (True, False):
                with self.subTest(section=section, fail_write=fail_write):
                    before = read()
                    content_before = self.path.read_bytes()
                    writing = threading.Event()
                    release = threading.Event()

                    def slow_write(snapshot, loaded):
                        writing.set()
                        if not release.wait(timeout=2 * WAIT_SECONDS):
                            raise AssertionError("test did not release the configuration writer")
                        if fail_write:
                            raise OSError("synthetic write failure")
                        return write_configuration(snapshot, loaded)

                    with patch("netizen_cli.config_file.write_configuration", side_effect=slow_write):
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            saving = pool.submit(service.update, settings, expected_revision=before[1]["revision"])
                            try:
                                self.assertTrue(writing.wait(timeout=WAIT_SECONDS), "save did not reach the writer")
                                self.assertEqual(pool.submit(read).result(timeout=WAIT_SECONDS), before)
                                self.assertEqual(self.path.read_bytes(), content_before)
                            finally:
                                release.set()
                            if fail_write:
                                with self.assertRaisesRegex(OSError, "synthetic write failure"):
                                    saving.result(timeout=WAIT_SECONDS)
                            else:
                                saving.result(timeout=WAIT_SECONDS)

                    if fail_write:
                        self.assertEqual(read(), before)
                        self.assertEqual(self.path.read_bytes(), content_before)
                    else:
                        after = read()
                        self.assertEqual(after[0], settings)
                        self.assertNotEqual(after[1]["revision"], before[1]["revision"])
                        if section in {"progressCard", "questionNotifications", "turnFiles"}:
                            expected_view = {"settings": settings.to_dict(), "editable": True}
                        elif section == "sessionTools":
                            expected_view = {**settings.to_dict(), "active": True}
                        elif section == "worktrees":
                            expected_view = {"root": str(settings.root), "effectiveRoot": str(settings.root),
                                             "fetchBeforeCreate": settings.fetch_before_create, "editable": True}
                        else:
                            expected_view = settings.to_dict()
                        self.assertEqual(after[1], {**expected_view, "revision": after[1]["revision"]})
                        if section not in {"progressCard", "questionNotifications", "turnFiles"}:
                            self.assertEqual(after[2], (settings, after[1]["revision"]))
                        self.assertEqual(yaml.safe_load(self.path.read_text())[section], settings.to_dict())

    def test_concurrent_saves_using_the_same_revision_allow_only_one_writer(self):
        for section, service, settings, conflict, read in self.cases():
            with self.subTest(section=section):
                before = read()
                writing = threading.Event()
                competing = threading.Event()
                release = threading.Event()

                def slow_write(snapshot, loaded):
                    writing.set()
                    if not release.wait(timeout=2 * WAIT_SECONDS):
                        raise AssertionError("test did not release the configuration writer")
                    return write_configuration(snapshot, loaded)

                def competing_save():
                    competing.set()
                    service.update(before[0], expected_revision=before[1]["revision"])

                with patch("netizen_cli.config_file.write_configuration", side_effect=slow_write) as writer:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        first = pool.submit(service.update, settings, expected_revision=before[1]["revision"])
                        try:
                            self.assertTrue(writing.wait(timeout=WAIT_SECONDS), "first save did not reach the writer")
                            second = pool.submit(competing_save)
                            self.assertTrue(competing.wait(timeout=WAIT_SECONDS), "competing save did not start")
                        finally:
                            release.set()
                        first.result(timeout=WAIT_SECONDS)
                        with self.assertRaises(conflict):
                            second.result(timeout=WAIT_SECONDS)
                    self.assertEqual(writer.call_count, 1)
                self.assertEqual(read()[0], settings)
                self.assertEqual(yaml.safe_load(self.path.read_text())[section], settings.to_dict())

    def test_successful_unchanged_saves_always_invalidate_the_revision(self):
        for section, service, _, conflict, read in self.cases():
            with self.subTest(section=section):
                value, view, *_ = read()
                revision = view["revision"]
                service.update(value, expected_revision=revision)
                self.assertEqual(service.current, value)
                self.assertNotEqual(service.revision, revision)
                with self.assertRaises(conflict):
                    service.update(value, expected_revision=revision)
