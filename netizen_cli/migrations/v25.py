"""Frozen v24 -> v25. Retire the group message window and its saved settings."""
from __future__ import annotations

import json
import sqlite3

from .schema import _tokens, require_schema
from .v16 import _require_workspace
from .v19 import _require_progress_card_intent
from .v24 import INDEXES, SCHEMA as V24_SCHEMA, VALID_OUTCOME

BINDINGS = """CREATE TABLE bindings (
    binding_id TEXT PRIMARY KEY,
    scope_key TEXT NOT NULL REFERENCES scopes(scope_key),
    project_alias TEXT NOT NULL,
    native_thread_id TEXT UNIQUE,
    working_cwd TEXT CHECK(working_cwd IS NULL OR length(working_cwd) > 0),
    worktree_id TEXT CHECK(worktree_id IS NULL OR
        (length(worktree_id) > 0 AND working_cwd IS NOT NULL)),
    model_id TEXT,
    effort_id TEXT,
    service_tier_id TEXT,
    settings_revision INTEGER NOT NULL DEFAULT 1
        CHECK(settings_revision >= 1),
    task_reactions_enabled INTEGER NOT NULL DEFAULT 0
        CHECK(
            typeof(task_reactions_enabled) = 'integer'
            AND task_reactions_enabled IN (0, 1)
        ),
    progress_card_enabled INTEGER NOT NULL DEFAULT 0
        CHECK(
            typeof(progress_card_enabled) = 'integer'
            AND progress_card_enabled IN (0, 1)
        ),
    process_enabled INTEGER NOT NULL DEFAULT 1 CHECK(typeof(process_enabled) = 'integer' AND process_enabled IN (0, 1)),
    completion_mention_enabled INTEGER NOT NULL DEFAULT 1
        CHECK(
            typeof(completion_mention_enabled) = 'integer'
            AND completion_mention_enabled IN (0, 1)
        ),
    progress_card_settings_json TEXT NOT NULL DEFAULT '{"show_commentary":true,"show_operations":true,"show_plan":true,"commentary_limit":4,"operation_limit":8,"commentary_max_chars":160,"operation_max_chars":120,"organization":"content"}'
        CHECK(typeof(progress_card_settings_json) = 'text'),
    feedback_revision INTEGER NOT NULL DEFAULT 1
        CHECK(
            typeof(feedback_revision) = 'integer'
            AND feedback_revision >= 1
        ),
    creator_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    activated_at TEXT NOT NULL,
    ever_activated INTEGER NOT NULL DEFAULT 1
        CHECK(ever_activated IN (0, 1)),
    CHECK(
        (
            model_id IS NULL
            AND effort_id IS NULL
            AND service_tier_id IS NULL
        ) OR (
            model_id IS NOT NULL
            AND effort_id IS NOT NULL
            AND service_tier_id IS NOT NULL
        )
    )
)"""
SCHEMA = (BINDINGS, *(sql for sql in V24_SCHEMA if not sql.strip().startswith((
    "CREATE TABLE bindings ", "ALTER TABLE bindings ",
    "CREATE TRIGGER bindings_context_", "CREATE TRIGGER scopes_context_",
))))


def apply(connection: sqlite3.Connection) -> None:
    # Hold the only referencing rows aside so foreign keys stay enabled throughout.
    connection.execute("CREATE TEMP TABLE saved_links AS SELECT rowid, * FROM work_item_sessions")
    connection.execute("DELETE FROM work_item_sessions")
    indexes = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='bindings' AND sql IS NOT NULL"
    ).fetchall()
    columns = (
        "rowid, binding_id, scope_key, project_alias, native_thread_id, working_cwd, worktree_id, "
        "model_id, effort_id, service_tier_id, settings_revision, task_reactions_enabled, "
        "progress_card_enabled, process_enabled, completion_mention_enabled, progress_card_settings_json, "
        "feedback_revision, creator_id, created_at, activated_at, ever_activated"
    )
    connection.execute(f"CREATE TEMP TABLE saved_bindings AS SELECT {columns} FROM bindings")
    connection.execute("DROP TRIGGER scopes_context_kind_update")
    connection.execute("DROP TABLE bindings")
    connection.execute(BINDINGS)
    connection.execute(f"INSERT INTO bindings({columns}) SELECT {columns} FROM saved_bindings")
    connection.execute("DROP TABLE saved_bindings")
    for (sql,) in indexes:
        connection.execute(sql)
    for sql in SCHEMA:
        if sql.strip().startswith("CREATE TRIGGER bindings_turn_settings_"):
            connection.execute(sql)
    connection.execute(
        "INSERT INTO work_item_sessions(rowid, item_id, binding_id, created_at) "
        "SELECT rowid, item_id, binding_id, created_at FROM saved_links"
    )
    connection.execute("DROP TABLE saved_links")
    for table in ("session_defaults", "schedule_plans"):
        rows = connection.execute(
            f"SELECT rowid, session_settings_json FROM {table} WHERE session_settings_json IS NOT NULL"
        ).fetchall()
        for rowid, raw in rows:
            settings = json.loads(raw)
            del settings["message_context_mode"]
            connection.execute(
                f"UPDATE {table} SET session_settings_json = ? WHERE rowid = ?",
                (json.dumps(settings, ensure_ascii=False, separators=(",", ":")), rowid),
            )


