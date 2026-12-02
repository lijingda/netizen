from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import asynccontextmanager
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.support.legacy_bindings import legacy_admin_lazy_binding

from netizen_cli.bindings import (
    AmbiguousBinding,
    BindingCursor,
    BindingConflict,
    BindingContextRevisionConflict,
    BindingFeedbackRevisionConflict,
    BindingNotFound,
    BindingQuery,
    BindingQueryBusy,
    BindingQueryClosed,
    BindingQueryTimeout,
    BindingSettingsRevisionConflict,
    BindingStore,
    validate_channel_database,
    BindingTaskFeedback,
    BindingTurnSettings,
    ProjectConflict,
    ProjectDisabled,
    ProjectNotFound,
    ProjectRevisionConflict,
    ScopeConflict,
    ScopeNotFound,
    SCHEMA_VERSION,
    SideTopicCursor,
    SideTopicConflict,
    SideTopicQuery,
    SideTopicState,
    _binding_inventory_statement,
    _side_inventory_statement,
    _Transaction,
)
from netizen_cli.domain import (
    FeishuScope,
    MentionContextMode,
    MessageContextAnchor,
    ScopeKind,
)


class BindingStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        ids = iter(
            [
                "aaaaaaaa-0000-0000-0000-000000000001",
                "aaaaaaaa-0000-0000-0000-000000000002",
                "bbbbbbbb-0000-0000-0000-000000000003",
                "cccccccc-0000-0000-0000-000000000004",
            ]
        )
        self.now = 100.0
        self.store = BindingStore(
            id_factory=lambda: next(ids),
            wall_clock=lambda: self.now,
        )
        self.store.bootstrap_project(alias="test", cwd="/tmp/test")
        self.store.bootstrap_project(alias="none", cwd="/tmp/none")
        self.scope = FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)

    def tearDown(self) -> None:
        self.store.close()

    def test_close_preserves_query_control_signals_after_cleanup(self) -> None:
        for signal in (KeyboardInterrupt(), SystemExit(7)):
            with self.subTest(signal=type(signal).__name__):
                store = BindingStore()
                self.addCleanup(store.close)
                query_connection = Mock()
                store._query_connection = query_connection
                future = Future()
                future.set_exception(signal)
                store._query_futures.add(future)

                with self.assertRaises(type(signal)) as raised:
                    store.close()

                self.assertIs(raised.exception, signal)
                query_connection.close.assert_called_once_with()
                self.assertTrue(store._closed)
                self.assertIsNone(store._query_connection)
                with self.assertRaises(sqlite3.ProgrammingError):
                    store._connection.execute("SELECT 1")
                with self.assertRaises(RuntimeError):
                    store._query_executor.submit(lambda: None)

    def test_close_suppresses_previously_reported_query_exception(self) -> None:
        future = Future()
        future.set_exception(RuntimeError("already reported"))
        self.store._query_futures.add(future)

        self.store.close()

        self.assertTrue(self.store._closed)

    def create(self, project: str = "none"):
        return self.store.create_channel_binding(
            scope=self.scope,
            project_alias=project,
            creator_id="ou_user",
        )

    def test_new_binding_is_lazy_and_switches_active_pointer(self) -> None:
        first = self.create("test")
        second = self.create("none")

        self.assertIsNone(first.native_thread_id)
        self.assertIsNone(first.turn_settings)
        self.assertEqual(first.settings_revision, 1)
        self.assertEqual(
            first.message_context_mode,
            MentionContextMode.CURRENT_ONLY,
        )
        self.assertIsNone(first.context_anchor)
        self.assertEqual(first.context_revision, 1)
        self.assertEqual(first.task_feedback, BindingTaskFeedback())
        self.assertEqual(first.feedback_revision, 1)
        self.assertEqual(self.store.active_binding(self.scope.key).id, second.id)
        bindings = self.store.list_bindings(self.scope.key)
        self.assertEqual({binding.id for binding in bindings}, {first.id, second.id})
        self.assertEqual(sum(binding.active for binding in bindings), 1)

    def test_native_thread_id_is_write_once_and_unique(self) -> None:
        first = self.create()
        second = self.create()
        self.store.assign_native_thread_id(first.id, "native-1")
        self.store.assign_native_thread_id(first.id, "native-1")

        with self.assertRaises(BindingConflict):
            self.store.assign_native_thread_id(first.id, "native-other")
        with self.assertRaises(BindingConflict):
            self.store.assign_native_thread_id(second.id, "native-1")

        self.assertEqual(self.store.get(first.id).native_thread_id, "native-1")
        self.assertIsNone(self.store.get(second.id).native_thread_id)

    def test_turn_settings_are_persistent_atomic_and_revision_guarded(self) -> None:
        selected = BindingTurnSettings("model", "high", "priority")
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_user",
            turn_settings=selected,
        )
        self.assertEqual(binding.turn_settings, selected)
        self.assertEqual(binding.settings_revision, 1)

        unchanged = self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=1,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=selected,
            task_feedback=binding.task_feedback,
            message_context_mode=binding.message_context_mode,
            context_anchor=None,
        )
        self.assertEqual(unchanged.settings_revision, 1)

        cleared = self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=1,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=None,
            task_feedback=binding.task_feedback,
            message_context_mode=binding.message_context_mode,
            context_anchor=None,
        )
        self.assertIsNone(cleared.turn_settings)
        self.assertEqual(cleared.settings_revision, 2)
        with self.assertRaises(BindingSettingsRevisionConflict):
            self.store.set_configuration(
                binding_id=binding.id,
                expected_settings_revision=1,
                expected_context_revision=binding.context_revision,
                expected_feedback_revision=binding.feedback_revision,
                settings=selected,
                task_feedback=binding.task_feedback,
                message_context_mode=binding.message_context_mode,
                context_anchor=None,
            )

    def test_database_rejects_partial_turn_settings(self) -> None:
        binding = self.create()

        with self.assertRaises(sqlite3.IntegrityError):
            self.store._connection.execute(
                "UPDATE bindings SET model_id = ? WHERE binding_id = ?",
                ("model", binding.id),
            )
        self.assertIsNone(self.store.get(binding.id).turn_settings)

    def test_completion_mention_defaults_on_and_changes_only_feedback_revision(self) -> None:
        binding = self.create()
        self.assertTrue(binding.task_feedback.completion_mention_enabled)
        arguments = dict(
            binding_id=binding.id, expected_settings_revision=1,
            expected_context_revision=1, expected_feedback_revision=1,
            settings=None, message_context_mode=MentionContextMode.CURRENT_ONLY,
            context_anchor=None,
        )
        changed = self.store.set_configuration(
            **arguments, task_feedback=BindingTaskFeedback(completion_mention_enabled=False),
        )
        self.assertEqual(changed.task_feedback, BindingTaskFeedback(False, False, False))
        self.assertEqual((changed.settings_revision, changed.context_revision, changed.feedback_revision), (1, 1, 2))
        with self.assertRaises(BindingFeedbackRevisionConflict):
            self.store.set_configuration(**arguments, task_feedback=BindingTaskFeedback())
        self.assertEqual(self.store.get(binding.id), changed)
        for value in (2, -1, "invalid", None):
            with self.subTest(value=value), self.assertRaises(sqlite3.IntegrityError):
                self.store._connection.execute(
                    "UPDATE bindings SET completion_mention_enabled=? WHERE binding_id=?", (value, binding.id),
                )
        with self.assertRaises(ValueError):
            BindingTaskFeedback(completion_mention_enabled=1)  # type: ignore[arg-type]

    def test_task_feedback_is_persistent_atomic_and_revision_guarded(self) -> None:
        binding = self.create()
        enabled = BindingTaskFeedback(
            reaction_pulse_enabled=True,
            progress_card_enabled=True,
        )

        unchanged = self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=1,
            expected_context_revision=1,
            expected_feedback_revision=1,
            settings=None,
            task_feedback=BindingTaskFeedback(),
            message_context_mode=MentionContextMode.CURRENT_ONLY,
            context_anchor=None,
        )
        self.assertEqual(unchanged.feedback_revision, 1)

        configured = self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=1,
            expected_context_revision=1,
            expected_feedback_revision=1,
            settings=None,
            task_feedback=enabled,
            message_context_mode=MentionContextMode.CURRENT_ONLY,
            context_anchor=None,
        )
        self.assertEqual(configured.task_feedback, enabled)
        self.assertEqual(configured.feedback_revision, 2)
        self.assertEqual(configured.settings_revision, 1)
        self.assertEqual(configured.context_revision, 1)
        self.assertEqual(
            self.store._connection.execute(
                "SELECT task_reactions_enabled FROM bindings "
                "WHERE binding_id = ?",
                (binding.id,),
            ).fetchone()[0],
            1,
        )

        with self.assertRaises(BindingFeedbackRevisionConflict):
            self.store.set_configuration(
                binding_id=binding.id,
                expected_settings_revision=1,
                expected_context_revision=1,
                expected_feedback_revision=1,
                settings=BindingTurnSettings("model", "high", "priority"),
                task_feedback=BindingTaskFeedback(),
                message_context_mode=MentionContextMode.CURRENT_ONLY,
                context_anchor=None,
            )
        self.assertEqual(self.store.get(binding.id), configured)

        with self.assertRaises(sqlite3.IntegrityError):
            self.store._connection.execute(
                "UPDATE bindings SET progress_card_enabled = 2 "
                "WHERE binding_id = ?",
                (binding.id,),
            )
        with self.assertRaisesRegex(ValueError, "booleans"):
            BindingTaskFeedback(reaction_pulse_enabled=1)  # type: ignore[arg-type]

        created_enabled = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="none",
            creator_id="ou_user",
            task_feedback=enabled,
        )
        self.assertEqual(created_enabled.task_feedback, enabled)
        self.assertEqual(created_enabled.feedback_revision, 1)

    def test_catch_up_context_is_group_or_topic_only_and_requires_anchor(
        self,
    ) -> None:
        anchor = MessageContextAnchor("om_initial", 1_700_000_000_000)
        with self.assertRaisesRegex(ValueError, "direct"):
            self.store.create_channel_binding(
                scope=self.scope,
                project_alias="none",
                creator_id="ou_user",
                message_context_mode=MentionContextMode.CATCH_UP,
                context_anchor=anchor,
            )
        self.assertEqual(
            self.store._connection.execute("SELECT COUNT(*) FROM scopes").fetchone()[
                0
            ],
            0,
        )

        group = FeishuScope("cli_test", "oc_group", ScopeKind.GROUP)
        with self.assertRaisesRegex(ValueError, "must not have"):
            self.store.create_channel_binding(
                scope=group,
                project_alias="none",
                creator_id="ou_user",
                context_anchor=anchor,
            )
        with self.assertRaisesRegex(ValueError, "requires"):
            self.store.create_channel_binding(
                scope=group,
                project_alias="none",
                creator_id="ou_user",
                message_context_mode=MentionContextMode.CATCH_UP,
            )
        binding = self.store.create_channel_binding(
            scope=group,
            project_alias="none",
            creator_id="ou_user",
            message_context_mode=MentionContextMode.CATCH_UP,
            context_anchor=anchor,
        )
        self.assertEqual(binding.message_context_mode, MentionContextMode.CATCH_UP)
        self.assertEqual(binding.context_anchor, anchor)
        self.assertEqual(binding.context_revision, 1)

        topic = FeishuScope(
            "cli_test",
            "oc_group",
            ScopeKind.TOPIC,
            "omt_topic",
        )
        topic_binding = self.store.create_channel_binding(
            scope=topic,
            project_alias="none",
            creator_id="ou_user",
            message_context_mode=MentionContextMode.CATCH_UP,
            context_anchor=anchor,
        )
        self.assertEqual(topic_binding.context_anchor, anchor)

        with self.assertRaises(sqlite3.IntegrityError):
            self.store._connection.execute(
                """
                UPDATE bindings
                SET context_anchor_message_id = NULL
                WHERE binding_id = ?
                """,
                (binding.id,),
            )
        self.assertEqual(self.store.get(binding.id).context_anchor, anchor)

        direct = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="none",
            creator_id="ou_user",
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "direct"):
            self.store._connection.execute(
                """
                UPDATE bindings
                SET message_context_mode = 'catch-up',
                    context_anchor_message_id = ?,
                    context_anchor_create_time_ms = ?
                WHERE binding_id = ?
                """,
                (anchor.message_id, anchor.create_time_ms, direct.id),
            )
        self.assertEqual(
            self.store.get(direct.id).message_context_mode,
            MentionContextMode.CURRENT_ONLY,
        )
        with self.assertRaisesRegex(ValueError, "direct"):
            self.store.set_configuration(
                binding_id=direct.id,
                expected_settings_revision=1,
                expected_context_revision=1,
                expected_feedback_revision=1,
                settings=BindingTurnSettings("model", "high", "priority"),
                task_feedback=BindingTaskFeedback(),
                message_context_mode=MentionContextMode.CATCH_UP,
                context_anchor=anchor,
            )
        unchanged = self.store.get(direct.id)
        self.assertIsNone(unchanged.turn_settings)
        self.assertEqual(unchanged.settings_revision, 1)
        self.assertEqual(unchanged.context_revision, 1)

    def test_configuration_atomically_guards_settings_and_context_revisions(
        self,
    ) -> None:
        group = FeishuScope("cli_test", "oc_group", ScopeKind.GROUP)
        binding = self.store.create_channel_binding(
            scope=group,
            project_alias="none",
            creator_id="ou_user",
        )
        selected = BindingTurnSettings("model", "high", "priority")
        initial = MessageContextAnchor("om_initial", 1_700_000_000_000)

        configured = self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=1,
            expected_context_revision=1,
            expected_feedback_revision=1,
            settings=selected,
            task_feedback=BindingTaskFeedback(),
            message_context_mode=MentionContextMode.CATCH_UP,
            context_anchor=initial,
        )
        self.assertEqual(configured.turn_settings, selected)
        self.assertEqual(configured.settings_revision, 2)
        self.assertEqual(configured.message_context_mode, MentionContextMode.CATCH_UP)
        self.assertEqual(configured.context_anchor, initial)
        self.assertEqual(configured.context_revision, 2)
        self.assertEqual(configured.task_feedback, BindingTaskFeedback())
        self.assertEqual(configured.feedback_revision, 1)

        inherited = self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=2,
            expected_context_revision=2,
            expected_feedback_revision=1,
            settings=None,
            task_feedback=BindingTaskFeedback(reaction_pulse_enabled=True),
            message_context_mode=MentionContextMode.CATCH_UP,
            context_anchor=None,
        )
        self.assertIsNone(inherited.turn_settings)
        self.assertEqual(inherited.settings_revision, 3)
        self.assertEqual(inherited.context_anchor, initial)
        self.assertEqual(inherited.context_revision, 2)
        self.assertEqual(
            inherited.task_feedback,
            BindingTaskFeedback(reaction_pulse_enabled=True),
        )
        self.assertEqual(inherited.feedback_revision, 2)

        with self.assertRaises(BindingContextRevisionConflict):
            self.store.set_configuration(
                binding_id=binding.id,
                expected_settings_revision=3,
                expected_context_revision=1,
                expected_feedback_revision=2,
                settings=selected,
                task_feedback=BindingTaskFeedback(reaction_pulse_enabled=True),
                message_context_mode=MentionContextMode.CURRENT_ONLY,
                context_anchor=None,
            )
        unchanged = self.store.get(binding.id)
        self.assertIsNone(unchanged.turn_settings)
        self.assertEqual(unchanged.settings_revision, 3)
        self.assertEqual(unchanged.context_anchor, initial)

        cleared = self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=3,
            expected_context_revision=2,
            expected_feedback_revision=2,
            settings=None,
            task_feedback=BindingTaskFeedback(reaction_pulse_enabled=True),
            message_context_mode=MentionContextMode.CURRENT_ONLY,
            context_anchor=None,
        )
        self.assertEqual(cleared.settings_revision, 3)
        self.assertEqual(cleared.context_revision, 3)
        self.assertIsNone(cleared.context_anchor)
        self.assertEqual(cleared.feedback_revision, 2)

    def test_context_anchor_commit_is_revision_guarded(self) -> None:
        group = FeishuScope("cli_test", "oc_group", ScopeKind.GROUP)
        initial = MessageContextAnchor("om_initial", 1_700_000_000_000)
        binding = self.store.create_channel_binding(
            scope=group,
            project_alias="none",
            creator_id="ou_user",
            message_context_mode=MentionContextMode.CATCH_UP,
            context_anchor=initial,
        )
        current = MessageContextAnchor("om_current", 1_700_000_001_000)

        committed = self.store.commit_context_anchor(
            binding_id=binding.id,
            expected_context_revision=1,
            anchor=current,
        )
        self.assertEqual(committed.context_anchor, current)
        self.assertEqual(committed.context_revision, 2)
        with self.assertRaises(BindingContextRevisionConflict):
            self.store.commit_context_anchor(
                binding_id=binding.id,
                expected_context_revision=1,
                anchor=MessageContextAnchor("om_late", 1_700_000_002_000),
            )
        self.assertEqual(self.store.get(binding.id), committed)

        current_only = self.store.create_channel_binding(
            scope=group,
            project_alias="none",
            creator_id="ou_user",
        )
        with self.assertRaisesRegex(BindingConflict, "no context anchor"):
            self.store.commit_context_anchor(
                binding_id=current_only.id,
                expected_context_revision=1,
                anchor=current,
            )

    def test_catch_up_activation_requires_and_commits_a_reset_anchor(self) -> None:
        group = FeishuScope("cli_test", "oc_group", ScopeKind.GROUP)
        initial = MessageContextAnchor("om_initial", 1_700_000_000_000)
        catch_up = self.store.create_channel_binding(
            scope=group,
            project_alias="none",
            creator_id="ou_user",
            message_context_mode=MentionContextMode.CATCH_UP,
            context_anchor=initial,
        )
        current_only = self.store.create_channel_binding(
            scope=group,
            project_alias="none",
            creator_id="ou_user",
        )
        self.assertEqual(self.store.active_binding(group.key).id, current_only.id)

        with self.assertRaisesRegex(ValueError, "requires"):
            self.store.activate(scope_key=group.key, binding_id=catch_up.id)
        self.assertEqual(self.store.active_binding(group.key).id, current_only.id)

        reset = MessageContextAnchor("om_resume", 1_700_000_003_000)
        activated = self.store.activate(
            scope_key=group.key,
            binding_id=catch_up.id,
            context_anchor=reset,
        )
        self.assertTrue(activated.active)
        self.assertEqual(activated.context_anchor, reset)
        self.assertEqual(activated.context_revision, 2)

    def test_reference_resolution_is_scope_local_and_detects_ambiguity(self) -> None:
        first = self.create()
        second = self.create()

        self.assertEqual(
            self.store.resolve_reference(
                scope_key=self.scope.key,
                reference=first.id,
            ).id,
            first.id,
        )
        with self.assertRaises(AmbiguousBinding):
            self.store.resolve_reference(
                scope_key=self.scope.key,
                reference="aaaaaaaa",
            )
        with self.assertRaises(BindingNotFound):
            self.store.resolve_reference(
                scope_key=self.scope.key,
                reference="missing",
            )
        self.store.activate(scope_key=self.scope.key, binding_id=first.id)
        self.assertEqual(self.store.active_binding(self.scope.key).id, first.id)
        self.assertNotEqual(first.id, second.id)

    def test_reference_queries_are_exact_or_bounded_and_keep_scope(self) -> None:
        first = self.create()
        self.create()
        other_scope = FeishuScope("cli_test", "oc_other", ScopeKind.DIRECT)
        outside = self.store.create_channel_binding(
            scope=other_scope, project_alias="test", creator_id="user",
        )
        statements = []
        self.store._connection.set_trace_callback(statements.append)
        try:
            with patch.object(self.store, "list_bindings", side_effect=AssertionError("full scope scan")):
                self.assertEqual(self.store.resolve_reference(scope_key=self.scope.key, reference=first.id).id, first.id)
                self.assertEqual(self.store.resolve_reference(scope_key=other_scope.key, reference=outside.short_id).id, outside.id)
                for reference in (outside.id, "bbbbbbbb", "%", "_", "*", "?", "[", "AAAAAAAA"):
                    with self.subTest(reference=reference), self.assertRaises(BindingNotFound):
                        self.store.resolve_reference(scope_key=self.scope.key, reference=reference)
                with self.assertRaises(AmbiguousBinding):
                    self.store.resolve_reference(scope_key=self.scope.key, reference="aaaaaaaa")
        finally:
            self.store._connection.set_trace_callback(None)
        prefix_queries = [statement for statement in statements if "binding_id GLOB" in statement]
        self.assertTrue(prefix_queries)
        self.assertTrue(all("LIMIT 2" in statement for statement in prefix_queries))

    def test_binding_existence_uses_scope_and_materialization(self) -> None:
        self.assertFalse(self.store.has_bindings(self.scope.key))
        binding = self.create()
        with patch.object(self.store, "list_bindings", side_effect=AssertionError("full scope scan")):
            self.assertTrue(self.store.has_bindings(self.scope.key))
            self.assertTrue(self.store.has_bindings(self.scope.key, materialized=False))
            self.assertFalse(self.store.has_bindings(self.scope.key, materialized=True))
            self.store.assign_native_thread_id(binding.id, "native")
            self.assertFalse(self.store.has_bindings(self.scope.key, materialized=False))
            self.assertTrue(self.store.has_bindings(self.scope.key, materialized=True))
            self.assertFalse(self.store.has_bindings("other-scope"))

    def test_latest_activated_binding_respects_eligible_projects_and_scope(self) -> None:
        with patch("netizen_cli.bindings._now", return_value="2026-01-01T00:00:00+00:00"):
            first = self.create("test")
        with patch("netizen_cli.bindings._now", return_value="2026-01-02T00:00:00+00:00"):
            second = self.create("none")
        with patch("netizen_cli.bindings._now", return_value="2026-01-03T00:00:00+00:00"):
            unused = legacy_admin_lazy_binding(
                self.store, scope=self.scope, project_alias="test",
                expected_project_revision=self.store.get_project("test").revision,
            )
        self.assertIsNone(unused.activated_at)
        with patch.object(self.store, "list_bindings", side_effect=AssertionError("full scope scan")):
            self.assertEqual(self.store.get_latest_activated_binding(self.scope.key, project_aliases=("test", "none")).id, second.id)
            self.assertEqual(self.store.get_latest_activated_binding(self.scope.key, project_aliases=("test",)).id, first.id)
            self.assertIsNone(self.store.get_latest_activated_binding(self.scope.key, project_aliases=()))
            self.assertIsNone(self.store.get_latest_activated_binding("other-scope", project_aliases=("test",)))
            self.assertIsNone(self.store.get_latest_activated_binding(self.scope.key, project_aliases=("missing",)))

    def test_archive_clears_only_the_exact_active_pointer(self) -> None:
        binding = self.create("test")
        self.store.assign_native_thread_id(binding.id, "native-1")

        archived = self.store.archive_binding(binding.id)

        self.assertFalse(archived.active)
        self.assertEqual(archived.native_thread_id, "native-1")
        self.assertIsNone(self.store.active_binding(self.scope.key))
        current = self.create("none")
        self.store.archive_binding(binding.id)
        self.assertEqual(self.store.active_binding(self.scope.key).id, current.id)

    def test_delete_binding_is_atomic_and_clears_active_pointer(self) -> None:
        first = self.create("test")
        second = self.create("none")
        self.store.activate(scope_key=self.scope.key, binding_id=first.id)

        deleted = self.store.delete_binding(first.id)

        self.assertEqual(deleted.id, first.id)
        self.assertIsNone(self.store.active_binding(self.scope.key))
        with self.assertRaises(BindingNotFound):
            self.store.get(first.id)
        self.assertEqual(self.store.get(second.id).id, second.id)

    def test_dedup_store_uses_ttl(self) -> None:
        self.assertFalse(self.store.seen("msg:one"))
        self.store.mark("msg:one", 10)
        self.assertTrue(self.store.seen("msg:one"))

        self.now = 111
        self.assertFalse(self.store.seen("msg:one"))

    def test_dedup_sweeps_oldest_bounded_batch_without_delaying_expiry(self) -> None:
        from netizen_cli.bindings import _DEDUP_EXPIRY_BATCH

        count = _DEDUP_EXPIRY_BATCH * 4
        self.store._connection.executemany(
            "INSERT INTO dedup_keys VALUES (?, ?)",
            ((f"expired-{i:04d}", i) for i in reversed(range(count))),
        )
        self.now = count
        self.store.mark("live", 100)
        remaining = [row[0] for row in self.store._connection.execute(
            "SELECT dedup_key FROM dedup_keys WHERE expires_at<=? ORDER BY expires_at", (self.now,),
        )]
        self.assertEqual(remaining, [f"expired-{i:04d}" for i in range(_DEDUP_EXPIRY_BATCH, count)])
        # The exact key remains logically expired even beyond this sweep's batch.
        self.assertFalse(self.store.seen(f"expired-{count - 1:04d}"))
        self.store.mark(f"expired-{count - 2:04d}", 100)
        self.assertTrue(self.store.seen(f"expired-{count - 2:04d}"))
        self.assertTrue(self.store.seen("live"))
        self.now += 100
        self.assertFalse(self.store.seen("live"))
        plan = self.store._connection.execute(
            "EXPLAIN QUERY PLAN SELECT rowid FROM dedup_keys WHERE expires_at<=? ORDER BY expires_at LIMIT ?",
            (self.now, _DEDUP_EXPIRY_BATCH),
        ).fetchall()
        self.assertTrue(any("USING COVERING INDEX dedup_keys_expiry" in row[3] for row in plan), plan)

    def test_memory_store_admin_reads_share_the_test_connection(self) -> None:
        binding = self.create("test")

        page = asyncio.run(self.store.query_bindings())

        self.assertEqual([item.binding.id for item in page.items], [binding.id])
        self.assertIsNone(self.store._query_connection)

    def test_failed_begin_releases_transaction_lock(self) -> None:
        class FailingConnection:
            def execute(self, _statement: str) -> None:
                raise RuntimeError("begin failed")

        lock = threading.Lock()
        transaction = _Transaction(FailingConnection(), lock)  # type: ignore[arg-type]

        with self.assertRaisesRegex(RuntimeError, "begin failed"):
            transaction.__enter__()

        self.assertFalse(lock.locked())

    def test_failed_commit_rolls_back_before_the_writer_is_reused(self) -> None:
        def deny_commit(action, argument, _second, _database, _trigger):
            if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection = self.store._connection
        connection.set_authorizer(deny_commit)
        try:
            with self.assertRaises(sqlite3.DatabaseError) as failure:
                self.store.mark("uncommitted", ttl_seconds=60)
        finally:
            connection.set_authorizer(None)

        self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)
        self.assertFalse(self.store.seen("uncommitted"))
        binding = self.create()
        self.assertEqual(self.store.active_binding(self.scope.key), binding)

    def test_automatic_rollback_preserves_the_body_error(self) -> None:
        self.store.mark("existing", ttl_seconds=60)
        with self.assertRaises(sqlite3.IntegrityError) as failure:
            with self.store._transaction():
                self.store._connection.execute(
                    "INSERT OR ROLLBACK INTO dedup_keys(dedup_key, expires_at) VALUES (?, ?)",
                    ("existing", 200),
                )
        self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY)

    def test_file_store_survives_restart_and_is_private(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "channel.sqlite3"
            first = BindingStore(path, id_factory=lambda: "binding-one")
            first.bootstrap_project(alias="test", cwd="/tmp/test")
            scope = FeishuScope("cli_test", "oc_chat", ScopeKind.GROUP)
            anchor = MessageContextAnchor("om_initial", 1_700_000_000_000)
            binding = first.create_channel_binding(
                scope=scope,
                project_alias="test",
                creator_id="ou_operator",
                message_context_mode=MentionContextMode.CATCH_UP,
                context_anchor=anchor,
            )
            first.assign_native_thread_id(binding.id, "native-one")
            first.close()

            second = BindingStore(path)
            try:
                restored = second.active_binding(scope.key)
                self.assertEqual(restored.native_thread_id, "native-one")
                self.assertEqual(
                    restored.message_context_mode,
                    MentionContextMode.CATCH_UP,
                )
                self.assertEqual(restored.context_anchor, anchor)
                self.assertEqual(restored.context_revision, 1)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            finally:
                second.close()

    def test_side_topic_identity_is_idempotent_and_terminal_rows_are_tombstones(
        self,
    ) -> None:
        binding = self.create("test")
        side = self.store.create_side_topic(
            app_id="cli_test",
            chat_id="oc_direct",
            source_message_id="om_side",
            parent_binding_id=binding.id,
            creator_id="ou_user",
            requires_mention=False,
        )
        duplicate = self.store.create_side_topic(
            app_id="cli_test",
            chat_id="oc_direct",
            source_message_id="om_side",
            parent_binding_id=binding.id,
            creator_id="ou_user",
            requires_mention=False,
        )
        self.assertEqual(duplicate.id, side.id)
        self.assertEqual(side.state, SideTopicState.CREATING)

        for changed in (
            {"chat_id": "oc_other"},
            {"parent_binding_id": "binding-other"},
            {"creator_id": "ou_other"},
            {"requires_mention": True},
        ):
            identity = {
                "app_id": "cli_test",
                "chat_id": "oc_direct",
                "source_message_id": "om_side",
                "parent_binding_id": binding.id,
                "creator_id": "ou_user",
                "requires_mention": False,
            }
            identity.update(changed)
            with self.subTest(changed=changed), self.assertRaises(
                SideTopicConflict
            ):
                self.store.create_side_topic(**identity)

        with self.assertRaisesRegex(ValueError, "boolean"):
            self.store.create_side_topic(
                app_id="cli_test",
                chat_id="oc_direct",
                source_message_id="om_other",
                parent_binding_id=binding.id,
                creator_id="ou_user",
                requires_mention=1,  # type: ignore[arg-type]
            )

        side = self.store.set_side_topic_root(side.id, "om_root")
        side = self.store.set_side_topic_topic(side.id, "omt_side")
        self.assertEqual(side.state, SideTopicState.CREATING)
        self.assertEqual(side.topic_id, "omt_side")
        side = self.store.open_side_topic(side.id, "omt_side")
        self.assertEqual(side.state, SideTopicState.OPEN)
        self.assertEqual(
            self.store.side_topic_for_message(
                app_id="cli_test",
                chat_id="oc_direct",
                topic_id="omt_side",
            ).id,
            side.id,
        )
        closed = self.store.transition_side_topic(side.id, SideTopicState.CLOSED)
        self.assertEqual(closed.state, SideTopicState.CLOSED)
        self.assertEqual(
            self.store.side_topic_for_message(
                app_id="cli_test",
                chat_id="oc_direct",
                topic_id="omt_side",
            ).state,
            SideTopicState.CLOSED,
        )
        with self.assertRaises(SideTopicConflict):
            self.store.transition_side_topic(side.id, SideTopicState.EXPIRED)

    def test_side_message_route_cross_validates_topic_and_root(self) -> None:
        binding = self.create("test")
        first = self.store.create_side_topic(
            app_id="cli_test",
            chat_id="oc_direct",
            source_message_id="om_first_source",
            parent_binding_id=binding.id,
            creator_id="ou_user",
            requires_mention=False,
        )
        self.store.set_side_topic_root(first.id, "om_first_root")
        first = self.store.open_side_topic(first.id, "omt_first")
        second = self.store.create_side_topic(
            app_id="cli_test",
            chat_id="oc_direct",
            source_message_id="om_second_source",
            parent_binding_id=binding.id,
            creator_id="ou_user",
            requires_mention=False,
        )
        self.store.set_side_topic_root(second.id, "om_second_root")
        self.store.open_side_topic(second.id, "omt_second")

        self.assertEqual(
            self.store.side_topic_for_message(
                app_id="cli_test",
                chat_id="oc_direct",
                topic_id="omt_first",
                root_message_id="om_first_root",
            ).id,
            first.id,
        )
        self.assertEqual(
            self.store.side_topic_for_message(
                app_id="cli_test",
                chat_id="oc_direct",
                topic_id=None,
                root_message_id="om_first_root",
            ).id,
            first.id,
        )
        for topic_id, root_id in (
            ("omt_first", "om_second_root"),
            ("omt_first", "om_unknown_root"),
            ("omt_unknown", "om_first_root"),
        ):
            with self.subTest(topic_id=topic_id, root_id=root_id), self.assertRaises(
                SideTopicConflict
            ):
                self.store.side_topic_for_message(
                    app_id="cli_test",
                    chat_id="oc_direct",
                    topic_id=topic_id,
                    root_message_id=root_id,
                )

        creating = self.store.create_side_topic(
            app_id="cli_test",
            chat_id="oc_direct",
            source_message_id="om_creating_source",
            parent_binding_id=binding.id,
            creator_id="ou_user",
            requires_mention=False,
        )
        self.store.set_side_topic_root(creating.id, "om_creating_root")
        self.assertEqual(
            self.store.side_topic_for_message(
                app_id="cli_test",
                chat_id="oc_direct",
                topic_id="omt_unconfirmed",
                root_message_id="om_creating_root",
            ).id,
            creating.id,
        )

    def test_service_start_explicitly_expires_live_side_topics(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "channel.sqlite3"
            ids = iter(("binding-one", "side-one"))
            first = BindingStore(path, id_factory=lambda: next(ids))
            first.bootstrap_project(alias="test", cwd="/tmp/test")
            scope = FeishuScope("cli_test", "oc_chat", ScopeKind.GROUP)
            binding = first.create_channel_binding(
                scope=scope,
                project_alias="test",
                creator_id="ou_operator",
            )
            side = first.create_side_topic(
                app_id="cli_test",
                chat_id="oc_chat",
                source_message_id="om_side",
                parent_binding_id=binding.id,
                creator_id="ou_operator",
                requires_mention=True,
            )
            first.set_side_topic_root(side.id, "om_root")
            first.open_side_topic(side.id, "omt_side")
            first.close()

            second = BindingStore(path)
            try:
                self.assertEqual(
                    second.get_side_topic(side.id).state,
                    SideTopicState.OPEN,
                )
                expired = second.expire_live_side_topics()
                self.assertEqual([item.id for item in expired], [side.id])
                restored = second.get_side_topic(side.id)
                self.assertEqual(restored.state, SideTopicState.EXPIRED)
                self.assertTrue(restored.requires_mention)
                self.assertEqual(second.expire_live_side_topics(), ())
            finally:
                second.close()

    def test_schema_preserves_native_history_boundary_with_schedule_metadata(
        self,
    ) -> None:
        connection = self.store._connection  # Architecture contract.
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        columns = {
            row[1]
            for table in tables
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }

        self.assertEqual(
            tables,
            {
                "schema_version",
                "sqlite_sequence",
                "work_items",
                "work_item_sessions",
                "work_item_relations",
                "work_item_labels",
                "scopes",
                "bindings",
                "projects",
                "dedup_keys",
                "side_topics",
                "schedule_plans",
                "schedule_runs",
                "schedule_requests",
                "session_defaults",
                "session_defaults_order",
                "managed_worktrees",
            },
        )
        self.assertTrue(
            {
                "prompt",
                "response",
                "cwd_copy",
                "turn_status",
                "turn_id",
                "queue",
                "effective_model",
                "effective_effort",
                "effective_service_tier",
            }.isdisjoint(columns)
        )
        for column, owning_table in (
            ("instructions", "schedule_plans"),
            ("initial_turn_id", "schedule_runs"),
        ):
            self.assertEqual(
                {
                    table
                    for table in tables
                    if column in {
                        row[1]
                        for row in connection.execute(f"PRAGMA table_info({table})")
                    }
                },
                {owning_table},
            )
        self.assertTrue(
            {
                "model_id",
                "effort_id",
                "service_tier_id",
                "settings_revision",
                "ever_activated",
                "message_context_mode",
                "context_anchor_message_id",
                "context_anchor_create_time_ms",
                "context_revision",
                "task_reactions_enabled",
                "progress_card_enabled",
                "feedback_revision",
            }.issubset(columns)
        )
        side_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(side_topics)").fetchall()
        }
        self.assertTrue(
            {
                "native_thread_id",
                "prompt",
                "response",
                "turn_id",
                "model_id",
                "effort_id",
                "service_tier_id",
            }.isdisjoint(side_columns)
        )

    def test_project_registry_rows_are_persistent_and_revision_guarded(self) -> None:
        first = self.store.bootstrap_project(alias="bootstrap", cwd="/tmp/default")
        self.assertTrue(first.enabled)
        self.assertEqual(first.revision, 1)
        self.store.bootstrap_project(alias="bootstrap", cwd="/tmp/ignored")
        self.assertEqual(self.store.get_project("bootstrap").cwd, "/tmp/default")

        project = self.store.register_project(alias="registered", cwd="/tmp/test")
        with self.assertRaises(ProjectConflict):
            self.store.register_project(alias="registered", cwd="/tmp/other")
        disabled = self.store.set_project_enabled(
            alias="registered",
            enabled=False,
            expected_revision=project.revision,
        )
        self.assertFalse(disabled.enabled)
        self.assertEqual(disabled.revision, 2)
        with self.assertRaises(ProjectRevisionConflict):
            self.store.set_project_enabled(
                alias="registered",
                enabled=True,
                expected_revision=project.revision,
            )


class BindingStoreManagementSchemaTest(unittest.TestCase):
    def test_unsupported_database_versions_are_rejected_without_changes(self) -> None:
        for version in (3, 6, 7, 8, 9, 10, 11, 12, SCHEMA_VERSION + 1):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as raw:
                path = Path(raw) / "channel.sqlite3"
                with sqlite3.connect(path) as connection:
                    connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
                    connection.execute("INSERT INTO schema_version VALUES (?)", (version,))
                    connection.execute("CREATE TABLE retained (value TEXT)")
                    connection.execute("INSERT INTO retained VALUES ('keep this data')")
                before = path.read_bytes()
                for opener in (validate_channel_database, BindingStore, lambda path: BindingStore(path, create=False)):
                    with self.subTest(opener=opener.__name__), self.assertRaisesRegex(RuntimeError, "unsupported.*schema version"):
                        opener(path)
                    self.assertEqual(path.read_bytes(), before)
                    self.assertFalse(Path(str(path) + "-wal").exists())
                    self.assertFalse(Path(str(path) + "-shm").exists())

    def test_nonempty_database_without_version_is_rejected_without_repair(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "channel.sqlite3"
            with sqlite3.connect(path) as connection:
                connection.execute("CREATE TABLE retained (value TEXT)")
                connection.execute("INSERT INTO retained VALUES ('keep this data')")
            before = path.read_bytes()
            for opener in (validate_channel_database, BindingStore, lambda path: BindingStore(path, create=False)):
                with self.assertRaises(RuntimeError):
                    opener(path)
                self.assertEqual(path.read_bytes(), before)

    def test_old_schema_with_hot_wal_is_rejected_without_checkpointing(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "channel.sqlite3"
            subprocess.run(
                [sys.executable, "-c", """
import os
import sys
from netizen_cli.bindings import BindingStore
store = BindingStore(sys.argv[1])
store._connection.execute("PRAGMA wal_autocheckpoint = 0")
store.register_project(alias="retained", cwd="/tmp/retained")
store._connection.execute("UPDATE schema_version SET version = 9")
os._exit(0)
""", str(path)],
                check=True, capture_output=True, timeout=10,
            )
            wal = Path(str(path) + "-wal")
            before, before_wal = path.read_bytes(), wal.read_bytes()
            self.assertTrue(before_wal)
            for opener in (validate_channel_database, BindingStore, lambda path: BindingStore(path, create=False)):
                with self.subTest(opener=opener.__name__), self.assertRaisesRegex(RuntimeError, "unsupported.*schema version"):
                    opener(path)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(wal.read_bytes(), before_wal)

    def test_current_schema_with_hot_wal_reopens_committed_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "channel.sqlite3"
            subprocess.run(
                [sys.executable, "-c", """
import os
import sys
from netizen_cli.bindings import BindingStore
store = BindingStore(sys.argv[1])
store._connection.execute("PRAGMA wal_autocheckpoint = 0")
store.register_project(alias="retained", cwd="/tmp/retained")
os._exit(0)
""", str(path)],
                check=True, capture_output=True, timeout=10,
            )
            self.assertTrue(Path(str(path) + "-wal").is_file())
            store = BindingStore(path, create=False)
            try:
                self.assertEqual(store.get_project("retained").cwd, "/tmp/retained")
            finally:
                store.close()

    def test_empty_file_or_empty_sqlite_database_can_be_initialized(self) -> None:
        for sqlite_header in (False, True):
            with self.subTest(sqlite_header=sqlite_header), tempfile.TemporaryDirectory() as raw:
                path = Path(raw) / "channel.sqlite3"
                path.touch()
                if sqlite_header:
                    with sqlite3.connect(path) as connection:
                        connection.execute("VACUUM")
                    self.assertGreater(path.stat().st_size, 0)
                store = BindingStore(path)
                store.close()
                validate_channel_database(path)

    def test_open_existing_rejects_missing_or_empty_database_without_creating_it(self) -> None:
        for kind in ("missing", "empty", "sqlite_header"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as raw:
                path = Path(raw) / "channel.sqlite3"
                if kind != "missing":
                    path.touch()
                if kind == "sqlite_header":
                    with sqlite3.connect(path) as connection:
                        connection.execute("VACUUM")
                before = path.read_bytes() if path.exists() else None
                with self.assertRaises(RuntimeError):
                    BindingStore(path, create=False)
                self.assertEqual(path.read_bytes() if path.exists() else None, before)
                self.assertFalse(Path(str(path) + "-wal").exists())

    def test_open_existing_does_not_initialize_database_lost_after_validation(self) -> None:
        for replacement in ("missing", "empty"):
            with self.subTest(replacement=replacement), tempfile.TemporaryDirectory() as raw:
                path = Path(raw) / "channel.sqlite3"
                BindingStore(path).close()

                def lose_database(database, **kwargs):
                    validate_channel_database(database, **kwargs)
                    path.unlink()
                    if replacement == "empty":
                        path.touch()

                with patch("netizen_cli.bindings.validate_channel_database", side_effect=lose_database):
                    with self.assertRaises((RuntimeError, sqlite3.OperationalError)):
                        BindingStore(path, create=False)
                self.assertEqual(path.read_bytes() if path.exists() else None,
                                 b"" if replacement == "empty" else None)

    def test_current_database_missing_activation_column_is_rejected_without_repair(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "channel.sqlite3"
            BindingStore(path).close()
            with sqlite3.connect(path) as connection:
                connection.execute("DROP TRIGGER scopes_activate_binding")
                connection.execute("ALTER TABLE bindings DROP COLUMN ever_activated")
            before = path.read_bytes()
            for opener in (validate_channel_database, BindingStore, lambda path: BindingStore(path, create=False)):
                with self.subTest(opener=opener.__name__), self.assertRaisesRegex(RuntimeError, "missing Binding columns: ever_activated"):
                    opener(path)
                self.assertEqual(path.read_bytes(), before)

    def test_current_database_read_only_validation_preserves_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "channel.sqlite3"
            store = BindingStore(path)
            project = store.register_project(alias="p", cwd="/tmp/project")
            binding = store.create_channel_binding(
                scope=FeishuScope("app", "chat", ScopeKind.DIRECT),
                project_alias="p", creator_id="user",
            )
            store.close()
            before = path.read_bytes()
            validate_channel_database(path)
            validate_channel_database(path)
            self.assertEqual(path.read_bytes(), before)
            restarted = BindingStore(path, create=False)
            try:
                self.assertEqual(restarted.get_project("p"), project)
                self.assertEqual(restarted.get(binding.id), binding)
            finally:
                restarted.close()


    def test_atomic_create_variants_enforce_project_and_scope_facts(self) -> None:
        next_id = 0

        def make_id() -> str:
            nonlocal next_id
            next_id += 1
            return f"binding-{next_id}"

        store = BindingStore(id_factory=make_id)
        direct = FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)
        missing = FeishuScope("cli_test", "oc_missing", ScopeKind.DIRECT)
        try:
            project = store.bootstrap_project(alias="enabled", cwd="/tmp/enabled")
            disabled = store.bootstrap_project(alias="disabled", cwd="/tmp/disabled")
            disabled = store.set_project_enabled(
                alias=disabled.alias,
                enabled=False,
                expected_revision=disabled.revision,
            )

            channel = store.create_channel_binding(
                scope=direct,
                project_alias=project.alias,
                expected_project_revision=project.revision,
                creator_id="ou_user",
            )
            self.assertTrue(channel.active)
            self.assertIsNotNone(channel.activated_at)
            self.assertEqual(store.get_scope(direct.key).scope, direct)

            admin = legacy_admin_lazy_binding(
                store,
                scope=direct,
                project_alias=project.alias,
                expected_project_revision=project.revision,
            )
            self.assertFalse(admin.active)
            self.assertIsNone(admin.activated_at)
            self.assertEqual(admin.creator_id, "admin:web")
            self.assertEqual(store.active_binding(direct.key).id, channel.id)
            activated = store.activate(
                scope_key=direct.key,
                binding_id=admin.id,
            )
            self.assertIsNotNone(activated.activated_at)
            self.assertTrue(activated.active)
            self.assertEqual(
                store._connection.execute(
                    "SELECT ever_activated FROM bindings WHERE binding_id = ?",
                    (admin.id,),
                ).fetchone()[0],
                1,
            )

            with self.assertRaises(ProjectDisabled):
                store.create_channel_binding(
                    scope=missing,
                    project_alias=disabled.alias,
                    creator_id="ou_user",
                )
            with self.assertRaises(ScopeNotFound):
                store.get_scope(missing.key)
            with self.assertRaises(ProjectRevisionConflict):
                store.create_channel_binding(
                    scope=missing,
                    project_alias=project.alias,
                    expected_project_revision=project.revision + 1,
                    creator_id="ou_user",
                )
            with self.assertRaises(ScopeNotFound):
                store.get_scope(missing.key)

            store._connection.execute(
                "UPDATE scopes SET app_id = 'tampered' WHERE scope_key = ?",
                (direct.key,),
            )
            with self.assertRaises(ScopeConflict):
                store.create_channel_binding(
                    scope=direct,
                    project_alias=project.alias,
                    creator_id="ou_user",
                )
        finally:
            store.close()

    def test_create_requires_registered_project_and_rolls_back_scope(self) -> None:
        scope = FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)
        for populated in (False, True):
            with self.subTest(populated=populated):
                store = BindingStore(id_factory=lambda: "binding")
                try:
                    if populated:
                        store.bootstrap_project(alias="known", cwd="/tmp/known")
                    with self.assertRaises(ProjectNotFound):
                        store.create_channel_binding(
                            scope=scope,
                            project_alias="missing",
                            creator_id="ou_user",
                        )
                    with self.assertRaises(ScopeNotFound):
                        store.get_scope(scope.key)
                    self.assertEqual(store.list_bindings(scope.key), [])
                finally:
                    store.close()


    def test_file_database_uses_bounded_full_wal_writer_and_hot_wal_is_legacy_readable(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "channel.sqlite3"
            store = BindingStore(path, id_factory=lambda: "binding")
            try:
                self.assertEqual(
                    store._connection.execute("PRAGMA journal_mode").fetchone()[0],
                    "wal",
                )
                self.assertEqual(
                    store._connection.execute("PRAGMA synchronous").fetchone()[0],
                    2,
                )
                self.assertLessEqual(
                    store._connection.execute("PRAGMA busy_timeout").fetchone()[0],
                    250,
                )
                assert store._query_connection is not None
                self.assertEqual(
                    store._query_connection.execute("PRAGMA query_only").fetchone()[0],
                    1,
                )
                self.assertEqual(
                    store._query_connection.execute("PRAGMA busy_timeout").fetchone()[0],
                    0,
                )
                store._connection.execute("PRAGMA wal_autocheckpoint = 0")
                store.bootstrap_project(alias="none", cwd="/tmp/none")
                scope = FeishuScope("cli_test", "oc_hot", ScopeKind.DIRECT)
                store.create_channel_binding(
                    scope=scope,
                    project_alias="none",
                    creator_id="ou_user",
                )
                wal_path = Path(str(path) + "-wal")
                self.assertTrue(wal_path.exists())
                self.assertGreater(wal_path.stat().st_size, 0)

                legacy = sqlite3.connect(path, timeout=0.1)
                try:
                    self.assertEqual(
                        legacy.execute("SELECT COUNT(*) FROM bindings").fetchone()[0],
                        1,
                    )
                    legacy.execute(
                        """
                        INSERT INTO bindings(
                            binding_id, scope_key, project_alias, native_thread_id,
                            model_id, effort_id, service_tier_id, settings_revision,
                            creator_id, created_at, activated_at
                        ) VALUES (?, ?, ?, NULL, NULL, NULL, NULL, 1, ?, ?, ?)
                        """,
                        (
                            "legacy-hot",
                            scope.key,
                            "none",
                            "ou_legacy",
                            "2030-01-01T00:00:00+00:00",
                            "2030-01-01T00:00:00+00:00",
                        ),
                    )
                    legacy.commit()
                finally:
                    legacy.close()
                self.assertIsNotNone(store.get("legacy-hot").activated_at)
            finally:
                store.close()

    def test_project_disable_serializes_before_binding_create(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "channel.sqlite3"
            writer = BindingStore(path)
            creator = BindingStore(path, id_factory=lambda: "binding")
            scope = FeishuScope("cli_test", "oc_race", ScopeKind.DIRECT)
            project = writer.bootstrap_project(alias="race", cwd="/tmp/race")
            # This tests transaction ordering, not the production lock timeout.
            # Leave room for slow CI scheduling while the writer holds its lock.
            creator._connection.execute("PRAGMA busy_timeout = 5000")
            attempting_transaction = threading.Event()
            result: list[BaseException | object] = []

            def trace(statement: str) -> None:
                if statement == "BEGIN IMMEDIATE":
                    attempting_transaction.set()

            creator._connection.set_trace_callback(trace)

            def create() -> None:
                try:
                    result.append(
                        creator.create_channel_binding(
                            scope=scope,
                            project_alias=project.alias,
                            creator_id="ou_user",
                        )
                    )
                except BaseException as error:
                    result.append(error)

            thread = threading.Thread(target=create)
            try:
                with writer._transaction():
                    writer._connection.execute(
                        """
                        UPDATE projects
                        SET enabled = 0, revision = revision + 1, updated_at = ?
                        WHERE alias = ?
                        """,
                        ("2030-01-01T00:00:00+00:00", project.alias),
                    )
                    thread.start()
                    self.assertTrue(
                        attempting_transaction.wait(5),
                        "binding creation did not attempt its transaction",
                    )
                    self.assertTrue(thread.is_alive())
                thread.join(10)
                self.assertFalse(thread.is_alive(), "binding creation did not finish")
                self.assertEqual(len(result), 1)
                self.assertIsInstance(result[0], ProjectDisabled)
                self.assertEqual(
                    writer._connection.execute(
                        "SELECT COUNT(*) FROM bindings"
                    ).fetchone()[0],
                    0,
                )
                with self.assertRaises(ScopeNotFound):
                    writer.get_scope(scope.key)
            finally:
                if thread.is_alive():
                    thread.join(10)
                creator._connection.set_trace_callback(None)
                creator.close()
                writer.close()

    def test_project_revision_cas_has_one_concurrent_winner(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "channel.sqlite3"
            first = BindingStore(path)
            second = BindingStore(path)
            project = first.bootstrap_project(alias="race", cwd="/tmp/race")
            barrier = threading.Barrier(2)
            results: list[BaseException | object] = []
            result_lock = threading.Lock()

            def disable(store: BindingStore) -> None:
                barrier.wait()
                try:
                    result: BaseException | object = store.set_project_enabled(
                        alias=project.alias,
                        enabled=False,
                        expected_revision=project.revision,
                    )
                except BaseException as error:
                    result = error
                with result_lock:
                    results.append(result)

            threads = (
                threading.Thread(target=disable, args=(first,)),
                threading.Thread(target=disable, args=(second,)),
            )
            try:
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(0.5)
                    self.assertFalse(thread.is_alive())
                self.assertEqual(
                    sum(not isinstance(result, BaseException) for result in results),
                    1,
                )
                self.assertEqual(
                    sum(
                        isinstance(result, ProjectRevisionConflict)
                        for result in results
                    ),
                    1,
                )
                self.assertFalse(first.get_project(project.alias).enabled)
                self.assertEqual(first.get_project(project.alias).revision, 2)
            finally:
                second.close()
                first.close()

    def test_context_anchor_cas_has_one_concurrent_winner(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "channel.sqlite3"
            first = BindingStore(path, id_factory=lambda: "binding")
            second = BindingStore(path)
            first.bootstrap_project(alias="none", cwd="/tmp/none")
            group = FeishuScope("cli_test", "oc_context_race", ScopeKind.GROUP)
            initial = MessageContextAnchor("om_initial", 1_700_000_000_000)
            binding = first.create_channel_binding(
                scope=group,
                project_alias="none",
                creator_id="ou_user",
                message_context_mode=MentionContextMode.CATCH_UP,
                context_anchor=initial,
            )
            barrier = threading.Barrier(2)
            results: list[BaseException | object] = []
            result_lock = threading.Lock()

            def commit(store: BindingStore, suffix: str) -> None:
                barrier.wait()
                try:
                    result: BaseException | object = store.commit_context_anchor(
                        binding_id=binding.id,
                        expected_context_revision=1,
                        anchor=MessageContextAnchor(
                            f"om_{suffix}",
                            1_700_000_001_000,
                        ),
                    )
                except BaseException as error:
                    result = error
                with result_lock:
                    results.append(result)

            threads = (
                threading.Thread(target=commit, args=(first, "first")),
                threading.Thread(target=commit, args=(second, "second")),
            )
            try:
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(0.5)
                    self.assertFalse(thread.is_alive())
                self.assertEqual(
                    sum(not isinstance(result, BaseException) for result in results),
                    1,
                )
                self.assertEqual(
                    sum(
                        isinstance(result, BindingContextRevisionConflict)
                        for result in results
                    ),
                    1,
                )
                self.assertEqual(first.get(binding.id).context_revision, 2)
            finally:
                second.close()
                first.close()


class BindingStoreQueryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        ids = (f"binding-{number:03d}" for number in range(100))
        self.store = BindingStore(
            Path(self.temp.name) / "channel.sqlite3",
            id_factory=lambda: next(ids),
        )
        self.store.bootstrap_project(alias="alpha", cwd="/tmp/alpha")
        self.store.bootstrap_project(alias="beta", cwd="/tmp/beta")
        self.direct = FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)
        self.topic = FeishuScope(
            "cli_test", "oc_group", ScopeKind.TOPIC, "omt_topic"
        )

    async def asyncTearDown(self) -> None:
        await self.store.aclose()
        self.temp.cleanup()

    def create_binding(
        self,
        *,
        scope: FeishuScope,
        project: str,
        created_at: str,
        native: bool = False,
    ):
        binding = self.store.create_channel_binding(
            scope=scope,
            project_alias=project,
            creator_id="ou_user",
        )
        self.store._connection.execute(
            "UPDATE bindings SET created_at = ?, activated_at = ? WHERE binding_id = ?",
            (created_at, created_at, binding.id),
        )
        if native:
            self.store.assign_native_thread_id(binding.id, "native-" + binding.id)
        return self.store.get(binding.id)

    async def test_binding_keyset_is_stable_and_filters_in_sql(self) -> None:
        first = self.create_binding(
            scope=self.direct,
            project="alpha",
            created_at="2030-01-01T00:00:00+00:00",
        )
        second = self.create_binding(
            scope=self.topic,
            project="beta",
            created_at="2030-01-02T00:00:00+00:00",
            native=True,
        )
        third = self.create_binding(
            scope=self.topic,
            project="beta",
            created_at="2030-01-02T00:00:00+00:00",
        )

        page = await self.store.query_bindings(limit=2)
        self.assertEqual(
            [item.binding.id for item in page.items],
            sorted((second.id, third.id), reverse=True),
        )
        self.assertIsNotNone(page.next_cursor)
        remainder = await self.store.query_bindings(
            cursor=page.next_cursor,
            limit=2,
        )
        self.assertEqual([item.binding.id for item in remainder.items], [first.id])
        self.assertIsNone(remainder.next_cursor)

        filtered = await self.store.query_bindings(
            query=BindingQuery(
                project_alias="beta",
                scope_kind=ScopeKind.TOPIC,
                chat_id="oc_group",
                topic_id="omt_topic",
                materialized=True,
                identity=second.native_thread_id,
                created_from="2030-01-02T00:00:00+00:00",
                created_before="2030-01-03T00:00:00+00:00",
            )
        )
        self.assertEqual([item.binding.id for item in filtered.items], [second.id])
        self.assertEqual(filtered.items[0].scope.kind, ScopeKind.TOPIC)

        current = await self.store.query_bindings(
            query=BindingQuery(current=True)
        )
        self.assertEqual(
            {item.binding.id for item in current.items},
            {first.id, third.id},
        )
        hundred = await self.store.query_bindings(limit=100)
        self.assertEqual(len(hundred.items), 3)
        with self.assertRaises(ValueError):
            await self.store.query_bindings(limit=101)
        with self.assertRaises(ValueError):
            await self.store.query_bindings(query=BindingQuery(chat_id=""))

    async def test_binding_multiselect_is_or_within_filters_and_and_across(self) -> None:
        first = self.create_binding(
            scope=self.direct, project="alpha", created_at="2030-01-01T00:00:00+00:00",
        )
        second = self.create_binding(
            scope=self.topic, project="beta", created_at="2030-01-02T00:00:00+00:00",
        )
        third = self.create_binding(
            scope=self.topic, project="alpha", created_at="2030-01-03T00:00:00+00:00",
        )
        self.create_binding(
            scope=FeishuScope("cli_test", "oc_group", ScopeKind.GROUP),
            project="beta", created_at="2030-01-04T00:00:00+00:00",
        )
        self.store.set_project_enabled(alias="beta", enabled=False, expected_revision=1)
        filters = BindingQuery(
            project_aliases=("alpha", "beta"),
            scope_kinds=(ScopeKind.DIRECT, ScopeKind.TOPIC),
        )
        first_page = await self.store.query_bindings(query=filters, limit=2)
        self.assertEqual([item.binding.id for item in first_page.items], [third.id, second.id])
        second_page = await self.store.query_bindings(
            query=filters, limit=2, cursor=first_page.next_cursor,
        )
        self.assertEqual([item.binding.id for item in second_page.items], [first.id])
        self.assertIsNone(second_page.next_cursor)
        current = await self.store.query_bindings(query=BindingQuery(
            project_aliases=("alpha", "beta"),
            scope_kinds=(ScopeKind.DIRECT, ScopeKind.TOPIC), current=True,
            created_from="2030-01-02T00:00:00+00:00",
        ))
        self.assertEqual([item.binding.id for item in current.items], [third.id])
        inactive = await self.store.query_bindings(query=BindingQuery(
            project_aliases=("alpha", "beta"),
            scope_kinds=(ScopeKind.DIRECT, ScopeKind.TOPIC), current=False,
        ))
        self.assertEqual([item.binding.id for item in inactive.items], [second.id])

    async def test_binding_sort_orders_all_filtered_rows_before_pagination(self) -> None:
        matching = []
        for index in range(40):
            binding = self.create_binding(
                scope=self.topic, project="alpha" if index < 30 else "beta",
                created_at=f"2030-01-01T00:{index // 3:02d}:00+00:00",
            )
            if index < 30:
                matching.append(binding)
        for direction in ("asc", "desc"):
            with self.subTest(direction=direction):
                query = BindingQuery(project_alias="alpha", sort_direction=direction)
                expected = sorted(
                    matching, key=lambda binding: (binding.created_at, binding.id),
                    reverse=direction == "desc",
                )
                first = await self.store.query_bindings(query=query, limit=20)
                self.assertEqual(
                    [item.binding.id for item in first.items],
                    [binding.id for binding in expected[:20]],
                )
                self.assertIsNotNone(first.next_cursor)
                second = await self.store.query_bindings(query=query, cursor=first.next_cursor, limit=20)
                self.assertEqual(
                    [item.binding.id for item in second.items],
                    [binding.id for binding in expected[20:]],
                )
                self.assertIsNone(second.next_cursor)

    async def test_binding_native_page_lookup_joins_only_filtered_requested_ids_off_loop(self) -> None:
        older = self.create_binding(
            scope=self.topic, project="alpha", created_at="2030-01-01T00:00:00+00:00", native=True,
        )
        current = self.create_binding(
            scope=self.topic, project="alpha", created_at="2030-01-02T00:00:00+00:00", native=True,
        )
        other = self.create_binding(
            scope=self.direct, project="beta", created_at="2030-01-03T00:00:00+00:00", native=True,
        )
        statements = []
        reader_threads = []

        def trace(statement):
            statements.append(statement)
            reader_threads.append(threading.get_ident())

        await self.store._submit_query(
            lambda connection: connection.set_trace_callback(trace), deadline_seconds=1,
        )
        query = BindingQuery(
            project_alias="alpha", scope_kind=ScopeKind.TOPIC,
            app_id="cli_test", chat_id="oc_group", topic_id="omt_topic", current=False,
        )
        items = await self.store.query_bindings_by_native_thread_ids(
            thread_ids=(older.native_thread_id, current.native_thread_id, other.native_thread_id),
            query=query,
        )
        self.assertEqual([item.binding.id for item in items], [older.id])
        self.assertEqual(items[0].scope.scope, self.topic)
        self.assertEqual(len(statements), 1)
        self.assertIn("b.native_thread_id IN (", statements[0])
        self.assertEqual(len(set(reader_threads)), 1)
        self.assertNotEqual(reader_threads[0], threading.get_ident())

        items = await self.store.query_bindings_by_native_thread_ids(
            thread_ids=(current.native_thread_id,), query=BindingQuery(identity=older.id),
        )
        self.assertEqual(items, ())
        items = await self.store.query_bindings_by_native_thread_ids(
            thread_ids=(current.native_thread_id, current.native_thread_id, "unknown"),
            query=BindingQuery(identity=current.native_thread_id),
        )
        self.assertEqual([item.binding.id for item in items], [current.id])

    async def test_binding_native_page_lookup_rejects_unbounded_or_invalid_ids(self) -> None:
        for thread_ids in (("",), (None,), (1,), tuple(f"native-{index}" for index in range(101))):
            with self.subTest(thread_ids=thread_ids), self.assertRaises(ValueError):
                await self.store.query_bindings_by_native_thread_ids(thread_ids=thread_ids)
        with patch.object(self.store, "_submit_query", side_effect=AssertionError("empty lookup read")):
            self.assertEqual(await self.store.query_bindings_by_native_thread_ids(thread_ids=()), ())

    async def test_native_id_batch_work_stays_bounded_as_scope_and_project_grow(self) -> None:
        target = self.create_binding(
            scope=self.topic, project="alpha", created_at="2030-01-01T00:00:00+00:00", native=True,
        )
        connection = self.store._connection
        # These newer rows used to make a tiny ID lookup traverse the whole
        # Scope/Project. Count VM work, not elapsed time or a planner's wording.
        connection.execute(
            """
            WITH RECURSIVE numbers(value) AS (
                VALUES(1) UNION ALL SELECT value + 1 FROM numbers WHERE value < 10000
            )
            INSERT INTO bindings (
                binding_id, scope_key, project_alias, native_thread_id,
                creator_id, created_at, activated_at
            )
            SELECT 'bulk-' || value, ?, 'alpha', 'native-bulk-' || value,
                   'ou_user', '2030-01-02T00:00:00+00:00', '2030-01-02T00:00:00+00:00'
            FROM numbers
            """,
            (self.topic.key,),
        )
        for query in (
            BindingQuery(project_alias="alpha", materialized=True),
            BindingQuery(app_id="cli_test", scope_kind=ScopeKind.TOPIC,
                         chat_id="oc_group", topic_id="omt_topic", materialized=True),
        ):
            with self.subTest(query=query):
                statement, parameters = _binding_inventory_statement(
                    query=query, cursor=None, limit=1, thread_ids=(target.native_thread_id,),
                )
                steps = 0

                def progress():
                    nonlocal steps
                    steps += 100
                    return int(steps > 10000)

                connection.set_progress_handler(progress, 100)
                try:
                    rows = connection.execute(statement, parameters).fetchall()
                finally:
                    connection.set_progress_handler(None, 0)
                self.assertEqual([row["binding_id"] for row in rows], [target.id])
                self.assertLess(steps, 10000)

    async def test_binding_candidates_filter_once_and_reject_overflow(self) -> None:
        expected = []
        for index in range(4):
            binding = self.create_binding(
                scope=self.topic, project="alpha" if index < 2 else "beta",
                created_at=f"2030-01-0{index + 1}T00:00:00+00:00", native=True,
            )
            if index < 2:
                expected.append(binding.id)
        statements = []
        await self.store._submit_query(
            lambda connection: connection.set_trace_callback(statements.append), deadline_seconds=1,
        )
        query = BindingQuery(project_alias="alpha", chat_id="oc_group", materialized=True)
        candidates = await self.store.query_binding_candidates(query=query, limit=2)
        self.assertEqual([item.binding.id for item in candidates], list(reversed(expected)))
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].lstrip().startswith("SELECT"))
        self.assertIn("LIMIT 3", statements[0])
        with self.assertRaisesRegex(ValueError, "bounded inventory limit"):
            await self.store.query_binding_candidates(query=query, limit=1)
        self.assertEqual(
            await self.store.query_binding_candidates(query=BindingQuery(chat_id="no-match"), limit=1), (),
        )
        for limit in (0, -1, True, 100_001):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                await self.store.query_binding_candidates(limit=limit)

    async def test_side_sort_uses_selected_time_and_filters_before_pagination(self) -> None:
        parent = self.create_binding(
            scope=self.topic, project="alpha", created_at="2030-01-01T00:00:00+00:00",
        )
        matching = []
        for index in range(40):
            side = self.store.create_side_topic(
                app_id="cli_test", chat_id="oc_group", source_message_id=f"om_source_{index}",
                parent_binding_id=parent.id, creator_id="ou_user", requires_mention=True,
            )
            created = f"2030-01-01T00:{index // 3:02d}:00+00:00"
            updated = f"2030-02-01T00:{20 - index // 3:02d}:00+00:00"
            self.store._connection.execute(
                "UPDATE side_topics SET created_at = ?, updated_at = ?, state = ? WHERE side_id = ?",
                (created, updated, "open" if index < 30 else "failed", side.id),
            )
            if index < 30:
                matching.append((side.id, created, updated))
        for sort_by in ("created_at", "updated_at"):
            for direction in ("asc", "desc"):
                with self.subTest(sort_by=sort_by, direction=direction):
                    query = SideTopicQuery(
                        states=(SideTopicState.OPEN,), chat_id="oc_group",
                        sort_by=sort_by, sort_direction=direction,
                    )
                    expected = sorted(
                        matching, key=lambda item: (item[1 if sort_by == "created_at" else 2], item[0]),
                        reverse=direction == "desc",
                    )
                    # Check ordering and page boundaries independently of CI
                    # scheduling latency; deadline behavior has separate tests.
                    first = await self.store.query_side_topics(query=query, limit=20, deadline_seconds=2)
                    self.assertEqual([item.side_topic.id for item in first.items], [item[0] for item in expected[:20]])
                    self.assertIsNotNone(first.next_cursor)
                    self.assertEqual(first.next_cursor.created_at, expected[19][1])
                    self.assertEqual(first.next_cursor.updated_at, expected[19][2] if sort_by == "updated_at" else None)
                    second = await self.store.query_side_topics(
                        query=query, cursor=first.next_cursor, limit=20, deadline_seconds=2,
                    )
                    self.assertEqual([item.side_topic.id for item in second.items], [item[0] for item in expected[20:]])
                    self.assertIsNone(second.next_cursor)

    async def test_sort_inputs_and_missing_updated_cursor_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "sort direction"):
            await self.store.query_bindings(query=BindingQuery(sort_direction="DESC; DROP TABLE bindings"))
        with self.assertRaisesRegex(ValueError, "sort direction"):
            await self.store.query_binding_candidates(query=BindingQuery(sort_direction="invalid"))
        for query in (
            SideTopicQuery(sort_by="created_at DESC; DROP TABLE side_topics"),
            SideTopicQuery(sort_direction="invalid"),
        ):
            with self.subTest(query=query), self.assertRaisesRegex(ValueError, "sort"):
                await self.store.query_side_topics(query=query)
        with self.assertRaisesRegex(ValueError, "cursor time"):
            await self.store.query_side_topics(
                query=SideTopicQuery(sort_by="updated_at"), cursor=SideTopicCursor("2030-01-01", "side"),
            )

    async def test_side_extra_ids_preserve_other_filters_and_keyset_pagination(self) -> None:
        alpha = self.create_binding(
            scope=self.direct, project="alpha", created_at="2030-01-01T00:00:00+00:00",
        )
        beta = self.create_binding(
            scope=self.topic, project="beta", created_at="2030-01-01T00:00:00+00:00",
        )
        side_ids = []
        for index, (parent, day, chat_id, state) in enumerate((
            (alpha, 1, "oc_group", SideTopicState.CREATING),
            (alpha, 2, "oc_group", SideTopicState.CREATING),
            (alpha, 3, "oc_group", SideTopicState.CREATING),
            (alpha, 3, "oc_other", SideTopicState.CREATING),
            (alpha, 3, "oc_group", SideTopicState.FAILED),
            (alpha, 4, "oc_group", SideTopicState.CREATING),
            (beta, 3, "oc_group", SideTopicState.CREATING),
        )):
            side = self.store.create_side_topic(
                app_id="cli_test", chat_id=chat_id, source_message_id=f"om_source_{index}",
                parent_binding_id=parent.id, creator_id="ou_user", requires_mention=True,
            )
            self.store._connection.execute(
                "UPDATE side_topics SET created_at = ?, state = ? WHERE side_id = ?",
                (f"2030-01-0{day}T00:00:00+00:00", state.value, side.id),
            )
            side_ids.append(side.id)
        self.store.delete_binding(alpha.id)
        query = SideTopicQuery(
            project_aliases=("alpha",), chat_id="oc_group", states=(SideTopicState.CREATING,),
            created_from="2030-01-02T00:00:00+00:00", created_before="2030-01-04T00:00:00+00:00",
        )
        first = await self.store.query_side_topics(
            query=query, extra_side_ids=tuple(side_ids[:-1]), limit=1,
        )
        self.assertEqual([item.side_topic.id for item in first.items], [side_ids[2]])
        self.assertIsNone(first.items[0].project_alias)
        self.assertIsNotNone(first.next_cursor)
        following = await self.store.query_side_topics(
            query=query, extra_side_ids=tuple(side_ids[:-1]), cursor=first.next_cursor, limit=100,
        )
        self.assertEqual([item.side_topic.id for item in following.items], [side_ids[1]])
        self.assertIsNone(following.next_cursor)

    async def test_side_keyset_project_filters_and_project_aggregates(self) -> None:
        alpha = self.create_binding(
            scope=self.direct,
            project="alpha",
            created_at="2030-01-01T00:00:00+00:00",
            native=True,
        )
        beta = self.create_binding(
            scope=self.topic,
            project="beta",
            created_at="2030-01-02T00:00:00+00:00",
        )
        side_ids: list[str] = []
        for number, binding in enumerate((alpha, beta, beta)):
            side = self.store.create_side_topic(
                app_id="cli_test",
                chat_id="oc_group",
                source_message_id=f"om_source_{number}",
                parent_binding_id=binding.id,
                creator_id="ou_user",
                requires_mention=True,
            )
            timestamp = f"2030-01-0{number + 1}T00:00:00+00:00"
            self.store._connection.execute(
                "UPDATE side_topics SET created_at = ?, updated_at = ? WHERE side_id = ?",
                (timestamp, timestamp, side.id),
            )
            side_ids.append(side.id)
        self.store.transition_side_topic(side_ids[-1], SideTopicState.FAILED)

        first_page = await self.store.query_side_topics(limit=2)
        self.assertEqual(
            [item.side_topic.id for item in first_page.items],
            list(reversed(side_ids[1:])),
        )
        second_page = await self.store.query_side_topics(
            cursor=first_page.next_cursor,
            limit=2,
        )
        self.assertEqual(
            [item.side_topic.id for item in second_page.items],
            [side_ids[0]],
        )
        filtered = await self.store.query_side_topics(
            query=SideTopicQuery(
                project_alias="beta",
                parent_binding_id=beta.id,
                chat_id="oc_group",
                state=SideTopicState.FAILED,
            )
        )
        self.assertEqual(
            [item.side_topic.id for item in filtered.items],
            [side_ids[-1]],
        )
        self.assertEqual(filtered.items[0].project_alias, "beta")

        multi = await self.store.query_side_topics(
            query=SideTopicQuery(
                project_aliases=("beta", "alpha", "beta"),
                states=(SideTopicState.FAILED, SideTopicState.CREATING),
                chat_id="oc_group",
            ), limit=1,
        )
        self.assertEqual(multi.items[0].side_topic.id, side_ids[-1])
        following = await self.store.query_side_topics(
            query=SideTopicQuery(
                project_aliases=("alpha", "beta"),
                states=(SideTopicState.CREATING, SideTopicState.FAILED),
                chat_id="oc_group",
            ), limit=100, cursor=multi.next_cursor,
        )
        self.assertEqual([item.side_topic.id for item in following.items], side_ids[-2::-1])

        inactive = legacy_admin_lazy_binding(
            self.store,
            scope=self.direct,
            project_alias="alpha",
            expected_project_revision=1,
        )
        aggregates = await self.store.query_project_aggregates(limit=1)
        self.assertEqual(aggregates.items[0].project.alias, "alpha")
        self.assertEqual(aggregates.items[0].binding_count, 2)
        self.assertEqual(aggregates.items[0].lazy_binding_count, 1)
        self.assertEqual(aggregates.items[0].materialized_binding_count, 1)
        self.assertEqual(
            aggregates.items[0].last_activated_at,
            "2030-01-01T00:00:00+00:00",
        )
        self.assertIsNone(inactive.activated_at)
        for query in (
            SideTopicQuery(project_aliases=()), SideTopicQuery(states=()),
            SideTopicQuery(states=("open",)), SideTopicQuery(project_aliases=("",)),
        ):
            with self.subTest(query=query), self.assertRaises(ValueError):
                await self.store.query_side_topics(query=query)
        with self.assertRaises(ValueError):
            await self.store.query_side_topics(limit=101)
        with self.assertRaises(ValueError):
            await self.store.query_project_aggregates(limit=51)
        self.assertEqual(aggregates.next_cursor, "alpha")
        beta_page = await self.store.query_project_aggregates(
            cursor=aggregates.next_cursor,
            limit=1,
        )
        self.assertEqual(beta_page.items[0].project.alias, "beta")
        native_projects = await self.store.project_aliases_for_native_threads(
            (alpha.native_thread_id, "native-missing")
        )
        self.assertEqual(
            native_projects,
            {alpha.native_thread_id: "alpha"},
        )

    async def test_query_deadline_interrupts_sql_and_reader_recovers(self) -> None:
        with self.assertRaises(BindingQueryTimeout):
            await self.store._read_rows(
                """
                WITH RECURSIVE numbers(value) AS (
                    VALUES(1) UNION ALL
                    SELECT value + 1 FROM numbers WHERE value < 1000000
                )
                SELECT SUM(left_side.value * right_side.value)
                FROM numbers left_side, numbers right_side
                """,
                deadline_seconds=0.002,
            )
        rows = await self.store._read_rows("SELECT 1", deadline_seconds=2)
        self.assertEqual([row[0] for row in rows], [1])

    @asynccontextmanager
    async def held_query_worker(self, *, deadline_seconds=10):
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()

        def blocked_query(connection: sqlite3.Connection) -> int:
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise AssertionError("event loop did not release the query worker")
            return connection.execute("SELECT 1").fetchone()[0]

        first = asyncio.create_task(
            self.store._submit_query(blocked_query, deadline_seconds=deadline_seconds)
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            yield first, release
        finally:
            release.set()
            await asyncio.gather(first, return_exceptions=True)
            await asyncio.wait_for(self.store.drain_queries(), timeout=5)

    async def test_query_queue_is_bounded_without_stalling_loop_or_parallel_sql(self) -> None:
        with patch("netizen_cli.bindings._ADMIN_QUERY_CAPACITY", 3):
            async with self.held_query_worker() as (first, release):
                executed = []

                def queued(connection):
                    executed.append(threading.get_ident())
                    return connection.execute("SELECT 1").fetchone()[0]

                pending = [asyncio.create_task(self.store._submit_query(
                    queued, deadline_seconds=5,
                )) for _ in range(2)]
                try:
                    await asyncio.sleep(0)
                    self.assertFalse(first.done())
                    self.assertTrue(all(not task.done() for task in pending))
                    self.assertEqual(executed, [])
                    with self.assertRaises(BindingQueryBusy):
                        await self.store.query_bindings()
                    release.set()
                    self.assertEqual(await asyncio.gather(first, *pending), [1, 1, 1])
                    self.assertEqual(len(set(executed)), 1)
                    self.assertNotEqual(executed[0], threading.get_ident())
                finally:
                    release.set()
                    await asyncio.gather(*pending, return_exceptions=True)
        self.assertEqual((await self.store._read_rows("SELECT 2", deadline_seconds=2))[0][0], 2)

    async def test_cancelled_query_waiters_and_drain_keep_actual_work_counted(self) -> None:
        with patch("netizen_cli.bindings._ADMIN_QUERY_CAPACITY", 2):
            async with self.held_query_worker() as (first, _):
                queued = asyncio.create_task(self.store.query_bindings(deadline_seconds=5))
                await asyncio.sleep(0)
                for task in (first, queued):
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                drain = asyncio.create_task(self.store.drain_queries())
                await asyncio.sleep(0)
                drain.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await drain
                self.assertEqual(len(self.store._query_futures), 2)
                self.assertTrue(all(not future.done() for future in self.store._query_futures))
                with self.assertRaises(BindingQueryBusy):
                    await self.store.query_bindings()
        self.assertFalse(self.store._query_futures)

    async def test_queued_timeout_returns_before_worker_is_free_and_skips_sql(self) -> None:
        executed = threading.Event()
        with patch("netizen_cli.bindings._ADMIN_QUERY_CAPACITY", 2):
            async with self.held_query_worker() as (first, _):
                with self.assertRaises(BindingQueryTimeout):
                    await asyncio.wait_for(self.store._submit_query(
                        lambda connection: executed.set(), deadline_seconds=0.02,
                    ), timeout=2)
                self.assertFalse(first.done())
                self.assertFalse(executed.is_set())
                with self.assertRaises(BindingQueryBusy):
                    await self.store.query_bindings()
        self.assertFalse(executed.is_set())
        self.assertFalse(self.store._query_futures)
        self.assertEqual((await self.store._read_rows("SELECT 1", deadline_seconds=2))[0][0], 1)

    async def test_running_timeout_keeps_capacity_until_worker_finishes(self) -> None:
        with patch("netizen_cli.bindings._ADMIN_QUERY_CAPACITY", 1):
            async with self.held_query_worker(deadline_seconds=0.05) as (first, _):
                with self.assertRaises(BindingQueryTimeout):
                    await asyncio.wait_for(first, timeout=2)
                self.assertEqual(len(self.store._query_futures), 1)
                with self.assertRaises(BindingQueryBusy):
                    await self.store.query_bindings()
        self.assertFalse(self.store._query_futures)
        self.assertEqual((await self.store._read_rows("SELECT 1", deadline_seconds=2))[0][0], 1)

    async def test_queue_time_and_short_sql_share_one_deadline(self) -> None:
        async with self.held_query_worker() as (_, release):
            now = 100.0

            def operation(connection):
                nonlocal now
                # Nine seconds were spent queued; two more exceed the original
                # ten-second budget, even for SQL shorter than 100 opcodes.
                now += 2
                return connection.execute("SELECT 1").fetchone()[0]

            with patch("netizen_cli.bindings.time", SimpleNamespace(monotonic=lambda: now)):
                query = asyncio.create_task(self.store._submit_query(operation, deadline_seconds=10))
                await asyncio.sleep(0)
                now += 9
                release.set()
                with self.assertRaises(BindingQueryTimeout):
                    await query

    async def test_close_rejects_new_queries_and_drains_queued_work(self) -> None:
        async with self.held_query_worker() as (first, release):
            queued = asyncio.create_task(self.store._read_rows("SELECT 2", deadline_seconds=5))
            closing = asyncio.create_task(self.store.aclose())
            try:
                await asyncio.sleep(0)
                self.assertFalse(closing.done())
                with self.assertRaises(BindingQueryClosed):
                    await self.store.query_bindings()
                release.set()
                self.assertEqual(await first, 1)
                self.assertEqual((await queued)[0][0], 2)
                await closing
            finally:
                release.set()
                await asyncio.gather(queued, closing, return_exceptions=True)
        with self.assertRaises(BindingQueryClosed):
            await self.store.query_bindings()

    async def test_query_deadline_must_be_positive_and_finite(self) -> None:
        for budget in (0, -1, float("inf"), float("nan")):
            with self.subTest(budget=budget), self.assertRaises(ValueError):
                await self.store._submit_query(lambda connection: None, deadline_seconds=budget)

    async def test_wal_reader_does_not_block_real_writer_commit(self) -> None:
        project = self.store.get_project("alpha")
        self.create_binding(
            scope=self.direct,
            project="alpha",
            created_at="2030-01-01T00:00:00+00:00",
        )
        entered = threading.Event()
        release = threading.Event()

        def held_read(connection: sqlite3.Connection) -> int:
            connection.execute("BEGIN")
            try:
                count = connection.execute("SELECT COUNT(*) FROM bindings").fetchone()[0]
                entered.set()
                release.wait(1)
                return count
            finally:
                connection.execute("COMMIT")

        reader = asyncio.create_task(
            self.store._submit_query(held_read, deadline_seconds=2)
        )
        while not entered.is_set():
            await asyncio.sleep(0)
        started = time.monotonic()
        disabled = await asyncio.to_thread(
            self.store.set_project_enabled,
            alias=project.alias,
            enabled=False,
            expected_revision=project.revision,
        )
        elapsed = time.monotonic() - started
        self.assertFalse(disabled.enabled)
        self.assertLess(elapsed, 0.25)
        release.set()
        self.assertEqual(await reader, 1)

    async def test_query_plans_use_compatible_keyset_indexes(self) -> None:
        binding_sql, binding_parameters = _binding_inventory_statement(
            query=BindingQuery(),
            cursor=BindingCursor("2030-01-02", "binding-050"),
            limit=26,
        )
        binding_plan = " ".join(
            row[3]
            for row in self.store._connection.execute(
                "EXPLAIN QUERY PLAN " + binding_sql,
                binding_parameters,
            ).fetchall()
        )
        self.assertIn("bindings_global_created", binding_plan)
        self.assertNotIn("USE TEMP B-TREE", binding_plan)

        project_sql, project_parameters = _binding_inventory_statement(
            query=BindingQuery(project_alias="alpha"),
            cursor=None,
            limit=26,
        )
        project_plan = " ".join(
            row[3]
            for row in self.store._connection.execute(
                "EXPLAIN QUERY PLAN " + project_sql,
                project_parameters,
            ).fetchall()
        )
        self.assertIn("bindings_project_created", project_plan)
        self.assertNotIn("USE TEMP B-TREE", project_plan)

        side_sql, side_parameters = _side_inventory_statement(
            query=SideTopicQuery(state=SideTopicState.OPEN),
            cursor=SideTopicCursor("2030-01-02", "side-050"),
            limit=26,
        )
        side_plan = " ".join(
            row[3]
            for row in self.store._connection.execute(
                "EXPLAIN QUERY PLAN " + side_sql,
                side_parameters,
            ).fetchall()
        )
        self.assertIn("side_topics_state_created", side_plan)
        self.assertNotIn("USE TEMP B-TREE", side_plan)

    async def test_bidirectional_updated_and_created_plans_use_index_seek(self) -> None:
        for direction in ("asc", "desc"):
            for state in (None, SideTopicState.OPEN):
                with self.subTest(direction=direction, state=state):
                    statement, parameters = _side_inventory_statement(
                        query=SideTopicQuery(state=state, sort_by="updated_at", sort_direction=direction),
                        cursor=SideTopicCursor("2030-01-01", "side-050", "2030-02-01"), limit=21,
                    )
                    plan = " ".join(row[3] for row in self.store._connection.execute(
                        "EXPLAIN QUERY PLAN " + statement, parameters,
                    ))
                    self.assertIn("SEARCH st USING INDEX side_topics_" + ("state" if state else "global") + "_updated", plan)
                    self.assertNotIn("USE TEMP B-TREE", plan)
            with self.subTest(direction=direction):
                statement, parameters = _binding_inventory_statement(
                    query=BindingQuery(sort_direction=direction),
                    cursor=BindingCursor("2030-01-01", "binding-050"), limit=21,
                )
                plan = " ".join(row[3] for row in self.store._connection.execute(
                    "EXPLAIN QUERY PLAN " + statement, parameters,
                ))
                self.assertIn("SEARCH b USING INDEX bindings_global_created", plan)
                self.assertNotIn("USE TEMP B-TREE", plan)
