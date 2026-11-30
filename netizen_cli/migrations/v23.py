"""Frozen v22 -> v23 process display setting migration."""

from __future__ import annotations

import json
import sqlite3

from .schema import _tokens, require_schema
from .v16 import _require_workspace
from .v19 import _require_progress_card_intent, _require_session_settings as _require_v22_settings
from .v22 import INDEXES, VALID_OUTCOME, SCHEMA as V22_SCHEMA

COLUMN = (
    "process_enabled INTEGER NOT NULL DEFAULT 1 "
    "CHECK(typeof(process_enabled) = 'integer' AND process_enabled IN (0, 1))"
)
ADD_COLUMN = f"ALTER TABLE bindings ADD COLUMN {COLUMN}"
SCHEMA = (*V22_SCHEMA, ADD_COLUMN)


def apply(connection: sqlite3.Connection) -> None:
    connection.execute(ADD_COLUMN)
    for table, key in (("session_defaults", "id"), ("schedule_plans", "plan_id")):
        rows = connection.execute(
            f"SELECT {key}, session_settings_json FROM {table} WHERE session_settings_json IS NOT NULL"
        ).fetchall()
        for row in rows:
            settings = json.loads(row["session_settings_json"])
            settings["process_enabled"] = True
            connection.execute(
                f"UPDATE {table} SET session_settings_json = ? WHERE {key} = ?",
                (json.dumps(settings, ensure_ascii=False, separators=(",", ":")), row[key]),
            )


def _require_session_settings(raw: str) -> None:
    value = json.loads(raw)
    if not isinstance(value, dict) or type(value.pop("process_enabled", None)) is not bool:
        raise ValueError("invalid process display setting")
    _require_v22_settings(json.dumps(value))


def validate(connection: sqlite3.Connection) -> None:
    require_schema(connection, SCHEMA)
    if connection.execute(
        "SELECT 1 FROM bindings WHERE typeof(process_enabled) != 'integer' OR process_enabled NOT IN (0,1) LIMIT 1"
    ).fetchone():
        raise RuntimeError("schema v23 process display setting is invalid")
    if connection.execute(f"SELECT 1 FROM schedule_runs WHERE NOT ({VALID_OUTCOME}) LIMIT 1").fetchone():
        raise RuntimeError("schema v23 scheduled Run self-assessment is invalid")
    for statement in INDEXES:
        name = statement.split()[2]
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,),
        ).fetchone()
        if row is None or _tokens(row[0]) != _tokens(statement):
            raise RuntimeError(f"schema v23 query index is invalid: {name}")
    if connection.execute(
        "SELECT 1 FROM schedule_plans WHERE typeof(auto_archive) != 'integer' OR auto_archive NOT IN (0,1) "
        "OR (auto_archive != 0 AND (target_kind != 'new_topic' OR deleted != 0)) LIMIT 1"
    ).fetchone():
        raise RuntimeError("schema v23 scheduling auto archive is invalid")
    if connection.execute(
        "SELECT 1 FROM schedule_runs WHERE (target_kind='binding' AND (binding_id IS NULL OR binding_id='')) "
        "OR (disposition IS NOT NULL AND (target_kind!='binding' "
        "OR initial_turn_id IS NULL OR initial_turn_id='' OR barrier!='released')) LIMIT 1"
    ).fetchone():
        raise RuntimeError("schema v23 scheduling input receipt is invalid")
    if connection.execute(
        "SELECT 1 FROM session_defaults_order WHERE app_id IS NULL OR app_id = '' "
        "OR typeof(revision) != 'integer' OR revision < 1 LIMIT 1"
    ).fetchone():
        raise RuntimeError("schema v23 defaults order revision is invalid")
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
        raise RuntimeError(f"schema v23 persisted configuration is invalid: {error}") from error
