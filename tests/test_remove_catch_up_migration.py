from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from netizen_cli import database_migrations as migrations
from netizen_cli.bindings import BindingStore, validate_channel_database
from netizen_cli.migrations import v25
from netizen_cli.migrations.schema import require_schema


class RemoveCatchUpMigrationTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "channel.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript((Path(__file__).parent / "fixtures/channel_v24.sql").read_text())

    @staticmethod
    def rows(db):
        db.row_factory = sqlite3.Row
        return {
            table: [dict(row) for row in db.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid")]
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name!='schema_version'")
        }

    def test_preserves_every_other_value_and_matches_fresh_schema(self):
        indexes = "SELECT name,sql FROM sqlite_master WHERE type='index' ORDER BY name"
        with closing(sqlite3.connect(self.path)) as db:
            expected = self.rows(db)
            original_indexes = list(db.execute(indexes))
        self.assertTrue(any(row["message_context_mode"] == "catch-up" and row["context_anchor_message_id"]
                            for row in expected["bindings"]))
        for row in expected["bindings"]:
            for key in ("message_context_mode", "context_anchor_message_id", "context_anchor_create_time_ms",
                        "context_revision"):
                del row[key]
        for table in ("session_defaults", "schedule_plans"):
            modes = set()
            for row in expected[table]:
                if row["session_settings_json"] is not None:
                    settings = json.loads(row["session_settings_json"])
                    modes.add(settings.pop("message_context_mode"))
                    row["session_settings_json"] = settings
            self.assertIn("catch-up", modes)
        self.assertTrue(expected["work_item_sessions"])
        self.assertTrue(any(row["deleted"] for row in expected["schedule_plans"]))
        plan = migrations.plan_channel_database(self.path)
        self.assertEqual(plan, {"source_version": 24, "target_version": 25,
                                "steps": [{"from_version": 24, "to_version": 25}]})
        self.assertEqual(migrations.migrate_channel_database(self.path, expected_source_version=24), plan)
        validate_channel_database(self.path)
        self.assertEqual(migrations.migrate_channel_database(self.path, expected_source_version=25)["steps"], [])
        with closing(sqlite3.connect(self.path)) as db:
            actual = self.rows(db)
            for table in ("session_defaults", "schedule_plans"):
                for row in actual[table]:
                    if row["session_settings_json"] is not None:
                        row["session_settings_json"] = json.loads(row["session_settings_json"])
            self.assertEqual(expected, actual)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(list(db.execute(indexes)), original_indexes)
        # BindingStore also creates the compatible, optional indexes on open.
        with closing(BindingStore(self.path)) as migrated, closing(BindingStore()) as fresh:
            db = migrated._connection
            statements = tuple(row[0] for row in fresh._connection.execute(
                "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END"
            ))
            require_schema(db, statements)
            for query in ("SELECT type,name FROM sqlite_master ORDER BY type,name",
                          "SELECT name,sql FROM sqlite_master WHERE type='index' ORDER BY name"):
                self.assertEqual(list(db.execute(query)), list(fresh._connection.execute(query)))

    def test_failure_during_settings_rewrite_rolls_back_rebuild_links_data_and_version(self):
        with closing(sqlite3.connect(self.path)) as db:
            before = tuple(db.iterdump())

        def fail(db):
            def dumps(settings, **options):
                if db.execute("SELECT 1 FROM session_defaults WHERE session_settings_json NOT LIKE "
                              "'%message_context_mode%'").fetchone():
                    raise RuntimeError("injected after one settings update")
                return json.dumps(settings, **options)

            with patch.object(v25, "json", wraps=json) as codec:
                codec.dumps.side_effect = dumps
                v25.apply(db)

        step = migrations.Migration(24, 25, fail, v25.validate)
        with patch.object(migrations, "MIGRATIONS", (*migrations.MIGRATIONS[:-1], step)):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                migrations.migrate_channel_database(self.path, expected_source_version=24)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(tuple(db.iterdump()), before)

    def test_obsolete_setting_rejected_in_both_tables(self):
        migrations.migrate_channel_database(self.path, expected_source_version=24)
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            for table in ("session_defaults", "schedule_plans"):
                with self.subTest(table=table):
                    rowid, raw = db.execute(
                        f"SELECT rowid, session_settings_json FROM {table} WHERE session_settings_json IS NOT NULL LIMIT 1"
                    ).fetchone()
                    obsolete = {**json.loads(raw), "message_context_mode": "current-only"}
                    db.execute(f"UPDATE {table} SET session_settings_json=? WHERE rowid=?", (json.dumps(obsolete), rowid))
                    with self.assertRaises(RuntimeError):
                        v25.validate(db)
                    db.rollback()
