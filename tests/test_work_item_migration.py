from __future__ import annotations

import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from netizen_cli import database_migrations as migrations
from netizen_cli.bindings import BindingStore, validate_channel_database
from netizen_cli.migrations import v24, v25
from netizen_cli.migrations.schema import require_schema
from netizen_cli.work_items.models import RelationType, Status


class WorkItemMigrationTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "channel.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript((Path(__file__).parent / "fixtures/channel_v23.sql").read_text())

    def test_v24_items_survive_label_migration_and_rollback(self):
        path = self.path.with_name("trial.sqlite3")
        with closing(sqlite3.connect(path)) as db:
            db.executescript((Path(__file__).parent / "fixtures/channel_v24.sql").read_text())
            before = list(db.iterdump())
            tables = ("work_items", "work_item_sessions", "work_item_relations", "sqlite_sequence")
            rows = {t: db.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables}
            self.assertTrue(all(rows.values()))
        for ddl in (v25.LABEL_TABLE.replace("BETWEEN 1 AND 40", "> 0"),
                    v25.LABEL_TABLE.replace("PRIMARY KEY(item_id,label_key)", "UNIQUE(label_key)")):
            with patch.object(v25, "LABEL_TABLE", ddl), self.assertRaises(RuntimeError):
                migrations.migrate_channel_database(path, expected_source_version=24)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(list(db.iterdump()), before)
        result = migrations.migrate_channel_database(path, expected_source_version=24)
        self.assertEqual(result["steps"], [{"from_version": 24, "to_version": 25}])
        validate_channel_database(path)
        with closing(BindingStore(path)) as trial, closing(BindingStore()) as fresh:
            db = trial._connection
            for t, saved in rows.items():
                self.assertEqual([tuple(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY rowid")], saved)
            self.assertFalse(db.execute("SELECT 1 FROM work_item_labels").fetchall())
            statements = tuple(row[0] for row in fresh._connection.execute(
                "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END"
            ))
            require_schema(db, statements)
            index = "SELECT sql FROM sqlite_master WHERE name='work_item_label_key'"
            self.assertEqual(db.execute(index).fetchone()[0], fresh._connection.execute(index).fetchone()[0])
            db.execute("DROP INDEX work_item_label_key")
        with self.assertRaisesRegex(RuntimeError, "index"):
            validate_channel_database(path)

    def test_v23_additive_and_matches_fresh_database(self):
        with closing(sqlite3.connect(self.path)) as db:
            objects = db.execute("SELECT type,name,sql FROM sqlite_master").fetchall()
            tables = [n for typ, n, _ in objects if typ == "table" and n != "schema_version"]
            rows = {t: db.execute(f"SELECT * FROM {t}").fetchall() for t in tables}
        result = migrations.migrate_channel_database(self.path, expected_source_version=23)
        self.assertEqual(result["steps"], [{"from_version": 23, "to_version": 24}, {"from_version": 24, "to_version": 25}])
        with closing(sqlite3.connect(self.path)) as db, closing(BindingStore()) as fresh:
            self.assertTrue(set(objects).issubset(db.execute("SELECT type,name,sql FROM sqlite_master")))
            self.assertEqual(rows, {t: db.execute(f"SELECT * FROM {t}").fetchall() for t in tables})
            sql = "SELECT type,name,sql FROM sqlite_master WHERE name LIKE 'work_item%' ORDER BY type,name"
            self.assertEqual(db.execute(sql).fetchall(), [tuple(r) for r in fresh._connection.execute(sql)])
            for table, field, values in (
                ("work_items", "status", Status),
                ("work_item_relations", "type", RelationType),
            ):
                ddl = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
                allowed = re.search(rf"{field} IN \(([^)]+)\)", ddl).group(1)
                self.assertEqual({s.value for s in values}, set(re.findall("'([^']+)'", allowed)))
        validate_channel_database(self.path)

    def test_rollback_before_commit(self):
        with closing(sqlite3.connect(self.path)) as db:
            before = tuple(db.iterdump())

        def fail(db):
            v24.apply(db)
            raise RuntimeError("injected before commit")

        step = migrations.Migration(23, 24, fail, v24.validate)
        with patch.object(migrations, "MIGRATIONS", (*migrations.MIGRATIONS[:-2], step, migrations.MIGRATIONS[-1])):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                migrations.migrate_channel_database(self.path, expected_source_version=23)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(tuple(db.iterdump()), before)

    def test_broken_constraint_index_and_number_reuse_rejected(self):
        for before, after in (
            (" BETWEEN 1 AND 120", " BETWEEN 1 AND 999"),
            ("AUTOINCREMENT", ""),
            ("source_item_id != target_item_id", "1"),
        ):

            def broken(db):
                for sql in (*v24.TABLES, *v24.ITEM_INDEXES):
                    db.execute(sql.replace(before, after))

            step = migrations.Migration(23, 24, broken, v24.validate)
            with (
                self.subTest(before=before),
                patch.object(migrations, "MIGRATIONS", (*migrations.MIGRATIONS[:-2], step, migrations.MIGRATIONS[-1])),
            ):
                with self.assertRaises(RuntimeError):
                    migrations.migrate_channel_database(self.path, expected_source_version=23)
        migrations.migrate_channel_database(self.path, expected_source_version=23)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP INDEX work_item_target")
            db.execute("CREATE INDEX work_item_target ON work_items(title)")
            db.commit()
        for validate in (migrations.plan_channel_database, validate_channel_database):
            with self.assertRaisesRegex(RuntimeError, "index"):
                validate(self.path)

    def test_length_constraints_count_characters_and_ids_never_recycle(self):
        with closing(BindingStore()) as fresh:
            db = fresh._connection

            def insert(title="valid", description=""):
                return db.execute(
                    "INSERT INTO work_items(app_id,revision,title,description,status,create_request_id,"
                    "create_request_digest,created_at,updated_at) VALUES('a',1,?,?,'todo','r',?,'a','b')",
                    (title, description, "0" * 64),
                ).lastrowid

            number = insert("界" * 120, "🙂" * 1000)
            db.execute("DELETE FROM work_items")
            for title in ("", "界" * 121):
                with self.assertRaises(sqlite3.IntegrityError):
                    insert(title)
            with self.assertRaises(sqlite3.IntegrityError):
                insert(description="事" * 1001)
            self.assertGreater(insert(), number)
