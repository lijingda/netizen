from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from netizen_cli.worktrees.policy import WorkspacePolicy
from netizen_cli.bindings import (
    BindingStore, ProjectDeleting, ProjectDisabled, ProjectInventoryConflict,
    ScopeConflict, ScopeNotFound, SideTopicState, validate_channel_database,
)
from netizen_cli.domain import FeishuScope, ScopeKind, MentionContextMode, MessageContextAnchor
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.session_settings import SessionSettings, BindingTurnSettings, BindingTaskFeedback
from netizen_cli.schedules.models import (
    ScheduleConflict, ScheduleError, ScheduleNotFound, ScheduleRequestConflict,
    ScheduleRevisionConflict, ScheduleRule, plan_lifecycle,
)


def stamp(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


class ScheduleRuleTest(unittest.TestCase):
    def test_daily_dst_skips_missing_time_and_uses_first_repeated_time(self):
        spring = ScheduleRule("daily", "America/New_York", at="02:30")
        self.assertEqual(spring.preview(stamp("2026-03-07T03:00:00-05:00"), 2), (
            stamp("2026-03-09T02:30:00-04:00"), stamp("2026-03-10T02:30:00-04:00"),
        ))
        autumn = ScheduleRule("daily", "America/New_York", at="01:30")
        first, second = autumn.preview(stamp("2026-11-01T00:00:00-04:00"), 2)
        self.assertEqual(first, stamp("2026-11-01T01:30:00-04:00"))
        self.assertEqual(second, stamp("2026-11-02T01:30:00-05:00"))
        self.assertEqual(autumn.next_after(first), second)

    def test_weekly_normalizes_selection_and_interval_does_not_follow_dst(self):
        weekly = ScheduleRule("weekly", "Asia/Shanghai", at="09:00", weekdays=(4, 0, 4))
        self.assertEqual(weekly.weekdays, (0, 4))
        self.assertEqual(weekly.next_after(stamp("2026-09-07T09:00:00+08:00")), stamp("2026-09-11T09:00:00+08:00"))
        start = stamp("2026-03-07T09:00:00-05:00")
        interval = ScheduleRule("interval", "America/New_York", every_minutes=1440, anchor=start)
        self.assertEqual(interval.next_after(start), stamp("2026-03-08T10:00:00-04:00"))
        self.assertEqual(interval.through(start + 86400, start + 86400 * 100000), (start + 86400 * 100000, 100000))

    def test_once_requires_absolute_minute_and_rule_roundtrip(self):
        once = ScheduleRule("once", "Asia/Shanghai", at="2026-09-09T09:00+08:00")
        self.assertEqual(once.preview(stamp("2026-09-08T09:00+08:00")), (stamp("2026-09-09T09:00+08:00"),))
        self.assertIsNone(once.next_after(stamp("2026-09-09T09:00+08:00")))
        self.assertEqual(ScheduleRule.from_dict(once.to_dict()), once)
        for payload in (
            dict(kind="once", timezone="UTC", at="2026-11-01T01:30"),
            dict(kind="once", timezone="UTC", at="2026-11-01T01:30:01Z"),
            dict(kind="weekly", timezone="UTC", at="09:00", weekdays=[]),
            dict(kind="weekly", timezone="UTC", at="09:00", weekdays=[True]),
            dict(kind="daily", timezone="UTC", at="25:00"),
            dict(kind="daily", timezone="bad/timezone", at="09:00"),
            dict(kind="interval", timezone="UTC", every_minutes=0, anchor=100),
            dict(kind="interval", timezone="UTC", every_minutes=True, anchor=100),
            dict(kind="daily", timezone="UTC", at="09:00", cron="* * * * *"),
        ):
            with self.subTest(payload=payload), self.assertRaises(ScheduleError):
                ScheduleRule.from_dict(payload)

    def test_unrepresentable_dates_and_wrong_types_are_schedule_errors(self):
        for payload in (
            dict(kind="interval", timezone="UTC", every_minutes=1, anchor=10 ** 1000),
            dict(kind="interval", timezone="UTC", every_minutes=1, anchor=10 ** 20),
            dict(kind="interval", timezone="UTC", every_minutes=1, anchor=float("inf")),
            dict(kind="interval", timezone="UTC", every_minutes=10 ** 1000, anchor=100),
            dict(kind="interval", timezone="UTC", every_minutes=1, anchor="100"),
            dict(kind="once", timezone="UTC", at=100),
            dict(kind="once", timezone="UTC", at={"hour": 9}),
            dict(kind="daily", timezone="UTC", at=[9, 0]),
            dict(kind="once", timezone="UTC", at="0001-01-01T00:00+01:00"),
            dict(kind="once", timezone="Asia/Shanghai", at="9999-12-31T23:59Z"),
        ):
            with self.subTest(payload=payload), self.assertRaises(ScheduleError):
                ScheduleRule.from_dict(payload)
        long_interval = ScheduleRule("interval", "UTC", every_minutes=3_000_000_000, anchor=100)
        with self.assertRaises(ScheduleError):
            long_interval.preview(100)

    def test_recurring_cutoff_is_inclusive_for_all_rules_and_missed_ranges(self):
        first = stamp("2026-09-07T09:00+08:00")
        cutoff = "2026-09-14T09:00+08:00"
        for rule, expected in (
            (ScheduleRule("daily", "Asia/Shanghai", at="09:00", end_at=cutoff), 8),
            (ScheduleRule("weekly", "Asia/Shanghai", at="09:00", weekdays=(0,), end_at=cutoff), 2),
            (ScheduleRule("interval", "Asia/Shanghai", every_minutes=1440, anchor=first - 86400, end_at=cutoff), 8),
        ):
            with self.subTest(kind=rule.kind):
                self.assertEqual(rule.next_after(first - 1), first)
                self.assertEqual(rule.next_after(stamp(cutoff) - 1), stamp(cutoff))
                self.assertIsNone(rule.next_after(stamp(cutoff)))
                self.assertEqual(rule.through(first, stamp("2027-01-01T00:00Z")), (stamp(cutoff), expected))
                self.assertEqual(rule.through(stamp(cutoff) + 1, stamp(cutoff) + 86400)[1], 0)
                self.assertEqual(len(rule.preview(first - 1, 100)), expected)
                self.assertEqual(ScheduleRule.from_dict(rule.to_dict()), rule)

    def test_recurring_cutoff_rejects_invalid_types_and_once_rules(self):
        base = dict(kind="daily", timezone="UTC", at="09:00")
        for value in (1, {}, "not-a-time", "2026-09-09T09:00", "2026-09-09T09:00:01Z",
                      "2026-09-09T09:00:00.000001Z", "0001-01-01T00:00+01:00"):
            with self.subTest(end_at=value), self.assertRaises(ScheduleError):
                ScheduleRule.from_dict(base | {"end_at": value})
        with self.assertRaises(ScheduleError):
            ScheduleRule("once", "UTC", at="2026-09-08T09:00Z", end_at="2026-09-09T09:00Z")


class BindingScheduleStorageTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.store = BindingStore(wall_clock=lambda: self.now)
        self.store.register_project(alias="p", cwd="/tmp/project-p")
        self.scope = FeishuScope("app", "chat", ScopeKind.TOPIC, "original-topic")
        self.binding = self.store.create_channel_binding(scope=self.scope, project_alias="p", creator_id="person")
        self.schedules = self.store.schedules
        self.sequence = 0

    def tearDown(self):
        self.store.close()

    def create(self, **changes):
        self.sequence += 1
        return self.schedules.create(**{
            "name": "Continue", "instructions": "Recheck the current work.",
            "project_alias": "p", "app_id": "app", "chat_id": "chat",
            "schedule": ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
            "target_kind": "binding", "target_binding_id": self.binding.id,
            "session_settings": None, "workspace": None, "request_id": f"create-{self.sequence}", **changes,
        }).plan_id

    def submission(self, claim):
        self.schedules.begin_publication(claim.run.id)
        self.schedules.set_run(claim.run.id, origin_message_id="anchor-" + claim.run.id)
        return self.schedules.begin_binding_submission(claim.run.id, claim.run.binding_id)

    def test_multiple_occurrences_share_binding_and_turn_without_initial_reservation(self):
        plan_id = self.create()
        self.assertIsNone(self.schedules.get(plan_id).session_settings)
        for due, disposition in ((160, "started"), (220, "steered")):
            claim = self.schedules.claim_due(plan_id, app_id="app", now=due)
            self.assertEqual((claim.run.binding_id, claim.run.topic_id), (self.binding.id, "original-topic"))
            self.submission(claim)
            self.assertIsNone(self.store.scheduled_initial_reservation(self.binding.id))
            self.assertIsNone(self.schedules.pending_route(app_id="app", chat_id="chat", topic_id="original-topic"))
            # A terminal observed on this same Turn is not an input receipt.
            self.store.release_scheduled_initial_turn(self.binding.id, "same-turn")
            self.assertIsNone(self.schedules.get_run(claim.run.id).initial_turn_id)
            self.assertEqual(self.schedules.get_run(claim.run.id).barrier, "held")
            run = self.schedules.finish_binding_submission(claim.run.id, "same-turn", disposition)
            self.assertEqual((run.phase, run.barrier, run.disposition), ("handed_off", "released", disposition))
            self.assertIsNone(self.schedules.pending_for_plan(plan_id))
        self.assertEqual(len(self.schedules.list_runs(plan_id)), 2)

    def test_target_identity_settings_and_inactive_manual_admission(self):
        for changes in ({"chat_id": "other-chat"}, {"target_binding_id": "missing"},
                        {"session_settings": SessionSettings()}, {"target_kind": "invalid"}, {"auto_archive": True}):
            with self.subTest(changes=changes), self.assertRaises(ScheduleError):
                self.create(**changes)
        self.store.create_channel_binding(scope=self.scope, project_alias="p", creator_id="other")
        plan_id = self.create(enabled=False)
        plan = self.schedules.get(plan_id)
        self.assertEqual(self.schedules.binding_target_error(plan), "target_inactive")
        with self.assertRaises(ScheduleConflict):
            self.schedules.claim_manual(plan_id, app_id="app", expected_revision=1, request_id="inactive")
        self.store.activate(scope_key=self.scope.key, binding_id=self.binding.id)
        _, claim = self.schedules.claim_manual(plan_id, app_id="app", expected_revision=1, request_id="active")
        self.assertEqual(claim.run.binding_id, self.binding.id)
        self.assertFalse(self.schedules.get(plan_id).enabled)

    def test_update_keeps_exact_binding_target_and_rejects_rerouting_atomically(self):
        plan_id = self.create()
        before = self.schedules.get(plan_id)
        other = self.store.create_channel_binding(scope=self.scope, project_alias="p", creator_id="other")
        for index, changes in enumerate((
            {"target_binding_id": other.id},
            {"target_kind": "new_topic", "target_binding_id": None, "session_settings": SessionSettings()},
            {"chat_id": "other-chat"},
            {"project_alias": "other-project"},
        )):
            with self.subTest(changes=changes), self.assertRaises(ScheduleConflict):
                self.schedules.update(plan_id, expected_revision=1, request_id=f"retarget-{index}", changes=changes)
            self.assertEqual(self.schedules.get(plan_id), before)
        changes = {"target_kind": "binding", "target_binding_id": self.binding.id,
                   "chat_id": before.chat_id, "project_alias": before.project_alias, "name": "Renamed"}
        result = self.schedules.update(plan_id, expected_revision=1, request_id="same-target", changes=changes)
        self.assertEqual(result.revision, 2)
        saved = self.schedules.get(plan_id)
        self.assertEqual((saved.target_kind, saved.target_binding_id, saved.name), ("binding", self.binding.id, "Renamed"))
        self.assertTrue(self.schedules.update(plan_id, expected_revision=1, request_id="same-target", changes=changes).replayed)

    def test_new_topic_update_allows_project_and_chat_but_not_target_mode_change(self):
        plan_id = self.create(target_kind="new_topic", target_binding_id=None,
                              session_settings=SessionSettings(), workspace=WorkspacePolicy())
        before = self.schedules.get(plan_id)
        with self.assertRaises(ScheduleConflict):
            self.schedules.update(plan_id, expected_revision=1, request_id="change-mode", changes={
                "target_kind": "binding", "target_binding_id": self.binding.id, "session_settings": None,
            })
        self.assertEqual(self.schedules.get(plan_id), before)
        self.store.register_project(alias="q", cwd="/tmp/project-q")
        self.schedules.update(plan_id, expected_revision=1, request_id="new-destination", changes={
            "target_kind": "new_topic", "target_binding_id": None, "chat_id": "other-chat", "project_alias": "q",
        })
        saved = self.schedules.get(plan_id)
        self.assertEqual((saved.target_kind, saved.target_binding_id, saved.project_alias, saved.chat_id),
                         ("new_topic", None, "q", "other-chat"))

    def test_short_switch_pause_does_not_replay_once_inside_grace(self):
        plan_id = self.create(schedule=ScheduleRule("once", "UTC", at="1970-01-01T00:03Z"))
        self.now = 179
        self.store.create_channel_binding(scope=self.scope, project_alias="p", creator_id="person")
        self.now = 181
        self.store.activate(scope_key=self.scope.key, binding_id=self.binding.id)
        plan = self.schedules.get(plan_id)
        self.assertTrue(plan.enabled)
        self.assertIsNone(plan.next_due_at)
        self.assertIsNone(self.schedules.claim_due(plan_id, app_id="app", now=181))
        self.assertEqual(self.schedules.list_runs(plan_id)[0].error_code, "missed")
        self.assertTrue(plan_lifecycle(plan, now=181, has_pending=False).ended)

    def test_archive_pause_resume_preserves_manual_intent_and_future_interval(self):
        plan_id = self.create()
        paused_id = self.create(enabled=False)
        self.now = 159
        self.store.archive_binding(self.binding.id)
        self.now = 161
        self.store.activate(scope_key=self.scope.key, binding_id=self.binding.id)
        self.assertEqual(self.schedules.get(plan_id).next_due_at, 220)
        self.assertTrue(self.schedules.get(plan_id).enabled)
        self.assertFalse(self.schedules.get(paused_id).enabled)
        self.assertEqual(self.schedules.list_runs(paused_id), ())
        self.assertIsNotNone(self.schedules.claim_due(plan_id, app_id="app", now=220))

    def test_switch_during_handoff_rejects_original_target_and_delete_tombstones(self):
        plan_id = self.create()
        claim = self.schedules.claim_due(plan_id, app_id="app", now=160)
        self.schedules.begin_publication(claim.run.id)
        self.schedules.set_run(claim.run.id, origin_message_id="anchor")
        replacement = self.store.create_channel_binding(scope=self.scope, project_alias="p", creator_id="person")
        with self.assertRaises(ScheduleConflict):
            self.schedules.begin_binding_submission(claim.run.id, self.binding.id)
        self.store.delete_binding(self.binding.id)
        with self.assertRaises(ScheduleNotFound):
            self.schedules.get(plan_id)
        tombstone = self.schedules.get(plan_id, include_deleted=True)
        self.assertEqual(tombstone.instructions, "")
        self.assertIsNone(tombstone.session_settings)
        self.assertTrue(self.schedules.get_run(claim.run.id).binding_removed)
        self.assertIsNone(self.schedules.pending_for_plan(plan_id))
        self.assertEqual(self.store.active_binding(self.scope.key).id, replacement.id)

    def test_claim_snapshot_survives_plan_delete_and_records_acceptance_only(self):
        plan_id = self.create()
        claim = self.schedules.claim_due(plan_id, app_id="app", now=160)
        self.schedules.delete(plan_id, expected_revision=1, request_id="delete")
        self.submission(claim)
        run = self.schedules.finish_binding_submission(claim.run.id, "turn", "steered")
        self.schedules.abandon_pending_deliveries()
        self.assertIsNone(self.schedules.get_run(run.id).delivery_state)
        self.assertEqual(asyncio.run(self.schedules.list(app_id="app", target_kind="binding")), ())

    def test_input_receipts_are_bounded_without_independent_result_delivery(self):
        plan_id = self.create()
        for index in range(105):
            _, claim = self.schedules.claim_manual(plan_id, app_id="app", expected_revision=1,
                                                   request_id=f"manual-{index}", now=160 + index)
            self.submission(claim)
            self.schedules.finish_binding_submission(claim.run.id, "same-turn", "steered")
        self.assertEqual(len(self.schedules.list_runs(plan_id, limit=1001)), 100)
        replay, claim = self.schedules.claim_manual(plan_id, app_id="app", expected_revision=1,
                                                   request_id="manual-0", now=300)
        self.assertTrue(replay.replayed)
        self.assertIsNone(claim)

    def test_exact_receipt_after_binding_removal_does_not_reopen_barrier(self):
        plan_id = self.create()
        claim = self.schedules.claim_due(plan_id, app_id="app", now=160)
        self.submission(claim)
        self.store.delete_binding(self.binding.id)
        run = self.schedules.finish_binding_submission(claim.run.id, "accepted-turn", "started")
        self.assertEqual((run.barrier, run.disposition, run.initial_turn_id), ("released", "started", "accepted-turn"))
        self.assertTrue(run.binding_removed)

    def test_binding_anchor_unknown_does_not_create_unknown_topic_inventory(self):
        plan_id = self.create()
        for index in range(105):
            claim = self.schedules.claim_due(plan_id, app_id="app", now=160 + index * 60)
            self.schedules.begin_publication(claim.run.id)
            self.schedules.release(claim.run.id, error_code="publishing_unknown")
        self.assertEqual(len(self.schedules.list_runs(plan_id, limit=1001)), 100)
        self.assertEqual(self.schedules.project_pending_runs("p"), ())
        inventory = asyncio.run(self.store.preview_project_delete("p"))
        self.assertEqual(inventory.scheduled_runs, ())


class ScheduleStorageTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.store = BindingStore(wall_clock=lambda: self.now)
        self.store.register_project(alias="p", cwd="/tmp/project-p")
        self.store.register_project(alias="q", cwd="/tmp/project-q")
        self.schedules = self.store.schedules
        self.rule = ScheduleRule("interval", "UTC", every_minutes=1, anchor=100)
        self.requests = 0

    def tearDown(self):
        self.store.close()

    def request(self):
        self.requests += 1
        return f"request-{self.requests}"

    def create(self, **overrides):
        values = dict(name="daily report", instructions="Inspect the exact repository.", project_alias="p", app_id="app", chat_id="chat", schedule=self.rule, request_id=self.request(), workspace=WorkspacePolicy(), now=self.now)
        values.update(overrides)
        return self.schedules.create(**values)

    def claim(self, plan_id, at=160):
        self.now = at
        return self.schedules.claim_due(plan_id, app_id="app", now=at)

    def binding(self, claim, topic="topic"):
        self.schedules.set_run(claim.run.id, phase="publishing_topic", root_message_id=f"root-{topic}", topic_id=topic, origin_message_id=f"seed-{topic}")
        return self.store.create_scheduled_binding(run_id=claim.run.id, scope=FeishuScope("app", "chat", ScopeKind.TOPIC, topic))

    def lifecycle(self, plan_id, *, now):
        return plan_lifecycle(
            self.schedules.get(plan_id), now=now,
            has_pending=self.schedules.pending_for_plan(plan_id) is not None,
        )

    def manual(self, plan_id, *, request_id=None, expected_revision=1, now=110, app_id="app"):
        return self.schedules.claim_manual(
            plan_id, app_id=app_id, expected_revision=expected_revision,
            request_id=request_id or self.request(), now=now,
        )

    def test_request_sweeps_oldest_batch_and_expired_keys_can_be_reused(self):
        from netizen_cli.schedules.store import _REQUEST_EXPIRY_BATCH

        original = self.create(request_id="reuse", request_payload={"v": 1})
        replay = self.schedules.lookup_request("reuse", "create", {"v": 1})
        self.assertEqual(replay.plan_id, original.plan_id)
        self.assertTrue(replay.replayed)
        with self.assertRaises(ScheduleRequestConflict):
            self.schedules.lookup_request("reuse", "update", {"v": 1})
        count = _REQUEST_EXPIRY_BATCH * 4
        self.store._connection.executemany(
            "INSERT INTO schedule_requests VALUES (?, 'create', 'digest', ?, 1, ?, NULL)",
            ((f"expired-{i:04d}", original.plan_id, i) for i in reversed(range(count))),
        )
        self.now += 7 * 86400
        self.assertIsNone(self.schedules.lookup_request("absent", "create", {}))
        remaining = [row[0] for row in self.store._connection.execute(
            "SELECT request_id FROM schedule_requests WHERE request_id LIKE 'expired-%' ORDER BY expires_at",
        )]
        self.assertEqual(remaining, [f"expired-{i:04d}" for i in range(_REQUEST_EXPIRY_BATCH, count)])
        # Reuse is exact even while older expired receipts occupy the next batch.
        renewed = self.create(request_id="reuse", request_payload={"v": 2})
        self.assertFalse(renewed.replayed)
        self.assertNotEqual(renewed.plan_id, original.plan_id)
        plan = self.store._connection.execute(
            "EXPLAIN QUERY PLAN SELECT rowid FROM schedule_requests WHERE expires_at<=? ORDER BY expires_at LIMIT ?",
            (self.now, _REQUEST_EXPIRY_BATCH),
        ).fetchall()
        self.assertTrue(any("USING COVERING INDEX schedule_requests_expiry" in row[3] for row in plan), plan)

    def test_expired_request_cleanup_rollback_does_not_revive_replay(self):
        original = self.create(request_id="reuse", request_payload={"v": 1})
        self.now += 7 * 86400
        with self.assertRaises(ScheduleError):
            self.create(request_id="reuse", request_payload={"v": 2}, instructions="")
        self.assertIsNotNone(self.store._connection.execute(
            "SELECT 1 FROM schedule_requests WHERE request_id='reuse'",
        ).fetchone())
        renewed = self.create(request_id="reuse", request_payload={"v": 2})
        self.assertFalse(renewed.replayed)
        self.assertNotEqual(renewed.plan_id, original.plan_id)

    def test_archive_uses_partial_run_index_and_delete_releases_both_target_kinds(self):
        new_topic_plan = self.create().plan_id
        new_topic_run = self.claim(new_topic_plan)
        binding = self.binding(new_topic_run)
        binding_plan = self.create(target_kind="binding", target_binding_id=binding.id,
                                   session_settings=None, workspace=None).plan_id
        binding_run = self.claim(binding_plan, self.now + 60)
        statements = []
        self.store._connection.set_trace_callback(statements.append)
        self.store.archive_binding(binding.id)
        self.store._connection.set_trace_callback(None)
        queries = [sql for sql in statements if sql.startswith("SELECT run_id,plan_id FROM schedule_runs WHERE binding_id=")]
        self.assertEqual(len(queries), 1)
        plan = self.store._connection.execute("EXPLAIN QUERY PLAN " + queries[0]).fetchall()
        self.assertTrue(any("SEARCH schedule_runs USING INDEX schedule_runs_binding" in row[3] for row in plan), plan)
        self.assertEqual(self.schedules.get_run(new_topic_run.run.id).barrier, "released")
        self.assertEqual(self.schedules.get_run(binding_run.run.id).barrier, "held")
        self.assertFalse(self.schedules.get(binding_plan).deleted)
        statements.clear()
        self.store._connection.set_trace_callback(statements.append)
        self.store.delete_binding(binding.id)
        self.store._connection.set_trace_callback(None)
        query = next(sql for sql in statements if sql.startswith("SELECT run_id,plan_id FROM schedule_runs")
                     and "target_kind='binding'" in sql)
        plan = self.store._connection.execute("EXPLAIN QUERY PLAN " + query).fetchall()
        self.assertTrue(any("USING INDEX schedule_runs_binding_target" in row[3] for row in plan), plan)
        for run_id in (new_topic_run.run.id, binding_run.run.id):
            run = self.schedules.get_run(run_id)
            self.assertEqual(run.barrier, "released")
            self.assertTrue(run.binding_removed)
        self.assertTrue(self.schedules.get(binding_plan, include_deleted=True).deleted)

    def test_auto_archive_defaults_updates_and_claim_snapshots(self):
        self.assertFalse(self.schedules.get(self.create().plan_id).auto_archive)
        for manual in (False, True):
            with self.subTest(manual=manual):
                plan_id = self.create(auto_archive=True).plan_id
                claim = self.manual(plan_id)[1] if manual else self.claim(plan_id, self.now + 60)
                self.assertTrue(claim.plan.auto_archive)
                self.schedules.update(plan_id, expected_revision=1, request_id=self.request(),
                                      changes={"name": "renamed"})
                self.assertTrue(self.schedules.get(plan_id).auto_archive)
                self.schedules.update(plan_id, expected_revision=2, request_id=self.request(),
                                      changes={"auto_archive": False})
                self.assertFalse(self.schedules.get(plan_id).auto_archive)
                self.assertTrue(claim.plan.auto_archive)
                self.schedules.delete(plan_id, expected_revision=3, request_id=self.request())
                self.assertFalse(self.schedules.get(plan_id, include_deleted=True).auto_archive)
                self.assertTrue(claim.plan.auto_archive)

    def test_auto_archive_rejects_non_boolean_values_atomically(self):
        plan_id = self.create(auto_archive=True).plan_id
        before = self.schedules.get(plan_id)
        for value in (None, 0, 1, "false", [], {}):
            with self.subTest(value=value), self.assertRaises(ScheduleError):
                self.create(auto_archive=value)
            with self.subTest(value=value), self.assertRaises(ScheduleError):
                self.schedules.update(plan_id, expected_revision=1, request_id=self.request(),
                                      changes={"auto_archive": value})
            self.assertEqual(self.schedules.get(plan_id), before)

    def test_manual_claim_freezes_saved_plan_without_changing_schedule(self):
        settings = SessionSettings(BindingTurnSettings("model", "high", "default"), BindingTaskFeedback(False, True))
        plan_id = self.create(session_settings=settings).plan_id
        before = self.schedules.get(plan_id)
        result, claim = self.manual(plan_id, request_id="manual")
        self.assertEqual((result.plan_id, result.revision, result.run_id, result.replayed), (plan_id, 1, claim.run.id, False))
        self.assertEqual(claim.plan, before)
        self.assertEqual(self.schedules.get(plan_id), before)
        self.assertEqual((claim.run.trigger_source, claim.run.phase, claim.run.barrier, claim.run.due_at), ("manual", "claimed", "held", 110))
        changed_settings = dataclasses.replace(settings, task_feedback=BindingTaskFeedback(False, False))
        self.schedules.update(plan_id, expected_revision=1, request_id=self.request(),
            changes={"instructions": "changed", "session_settings": changed_settings})
        self.assertEqual(claim.plan.instructions, before.instructions)
        self.assertEqual(claim.plan.session_settings, settings)
        replay, replay_claim = self.manual(plan_id, request_id="manual")
        self.assertEqual(replay, dataclasses.replace(result, replayed=True))
        self.assertIsNone(replay_claim)

    def test_manual_claim_allows_paused_and_ended_plans_without_reenabling(self):
        once = ScheduleRule("once", "UTC", at="1970-01-01T00:03Z")
        for rule, enabled, consume in ((self.rule, False, False), (once, False, False), (once, True, True),
                                      (dataclasses.replace(self.rule, end_at="1970-01-01T00:03Z"), True, True)):
            with self.subTest(rule=rule, enabled=enabled, consume=consume):
                plan_id = self.create(schedule=rule, enabled=enabled, now=100).plan_id
                if consume:
                    scheduled = self.schedules.claim_due(plan_id, app_id="app", now=180)
                    self.schedules.release(scheduled.run.id)
                before = self.schedules.get(plan_id)
                _, claim = self.manual(plan_id, now=300)
                self.assertEqual(claim.plan, before)
                self.assertEqual(self.schedules.get(plan_id), before)
                self.assertFalse(self.lifecycle(plan_id, now=300).ended)
                self.schedules.release(claim.run.id)

    def test_manual_rechecks_revision_app_and_project_without_writing_a_run(self):
        plan_id = self.create().plan_id
        for overrides, error in (({"expected_revision": 2}, ScheduleRevisionConflict),
                                 ({"expected_revision": True}, ScheduleRevisionConflict),
                                 ({"app_id": "other"}, ScheduleNotFound)):
            with self.subTest(overrides=overrides), self.assertRaises(error):
                self.manual(plan_id, **overrides)
        project = self.store.get_project("p")
        self.store.set_project_enabled(alias="p", enabled=False, expected_revision=project.revision)
        with self.assertRaises(ProjectDisabled):
            self.manual(plan_id)
        self.assertEqual(self.schedules.list_runs(plan_id), ())
        snapshot = asyncio.run(self.store.preview_project_delete("p"))
        self.store.begin_project_delete(alias="p", expected_revision=snapshot.project.revision, expected_inventory_fingerprint=snapshot.fingerprint)
        with self.assertRaises(ScheduleNotFound):
            self.manual(plan_id)
        self.assertEqual(self.schedules.list_runs(plan_id), ())

    def test_manual_rejects_held_and_unknown_without_clearing_barrier(self):
        plan_id = self.create().plan_id
        _, first = self.manual(plan_id)
        for barrier, expected in (("held", "run_in_progress"), ("unknown", "blocked_unknown")):
            self.schedules.set_run(first.run.id, barrier=barrier)
            before = self.schedules.get(plan_id)
            with self.assertRaises(ScheduleError) as raised:
                self.manual(plan_id)
            self.assertEqual(raised.exception.code, expected)
            self.assertEqual(self.schedules.get_run(first.run.id).barrier, barrier)
            self.assertEqual(self.schedules.get(plan_id), before)
            self.assertEqual(len(self.schedules.list_runs(plan_id)), 1)

    def test_manual_request_conflicts_preserve_the_first_claim(self):
        plan_id = self.create().plan_id
        other = self.create().plan_id
        result, claim = self.manual(plan_id, request_id="stable")
        for target, revision in ((other, 1), (plan_id, 2)):
            with self.assertRaises(ScheduleRequestConflict):
                self.manual(target, request_id="stable", expected_revision=revision)
        with self.assertRaises(ScheduleRequestConflict):
            self.schedules.delete(plan_id, request_id="stable", expected_revision=1)
        replay, duplicate = self.manual(plan_id, request_id="stable")
        self.assertEqual(replay.run_id, result.run_id)
        self.assertIsNone(duplicate)
        self.assertEqual(self.schedules.pending_for_plan(plan_id), claim.run)

    def test_manual_claims_can_share_a_timestamp_with_each_other_and_schedule(self):
        plan_id = self.create().plan_id
        for _ in range(2):
            _, claim = self.manual(plan_id, now=160)
            self.schedules.release(claim.run.id)
        due = self.schedules.claim_due(plan_id, app_id="app", now=160)
        runs = self.schedules.list_runs(plan_id)
        self.assertEqual(len(runs), 3)
        self.assertEqual({run.due_at for run in runs}, {160})
        self.assertEqual(sorted(run.trigger_source for run in runs), ["manual", "manual", "scheduled"])
        self.assertEqual(self.schedules.pending_for_plan(plan_id).id, due.run.id)
        self.assertIsNone(self.schedules.claim_due(plan_id, app_id="app", now=160))

    def test_concurrent_manual_and_scheduled_claims_share_one_plan_barrier(self):
        for kind in ("scheduled", "different_request", "same_request"):
            with self.subTest(kind=kind):
                plan_id = self.create().plan_id
                gate = threading.Barrier(2)

                def trigger(index):
                    gate.wait(timeout=5)
                    try:
                        if index == 1 and kind == "scheduled":
                            return self.schedules.claim_due(plan_id, app_id="app", now=160)
                        request_id = f"{plan_id}-{0 if kind == 'same_request' else index}"
                        return self.manual(plan_id, request_id=request_id, now=160)
                    except ScheduleError as error:
                        return error

                with ThreadPoolExecutor(max_workers=2) as executor:
                    outputs = list(executor.map(trigger, (0, 1)))
                pending = [run for run in self.schedules.list_runs(plan_id) if run.barrier != "released"]
                self.assertEqual(len(pending), 1)
                if kind == "same_request":
                    self.assertEqual({result.run_id for result, _ in outputs}, {pending[0].id})
                    self.assertEqual(sorted(result.replayed for result, _ in outputs), [False, True])
                    self.assertEqual(sum(claim is not None for _, claim in outputs), 1)
                else:
                    claims = [value[1] if isinstance(value, tuple) else value for value in outputs]
                    self.assertEqual(sum(value is not None and not isinstance(value, ScheduleError) for value in claims), 1)
                    for value in outputs:
                        if isinstance(value, ScheduleError):
                            self.assertEqual(value.code, "run_in_progress")
                    if kind == "scheduled":
                        self.assertEqual(self.schedules.get(plan_id).next_due_at, 220)

    def test_last_cutoff_claim_waits_for_exact_terminal_before_ending(self):
        plan_id = self.create(schedule=dataclasses.replace(self.rule, end_at="1970-01-01T00:03Z")).plan_id
        claim = self.claim(plan_id)
        plan = self.schedules.get(plan_id)
        self.assertIsNone(plan.next_due_at)
        binding = self.binding(claim)
        self.store.begin_scheduled_initial(claim.run.id, binding.id)
        self.store.mark_scheduled_turn_started(claim.run.id, binding.id, "last-turn")
        self.schedules.set_run(claim.run.id, barrier="unknown")
        state = self.lifecycle(plan_id, now=220)
        self.assertEqual((state.ended, state.has_future, state.has_trigger), (False, False, False))
        self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", ended=False, now=220))], [plan_id])
        self.assertIsNone(self.claim(plan_id, at=220))
        self.store.release_scheduled_initial_turn(binding.id, "different")
        self.assertFalse(self.lifecycle(plan_id, now=220).ended)
        self.store.release_scheduled_initial_turn(binding.id, "last-turn")
        self.assertTrue(self.lifecycle(plan_id, now=220).ended)
        self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", ended=True, now=220))], [plan_id])
        self.assertEqual(len(self.schedules.list_runs(plan_id)), 1)

    def test_pause_and_cutoff_edits_restore_future_without_replaying_processed_time(self):
        rule = ScheduleRule("interval", "UTC", every_minutes=1, anchor=0, end_at="1970-01-01T00:03Z")
        plan_id = self.create(schedule=rule).plan_id
        first = self.claim(plan_id, at=180)
        self.schedules.release(first.run.id)
        self.schedules.update(plan_id, expected_revision=1, request_id=self.request(), changes={"enabled": False}, now=181)
        self.schedules.update(plan_id, expected_revision=2, request_id=self.request(), changes={
            "schedule": dataclasses.replace(rule, end_at="1970-01-01T00:02Z"), "name": "already ended",
        }, now=181)
        self.assertTrue(self.lifecycle(plan_id, now=181).ended)
        with self.assertRaises(ScheduleError):
            self.schedules.update(plan_id, expected_revision=3, request_id=self.request(), changes={"enabled": True}, now=181)
        self.schedules.update(plan_id, expected_revision=3, request_id=self.request(), changes={
            "schedule": dataclasses.replace(rule, end_at="1970-01-01T00:04Z"), "enabled": True,
        }, now=181)
        self.assertEqual(self.schedules.get(plan_id).next_due_at, 240)
        second = self.claim(plan_id, at=240)
        self.schedules.update(plan_id, expected_revision=4, request_id=self.request(), changes={"schedule": rule}, now=241)
        self.assertFalse(self.lifecycle(plan_id, now=241).ended)
        self.schedules.release(second.run.id)
        self.assertTrue(self.lifecycle(plan_id, now=241).ended)
        self.schedules.update(plan_id, expected_revision=5, request_id=self.request(), changes={
            "schedule": dataclasses.replace(rule, end_at="1970-01-01T00:05Z"),
        }, now=100)
        restored = self.schedules.get(plan_id)
        self.assertEqual((restored.processed_through, restored.next_due_at), (240, 300))
        self.assertIsNone(self.claim(plan_id, at=240))
        self.assertEqual(self.claim(plan_id, at=300).run.due_at, 300)

    def test_cutoff_claim_grace_missed_range_and_edit_to_past(self):
        rule = ScheduleRule("interval", "UTC", every_minutes=1, anchor=0, end_at="1970-01-01T00:03Z")
        grace = self.create(schedule=rule).plan_id
        missed = self.create(schedule=rule).plan_id
        paused = self.create(schedule=rule, enabled=False).plan_id
        claim = self.claim(grace, at=240)
        self.assertEqual(claim.run.due_at, 180)
        self.assertIsNone(self.schedules.get(grace).next_due_at)
        self.schedules.release(claim.run.id)
        self.assertTrue(self.lifecycle(grace, now=240).ended)
        self.assertIsNone(self.claim(missed, at=241))
        missed_run = self.schedules.list_runs(missed)[0]
        self.assertEqual((missed_run.due_at, missed_run.missed_from, missed_run.missed_count), (180, 120, 2))
        self.assertTrue(self.lifecycle(paused, now=181).ended)
        unbounded = self.create().plan_id
        self.schedules.update(unbounded, expected_revision=1, request_id=self.request(), changes={"schedule": rule}, now=241)
        self.assertTrue(self.lifecycle(unbounded, now=241).ended)
        self.assertIsNone(self.schedules.get(unbounded).next_due_at)
        with self.assertRaises(ScheduleError):
            self.create(schedule=rule)

    def test_metadata_and_unchanged_form_preserve_due_grace_even_when_project_disabled(self):
        once_rule = ScheduleRule("once", "UTC", at="1970-01-01T00:03Z")
        for rule, due in ((self.rule, 160), (once_rule, 180)):
            with self.subTest(kind=rule.kind):
                self.now = 100
                self.store.set_project_enabled(alias="p", enabled=True, expected_revision=self.store.get_project("p").revision)
                plan_id = self.create(schedule=rule).plan_id
                self.store.set_project_enabled(alias="p", enabled=False, expected_revision=self.store.get_project("p").revision)
                self.schedules.update(plan_id, expected_revision=1, request_id=self.request(), changes={
                    "name": "new name", "instructions": "new instructions", "project_alias": "p",
                    "enabled": True, "schedule": rule,
                    "session_settings": SessionSettings(task_feedback=BindingTaskFeedback(progress_card_enabled=True)),
                }, now=due + 1)
                current = self.schedules.get(plan_id)
                self.assertEqual((current.next_due_at, current.processed_through), (due, None))
                self.store.set_project_enabled(alias="p", enabled=True, expected_revision=self.store.get_project("p").revision)
                self.assertEqual(self.claim(plan_id, at=due + 1).run.due_at, due)

    def test_ended_projection_agrees_with_latest_claimable_occurrence(self):
        for minute in (3, 4):
            rule = ScheduleRule("interval", "UTC", every_minutes=1, anchor=0,
                                end_at=f"1970-01-01T00:0{minute}Z")
            for created in (0, 60, 120):
                for now in (179, 180, 239, 240, 241, 300, 301):
                    with self.subTest(end=minute, created=created, now=now):
                        plan_id = self.create(schedule=rule, now=created).plan_id
                        ended = self.lifecycle(plan_id, now=now).ended
                        matches = asyncio.run(self.schedules.list(app_id="app", ended=True, now=now, limit=100))
                        self.assertEqual(plan_id in {plan.id for plan in matches}, ended)
                        claim = self.schedules.claim_due(plan_id, app_id="app", now=now)
                        if claim is not None:
                            self.assertFalse(ended)

    def test_cutoff_ended_filter_precedes_pagination_and_reads_do_not_write(self):
        rule = dataclasses.replace(self.rule, end_at="1970-01-01T00:03Z")
        plan_ids = sorted(self.create(schedule=rule).plan_id for _ in range(8))
        ended = []
        for index, plan_id in enumerate(plan_ids):
            claim = self.claim(plan_id)
            if index % 2:
                self.schedules.release(claim.run.id)
                ended.append(plan_id)
        before = tuple(self.store._connection.iterdump())
        changes = self.store._connection.total_changes
        for _ in range(2):
            first = asyncio.run(self.schedules.list(app_id="app", ended=True, now=220, limit=2))
            second = asyncio.run(self.schedules.list(app_id="app", enabled=True, ended=True, now=220, limit=2, after=first[-1].id))
            self.assertEqual([plan.id for plan in (*first, *second)], ended)
            self.assertTrue(all(not self.lifecycle(plan_id, now=220).has_trigger for plan_id in plan_ids))
        self.assertEqual(self.store._connection.total_changes, changes)
        self.assertEqual(tuple(self.store._connection.iterdump()), before)

    def test_paused_lifecycle_depends_on_the_rule_not_the_enabled_switch(self):
        recurring = self.create(enabled=False).plan_id
        once = self.create(enabled=False, schedule=ScheduleRule("once", "UTC", at="1970-01-01T00:03Z")).plan_id
        for plan_id in (recurring, once):
            before = self.lifecycle(plan_id, now=100)
            self.assertEqual((before.ended, before.has_future, before.has_trigger), (False, True, True))
        after = self.lifecycle(once, now=181)
        self.assertEqual((after.ended, after.has_future, after.has_trigger), (True, False, False))
        self.assertFalse(self.lifecycle(recurring, now=181).ended)
        self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", enabled=False, ended=True, now=181))], [once])
        self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", enabled=False, ended=False, now=181))], [recurring])

    def test_due_grace_and_expiry_are_read_only_and_use_one_explicit_clock(self):
        once = self.create(schedule=ScheduleRule("once", "UTC", at="1970-01-01T00:03Z")).plan_id
        before = tuple(self.store._connection.iterdump())
        changes = self.store._connection.total_changes
        for now, expected in ((179, (False, True, True)), (180, (False, False, True)),
                              (240, (False, False, True)), (240.001, (True, False, False))):
            with self.subTest(now=now):
                state = self.lifecycle(once, now=now)
                self.assertEqual((state.ended, state.has_future, state.has_trigger), expected)
                for _ in range(2):
                    self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", ended=state.ended, now=now))], [once])
                    self.assertEqual(asyncio.run(self.schedules.list(app_id="app", ended=not state.ended, now=now)), ())
        self.now = 240.001
        self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", ended=True))], [once])
        self.assertEqual(self.store._connection.total_changes, changes)
        self.assertEqual(tuple(self.store._connection.iterdump()), before)

    def test_processed_high_water_prevents_clock_rollback_from_reviving_once(self):
        once = self.create(schedule=ScheduleRule("once", "UTC", at="1970-01-01T00:03Z")).plan_id
        claimed = self.claim(once, at=180)
        self.schedules.release(claimed.run.id)
        for now in (100, 180, 181):
            with self.subTest(now=now):
                state = self.lifecycle(once, now=now)
                self.assertEqual((state.ended, state.has_future, state.has_trigger), (True, False, False))
                self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", ended=True, now=now))], [once])
        # Even a newly selected time after the rolled-back wall clock remains
        # consumed when it is earlier than the durable processed boundary.
        with self.assertRaises(ScheduleError):
            self.schedules.update(once, expected_revision=1, request_id=self.request(),
                changes={"schedule": ScheduleRule("once", "UTC", at="1970-01-01T00:02Z")}, now=100)
        self.assertEqual(self.schedules.get(once).processed_through, 180)
        self.assertTrue(self.lifecycle(once, now=100).ended)
        self.assertEqual(asyncio.run(self.schedules.list(app_id="app", ended=False, now=100)), ())

    def test_last_claim_is_unfinished_through_handoff_and_unknown_until_exact_release(self):
        once = self.create(schedule=ScheduleRule("once", "UTC", at="1970-01-01T00:03Z")).plan_id
        claimed = self.claim(once, at=180)

        def assert_pending():
            state = self.lifecycle(once, now=300)
            self.assertEqual((state.ended, state.has_future, state.has_trigger), (False, False, False))
            self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", ended=False, now=300))], [once])
            self.assertEqual(asyncio.run(self.schedules.list(app_id="app", ended=True, now=300)), ())

        assert_pending()
        self.schedules.begin_publication(claimed.run.id)
        assert_pending()
        binding = self.binding(claimed)
        assert_pending()
        self.store.begin_scheduled_initial(claimed.run.id, binding.id)
        assert_pending()
        self.store.mark_scheduled_turn_started(claimed.run.id, binding.id, "initial")
        assert_pending()
        self.schedules.set_run(claimed.run.id, barrier="unknown", error_code="observation_unavailable")
        assert_pending()
        self.store.release_scheduled_initial_turn(binding.id, "different-turn")
        assert_pending()
        self.store.release_scheduled_initial_turn(binding.id, "initial")
        self.assertTrue(self.lifecycle(once, now=300).ended)
        self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", ended=True, now=300))], [once])

    def test_recent_skipped_occurrence_does_not_hide_an_older_pending_run(self):
        plan_id = self.create().plan_id
        claimed = self.claim(plan_id, at=160)
        self.assertIsNone(self.claim(plan_id, at=220))
        self.schedules.update(plan_id, expected_revision=1, request_id=self.request(),
            changes={"schedule": ScheduleRule("once", "UTC", at="1970-01-01T00:04Z")}, now=221)
        self.assertIsNone(self.claim(plan_id, at=240))
        self.assertEqual(self.schedules.list_runs(plan_id, limit=1)[0].error_code, "skipped_busy")
        for barrier in ("held", "unknown"):
            self.schedules.set_run(claimed.run.id, barrier=barrier)
            state = self.lifecycle(plan_id, now=301)
            self.assertEqual((state.ended, state.has_trigger), (False, False))
            self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", ended=False, now=301))], [plan_id])
        self.schedules.release(claimed.run.id)
        self.assertTrue(self.lifecycle(plan_id, now=301).ended)
        self.assertEqual([plan.id for plan in asyncio.run(self.schedules.list(app_id="app", ended=True, now=301))], [plan_id])

    def test_ended_and_enabled_filters_apply_before_limit_with_other_filters(self):
        once = ScheduleRule("once", "UTC", at="1970-01-01T00:03Z")
        plan_ids = sorted(self.create(schedule=once).plan_id for _ in range(12))
        expected = {}
        for index, plan_id in enumerate(plan_ids):
            kind = index % 4
            expected[plan_id] = (kind < 2, kind in {0, 2})
            if kind == 0:
                self.schedules.release(self.claim(plan_id, at=180).run.id)
            elif kind == 2:
                self.schedules.update(plan_id, expected_revision=1, request_id=self.request(), changes={"enabled": False}, now=181)
            elif kind == 3:
                self.schedules.update(plan_id, expected_revision=1, request_id=self.request(),
                    changes={"enabled": False, "schedule": self.rule}, now=181)
        for overrides in ({"app_id": "other"}, {"chat_id": "other"}, {"project_alias": "q"}, {"name": "unrelated"}):
            self.create(**overrides)
        for enabled in (None, False, True):
            for ended in (None, False, True):
                with self.subTest(enabled=enabled, ended=ended):
                    wanted = [plan_id for plan_id, state in expected.items()
                              if (enabled is None or state[0] == enabled) and (ended is None or state[1] == ended)]
                    seen, after = [], None
                    while True:
                        page = asyncio.run(self.schedules.list(app_id="app", chat_id="chat", project_alias="p", name="daily",
                            enabled=enabled, ended=ended, now=181, after=after, limit=2))
                        self.assertEqual([plan.id for plan in page], wanted[len(seen):len(seen) + 2])
                        seen.extend(plan.id for plan in page)
                        if len(page) < 2:
                            break
                        after = page[-1].id
                    self.assertEqual(seen, wanted)

    def test_ended_filter_rejects_non_boolean_values(self):
        for invalid in (0, 1, "true", "false", [], {}):
            with self.subTest(ended=invalid), self.assertRaises(ScheduleError):
                asyncio.run(self.schedules.list(app_id="app", ended=invalid))

    def test_scheduled_binding_rejects_terminal_side_topic_or_root_without_mutation(self):
        parent = self.store.create_channel_binding(
            scope=FeishuScope("app", "chat", ScopeKind.GROUP),
            project_alias="p", creator_id="user",
        )
        for match in ("topic", "root"):
            with self.subTest(identity=match):
                side = self.store.create_side_topic(
                    app_id="app", chat_id="chat", source_message_id=f"source-{match}",
                    parent_binding_id=parent.id, creator_id="user", requires_mention=True,
                )
                self.store.set_side_topic_root(side.id, f"side-root-{match}")
                self.store.open_side_topic(side.id, f"side-topic-{match}")
                self.store.transition_side_topic(side.id, SideTopicState.CLOSED)
                claim = self.claim(self.create().plan_id, at=self.now + 60)
                topic = f"side-topic-{match}" if match == "topic" else "different-topic"
                root = f"side-root-{match}" if match == "root" else "different-root"
                scope = FeishuScope("app", "chat", ScopeKind.TOPIC, topic)
                self.schedules.set_run(
                    claim.run.id, phase="publishing_topic", root_message_id=root,
                    topic_id=topic, origin_message_id=f"seed-{match}",
                )
                with self.assertRaises(ScheduleConflict):
                    self.store.create_scheduled_binding(run_id=claim.run.id, scope=scope)
                with self.assertRaises(ScopeNotFound):
                    self.store.get_scope(scope.key)
                self.assertFalse(self.store.has_bindings(scope.key))
                self.assertIsNone(self.schedules.get_run(claim.run.id).binding_id)
                self.assertEqual(self.store.get_side_topic(side.id).state, SideTopicState.CLOSED)

    def test_invalid_write_is_atomic_and_idempotency_retains_original_identity(self):
        with self.assertRaises(ScheduleError):
            self.create(instructions="", request_id="failed")
        self.assertEqual(asyncio.run(self.schedules.list(app_id="app")), ())
        first = self.create(request_id="stable")
        repeated = self.create(request_id="stable")
        self.assertEqual(repeated.plan_id, first.plan_id)
        self.assertTrue(repeated.replayed)
        with self.assertRaises(ScheduleRequestConflict):
            self.create(name="changed", request_id="stable")
        self.schedules.update(first.plan_id, expected_revision=1, request_id="edit", changes={"name": "new name"})
        self.assertEqual(self.create(request_id="stable").revision, 1)
        with self.assertRaises(ScheduleRevisionConflict):
            self.schedules.delete(first.plan_id, expected_revision=1, request_id="delete")
        self.schedules.delete(first.plan_id, expected_revision=2, request_id="delete")
        replay = self.schedules.delete(first.plan_id, expected_revision=2, request_id="delete")
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.revision, 3)
        tombstone = self.schedules.get(first.plan_id, include_deleted=True)
        self.assertTrue(tombstone.deleted)
        self.assertEqual(tombstone.instructions, "")
        self.assertIsNone(tombstone.schedule)
        with self.assertRaises(ScheduleNotFound):
            self.schedules.update(first.plan_id, expected_revision=3, request_id="revive", changes={"enabled": True})

    def test_preview_overflow_rejects_create_and_update_without_mutation(self):
        invalid = ScheduleRule("interval", "UTC", every_minutes=3_000_000_000, anchor=100)
        with self.assertRaises(ScheduleError):
            self.create(schedule=invalid, request_id="invalid-create")
        self.assertEqual(asyncio.run(self.schedules.list(app_id="app")), ())
        plan = self.create()
        before = self.schedules.get(plan.plan_id)
        with self.assertRaises(ScheduleError):
            self.schedules.update(plan.plan_id, expected_revision=1, request_id="invalid-update", changes={"schedule": invalid})
        self.assertEqual(self.schedules.get(plan.plan_id), before)
        self.assertEqual(self.store._connection.execute("SELECT COUNT(*) FROM schedule_requests").fetchone()[0], 1)

    def test_instruction_byte_limit_counts_chinese_and_json_escaping(self):
        for accepted, rejected in (
            ("中" * 16383 + "a", "中" * 16383 + "ab"),
            ('"' * 24575, '"' * 24576),
        ):
            with self.subTest(length=len(accepted)):
                plan = self.create(instructions=accepted)
                self.assertEqual(self.schedules.get(plan.plan_id).instructions, accepted)
                with self.assertRaisesRegex(ScheduleError, "执行指令过长，请缩短或引用文件/文档"):
                    self.create(instructions=rejected)
                with self.assertRaises(ScheduleError):
                    self.schedules.update(plan.plan_id, expected_revision=1, request_id=self.request(), changes={"instructions": rejected})
                self.assertEqual(self.schedules.get(plan.plan_id).revision, 1)
        ascii_plan = self.create(instructions="a" * 32000)
        self.assertEqual(len(self.schedules.get(ascii_plan.plan_id).instructions), 32000)

    def test_canonical_raw_request_allows_default_anchor_retry_and_expires_after_seven_days(self):
        payload = {"mode": "create", "schedule": {"kind": "interval", "every_minutes": 1}}
        first = self.create(request_id="raw", request_payload=payload)
        self.now = 200
        lookup = self.schedules.lookup_request("raw", "create", payload)
        self.assertEqual(lookup.plan_id, first.plan_id)
        retry = self.create(request_id="raw", request_payload=payload, schedule=dataclasses.replace(self.rule, anchor=200))
        self.assertTrue(retry.replayed)
        self.now = 100 + 7 * 86400
        self.assertIsNone(self.schedules.lookup_request("raw", "create", payload))
        for invalid in (float("inf"), float("nan"), object()):
            with self.subTest(invalid=invalid), self.assertRaises(ScheduleError):
                self.schedules.lookup_request("invalid", "create", {"anchor": invalid})
        self.assertEqual(self.store._connection.execute("SELECT COUNT(*) FROM schedule_requests WHERE request_id='invalid'").fetchone()[0], 0)

    def test_claim_freezes_definition_across_edit_pause_and_delete(self):
        plan = self.create()
        claim = self.claim(plan.plan_id)
        self.schedules.update(plan.plan_id, expected_revision=1, request_id=self.request(), changes={"instructions": "new task", "project_alias": "q", "enabled": False})
        self.schedules.delete(plan.plan_id, expected_revision=2, request_id=self.request())
        self.assertEqual(claim.plan.instructions, "Inspect the exact repository.")
        self.assertEqual(claim.plan.project_alias, "p")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            claim.plan.instructions = "rewrite"
        binding = self.binding(claim)
        self.assertEqual(binding.project_alias, "p")
        self.store.begin_scheduled_initial(claim.run.id, binding.id)

    def test_claimed_session_settings_are_independent_of_later_plan_and_binding_edits(self):
        copied = SessionSettings(
            BindingTurnSettings("model-a", "high", "priority"),
            BindingTaskFeedback(True, True, False, ProgressCardSettings(
                show_plan=False, commentary_limit=8, operation_max_chars=240, organization="time",
            )), MentionContextMode.CATCH_UP,
        )
        plan = self.create(session_settings=copied)
        claim = self.claim(plan.plan_id)
        self.schedules.update(plan.plan_id, expected_revision=1, request_id=self.request(), changes={
            "session_settings": SessionSettings(task_feedback=BindingTaskFeedback(False, True)),
        })
        changed = self.schedules.get(plan.plan_id)
        self.assertIsNone(changed.session_settings.turn_settings)
        self.assertEqual(changed.session_settings.task_feedback, BindingTaskFeedback(False, True))
        self.assertEqual(claim.plan.session_settings, copied)
        self.schedules.set_run(claim.run.id, phase="publishing_topic", root_message_id="root", topic_id="topic", origin_message_id="seed")
        anchor = MessageContextAnchor("seed", 123456)
        binding = self.store.create_scheduled_binding(
            run_id=claim.run.id, scope=FeishuScope("app", "chat", ScopeKind.TOPIC, "topic"),
            session_settings=claim.plan.session_settings, context_anchor=anchor,
        )
        self.assertEqual(SessionSettings.from_binding(binding), copied)
        self.assertEqual(binding.context_anchor, anchor)
        self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=binding.settings_revision,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=None,
            task_feedback=binding.task_feedback,
            message_context_mode=binding.message_context_mode,
            context_anchor=None,
        )
        self.assertEqual(self.schedules.get(plan.plan_id).session_settings, changed.session_settings)

    def test_update_requires_typed_values_without_consuming_request(self):
        plan = self.create(session_settings=SessionSettings(task_feedback=BindingTaskFeedback(True, True)))
        before = self.schedules.get(plan.plan_id)
        for changes in (
            {"schedule": self.rule.to_dict()},
            {"session_settings": {"progress_card_enabled": False}},
            {"session_settings": before.session_settings.to_dict()},
        ):
            with self.subTest(changes=changes), self.assertRaises(ScheduleError):
                self.schedules.update(plan.plan_id, expected_revision=1, request_id="typed-update", changes=changes)
            self.assertEqual(self.schedules.get(plan.plan_id), before)
        rule = dataclasses.replace(self.rule, every_minutes=2)
        settings = SessionSettings(task_feedback=BindingTaskFeedback(False, True))
        changes = {"schedule": rule, "session_settings": settings}
        updated = self.schedules.update(plan.plan_id, expected_revision=1, request_id="typed-update", changes=changes)
        current = self.schedules.get(plan.plan_id)
        self.assertEqual((updated.revision, current.schedule, current.session_settings), (2, rule, settings))
        replay = self.schedules.update(plan.plan_id, expected_revision=1, request_id="typed-update", changes=changes)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.revision, 2)
        for changes in (
            {"schedule": rule.to_dict(), "session_settings": settings},
            {"schedule": rule, "session_settings": settings.to_dict()},
        ):
            with self.subTest(changes=changes), self.assertRaises(ScheduleError):
                self.schedules.update(plan.plan_id, expected_revision=1, request_id="typed-update", changes=changes)
        self.assertEqual(self.schedules.get(plan.plan_id), current)

    def test_settings_validation_is_atomic_and_tombstone_clears_saved_intent(self):
        plan = self.create(session_settings=SessionSettings(task_feedback=BindingTaskFeedback(True, True)))
        with self.assertRaises(ScheduleError):
            self.schedules.update(plan.plan_id, expected_revision=1, request_id=self.request(), changes={"session_settings": None})
        self.assertEqual(self.schedules.get(plan.plan_id).revision, 1)
        self.schedules.delete(plan.plan_id, expected_revision=1, request_id=self.request())
        self.assertIsNone(self.store._connection.execute("SELECT session_settings_json FROM schedule_plans WHERE plan_id=?", (plan.plan_id,)).fetchone()[0])
        self.assertEqual(self.schedules.get(plan.plan_id, include_deleted=True).session_settings, SessionSettings())

    def test_catch_up_execution_requires_its_own_exact_anchor(self):
        settings = SessionSettings(message_context_mode=MentionContextMode.CATCH_UP)
        claim = self.claim(self.create(session_settings=settings).plan_id)
        self.schedules.set_run(claim.run.id, phase="publishing_topic", root_message_id="root", topic_id="topic", origin_message_id="seed")
        with self.assertRaises(ValueError):
            self.store.create_scheduled_binding(
                run_id=claim.run.id, scope=FeishuScope("app", "chat", ScopeKind.TOPIC, "topic"),
                session_settings=claim.plan.session_settings,
            )
        self.assertIsNone(self.schedules.get_run(claim.run.id).binding_id)

    def test_busy_unknown_and_other_plans_are_independent(self):
        plan, other = self.create(), self.create()
        first = self.claim(plan.plan_id)
        self.assertIsNotNone(self.claim(other.plan_id))
        self.assertIsNone(self.claim(plan.plan_id, 220))
        self.assertEqual(self.schedules.list_runs(plan.plan_id)[0].error_code, "skipped_busy")
        self.schedules.set_run(first.run.id, barrier="unknown", error_code="turn_start_unknown")
        self.assertIsNone(self.claim(plan.plan_id, 280))
        self.assertEqual(self.schedules.list_runs(plan.plan_id)[0].error_code, "blocked_unknown")
        self.schedules.update(plan.plan_id, expected_revision=1, request_id=self.request(), changes={"enabled": False})
        self.schedules.update(plan.plan_id, expected_revision=2, request_id=self.request(), changes={"enabled": True})
        self.assertEqual(self.schedules.pending_for_plan(plan.plan_id).id, first.run.id)

    def test_clock_jump_compacts_missed_range_and_only_claims_latest_grace(self):
        plan = self.create()
        claim = self.claim(plan.plan_id, 600_105)
        self.assertEqual(claim.run.due_at, 600_100)
        records = self.schedules.list_runs(plan.plan_id)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1].error_code, "missed")
        self.assertEqual(records[1].missed_count, 9999)
        self.assertEqual(records[1].missed_from, 160)
        self.assertEqual(self.schedules.get(plan.plan_id).processed_through, 600_100)

    def test_restart_does_not_backfill_even_inside_grace_and_once_is_exhausted(self):
        plan = self.create()
        self.assertIsNone(self.schedules.claim_due(plan.plan_id, app_id="app", now=165, recover=True))
        self.assertEqual(self.schedules.get(plan.plan_id).next_due_at, 220)
        self.assertEqual(self.schedules.list_runs(plan.plan_id)[0].error_code, "missed")
        once = self.create(schedule=ScheduleRule("once", "UTC", at="1970-01-01T00:03Z"))
        self.assertIsNone(self.schedules.claim_due(once.plan_id, app_id="app", now=241))
        self.assertIsNone(self.schedules.get(once.plan_id).next_due_at)
        self.schedules.update(once.plan_id, expected_revision=1, request_id=self.request(), changes={"enabled": False}, now=241)
        with self.assertRaises(ScheduleError):
            self.schedules.update(once.plan_id, expected_revision=2, request_id=self.request(), changes={"enabled": True}, now=241)

    def test_high_water_survives_pruning_edits_and_clock_rollback(self):
        plan = self.create()
        for index in range(105):
            claim = self.claim(plan.plan_id, 160 + 60 * index)
            self.schedules.release(claim.run.id, error_code="test_not_started")
        self.assertEqual(len(self.schedules.list_runs(plan.plan_id, limit=101)), 100)
        high = 160 + 60 * 104
        self.now = 100
        self.schedules.update(plan.plan_id, expected_revision=1, request_id=self.request(), changes={"name": "clock moved back"})
        changed = self.schedules.get(plan.plan_id)
        self.assertEqual(changed.processed_through, high)
        self.assertEqual(changed.next_due_at, high + 60)
        self.assertIsNone(self.claim(plan.plan_id, 160))
        self.assertIsNotNone(self.claim(plan.plan_id, high + 60))

    def test_exhausted_once_metadata_edit_preserves_exhaustion_and_enable_requires_future(self):
        once_rule = ScheduleRule("once", "UTC", at="1970-01-01T00:03Z")
        plan = self.create(schedule=once_rule)
        self.schedules.claim_due(plan.plan_id, app_id="app", now=241)
        self.now = 241
        self.schedules.update(plan.plan_id, expected_revision=1, request_id=self.request(), changes={"name": "renamed", "instructions": "new description"})
        updated = self.schedules.get(plan.plan_id)
        self.assertEqual((updated.name, updated.instructions), ("renamed", "new description"))
        self.assertTrue(updated.enabled)
        self.assertEqual(updated.processed_through, 180)
        self.assertIsNone(updated.next_due_at)
        self.schedules.update(plan.plan_id, expected_revision=2, request_id=self.request(), changes={
            "enabled": True, "schedule": once_rule, "name": "full form rename",
        })
        self.assertIsNone(self.schedules.get(plan.plan_id).next_due_at)
        self.schedules.update(plan.plan_id, expected_revision=3, request_id=self.request(), changes={"enabled": False})
        self.assertFalse(self.schedules.get(plan.plan_id).enabled)
        with self.assertRaises(ScheduleError):
            self.schedules.update(plan.plan_id, expected_revision=4, request_id=self.request(), changes={"enabled": True})

    def test_pending_record_not_pruned_and_unique_occurrence_ignores_revision(self):
        plan = self.create()
        first = self.claim(plan.plan_id)
        for index in range(105):
            self.claim(plan.plan_id, 220 + 60 * index)
        self.assertEqual(self.schedules.get_run(first.run.id).barrier, "held")
        self.assertEqual(len(self.schedules.list_runs(plan.plan_id, limit=102)), 101)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store._transaction():
                self.schedules._insert_run(dataclasses.replace(first.plan, revision=9), 160, self.now, reason="missed")

    def test_publishing_unknown_preserves_external_evidence_after_barrier_release(self):
        plan = self.create()
        first = self.claim(plan.plan_id)
        self.schedules.set_run(first.run.id, phase="publishing_topic", root_message_id="uncertain-root")
        self.schedules.release(first.run.id, error_code="publishing_unknown")
        for index in range(105):
            claim = self.claim(plan.plan_id, 220 + 60 * index)
            self.schedules.release(claim.run.id, error_code="test_no_start")
        self.assertEqual(self.schedules.get_run(first.run.id).root_message_id, "uncertain-root")
        snapshot = asyncio.run(self.store.preview_project_delete("p"))
        self.assertEqual([run.id for run in snapshot.scheduled_runs], [first.run.id])
        reserved = self.store.begin_project_delete(alias="p", expected_revision=snapshot.project.revision, expected_inventory_fingerprint=snapshot.fingerprint)
        with self.assertRaises(ProjectInventoryConflict):
            self.store.finish_project_delete(alias="p", expected_revision=reserved.project.revision, expected_inventory_fingerprint=reserved.fingerprint)

    def test_busy_history_does_not_prune_first_turn_before_final_delivery_receipt(self):
        plan = self.create()
        first = self.claim(plan.plan_id)
        binding = self.binding(first)
        self.store.begin_scheduled_initial(first.run.id, binding.id)
        self.store.mark_scheduled_turn_started(first.run.id, binding.id, "initial")
        for index in range(105):
            self.claim(plan.plan_id, 220 + 60 * index)
        self.store.release_scheduled_initial_turn(binding.id, "initial")
        self.assertEqual(self.schedules.get_run(first.run.id).barrier, "released")
        receipt = self.schedules.set_run(first.run.id, delivery_state="sent")
        self.assertEqual(receipt.delivery_state, "sent")
        with self.assertRaises(ScheduleNotFound):
            self.schedules.get_run(first.run.id)
        self.assertEqual(len(self.schedules.list_runs(plan.plan_id, limit=101)), 100)

    def test_restart_marks_unfinished_receipt_unknown_without_recreating_delivery(self):
        plan = self.create()
        first = self.claim(plan.plan_id)
        binding = self.binding(first)
        self.store.begin_scheduled_initial(first.run.id, binding.id)
        self.store.mark_scheduled_turn_started(first.run.id, binding.id, "initial")
        self.store.release_scheduled_initial_turn(binding.id, "initial")
        self.schedules.abandon_pending_deliveries()
        run = self.schedules.get_run(first.run.id)
        self.assertEqual((run.barrier, run.delivery_state), ("released", "unknown"))

    def test_atomic_binding_does_not_change_parent_pointer_and_rejects_topic_race(self):
        parent_scope = FeishuScope("app", "chat", ScopeKind.GROUP)
        parent = self.store.create_channel_binding(scope=parent_scope, project_alias="p", creator_id="user")
        plan = self.create()
        claim = self.claim(plan.plan_id)
        binding = self.binding(claim)
        self.assertEqual(self.store.active_binding(parent_scope.key).id, parent.id)
        self.assertEqual(self.schedules.get_run(claim.run.id).binding_id, binding.id)
        self.assertFalse(binding.task_feedback.reaction_pulse_enabled)
        self.assertIsNone(binding.turn_settings)
        self.assertEqual(binding.creator_id, "scheduled_plan")
        self.schedules.release(claim.run.id)
        second = self.claim(plan.plan_id, 220)
        self.schedules.set_run(second.run.id, phase="publishing_topic", root_message_id="other-root", topic_id="occupied-topic", origin_message_id="other-seed")
        occupied = self.store.create_channel_binding(scope=FeishuScope("app", "chat", ScopeKind.TOPIC, "occupied-topic"), project_alias="p", creator_id="user")
        with self.assertRaises(ScopeConflict):
            self.store.create_scheduled_binding(run_id=second.run.id, scope=FeishuScope("app", "chat", ScopeKind.TOPIC, "occupied-topic"))
        self.assertIsNone(self.schedules.get_run(second.run.id).binding_id)
        self.assertEqual(self.store.active_binding(binding.scope_key).id, binding.id)
        self.assertEqual(self.store.active_binding(occupied.scope_key).id, occupied.id)

    def test_initial_reservation_only_starts_once_and_terminal_cas_is_monotonic(self):
        plan = self.create()
        claim = self.claim(plan.plan_id)
        binding = self.binding(claim)
        self.assertEqual(self.store.scheduled_initial_reservation(binding.id), claim.run.id)
        self.store.begin_scheduled_initial(claim.run.id, binding.id)
        with self.assertRaises(ScheduleConflict):
            self.store.begin_scheduled_initial(claim.run.id, binding.id)
        self.store.assign_native_thread_id(binding.id, "native-thread")
        self.assertEqual(self.store.find_by_native_thread_id("native-thread").id, binding.id)
        self.store.release_scheduled_initial_turn(binding.id, "unrelated")
        self.assertIsNone(self.schedules.get_run(claim.run.id).initial_turn_id)
        self.store.release_scheduled_initial_turn(binding.id, "first-turn", opening_run_id=claim.run.id)
        self.store.mark_scheduled_turn_started(claim.run.id, binding.id, "first-turn")
        run = self.schedules.get_run(claim.run.id)
        self.assertEqual((run.phase, run.barrier), ("released", "released"))
        self.assertEqual(run.initial_turn_id, "first-turn")
        self.assertIsNone(self.store.scheduled_initial_reservation(binding.id))
        with self.assertRaises(ScheduleConflict):
            self.store.mark_scheduled_turn_started(claim.run.id, binding.id, "different-turn")

    def test_only_exact_initial_turn_releases_and_later_conversation_is_irrelevant(self):
        plan = self.create()
        claim = self.claim(plan.plan_id)
        binding = self.binding(claim)
        self.store.begin_scheduled_initial(claim.run.id, binding.id)
        self.store.mark_scheduled_turn_started(claim.run.id, binding.id, "initial")
        self.store.release_scheduled_initial_turn(binding.id, "unrelated")
        self.assertEqual(self.schedules.get_run(claim.run.id).barrier, "held")
        self.store.release_scheduled_initial_turn(binding.id, "initial")
        self.assertIsNotNone(self.claim(plan.plan_id, 220))
        self.store.release_scheduled_initial_turn(binding.id, "later-manual-turn")
        self.assertEqual(self.schedules.get_run(claim.run.id).initial_turn_id, "initial")

    def test_switching_active_binding_is_not_archive_and_delete_atomically_marks_removed(self):
        plan = self.create()
        claim = self.claim(plan.plan_id)
        binding = self.binding(claim)
        current = self.store.create_channel_binding(
            scope=self.store.get_scope(binding.scope_key).scope,
            project_alias="p", creator_id="other",
        )
        self.assertEqual(self.schedules.get_run(claim.run.id).barrier, "held")
        self.store.archive_binding(binding.id)
        self.assertEqual(self.schedules.get_run(claim.run.id).barrier, "released")
        self.assertFalse(self.schedules.get_run(claim.run.id).binding_removed)
        self.assertEqual(self.store.active_binding(binding.scope_key).id, current.id)
        self.store.delete_binding(binding.id)
        run = self.schedules.get_run(claim.run.id)
        self.assertTrue(run.binding_removed)
        self.assertEqual(run.binding_id, binding.id)

    def test_root_refs_are_write_once_and_pending_routes_end_after_handoff(self):
        plan = self.create()
        claim = self.claim(plan.plan_id)
        root_uuid, seed_uuid = claim.run.root_uuid, claim.run.seed_uuid
        self.assertNotEqual(root_uuid, seed_uuid)
        binding = self.binding(claim)
        self.assertEqual(self.schedules.get_run(claim.run.id).root_uuid, root_uuid)
        self.assertEqual(self.schedules.pending_route(app_id="app", chat_id="chat", root_message_id="root-topic").id, claim.run.id)
        with self.assertRaises(ScheduleConflict):
            self.schedules.set_run(claim.run.id, root_message_id="replacement")
        another = self.create()
        another_claim = self.claim(another.plan_id, 220)
        with self.assertRaises(ScheduleConflict):
            self.schedules.set_run(another_claim.run.id, phase="publishing_topic", root_message_id="root-topic")
        self.assertIsNone(self.schedules.get_run(another_claim.run.id).root_message_id)
        self.store.begin_scheduled_initial(claim.run.id, binding.id)
        self.store.mark_scheduled_turn_started(claim.run.id, binding.id, "initial")
        self.assertIsNone(self.schedules.pending_route(app_id="app", chat_id="chat", topic_id="topic"))

    def test_publication_reservation_rejects_duplicate_dispatch_without_releasing_owner(self):
        plan = self.create()
        claim = self.claim(plan.plan_id)
        self.schedules.begin_publication(claim.run.id)
        with self.assertRaises(ScheduleConflict):
            self.schedules.begin_publication(claim.run.id)
        run = self.schedules.get_run(claim.run.id)
        self.assertEqual((run.phase, run.barrier), ("publishing_topic", "held"))
        self.assertEqual(run.root_uuid, claim.run.root_uuid)

    def test_project_disable_preserves_intent_and_allows_pause(self):
        plan = self.create()
        project = self.store.get_project("p")
        self.store.set_project_enabled(alias="p", enabled=False, expected_revision=project.revision)
        self.assertIsNone(self.claim(plan.plan_id))
        self.assertEqual(self.schedules.list_runs(plan.plan_id)[0].error_code, "project_disabled")
        self.assertTrue(self.schedules.get(plan.plan_id).enabled)
        self.schedules.update(plan.plan_id, expected_revision=1, request_id=self.request(), changes={"enabled": False})
        with self.assertRaises(ProjectDisabled):
            self.schedules.update(plan.plan_id, expected_revision=2, request_id=self.request(), changes={"enabled": True})

    def test_project_delete_checks_plan_revision_and_keeps_pending_inventory(self):
        plan = self.create()
        stale = asyncio.run(self.store.preview_project_delete("p"))
        self.schedules.update(plan.plan_id, expected_revision=1, request_id=self.request(), changes={"name": "edited"})
        with self.assertRaises(ProjectInventoryConflict):
            self.store.begin_project_delete(alias="p", expected_revision=stale.project.revision, expected_inventory_fingerprint=stale.fingerprint)
        claim = self.claim(plan.plan_id)
        snapshot = asyncio.run(self.store.preview_project_delete("p"))
        self.assertEqual(snapshot.scheduled_plans, ((plan.plan_id, 2),))
        self.assertEqual(snapshot.scheduled_runs[0].id, claim.run.id)
        reserved = self.store.begin_project_delete(alias="p", expected_revision=snapshot.project.revision, expected_inventory_fingerprint=snapshot.fingerprint)
        self.assertTrue(self.schedules.get(plan.plan_id, include_deleted=True).deleted)
        with self.assertRaises(ProjectInventoryConflict):
            self.store.finish_project_delete(alias="p", expected_revision=reserved.project.revision, expected_inventory_fingerprint=reserved.fingerprint)
        self.assertEqual(self.schedules.project_pending_runs("p")[0].id, claim.run.id)
        with self.assertRaises(ProjectDeleting):
            self.binding(claim)
        self.schedules.release(claim.run.id, error_code="project_deleted_before_start")
        self.store.finish_project_delete(alias="p", expected_revision=reserved.project.revision, expected_inventory_fingerprint=reserved.fingerprint)
        self.store.register_project(alias="p", cwd="/tmp/new-project")
        self.assertTrue(self.schedules.get(plan.plan_id, include_deleted=True).deleted)
        with self.assertRaises(ScheduleNotFound):
            self.schedules.update(plan.plan_id, expected_revision=3, request_id=self.request(), changes={"enabled": True})

    def test_app_namespace_filters_and_keyset_pagination(self):
        first = self.create(name="100% literal _ report")
        second = self.create(name="other")
        self.create(app_id="other-app")
        records = asyncio.run(self.schedules.list(app_id="app", limit=1))
        more = asyncio.run(self.schedules.list(app_id="app", after=records[0].id))
        self.assertEqual({records[0].id, more[0].id}, {first.plan_id, second.plan_id})
        self.assertEqual(asyncio.run(self.schedules.list(app_id="app", name="% literal _"))[0].id, first.plan_id)
        self.assertIsNone(self.schedules.claim_due(first.plan_id, app_id="other-app", now=160))


