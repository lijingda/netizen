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
from netizen_cli.migrations import v23, v24, v25


class ProcessDisplayMigrationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "channel.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript((Path(__file__).parent / "fixtures/channel_v22.sql").read_text())

    def test_adds_only_the_process_choice_and_matches_fresh_database(self):
        def settings(db):
            return {(table, key): json.loads(raw) if raw is not None else None
                    for table, id_column in (("session_defaults", "id"), ("schedule_plans", "plan_id"))
                    for key, raw in db.execute(f"SELECT {id_column}, session_settings_json FROM {table}")}
        with closing(sqlite3.connect(self.path)) as db:
            before = settings(db)
            runs = db.execute("SELECT * FROM schedule_runs ORDER BY run_id").fetchall()
            bindings = db.execute("SELECT * FROM bindings").fetchall()
        with patch.multiple(migrations, SCHEMA_VERSION=24, MIGRATIONS=migrations.MIGRATIONS[:-1]):
            result = migrations.migrate_channel_database(self.path, expected_source_version=22)
        self.assertEqual(result["steps"], [{"from_version": 22, "to_version": 23}, {"from_version": 23, "to_version": 24}])
        with closing(sqlite3.connect(self.path)) as db, closing(BindingStore()) as fresh:
            self.assertEqual(db.execute("SELECT * FROM schedule_runs ORDER BY run_id").fetchall(), runs)
            self.assertEqual(db.execute("SELECT * FROM bindings").fetchall(), [(*row, 1) for row in bindings])
            self.assertEqual(settings(db), {k: None if v is None else {**v, "process_enabled": True}
                                            for k, v in before.items()})
            db.row_factory = sqlite3.Row
            v24.validate(db)
            v25.validate(fresh._connection)
        migrations.migrate_channel_database(self.path, expected_source_version=24)
        validate_channel_database(self.path)

    def test_invalid_settings_rejected_by_current_and_migration_validators(self):
        migrations.migrate_channel_database(self.path, expected_source_version=22)
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            for table, key in (("session_defaults", "id"), ("schedule_plans", "plan_id")):
                row = db.execute(f"SELECT {key}, session_settings_json FROM {table} "
                                 "WHERE session_settings_json IS NOT NULL LIMIT 1").fetchone()
                for missing in (True, False):
                    with self.subTest(table=table, missing=missing):
                        value = json.loads(row["session_settings_json"])
                        if missing:
                            del value["process_enabled"]
                        else:
                            value["process_enabled"] = 1
                        db.execute(f"UPDATE {table} SET session_settings_json=? WHERE {key}=?",
                                   (json.dumps(value), row[key]))
                        db.commit()
                        for validate in (migrations.plan_channel_database, validate_channel_database):
                            with self.assertRaises(RuntimeError):
                                validate(self.path)
                        db.execute(f"UPDATE {table} SET session_settings_json=? WHERE {key}=?",
                                   (row["session_settings_json"], row[key]))
                        db.commit()

    def test_validation_failure_rolls_back_column_and_json(self):
        with closing(sqlite3.connect(self.path)) as db:
            before = tuple(db.iterdump())
        with patch.object(v23, "ADD_COLUMN", "ALTER TABLE bindings ADD COLUMN process_enabled INTEGER DEFAULT 1"):
            with self.assertRaisesRegex(RuntimeError, "invalid table structure: bindings"):
                migrations.migrate_channel_database(self.path, expected_source_version=22)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(tuple(db.iterdump()), before)