def _require_session_settings(raw: str) -> None:
    value = json.loads(raw)
    feedback = {"reaction_pulse_enabled", "progress_card_enabled", "completion_mention_enabled", "process_enabled"}
    if not isinstance(value, dict) or value.keys() != feedback | {"turn_settings", "progress_card_settings"}:
        raise ValueError("invalid session settings fields")
    if any(type(value[key]) is not bool for key in feedback):
        raise ValueError("invalid task feedback")
    _require_progress_card_intent(value["progress_card_settings"])
    turn = value["turn_settings"]
    if turn is not None and (
        not isinstance(turn, dict)
        or turn.keys() != {"model_id", "effort_id", "service_tier_id"}
        or not all(isinstance(item, str) and item for item in turn.values())
    ):
        raise ValueError("invalid Turn settings")


def validate(connection: sqlite3.Connection) -> None:
    require_schema(connection, SCHEMA)
    sql = connection.execute("SELECT sql FROM sqlite_master WHERE name='work_items'").fetchone()[0]
    if "autoincrement" not in _tokens(sql):
        raise RuntimeError("schema v25 work item numbers must not be reused")

    if connection.execute(
        "SELECT 1 FROM bindings WHERE typeof(process_enabled) != 'integer' OR process_enabled NOT IN (0,1) LIMIT 1"
    ).fetchone():
        raise RuntimeError("schema v25 process display setting is invalid")
    if connection.execute(f"SELECT 1 FROM schedule_runs WHERE NOT ({VALID_OUTCOME}) LIMIT 1").fetchone():
        raise RuntimeError("schema v25 scheduled Run self-assessment is invalid")
    for statement in INDEXES:
        name = statement.split()[2]
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,),
        ).fetchone()
        if row is None or _tokens(row[0]) != _tokens(statement):
            raise RuntimeError(f"schema v25 query index is invalid: {name}")
    if connection.execute(
        "SELECT 1 FROM schedule_plans WHERE typeof(auto_archive) != 'integer' OR auto_archive NOT IN (0,1) "
        "OR (auto_archive != 0 AND (target_kind != 'new_topic' OR deleted != 0)) LIMIT 1"
    ).fetchone():
        raise RuntimeError("schema v25 scheduling auto archive is invalid")
    if connection.execute(
        "SELECT 1 FROM schedule_runs WHERE (target_kind='binding' AND (binding_id IS NULL OR binding_id='')) "
        "OR (disposition IS NOT NULL AND (target_kind!='binding' "
        "OR initial_turn_id IS NULL OR initial_turn_id='' OR barrier!='released')) LIMIT 1"
    ).fetchone():
        raise RuntimeError("schema v25 scheduling input receipt is invalid")
    if connection.execute(
        "SELECT 1 FROM session_defaults_order WHERE app_id IS NULL OR app_id = '' "
        "OR typeof(revision) != 'integer' OR revision < 1 LIMIT 1"
    ).fetchone():
        raise RuntimeError("schema v25 defaults order revision is invalid")
    try:
        for row in connection.execute("SELECT progress_card_settings_json FROM bindings"):
            _require_progress_card_intent(json.loads(row["progress_card_settings_json"]))
        for row in connection.execute("SELECT deleted, session_settings_json, workspace_json, target_kind, target_binding_id FROM schedule_plans"):
            if (row["target_kind"] == "binding") != bool(row["target_binding_id"]):
                raise ValueError("invalid scheduling target identity")
            if row["target_kind"] == "binding" or row["deleted"]:
                if row["session_settings_json"] is not None or row["workspace_json"] is not None:
                    raise ValueError("unexpected scheduling session settings or workspace policy")
            else:
                _require_session_settings(row["session_settings_json"])
                _require_workspace(row["workspace_json"])
        positions: dict[str, list[int]] = {}
        for row in connection.execute("SELECT * FROM session_defaults ORDER BY app_id, position"):
            if not all(isinstance(row[key], str) and row[key] for key in ("id", "app_id", "project")):
                raise ValueError("missing default identity")
            _require_session_settings(row["session_settings_json"])
            _require_workspace(row["workspace_json"])
            if row["kind"] == "group_name":
                if row["keyword"] != row["keyword"].strip():
                    raise ValueError("invalid group keyword")
                positions.setdefault(row["app_id"], []).append(row["position"])
        for app_id, values in positions.items():
            if len(values) > 200 or values != list(range(len(values))):
                raise ValueError("invalid defaults group order")
            if connection.execute("SELECT 1 FROM session_defaults_order WHERE app_id = ?", (app_id,)).fetchone() is None:
                raise ValueError("missing defaults group order revision")
        for row in connection.execute("SELECT * FROM managed_worktrees"):
            if any(not isinstance(row[key], str) or not row[key].startswith("/")
                   for key in ("root", "cwd", "common_dir")):
                raise ValueError("invalid worktree paths")
            if row["git_dir"] is not None and not row["git_dir"].startswith("/"):
                raise ValueError("invalid worktree Git directory")
        for row in connection.execute(
            "SELECT b.worktree_id,b.working_cwd,w.cwd,w.project_alias,b.project_alias AS binding_project "
            "FROM bindings b LEFT JOIN managed_worktrees w ON w.worktree_id=b.worktree_id "
            "WHERE b.worktree_id IS NOT NULL"
        ):
            if row["cwd"] is None or row["working_cwd"] != row["cwd"] or row["project_alias"] != row["binding_project"]:
                raise ValueError("invalid worktree Binding association")
        if connection.execute(
            "SELECT 1 FROM bindings WHERE working_cwd IS NOT NULL AND substr(working_cwd,1,1) != '/' LIMIT 1"
        ).fetchone():
            raise ValueError("invalid Binding working directory")
    except (TypeError, ValueError) as error:
        raise RuntimeError(f"schema v25 persisted configuration is invalid: {error}") from error