class ScheduleMigrationTest(unittest.TestCase):
    def test_manual_receipt_survives_run_pruning_edit_deletion_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "channel.db"
            store = BindingStore(path, wall_clock=lambda: 100)
            store.register_project(alias="p", cwd="/tmp/project")
            plan_id = store.schedules.create(workspace=WorkspacePolicy(),
                name="manual", instructions="saved task", project_alias="p", app_id="app", chat_id="chat",
                schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100), request_id="create",
            ).plan_id
            original = None
            for index in range(102):
                result, claim = store.schedules.claim_manual(
                    plan_id, app_id="app", expected_revision=1, request_id=f"manual-{index}", now=110 + index,
                )
                original = original or result
                store.schedules.release(claim.run.id, error_code="publication_failed")
            with self.assertRaises(ScheduleNotFound):
                store.schedules.get_run(original.run_id)
            self.assertEqual(len(store.schedules.list_runs(plan_id, limit=1000)), 100)
            store.schedules.update(plan_id, expected_revision=1, request_id="edit", changes={"instructions": "new instructions"}, now=250)
            store.schedules.delete(plan_id, expected_revision=2, request_id="delete", now=251)
            store.close()
            restarted = BindingStore(path, wall_clock=lambda: 300)
            try:
                result, claim = restarted.schedules.claim_manual(plan_id, app_id="app", expected_revision=1, request_id="manual-0")
                self.assertEqual(result, dataclasses.replace(original, replayed=True))
                self.assertIsNone(claim)
                self.assertEqual(len(restarted.schedules.list_runs(plan_id, limit=1000)), 100)
                row = restarted._connection.execute("SELECT * FROM schedule_requests WHERE request_id='manual-0'").fetchone()
                self.assertEqual(row["expires_at"], 110 + 7 * 86400)
                self.assertEqual(set(row.keys()), {"request_id", "operation", "payload_digest", "plan_id", "revision", "expires_at", "run_id"})
                with self.assertRaises(ScheduleNotFound):
                    restarted.schedules.claim_manual(plan_id, app_id="app", expected_revision=1, request_id="manual-0", now=row["expires_at"])
            finally:
                restarted.close()

    def test_cutoff_survives_history_pruning_and_file_store_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "channel.db"
            store = BindingStore(path, wall_clock=lambda: 100)
            store.register_project(alias="p", cwd="/tmp/project")
            rule = ScheduleRule("interval", "UTC", every_minutes=1, anchor=100, end_at="1970-01-01T01:48Z")
            plan_id = store.schedules.create(workspace=WorkspacePolicy(), name="limited", instructions="run", project_alias="p",
                app_id="app", chat_id="chat", schedule=rule, request_id="create").plan_id
            for index in range(105):
                claim = store.schedules.claim_due(plan_id, app_id="app", now=160 + index * 60)
                store.schedules.release(claim.run.id, error_code="publication_failed")
            self.assertEqual(len(store.schedules.list_runs(plan_id, limit=1000)), 100)
            store.close()
            restarted = BindingStore(path, wall_clock=lambda: 6460)
            try:
                saved = restarted.schedules.get(plan_id)
                self.assertEqual(saved.next_due_at, 6460)
                self.assertEqual(saved.schedule.preview(6400), (6460,))
                last = restarted.schedules.claim_due(plan_id, app_id="app")
                self.assertIsNone(restarted.schedules.get(plan_id).next_due_at)
                restarted.schedules.release(last.run.id)
                self.assertIsNone(restarted.schedules.claim_due(plan_id, app_id="app", now=6520))
            finally:
                restarted.close()

    def test_current_schema_missing_columns_indexes_or_routes_rejects_without_repair(self):
        mutations = (
            ("ALTER TABLE schedule_plans DROP COLUMN chat_id",),
            ("DROP INDEX schedule_plans_due", "ALTER TABLE schedule_plans DROP COLUMN next_due_at"),
            ("ALTER TABLE schedule_runs DROP COLUMN origin_message_id",),
            ("ALTER TABLE schedule_requests DROP COLUMN operation",),
            ("DROP INDEX schedule_runs_barrier",),
            ("DROP INDEX schedule_runs_root",),
            ("DROP TABLE side_topics",),
            ("CREATE TABLE requests_without_key AS SELECT * FROM schedule_requests", "DROP TABLE schedule_requests", "ALTER TABLE requests_without_key RENAME TO schedule_requests"),
            ("DROP INDEX schedule_runs_barrier", "CREATE UNIQUE INDEX schedule_runs_barrier ON schedule_runs(plan_id) WHERE barrier='held'"),
            ("ALTER TABLE schedule_plans RENAME COLUMN session_settings_json TO missing_settings",),
            ("ALTER TABLE schedule_plans RENAME COLUMN target_binding_id TO missing_target",),
            ("DROP INDEX schedule_runs_binding", "CREATE UNIQUE INDEX schedule_runs_binding ON schedule_runs(binding_id) WHERE binding_id IS NOT NULL"),
            ("DROP INDEX schedule_runs_due",),
            ("DROP INDEX schedule_runs_due", "CREATE UNIQUE INDEX schedule_runs_due ON schedule_runs(plan_id,due_at) WHERE trigger_source='manual'"),
            ("CREATE UNIQUE INDEX legacy_occurrence ON schedule_runs(plan_id,due_at)",),
            ("ALTER TABLE schedule_requests DROP COLUMN run_id",),
        )
        for statements in mutations:
            with self.subTest(statements=statements), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "channel.db"
                BindingStore(path).close()
                with sqlite3.connect(path) as db:
                    for statement in statements:
                        db.execute(statement)
                before = path.read_bytes()
                with self.assertRaises(RuntimeError):
                    validate_channel_database(path)
                self.assertEqual(path.read_bytes(), before)
                with self.assertRaises(RuntimeError):
                    BindingStore(path)
                self.assertEqual(path.read_bytes(), before)

    def test_file_store_restart_preserves_plan_cursor_and_exact_dispatch_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "channel.db"
            store = BindingStore(path, wall_clock=lambda: 100)
            store.register_project(alias="p", cwd="/tmp/project")
            settings = SessionSettings(BindingTurnSettings("m", "high", "default"), BindingTaskFeedback(True, False), MentionContextMode.CATCH_UP)
            plan = store.schedules.create(workspace=WorkspacePolicy(), name="report", instructions="task definition", project_alias="p", app_id="app", chat_id="chat", schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100), request_id="create", session_settings=settings)
            claim = store.schedules.claim_due(plan.plan_id, app_id="app", now=160)
            store.schedules.begin_publication(claim.run.id)
            store.schedules.set_run(claim.run.id, root_message_id="known-root")
            store.close()
            restarted = BindingStore(path, wall_clock=lambda: 220)
            try:
                saved = restarted.schedules.get(plan.plan_id)
                self.assertEqual((saved.instructions, saved.next_due_at, saved.processed_through), ("task definition", 220, 160))
                self.assertEqual(saved.session_settings, settings)
                run = restarted.schedules.get_run(claim.run.id)
                self.assertEqual((run.phase, run.root_message_id, run.root_uuid), ("publishing_topic", "known-root", claim.run.root_uuid))
                self.assertIsNone(restarted.schedules.claim_due(plan.plan_id, app_id="app", recover=True))
                self.assertEqual(restarted.schedules.get(plan.plan_id).processed_through, 220)
                self.assertEqual(restarted.schedules.get_run(claim.run.id).barrier, "held")
            finally:
                restarted.close()


if __name__ == "__main__":
    unittest.main()
