"""Read-only validation of the current Channel database."""
import sqlite3
from pathlib import Path

from .defaults.store import require_schema as require_defaults_schema
from .migrations.v24 import validate as validate_work_item_schema
from .schedules.store import require_schema


SCHEMA_VERSION = 24


def validate_channel_database(path: str | Path, *, allow_empty: bool = False) -> None:
    """Validate an existing current database without opening a writer or repairing it."""
    database = Path(path)
    if database.is_symlink() or not database.is_file():
        raise RuntimeError("Channel database must be a regular file")
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        if allow_empty and connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None:
            return
        _require_current_schema(connection)
        _require_database_integrity(connection)
    except sqlite3.Error as error:
        raise RuntimeError(f"Channel database validation failed: {error}") from error
    finally:
        connection.close()


def _require_current_schema(connection: sqlite3.Connection) -> None:
    versions = connection.execute("SELECT version FROM schema_version").fetchall()
    if len(versions) != 1 or versions[0]["version"] != SCHEMA_VERSION:
        raise RuntimeError(
            "unsupported channel database schema version; "
            "only the current schema is supported by the service; "
            "restart through Netizen startup preparation to migrate supported databases; existing data was not changed"
        )
    _require_project_metadata_schema(connection)
    require_schema(connection)
    require_defaults_schema(connection)
    validate_work_item_schema(connection)


def _require_project_metadata_schema(
    connection: sqlite3.Connection,
) -> dict[str, sqlite3.Row]:
    """Validate the current permanent metadata tables."""
    required_tables = {
        "schema_version", "scopes", "bindings", "projects", "dedup_keys", "side_topics",
    }
    actual_tables = {
        row["name"] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    if required_tables - actual_tables:
        raise RuntimeError(
            "Channel database is missing required tables: "
            + ", ".join(sorted(required_tables - actual_tables))
        )
    _require_binding_columns(connection)
    project_schema = {
        row["name"]: row
        for row in connection.execute("PRAGMA table_info(projects)").fetchall()
    }
    required = {"alias", "cwd", "enabled", "revision", "created_at", "updated_at"}
    if not required.issubset(project_schema):
        raise RuntimeError("Channel database is missing required Project columns")
    if "deleted" not in project_schema:
        raise RuntimeError("current Channel database is missing Project tombstones")
    deleted = project_schema["deleted"]
    if (
        deleted["type"].upper() != "INTEGER"
        or deleted["notnull"] != 1
        or deleted["dflt_value"] != "0"
    ):
        raise RuntimeError("current Project tombstone column has invalid shape")
    invalid = connection.execute(
        "SELECT 1 FROM projects WHERE typeof(deleted) != 'integer' "
        "OR deleted NOT IN (0, 1) LIMIT 1"
    ).fetchone()
    if invalid is not None:
        raise RuntimeError("current Project tombstone values are invalid")
    return project_schema


def _require_binding_columns(connection: sqlite3.Connection) -> None:
    columns = {
        row["name"]: row
        for row in connection.execute("PRAGMA table_info(bindings)").fetchall()
    }
    required = {
        "message_context_mode",
        "context_anchor_message_id",
        "context_anchor_create_time_ms",
        "context_revision",
        "task_reactions_enabled",
        "progress_card_enabled",
        "process_enabled",
        "completion_mention_enabled",
        "progress_card_settings_json",
        "feedback_revision",
        "ever_activated",
    }
    missing = required - columns.keys()
    if missing:
        raise RuntimeError(
            "current Channel database is missing Binding columns: "
            + ", ".join(sorted(missing))
        )
    mention = columns["completion_mention_enabled"]
    if (
        mention["type"].upper() != "INTEGER"
        or mention["notnull"] != 1
        or mention["dflt_value"] != "1"
    ):
        raise RuntimeError("current Binding completion mention column has invalid shape")


def _require_database_integrity(connection: sqlite3.Connection) -> None:
    integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
    if [row[0] for row in integrity_rows] != ["ok"]:
        raise RuntimeError("Channel database integrity check failed")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("Channel database foreign-key check failed")
