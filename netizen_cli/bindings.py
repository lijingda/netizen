"""Persistence for Feishu bindings and the Channel SDK dedup extension."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Literal, TypeVar

from .domain import (
    FeishuScope,
    MentionContextMode,
    MessageContextAnchor,
    ScopeKind,
)
from .defaults.store import (
    DefaultsStore, create_schema as create_defaults_schema,
    require_schema as require_defaults_schema,
)
from .schedules.models import Run, ScheduleConflict
from .schedules.store import (
    ScheduleStore, create_schema, require_schema, register_query_functions, _run,
)
from .progress_card_settings import ProgressCardSettings
from .session_settings import BindingTaskFeedback, BindingTurnSettings, SessionSettings
from .worktrees.models import WorktreeRecord, WorktreeConflict
from .worktrees.store import WorktreeStore, create_schema as create_worktree_schema, _record as _worktree_record
from .work_items.store import WorkItemStore
from .migrations.v24 import apply as create_work_item_schema


SCHEMA_VERSION = 24

# Includes the running query and all submitted queries waiting for the reader.
_ADMIN_QUERY_CAPACITY = 32
PROJECT_DELETE_LIMIT = 1000
# Logical expiry stays exact in seen(); each mark reclaims a small indexed batch.
_DEDUP_EXPIRY_BATCH = 16


_CONTEXT_INTEGRITY_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS bindings_context_shape_insert
    BEFORE INSERT ON bindings
    WHEN NOT (
        (
            NEW.message_context_mode = 'current-only'
            AND NEW.context_anchor_message_id IS NULL
            AND NEW.context_anchor_create_time_ms IS NULL
        ) OR (
            NEW.message_context_mode = 'catch-up'
            AND NEW.context_anchor_message_id IS NOT NULL
            AND length(NEW.context_anchor_message_id) > 0
            AND NEW.context_anchor_create_time_ms IS NOT NULL
            AND typeof(NEW.context_anchor_create_time_ms) = 'integer'
            AND NEW.context_anchor_create_time_ms > 0
        )
    )
    BEGIN
        SELECT RAISE(
            ABORT,
            'Binding context must match its mode'
        );
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS bindings_context_shape_update
    BEFORE UPDATE OF message_context_mode,
        context_anchor_message_id, context_anchor_create_time_ms
    ON bindings
    WHEN NOT (
        (
            NEW.message_context_mode = 'current-only'
            AND NEW.context_anchor_message_id IS NULL
            AND NEW.context_anchor_create_time_ms IS NULL
        ) OR (
            NEW.message_context_mode = 'catch-up'
            AND NEW.context_anchor_message_id IS NOT NULL
            AND length(NEW.context_anchor_message_id) > 0
            AND NEW.context_anchor_create_time_ms IS NOT NULL
            AND typeof(NEW.context_anchor_create_time_ms) = 'integer'
            AND NEW.context_anchor_create_time_ms > 0
        )
    )
    BEGIN
        SELECT RAISE(
            ABORT,
            'Binding context must match its mode'
        );
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS bindings_context_scope_insert
    BEFORE INSERT ON bindings
    WHEN NEW.message_context_mode = 'catch-up'
         AND EXISTS (
             SELECT 1
             FROM scopes
             WHERE scope_key = NEW.scope_key
               AND kind = 'direct'
         )
    BEGIN
        SELECT RAISE(
            ABORT,
            'direct Binding cannot use catch-up context'
        );
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS bindings_context_scope_update
    BEFORE UPDATE OF scope_key, message_context_mode,
        context_anchor_message_id, context_anchor_create_time_ms
    ON bindings
    WHEN NEW.message_context_mode = 'catch-up'
         AND EXISTS (
             SELECT 1
             FROM scopes
             WHERE scope_key = NEW.scope_key
               AND kind = 'direct'
         )
    BEGIN
        SELECT RAISE(
            ABORT,
            'direct Binding cannot use catch-up context'
        );
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS scopes_context_kind_update
    BEFORE UPDATE OF kind ON scopes
    WHEN NEW.kind = 'direct'
         AND EXISTS (
             SELECT 1
             FROM bindings
             WHERE scope_key = NEW.scope_key
               AND message_context_mode = 'catch-up'
         )
    BEGIN
        SELECT RAISE(
            ABORT,
            'direct Scope cannot contain catch-up Binding'
        );
    END
    """,
)


class BindingConflict(RuntimeError):
    pass


class BindingNotFound(LookupError):
    pass


class BindingSettingsRevisionConflict(RuntimeError):
    pass


class BindingContextRevisionConflict(RuntimeError):
    pass


class BindingFeedbackRevisionConflict(RuntimeError):
    pass


class AmbiguousBinding(LookupError):
    pass


class ProjectConflict(RuntimeError):
    pass


class ProjectNotFound(LookupError):
    pass


class ProjectRevisionConflict(RuntimeError):
    pass


class ProjectDisabled(ProjectConflict):
    pass


class ProjectDeleting(ProjectDisabled):
    pass


class ProjectInventoryConflict(ProjectConflict):
    pass


class ProjectDeleteLimitExceeded(ProjectConflict):
    pass


class SideTopicConflict(RuntimeError):
    pass


class SideTopicNotFound(LookupError):
    pass


class BindingQueryBusy(RuntimeError):
    """The Admin query capacity is full or SQLite cannot acquire a read lock."""


class BindingQueryClosed(RuntimeError):
    """The Store is draining or closed and accepts no new Admin query."""


class BindingQueryTimeout(TimeoutError):
    """An Admin query exceeded its combined queue and execution deadline."""


class BindingQueryLimitExceeded(ValueError):
    """A complete filtered inventory exceeds the bounded query capacity."""


class ScopeConflict(RuntimeError):
    pass


class ScopeNotFound(LookupError):
    pass


@dataclass(frozen=True, slots=True)
class ThreadBinding:
    id: str
    scope_key: str
    project_alias: str
    native_thread_id: str | None
    turn_settings: BindingTurnSettings | None
    settings_revision: int
    creator_id: str
    active: bool
    created_at: str
    activated_at: str | None
    message_context_mode: MentionContextMode = MentionContextMode.CURRENT_ONLY
    context_anchor: MessageContextAnchor | None = None
    context_revision: int = 1
    task_feedback: BindingTaskFeedback = BindingTaskFeedback()
    feedback_revision: int = 1
    working_cwd: str | None = None
    worktree_id: str | None = None

    @property
    def short_id(self) -> str:
        return self.id[:8]


@dataclass(frozen=True, slots=True)
class BindingCreation:
    """Complete Binding and the current pointer replaced in its transaction."""

    binding: ThreadBinding
    previous_active_binding_id: str | None


@dataclass(frozen=True, slots=True)
class ProjectRecord:
    alias: str
    cwd: str
    enabled: bool
    revision: int
    created_at: str
    updated_at: str
    deleted: bool = False
    generation: int = 1


@dataclass(frozen=True, slots=True)
class ScopeRecord:
    scope_key: str
    app_id: str
    chat_id: str
    kind: ScopeKind
    topic_id: str | None
    active_binding_id: str | None
    updated_at: str

    @property
    def scope(self) -> FeishuScope:
        return FeishuScope(
            app_id=self.app_id,
            chat_id=self.chat_id,
            kind=self.kind,
            topic_id=self.topic_id,
        )


@dataclass(frozen=True, slots=True)
class BindingCursor:
    created_at: str
    binding_id: str

    def __post_init__(self) -> None:
        if not self.created_at or not self.binding_id:
            raise ValueError("Binding cursor fields must not be empty")


@dataclass(frozen=True, slots=True)
class BindingQuery:
    project_alias: str | None = None
    scope_kind: ScopeKind | None = None
    chat_id: str | None = None
    topic_id: str | None = None
    identity: str | None = None
    materialized: bool | None = None
    current: bool | None = None
    created_from: str | None = None
    created_before: str | None = None
    project_aliases: tuple[str, ...] | None = None
    scope_kinds: tuple[ScopeKind, ...] | None = None
    app_id: str | None = None
    search: str | None = None
    sort_direction: Literal["asc", "desc"] = "desc"


@dataclass(frozen=True, slots=True)
class BindingInventoryRecord:
    binding: ThreadBinding
    scope: ScopeRecord


@dataclass(frozen=True, slots=True)
class BindingPage:
    items: tuple[BindingInventoryRecord, ...]
    next_cursor: BindingCursor | None


@dataclass(frozen=True, slots=True)
class SideTopicCursor:
    created_at: str
    side_id: str
    updated_at: str | None = None

    def __post_init__(self) -> None:
        if not self.created_at or not self.side_id:
            raise ValueError("Side Topic cursor fields must not be empty")


@dataclass(frozen=True, slots=True)
class SideTopicQuery:
    project_alias: str | None = None
    parent_binding_id: str | None = None
    app_id: str | None = None
    chat_id: str | None = None
    topic_id: str | None = None
    root_message_id: str | None = None
    state: SideTopicState | None = None
    created_from: str | None = None
    created_before: str | None = None
    project_aliases: tuple[str, ...] | None = None
    states: tuple[SideTopicState, ...] | None = None
    sort_by: Literal["created_at", "updated_at"] = "created_at"
    sort_direction: Literal["asc", "desc"] = "desc"


@dataclass(frozen=True, slots=True)
class SideTopicInventoryRecord:
    side_topic: SideTopicRecord
    project_alias: str | None


@dataclass(frozen=True, slots=True)
class SideTopicPage:
    items: tuple[SideTopicInventoryRecord, ...]
    next_cursor: SideTopicCursor | None


@dataclass(frozen=True, slots=True)
class ProjectAggregate:
    project: ProjectRecord
    binding_count: int
    lazy_binding_count: int
    materialized_binding_count: int
    last_activated_at: str | None


@dataclass(frozen=True, slots=True)
class ProjectAggregatePage:
    items: tuple[ProjectAggregate, ...]
    next_cursor: str | None


class SideTopicState(str, Enum):
    CREATING = "creating"
    OPEN = "open"
    CLOSED = "closed"
    EXPIRED = "expired"
    FAILED = "failed"

    @property
    def terminal(self) -> bool:
        return self in {
            SideTopicState.CLOSED,
            SideTopicState.EXPIRED,
            SideTopicState.FAILED,
        }


@dataclass(frozen=True, slots=True)
class SideTopicRecord:
    id: str
    app_id: str
    chat_id: str
    topic_id: str | None
    root_message_id: str | None
    source_message_id: str
    parent_binding_id: str
    creator_id: str
    requires_mention: bool
    state: SideTopicState
    created_at: str
    updated_at: str

    @property
    def short_id(self) -> str:
        return self.id[:8]


@dataclass(frozen=True, slots=True)
class ProjectDeleteSnapshot:
    project: ProjectRecord
    bindings: tuple[BindingInventoryRecord, ...]
    sides: tuple[SideTopicRecord, ...]
    fingerprint: str
    scheduled_plans: tuple[tuple[str, int], ...] = ()
    scheduled_runs: tuple[Run, ...] = ()
    worktrees: tuple[WorktreeRecord, ...] = ()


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
    from .migrations.v24 import validate
    validate(connection)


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


class BindingStore:
    """Keep only state that native Codex cannot own.

    This object also implements the Channel SDK 1.x ``DedupStore`` protocol:
    ``seen(key)`` and ``mark(key, ttl_seconds)``.

    A file-backed Store owns a WAL writer plus one query-only Admin reader.
    ``:memory:`` is the explicit compatibility/test mode: Admin reads run on
    the same connection under the writer lock, never against a second empty
    in-memory database. Service startup uses ``create=False`` so validation and
    opening share the requirement for an existing, nonempty database.
    """

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        create: bool = True,
        id_factory: Callable[[], str] | None = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._path_string = str(path)
        self._is_memory = self._path_string == ":memory:"
        if not create or (not self._is_memory and Path(path).exists()):
            # Reject unsupported data before a writer can recover/checkpoint a
            # previous process's WAL, even while closing after an open failure.
            validate_channel_database(path, allow_empty=create)
        self._connection_target = (
            self._path_string if create else Path(path).resolve().as_uri() + "?mode=rw"
        )
        self._connection_uri = not create
        self._id_factory = id_factory or (lambda: str(uuid.uuid4()))
        self._wall_clock = wall_clock
        self._lock = threading.RLock()
        self._project_delete_intents: dict[str, ProjectDeleteSnapshot] = {}
        self._query_state_lock = threading.Lock()
        self._query_futures: set[concurrent.futures.Future[object]] = set()
        self._query_closing = False
        self._closed = False
        self._query_connection: sqlite3.Connection | None = None
        self._query_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="netizen-binding-query",
        )
        if create and not self._is_memory:
            db_path = Path(path)
            db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._connection = sqlite3.connect(
            self._connection_target,
            uri=self._connection_uri,
            isolation_level=None,
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        self.schedules = ScheduleStore(self)
        self.defaults = DefaultsStore(self)
        self.worktrees = WorktreeStore(self)
        self.work_items = WorkItemStore(self)
        try:
            self._initialize(create=create)
            if not self._is_memory:
                self._query_connection = self._query_executor.submit(
                    self._open_query_connection
                ).result()
        except BaseException:
            self._connection.close()
            self._query_executor.shutdown(wait=True, cancel_futures=True)
            raise
        if not self._is_memory:
            os.chmod(Path(path), 0o600)

    def _initialize(self, *, create: bool) -> None:
        with self._lock:
            tables = {
                row["name"] for row in self._connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if tables or not create:
                if "schema_version" not in tables:
                    raise RuntimeError("Channel database is missing its schema version; existing data was not changed")
                _require_current_schema(self._connection)
                rows = True
            else:
                self._connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
                rows = False
            if not self._is_memory:
                journal_mode = self._connection.execute(
                    "PRAGMA journal_mode = WAL"
                ).fetchone()[0]
                if str(journal_mode).lower() != "wal":
                    raise RuntimeError("could not enable WAL for Channel database")
                self._connection.execute("PRAGMA synchronous = FULL")
                self._connection.execute("PRAGMA busy_timeout = 250")
            self._connection.executescript(
                """
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS scopes (
                    scope_key TEXT PRIMARY KEY,
                    app_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    topic_id TEXT,
                    active_binding_id TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bindings (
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
                    message_context_mode TEXT NOT NULL DEFAULT 'current-only'
                        CHECK(
                            message_context_mode IN ('current-only', 'catch-up')
                        ),
                    context_anchor_message_id TEXT,
                    context_anchor_create_time_ms INTEGER,
                    context_revision INTEGER NOT NULL DEFAULT 1
                        CHECK(
                            typeof(context_revision) = 'integer'
                            AND context_revision >= 1
                        ),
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
                    ),
                    CHECK(
                        (
                            message_context_mode = 'current-only'
                            AND context_anchor_message_id IS NULL
                            AND context_anchor_create_time_ms IS NULL
                        ) OR (
                            message_context_mode = 'catch-up'
                            AND context_anchor_message_id IS NOT NULL
                            AND length(context_anchor_message_id) > 0
                            AND context_anchor_create_time_ms IS NOT NULL
                            AND typeof(context_anchor_create_time_ms) = 'integer'
                            AND context_anchor_create_time_ms > 0
                        )
                    )
                );
                CREATE INDEX IF NOT EXISTS bindings_by_scope
                    ON bindings(scope_key, activated_at DESC, created_at DESC);
                CREATE TABLE IF NOT EXISTS dedup_keys (
                    dedup_key TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS dedup_keys_expiry ON dedup_keys(expires_at);
                CREATE TABLE IF NOT EXISTS side_topics (
                    side_id TEXT PRIMARY KEY,
                    app_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    topic_id TEXT,
                    root_message_id TEXT,
                    source_message_id TEXT NOT NULL,
                    parent_binding_id TEXT NOT NULL,
                    creator_id TEXT NOT NULL,
                    requires_mention INTEGER NOT NULL
                        CHECK(requires_mention IN (0, 1)),
                    state TEXT NOT NULL
                        CHECK(state IN ('creating', 'open', 'closed', 'expired', 'failed')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(app_id, source_message_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS side_topics_by_topic
                    ON side_topics(app_id, chat_id, topic_id)
                    WHERE topic_id IS NOT NULL;
                CREATE UNIQUE INDEX IF NOT EXISTS side_topics_by_root
                    ON side_topics(app_id, chat_id, root_message_id)
                    WHERE root_message_id IS NOT NULL;
                """
            )
            with self._transaction():
                self._connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS projects (
                        alias TEXT PRIMARY KEY,
                        cwd TEXT NOT NULL,
                        enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
                        deleted INTEGER NOT NULL DEFAULT 0
                            CHECK(typeof(deleted) = 'integer' AND deleted IN (0, 1)),
                        revision INTEGER NOT NULL CHECK(revision >= 1),
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        generation INTEGER NOT NULL DEFAULT 1
                            CHECK(typeof(generation) = 'integer' AND generation >= 1)
                    )
                    """
                )
                self._connection.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS bindings_turn_settings_insert
                    BEFORE INSERT ON bindings
                    WHEN NOT (
                        (
                            NEW.model_id IS NULL
                            AND NEW.effort_id IS NULL
                            AND NEW.service_tier_id IS NULL
                        ) OR (
                            NEW.model_id IS NOT NULL
                            AND NEW.effort_id IS NOT NULL
                            AND NEW.service_tier_id IS NOT NULL
                            AND length(NEW.model_id) > 0
                            AND length(NEW.effort_id) > 0
                            AND length(NEW.service_tier_id) > 0
                        )
                    )
                    BEGIN
                        SELECT RAISE(
                            ABORT,
                            'Binding Turn settings must be all NULL or all set'
                        );
                    END
                    """
                )
                self._connection.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS bindings_turn_settings_update
                    BEFORE UPDATE OF model_id, effort_id, service_tier_id ON bindings
                    WHEN NOT (
                        (
                            NEW.model_id IS NULL
                            AND NEW.effort_id IS NULL
                            AND NEW.service_tier_id IS NULL
                        ) OR (
                            NEW.model_id IS NOT NULL
                            AND NEW.effort_id IS NOT NULL
                            AND NEW.service_tier_id IS NOT NULL
                            AND length(NEW.model_id) > 0
                            AND length(NEW.effort_id) > 0
                            AND length(NEW.service_tier_id) > 0
                        )
                    )
                    BEGIN
                        SELECT RAISE(
                            ABORT,
                            'Binding Turn settings must be all NULL or all set'
                        );
                    END
                    """
                )
                for statement in _CONTEXT_INTEGRITY_TRIGGERS:
                    self._connection.execute(statement)
                self._connection.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS scopes_activate_binding
                    AFTER UPDATE OF active_binding_id ON scopes
                    WHEN NEW.active_binding_id IS NOT NULL
                    BEGIN
                        UPDATE bindings
                        SET ever_activated = 1
                        WHERE binding_id = NEW.active_binding_id
                          AND scope_key = NEW.scope_key;
                    END
                    """
                )
                for statement in _COMPATIBLE_INDEXES:
                    self._connection.execute(statement)
                if rows:
                    require_schema(self._connection)
                    require_defaults_schema(self._connection)
                else:
                    create_schema(self._connection)
                    create_defaults_schema(self._connection)
                    create_worktree_schema(self._connection)
                    create_work_item_schema(self._connection)
                if not rows:
                    self._connection.execute(
                        "INSERT INTO schema_version(version) VALUES (?)",
                        (SCHEMA_VERSION,),
                    )

    def _open_query_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self._connection_target,
            uri=self._connection_uri,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 0")
            connection.execute("PRAGMA query_only = ON")
            register_query_functions(connection)
        except BaseException:
            connection.close()
            raise
        return connection

    def expire_live_side_topics(self) -> tuple[SideTopicRecord, ...]:
        """Expire non-terminal Side routes at the explicit service boundary.

        Side Sessions and their ephemeral native Thread IDs are intentionally
        not persisted, so a freshly started service cannot resume either a
        ``creating`` or ``open`` route. Merely opening the Store is read-only
        with respect to this lifecycle decision; ``ServiceCore.start`` owns it.
        """

        with self._transaction():
            rows = self._connection.execute(
                _SIDE_TOPIC_SELECT
                + " WHERE state IN ('creating', 'open') ORDER BY created_at, side_id"
            ).fetchall()
            if rows:
                self._connection.execute(
                    """
                    UPDATE side_topics
                    SET state = 'expired', updated_at = ?
                    WHERE state IN ('creating', 'open')
                    """,
                    (_now(),),
                )
        return tuple(self.get_side_topic(row["side_id"]) for row in rows)

    def create_channel_binding(
        self,
        *,
        scope: FeishuScope,
        project_alias: str,
        creator_id: str,
        expected_project_revision: int | None = None,
        turn_settings: BindingTurnSettings | None = None,
        task_feedback: BindingTaskFeedback = BindingTaskFeedback(),
        message_context_mode: MentionContextMode = MentionContextMode.CURRENT_ONLY,
        context_anchor: MessageContextAnchor | None = None,
        empty_topic_root_message_id: str | None = None,
        working_cwd: str | None = None,
        worktree_id: str | None = None,
    ) -> ThreadBinding:
        """Atomically validate Project state, upsert exact Scope, and activate."""

        if expected_project_revision is not None and expected_project_revision < 1:
            raise ValueError("expected Project revision must be positive")
        if empty_topic_root_message_id is not None and (
            scope.kind is not ScopeKind.TOPIC or not empty_topic_root_message_id
        ):
            raise ValueError("a fresh topic requires its exact root message ID")
        return self._create_binding(
            scope=scope,
            project_alias=project_alias,
            creator_id=creator_id,
            turn_settings=turn_settings,
            task_feedback=task_feedback,
            message_context_mode=message_context_mode,
            context_anchor=context_anchor,
            expected_project_revision=expected_project_revision,
            empty_topic_root_message_id=empty_topic_root_message_id,
            working_cwd=working_cwd,
            worktree_id=worktree_id,
        ).binding

    def create_fork_binding(
        self,
        *,
        scope: FeishuScope,
        source: ThreadBinding,
        native_thread_id: str,
        root_message_id: str,
        creator_id: str,
        expected_project_revision: int,
        target_chat_kind: str,
        context_anchor: MessageContextAnchor | None = None,
    ) -> BindingCreation:
        """Bind a fork, atomically capturing any replaced main-line pointer."""

        if (
            (scope.kind is not ScopeKind.TOPIC and (
                scope.kind is not (ScopeKind.DIRECT if target_chat_kind == "p2p" else ScopeKind.GROUP)
            )) or scope.key == source.scope_key
            or not native_thread_id or native_thread_id == source.native_thread_id
            or source.native_thread_id is None or not root_message_id
            or expected_project_revision < 1
            or target_chat_kind not in {"group", "p2p"}
        ):
            raise ValueError("fork requires a new native Thread and a distinct valid destination")
        if self.get_scope(source.scope_key).app_id != scope.app_id:
            raise ScopeConflict("分支必须属于同一个飞书应用。")
        context_mode = (
            MentionContextMode.CURRENT_ONLY if target_chat_kind == "p2p"
            else source.message_context_mode
        )
        try:
            return self._create_binding(
                scope=scope, project_alias=source.project_alias, creator_id=creator_id,
                turn_settings=source.turn_settings, task_feedback=source.task_feedback,
                message_context_mode=context_mode,
                context_anchor=context_anchor if context_mode is MentionContextMode.CATCH_UP else None,
                expected_project_revision=expected_project_revision,
                native_thread_id=native_thread_id,
                empty_topic_root_message_id=root_message_id if scope.kind is ScopeKind.TOPIC else None,
                working_cwd=source.working_cwd,
                worktree_id=source.worktree_id,
            )
        except sqlite3.IntegrityError as error:
            raise BindingConflict("Codex 分支已绑定到其他会话，本次未覆盖。") from error

    def _create_binding(
        self,
        *,
        scope: FeishuScope,
        project_alias: str,
        creator_id: str,
        turn_settings: BindingTurnSettings | None,
        task_feedback: BindingTaskFeedback,
        message_context_mode: MentionContextMode,
        context_anchor: MessageContextAnchor | None,
        expected_project_revision: int | None,
        scheduled_run_id: str | None = None,
        native_thread_id: str | None = None,
        empty_topic_root_message_id: str | None = None,
        working_cwd: str | None = None,
        worktree_id: str | None = None,
    ) -> BindingCreation:
        if not project_alias or not creator_id:
            raise ValueError("Binding Project and creator must not be empty")
        if working_cwd is not None and (
            not isinstance(working_cwd, str) or not Path(working_cwd).is_absolute()
        ):
            raise ValueError("Binding working cwd must be an absolute path")
        _validate_context_state(
            scope_kind=scope.kind,
            mode=message_context_mode,
            anchor=context_anchor,
        )
        binding_id = self._id_factory()
        now = _now()
        settings_values = _settings_values(turn_settings)
        feedback_values = _feedback_values(task_feedback)
        context_values = _context_values(context_anchor)
        with self._transaction():
            if empty_topic_root_message_id is not None:
                if self._connection.execute(
                    "SELECT 1 FROM side_topics WHERE app_id=? AND chat_id=? "
                    "AND (topic_id=? OR root_message_id=?) LIMIT 1",
                    (scope.app_id, scope.chat_id, scope.topic_id, empty_topic_root_message_id),
                ).fetchone() is not None:
                    raise ScopeConflict("目标话题属于 Side，本次未绑定分支。")
            if scheduled_run_id is not None:
                run = self.schedules.get_run(scheduled_run_id)
                if (
                    run.target_kind != "new_topic"
                    or run.barrier != "held" or run.phase != "publishing_topic"
                    or run.binding_id is not None
                    or run.worktree_id != worktree_id
                    or run.project_alias != project_alias
                    or scope.kind is not ScopeKind.TOPIC
                    or (run.app_id, run.chat_id, run.topic_id)
                    != (scope.app_id, scope.chat_id, scope.topic_id)
                    or not run.root_message_id or not run.origin_message_id
                ):
                    raise ScheduleConflict("定时话题交接身份不匹配。")
                side_route = self._connection.execute(
                    "SELECT 1 FROM side_topics WHERE app_id=? AND chat_id=? "
                    "AND (topic_id=? OR root_message_id=?) LIMIT 1",
                    (scope.app_id, scope.chat_id, scope.topic_id, run.root_message_id),
                ).fetchone()
                if side_route is not None:
                    raise ScheduleConflict("定时话题与已有 Side 路由冲突，本次未创建普通会话。")
            scope_row = self._connection.execute(
                _SCOPE_SELECT + " WHERE scope_key = ?",
                (scope.key,),
            ).fetchone()
            previous_id = scope_row["active_binding_id"] if scope_row is not None else None
            if scope_row is None:
                self._connection.execute(
                    """
                    INSERT INTO scopes(
                        scope_key, app_id, chat_id, kind, topic_id,
                        active_binding_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        scope.key,
                        scope.app_id,
                        scope.chat_id,
                        scope.kind.value,
                        scope.topic_id,
                        now,
                    ),
                )
            else:
                _require_exact_scope(scope_row, scope)
                if (scheduled_run_id is not None or empty_topic_root_message_id is not None) and (
                    scope_row["active_binding_id"] is not None
                    or self._connection.execute(
                        "SELECT 1 FROM bindings WHERE scope_key=? LIMIT 1", (scope.key,)
                    ).fetchone() is not None
                ):
                    raise ScopeConflict("话题已经建立会话，请继续使用该会话。")
                self._connection.execute(
                    "UPDATE scopes SET updated_at = ? WHERE scope_key = ?",
                    (now, scope.key),
                )

            project_row = self._connection.execute(
                _PROJECT_SELECT + " WHERE alias = ? AND deleted = 0",
                (project_alias,),
            ).fetchone()
            self.require_project_not_deleting(project_alias)
            if project_row is None:
                raise ProjectNotFound(project_alias)
            if not bool(project_row["enabled"]):
                raise ProjectDisabled(project_alias)
            if (
                expected_project_revision is not None
                and project_row["revision"] != expected_project_revision
            ):
                raise ProjectRevisionConflict(project_alias)

            if working_cwd is not None:
                self.worktrees.require_cwd_not_deleting(working_cwd)
            if worktree_id is None and working_cwd is not None:
                matched = self.worktrees.find_by_cwd(
                    working_cwd, project_alias=project_alias,
                    project_generation=project_row["generation"],
                )
                if matched is not None:
                    worktree_id = matched.id
            if worktree_id is not None:
                self.worktrees.require_bindable(
                    worktree_id, project=_project_record(project_row), cwd=working_cwd,
                )

            self._connection.execute(
                """
                INSERT INTO bindings(
                    binding_id, scope_key, project_alias, native_thread_id,
                    model_id, effort_id, service_tier_id, settings_revision,
                    message_context_mode, context_anchor_message_id,
                    context_anchor_create_time_ms, context_revision,
                    task_reactions_enabled, progress_card_enabled,
                    completion_mention_enabled, process_enabled, progress_card_settings_json,
                    feedback_revision,
                    creator_id, created_at, activated_at, ever_activated,
                    working_cwd, worktree_id
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 1, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    binding_id,
                    scope.key,
                    project_alias,
                    native_thread_id,
                    *settings_values,
                    message_context_mode.value,
                    *context_values,
                    *feedback_values,
                    creator_id,
                    now,
                    now,
                    1,
                    working_cwd,
                    worktree_id,
                ),
            )
            self._connection.execute(
                """
                UPDATE scopes
                SET active_binding_id = ?, updated_at = ?
                WHERE scope_key = ?
                """,
                (binding_id, now, scope.key),
            )
            if scheduled_run_id is not None:
                self.schedules._set_run(
                    scheduled_run_id, phase="binding_ready", binding_id=binding_id,
                )
        return BindingCreation(self.get(binding_id), previous_id)

    def create_scheduled_binding(
        self, *, run_id: str, scope: FeishuScope,
        creator_id: str = "scheduled_plan",
        session_settings: SessionSettings = SessionSettings(),
        context_anchor: MessageContextAnchor | None = None,
        working_cwd: str | None = None, worktree_id: str | None = None,
        expected_project_revision: int | None = None,
    ) -> ThreadBinding:
        if not isinstance(session_settings, SessionSettings):
            raise ValueError("scheduled session_settings must be SessionSettings")
        run = self.schedules.get_run(run_id)
        return self._create_binding(
            scope=scope, project_alias=run.project_alias, creator_id=creator_id,
            turn_settings=session_settings.turn_settings,
            task_feedback=session_settings.task_feedback,
            message_context_mode=session_settings.message_context_mode,
            context_anchor=context_anchor, expected_project_revision=expected_project_revision,
            working_cwd=working_cwd, worktree_id=worktree_id,
            scheduled_run_id=run_id,
        ).binding

    def find_by_native_thread_id(self, native_thread_id: str) -> ThreadBinding | None:
        with self._lock:
            row = self._connection.execute(
                _BINDING_SELECT + " WHERE b.native_thread_id=?", (native_thread_id,),
            ).fetchone()
            return _binding(row) if row is not None else None

    def scheduled_initial_reservation(self, binding_id: str) -> str | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT run_id FROM schedule_runs WHERE binding_id=? "
                "AND target_kind='new_topic' AND phase IN ('binding_ready','starting_turn') AND barrier != 'released'",
                (binding_id,),
            ).fetchone()
            return row["run_id"] if row is not None else None

    def require_scheduled_initial(self, run_id: str, binding_id: str) -> Run:
        with self._lock:
            run = self.schedules.get_run(run_id)
            binding = self.get(binding_id)
            scope = self.get_scope(binding.scope_key)
            self.require_project_not_deleting(run.project_alias)
            if not self.get_project(run.project_alias).enabled:
                raise ProjectDisabled(run.project_alias)
            if (
                run.target_kind != "new_topic" or run.binding_id != binding_id or run.barrier != "held"
                or run.phase != "binding_ready" or run.initial_turn_id is not None
                or binding.native_thread_id is not None or not binding.active
                or binding.project_alias != run.project_alias
                or (scope.app_id, scope.chat_id, scope.topic_id)
                != (run.app_id, run.chat_id, run.topic_id)
            ):
                raise ScheduleConflict("定时初轮只能启动认领的初始会话。")
            return run

    def begin_scheduled_initial(self, run_id: str, binding_id: str) -> Run:
        with self._transaction():
            self.require_scheduled_initial(run_id, binding_id)
            return self.schedules._set_run(run_id, phase="starting_turn")

    def mark_scheduled_turn_started(self, run_id: str, binding_id: str, turn_id: str) -> Run:
        with self._transaction():
            run = self.schedules.get_run(run_id)
            if run.target_kind != "new_topic" or run.binding_id != binding_id or run.phase not in {"starting_turn", "handed_off", "released"}:
                raise ScheduleConflict("定时初轮交接不匹配。")
            return self.schedules._set_run(run_id, initial_turn_id=turn_id, phase="handed_off")

    def release_scheduled_initial_turn(self, binding_id: str, turn_id: str) -> None:
        with self._transaction():
            row = self._connection.execute(
                "SELECT run_id FROM schedule_runs WHERE binding_id=? AND barrier != 'released' "
                "AND target_kind='new_topic' "
                "AND (initial_turn_id=? OR (initial_turn_id IS NULL AND phase='starting_turn'))",
                (binding_id, turn_id),
            ).fetchone()
            if row is not None:
                run = self.schedules._set_run(row["run_id"], initial_turn_id=turn_id, barrier="released")
                self.schedules._prune(run.plan_id)

    def archive_binding(self, binding_id: str) -> ThreadBinding:
        """Apply a proven native archive and release its scheduling barrier."""
        with self._transaction():
            binding = self.get(binding_id)
            self._connection.execute(
                "UPDATE scopes SET active_binding_id=NULL, updated_at=? "
                "WHERE scope_key=? AND active_binding_id=?",
                (_now(), binding.scope_key, binding_id),
            )
            self.schedules._release_binding(binding_id, binding_removed=False)
        return self.get(binding_id)

    def set_configuration(
        self,
        *,
        binding_id: str,
        expected_settings_revision: int,
        expected_context_revision: int,
        expected_feedback_revision: int,
        settings: BindingTurnSettings | None,
        task_feedback: BindingTaskFeedback,
        message_context_mode: MentionContextMode,
        context_anchor: MessageContextAnchor | None,
    ) -> ThreadBinding:
        """Atomically replace Turn settings, context, and task feedback.

        Supplying an anchor is only meaningful when changing from
        ``current-only`` to ``catch-up``.  A model-only update on an existing
        catch-up Binding retains its exact boundary.
        """

        if expected_settings_revision < 1:
            raise ValueError("expected settings revision must be positive")
        if expected_context_revision < 1:
            raise ValueError("expected context revision must be positive")
        if expected_feedback_revision < 1:
            raise ValueError("expected feedback revision must be positive")
        if not isinstance(message_context_mode, MentionContextMode):
            raise ValueError("message context mode must be a MentionContextMode")
        settings_values = _settings_values(settings)
        feedback_values = _feedback_values(task_feedback)
        with self._transaction():
            row = self._connection.execute(
                """
                SELECT
                    b.model_id, b.effort_id, b.service_tier_id,
                    b.settings_revision, b.message_context_mode,
                    b.context_anchor_message_id,
                    b.context_anchor_create_time_ms, b.context_revision,
                    b.task_reactions_enabled, b.progress_card_enabled,
                    b.completion_mention_enabled, b.process_enabled, b.progress_card_settings_json,
                    b.feedback_revision,
                    s.kind AS scope_kind
                FROM bindings b
                JOIN scopes s ON s.scope_key = b.scope_key
                WHERE b.binding_id = ?
                """,
                (binding_id,),
            ).fetchone()
            if row is None:
                raise BindingNotFound(binding_id)
            if row["settings_revision"] != expected_settings_revision:
                raise BindingSettingsRevisionConflict(binding_id)
            if row["context_revision"] != expected_context_revision:
                raise BindingContextRevisionConflict(binding_id)
            if row["feedback_revision"] != expected_feedback_revision:
                raise BindingFeedbackRevisionConflict(binding_id)

            current_settings = (
                row["model_id"],
                row["effort_id"],
                row["service_tier_id"],
            )
            current_mode = _mention_context_mode(row["message_context_mode"])
            current_anchor = _message_context_anchor(
                row["context_anchor_message_id"],
                row["context_anchor_create_time_ms"],
            )
            scope_kind = ScopeKind(row["scope_kind"])
            if message_context_mode is current_mode:
                if context_anchor is not None:
                    raise ValueError(
                        "context anchor may only reset when context mode changes"
                    )
                next_anchor = current_anchor
                context_changed = False
            else:
                next_anchor = context_anchor
                context_changed = True
            _validate_context_state(
                scope_kind=scope_kind,
                mode=message_context_mode,
                anchor=next_anchor,
            )

            settings_changed = current_settings != settings_values
            current_feedback = (
                row["task_reactions_enabled"],
                row["progress_card_enabled"],
                row["completion_mention_enabled"],
                row["process_enabled"],
                _progress_card_settings(row["progress_card_settings_json"]),
            )
            feedback_changed = current_feedback != (
                *feedback_values[:4], task_feedback.progress_card_settings,
            )
            if (
                not settings_changed
                and not context_changed
                and not feedback_changed
            ):
                return self.get(binding_id)
            anchor_values = _context_values(next_anchor)
            cursor = self._connection.execute(
                """
                UPDATE bindings
                SET model_id = ?, effort_id = ?, service_tier_id = ?,
                    settings_revision = settings_revision + ?,
                    message_context_mode = ?,
                    context_anchor_message_id = ?,
                    context_anchor_create_time_ms = ?,
                    context_revision = context_revision + ?,
                    task_reactions_enabled = ?,
                    progress_card_enabled = ?,
                    completion_mention_enabled = ?,
                    process_enabled = ?,
                    progress_card_settings_json = ?,
                    feedback_revision = feedback_revision + ?
                WHERE binding_id = ?
                  AND settings_revision = ?
                  AND context_revision = ?
                  AND feedback_revision = ?
                """,
                (
                    *settings_values,
                    int(settings_changed),
                    message_context_mode.value,
                    *anchor_values,
                    int(context_changed),
                    *feedback_values,
                    int(feedback_changed),
                    binding_id,
                    expected_settings_revision,
                    expected_context_revision,
                    expected_feedback_revision,
                ),
            )
            if cursor.rowcount != 1:
                raise BindingConflict("会话配置已被其他操作修改")
        return self.get(binding_id)

    def commit_context_anchor(
        self,
        *,
        binding_id: str,
        expected_context_revision: int,
        anchor: MessageContextAnchor,
    ) -> ThreadBinding:
        """Advance one catch-up boundary after native submission is accepted."""

        if expected_context_revision < 1:
            raise ValueError("expected context revision must be positive")
        anchor_values = _context_values(anchor)
        with self._transaction():
            row = self._connection.execute(
                """
                SELECT b.message_context_mode, b.context_revision,
                       s.kind AS scope_kind
                FROM bindings b
                JOIN scopes s ON s.scope_key = b.scope_key
                WHERE b.binding_id = ?
                """,
                (binding_id,),
            ).fetchone()
            if row is None:
                raise BindingNotFound(binding_id)
            if row["context_revision"] != expected_context_revision:
                raise BindingContextRevisionConflict(binding_id)
            mode = _mention_context_mode(row["message_context_mode"])
            if mode is not MentionContextMode.CATCH_UP:
                raise BindingConflict(
                    "current-only Binding has no context anchor to commit"
                )
            _validate_context_state(
                scope_kind=ScopeKind(row["scope_kind"]),
                mode=mode,
                anchor=anchor,
            )
            cursor = self._connection.execute(
                """
                UPDATE bindings
                SET context_anchor_message_id = ?,
                    context_anchor_create_time_ms = ?,
                    context_revision = context_revision + 1
                WHERE binding_id = ? AND context_revision = ?
                """,
                (*anchor_values, binding_id, expected_context_revision),
            )
            if cursor.rowcount != 1:
                raise BindingContextRevisionConflict(binding_id)
        return self.get(binding_id)

    def activate(
        self,
        *,
        scope_key: str,
        binding_id: str,
        context_anchor: MessageContextAnchor | None = None,
    ) -> ThreadBinding:
        now = _now()
        with self._transaction():
            owner = self._connection.execute(
                """
                SELECT b.scope_key, b.message_context_mode,
                       s.kind AS scope_kind, s.active_binding_id
                FROM bindings b
                JOIN scopes s ON s.scope_key = b.scope_key
                WHERE b.binding_id = ?
                """,
                (binding_id,),
            ).fetchone()
            if owner is None or owner["scope_key"] != scope_key:
                raise BindingNotFound(binding_id)
            if owner["active_binding_id"] != binding_id:
                self.schedules._resume_binding(binding_id)
            mode = _mention_context_mode(owner["message_context_mode"])
            _validate_context_state(
                scope_kind=ScopeKind(owner["scope_kind"]),
                mode=mode,
                anchor=context_anchor,
            )
            if mode is MentionContextMode.CATCH_UP:
                anchor_values = _context_values(context_anchor)
                self._connection.execute(
                    """
                    UPDATE bindings
                    SET activated_at = ?, ever_activated = 1,
                        context_anchor_message_id = ?,
                        context_anchor_create_time_ms = ?,
                        context_revision = context_revision + 1
                    WHERE binding_id = ?
                    """,
                    (now, *anchor_values, binding_id),
                )
            else:
                self._connection.execute(
                    """
                    UPDATE bindings
                    SET activated_at = ?, ever_activated = 1
                    WHERE binding_id = ?
                    """,
                    (now, binding_id),
                )
            self._connection.execute(
                """
                UPDATE scopes
                SET active_binding_id = ?, updated_at = ?
                WHERE scope_key = ?
                """,
                (binding_id, now, scope_key),
            )
        return self.get(binding_id)

    def delete_binding(self, binding_id: str) -> ThreadBinding:
        """Delete one Binding and clear its Scope pointer in one transaction."""

        with self._transaction():
            row = self._connection.execute(
                _BINDING_SELECT + " WHERE b.binding_id = ?",
                (binding_id,),
            ).fetchone()
            if row is None:
                raise BindingNotFound(binding_id)
            binding = _binding(row)
            self._connection.execute(
                """
                UPDATE scopes
                SET active_binding_id = NULL, updated_at = ?
                WHERE scope_key = ? AND active_binding_id = ?
                """,
                (_now(), binding.scope_key, binding.id),
            )
            self.work_items._release_binding(binding.id)
            cursor = self._connection.execute(
                "DELETE FROM bindings WHERE binding_id = ?",
                (binding.id,),
            )
            if cursor.rowcount != 1:
                raise BindingNotFound(binding.id)
            self.schedules._release_binding(binding.id, binding_removed=True)
        return binding

    def assign_native_thread_id(self, binding_id: str, native_thread_id: str) -> None:
        if not native_thread_id:
            raise ValueError("native_thread_id must not be empty")
        with self._transaction():
            row = self._connection.execute(
                "SELECT native_thread_id FROM bindings WHERE binding_id = ?",
                (binding_id,),
            ).fetchone()
            if row is None:
                raise BindingNotFound(binding_id)
            existing = row["native_thread_id"]
            if existing == native_thread_id:
                return
            if existing is not None:
                raise BindingConflict("native Thread ID is write-once")
            try:
                self._connection.execute(
                    """
                    UPDATE bindings SET native_thread_id = ?
                    WHERE binding_id = ? AND native_thread_id IS NULL
                    """,
                    (native_thread_id, binding_id),
                )
            except sqlite3.IntegrityError as error:
                raise BindingConflict(
                    "native Thread is already bound to another Feishu session"
                ) from error

    def sync_native_workspace(
        self, binding_id: str, *, expected_native_thread_id: str, working_cwd: str,
    ) -> ThreadBinding:
        """Associate one exact native cwd observation; never change native execution.

        The Runtime supplies this fact from an already-bound native Thread read.
        No filesystem or native catalog access occurs inside the writer boundary.
        Deletion evidence reads deliberately do not use this mutating entry.
        """
        if not expected_native_thread_id:
            raise ValueError("native Thread identity must not be empty")
        if not isinstance(working_cwd, str) or not Path(working_cwd).is_absolute():
            raise ValueError("native working cwd must be an absolute path")
        with self._transaction():
            binding = self.get(binding_id)
            if binding.native_thread_id != expected_native_thread_id:
                raise BindingConflict("Codex 会话身份已变化，本次未同步 worktree 关联。")
            self.worktrees.require_binding_not_deleting(binding_id)
            self.worktrees.require_cwd_not_deleting(working_cwd)
            project = self.get_project(binding.project_alias)
            matched = self.worktrees.find_by_cwd(
                working_cwd, project_alias=project.alias, project_generation=project.generation,
            )
            worktree_id = matched.id if matched is not None else None
            if worktree_id is not None:
                self.worktrees.require_bindable(worktree_id, project=project, cwd=working_cwd)
            if (binding.working_cwd, binding.worktree_id) == (working_cwd, worktree_id):
                return binding
            self._connection.execute(
                "UPDATE bindings SET working_cwd=?, worktree_id=? "
                "WHERE binding_id=? AND native_thread_id=?",
                (working_cwd, worktree_id, binding_id, expected_native_thread_id),
            )
            return self.get(binding_id)

    def active_binding(self, scope_key: str) -> ThreadBinding | None:
        with self._lock:
            row = self._connection.execute(
                _BINDING_SELECT
                + " WHERE b.binding_id = s.active_binding_id AND s.scope_key = ?",
                (scope_key,),
            ).fetchone()
        return _binding(row) if row is not None else None

    def get_scope(self, scope_key: str) -> ScopeRecord:
        with self._lock:
            row = self._connection.execute(
                _SCOPE_SELECT + " WHERE scope_key = ?",
                (scope_key,),
            ).fetchone()
        if row is None:
            raise ScopeNotFound(scope_key)
        return _scope_record(row)

    def get(self, binding_id: str) -> ThreadBinding:
        with self._lock:
            row = self._connection.execute(
                _BINDING_SELECT + " WHERE b.binding_id = ?",
                (binding_id,),
            ).fetchone()
        if row is None:
            raise BindingNotFound(binding_id)
        return _binding(row)

    def has_direct_scope(self, app_id: str, chat_id: str) -> bool:
        """Only an exact App/chat DIRECT scope proves a direct conversation."""
        with self._lock:
            return self._connection.execute(
                "SELECT 1 FROM scopes WHERE app_id = ? AND chat_id = ? AND kind = ? LIMIT 1",
                (app_id, chat_id, ScopeKind.DIRECT.value),
            ).fetchone() is not None

    def list_bindings(self, scope_key: str) -> list[ThreadBinding]:
        with self._lock:
            rows = self._connection.execute(
                _BINDING_SELECT
                + " WHERE b.scope_key = ? "
                "ORDER BY b.ever_activated DESC, b.activated_at DESC, b.created_at DESC",
                (scope_key,),
            ).fetchall()
        return [_binding(row) for row in rows]

    def resolve_reference(self, *, scope_key: str, reference: str) -> ThreadBinding:
        try:
            exact = self.get(reference)
        except BindingNotFound:
            exact = None
        if exact is not None:
            if exact.scope_key != scope_key:
                raise BindingNotFound(reference)
            return exact
        # GLOB keeps case-sensitive prefix matching and permits an indexed
        # prefix range. Escape its metacharacters; a reference is never a glob.
        prefix = reference.replace("[", "[[]").replace("*", "[*]").replace("?", "[?]")
        with self._lock:
            rows = self._connection.execute(
                _BINDING_SELECT + " WHERE b.scope_key = ? AND b.binding_id GLOB ? LIMIT 2",
                (scope_key, prefix + "*"),
            ).fetchall()
        if not rows:
            raise BindingNotFound(reference)
        if len(rows) != 1:
            raise AmbiguousBinding(reference)
        return _binding(rows[0])

    def has_bindings(self, scope_key: str, *, materialized: bool | None = None) -> bool:
        """Check local membership without decoding an entire Scope inventory."""
        clause = ""
        if materialized is not None:
            clause = " AND native_thread_id IS NOT NULL" if materialized else " AND native_thread_id IS NULL"
        with self._lock:
            row = self._connection.execute(
                "SELECT 1 FROM bindings WHERE scope_key = ?" + clause + " LIMIT 1",
                (scope_key,),
            ).fetchone()
        return row is not None

    def get_latest_activated_binding(
        self, scope_key: str, *, project_aliases: tuple[str, ...],
    ) -> ThreadBinding | None:
        """Find the latest usable Project hint without decoding older sessions."""
        if not project_aliases:
            return None
        with self._lock:
            row = self._connection.execute(
                _BINDING_SELECT + " WHERE b.scope_key = ? AND b.ever_activated = 1 "
                "AND b.activated_at IS NOT NULL "
                "AND b.project_alias IN (" + ",".join("?" for _ in project_aliases) + ") "
                "ORDER BY b.ever_activated DESC, b.activated_at DESC, b.created_at DESC LIMIT 1",
                (scope_key, *project_aliases),
            ).fetchone()
        return _binding(row) if row is not None else None

    def bootstrap_project(self, *, alias: str, cwd: str) -> ProjectRecord:
        canonical_cwd = Path(cwd).resolve()
        now = _now()
        with self._transaction():
            self.worktrees.require_project_path_not_deleting(canonical_cwd)
            self._connection.execute(
                """
                INSERT OR IGNORE INTO projects(
                    alias, cwd, enabled, revision, created_at, updated_at
                ) VALUES (?, ?, 1, 1, ?, ?)
                """,
                (alias, cwd, now, now),
            )
        return self.get_project(alias, include_deleted=True)

    def register_project(self, *, alias: str, cwd: str) -> ProjectRecord:
        canonical_cwd = Path(cwd).resolve()
        now = _now()
        try:
            with self._transaction():
                self.worktrees.require_project_path_not_deleting(canonical_cwd)
                self.require_project_not_deleting(alias)
                inserted = self._connection.execute(
                    """
                    INSERT INTO projects(
                        alias, cwd, enabled, revision, created_at, updated_at
                    ) VALUES (?, ?, 1, 1, ?, ?)
                    ON CONFLICT(alias) DO UPDATE SET
                        cwd = excluded.cwd, enabled = 1, deleted = 0,
                        revision = projects.revision + 1,
                        generation = projects.generation + 1,
                        created_at = excluded.created_at,
                        updated_at = excluded.updated_at
                    WHERE projects.deleted = 1
                    """,
                    (alias, cwd, now, now),
                )
                if inserted.rowcount != 1:
                    raise ProjectConflict(alias)
        except sqlite3.IntegrityError as error:
            raise ProjectConflict(alias) from error
        return self.get_project(alias)

    def get_project(self, alias: str, *, include_deleted: bool = False) -> ProjectRecord:
        with self._lock:
            row = self._connection.execute(
                _PROJECT_SELECT + " WHERE alias = ?"
                + ("" if include_deleted else " AND deleted = 0"),
                (alias,),
            ).fetchone()
        if row is None:
            raise ProjectNotFound(alias)
        return _project_record(row)

    def list_projects(self) -> list[ProjectRecord]:
        with self._lock:
            rows = self._connection.execute(
                _PROJECT_SELECT + " WHERE deleted = 0 ORDER BY alias"
            ).fetchall()
        return [_project_record(row) for row in rows]

    def set_project_enabled(
        self,
        *,
        alias: str,
        enabled: bool,
        expected_revision: int,
    ) -> ProjectRecord:
        with self._transaction():
            self.require_project_not_deleting(alias)
            row = self._connection.execute(
                _PROJECT_SELECT + " WHERE alias = ? AND deleted = 0",
                (alias,),
            ).fetchone()
            if row is None:
                raise ProjectNotFound(alias)
            if row["revision"] != expected_revision:
                raise ProjectRevisionConflict(alias)
            if bool(row["enabled"]) == enabled:
                return _project_record(row)
            self._connection.execute(
                """
                UPDATE projects
                SET enabled = ?, revision = revision + 1, updated_at = ?
                WHERE alias = ? AND revision = ?
                """,
                (int(enabled), _now(), alias, expected_revision),
            )
        return self.get_project(alias)

    def project_delete_in_progress(self, alias: str) -> bool:
        with self._lock:
            return alias in self._project_delete_intents


    def require_project_not_deleting(self, alias: str) -> None:
        with self._lock:
            if alias in self._project_delete_intents:
                raise ProjectDeleting(f"Project {alias} 正在删除，请稍后刷新。")

    async def preview_project_delete(
        self,
        alias: str,
        *,
        limit: int = PROJECT_DELETE_LIMIT,
        extra_side_ids: tuple[str, ...] = (),
        deadline_seconds: float = 2.0,
    ) -> ProjectDeleteSnapshot:
        with self._lock:
            self.require_project_not_deleting(alias)
            creating = frozenset(self.worktrees._creating)

        def operation(connection: sqlite3.Connection) -> ProjectDeleteSnapshot:
            connection.execute("BEGIN")
            try:
                return self._project_delete_snapshot(
                    connection, alias, limit=limit, extra_side_ids=extra_side_ids,
                    creating_worktrees=creating,
                )
            finally:
                connection.rollback()

        snapshot = await self._submit_query(operation, deadline_seconds=deadline_seconds)
        with self._lock:
            self.require_project_not_deleting(alias)
            if any(item.id in self.worktrees._creating for item in snapshot.worktrees):
                raise WorktreeConflict("Project 仍有在途 worktree 创建，请完成后重试。")
        return snapshot

    def _project_delete_snapshot(
        self, connection: sqlite3.Connection, alias: str, *, limit: int,
        extra_side_ids: tuple[str, ...] = (), creating_worktrees: frozenset[str],
    ) -> ProjectDeleteSnapshot:
        if type(limit) is not int or not 1 <= limit <= PROJECT_DELETE_LIMIT:
            raise ValueError(
                f"Project deletion limit must be between 1 and {PROJECT_DELETE_LIMIT}"
            )
        limit_message = (
            f"Project {alias} 超过单次删除上限（{limit} Sessions / {limit} Side Topics）；"
            "请先分次清理会话。"
        )
        if not isinstance(extra_side_ids, tuple) or any(
            not isinstance(side_id, str) or not side_id for side_id in extra_side_ids
        ):
            raise ValueError("Extra Side IDs must be a tuple of exact IDs")
        if len(extra_side_ids) > limit:
            raise ProjectDeleteLimitExceeded(limit_message)
        project_row = connection.execute(
            _PROJECT_SELECT + " WHERE alias=? AND deleted=0", (alias,),
        ).fetchone()
        if project_row is None:
            raise ProjectNotFound(alias)
        project = _project_record(project_row)
        worktree_rows = connection.execute(
            "SELECT * FROM managed_worktrees WHERE project_alias=? AND project_generation=? "
            "ORDER BY worktree_id LIMIT ?", (alias, project.generation, limit + 1),
        ).fetchall()
        if len(worktree_rows) > limit:
            raise WorktreeConflict("关联 worktree 超过单次操作上限，请先分批处理。")
        worktrees = tuple(_worktree_record(row) for row in worktree_rows)
        if any(item.id in creating_worktrees for item in worktrees):
            raise WorktreeConflict("Project 仍有在途 worktree 创建，请完成后重试。")
        binding_rows = connection.execute(
            _BINDING_INVENTORY_SELECT
            + " WHERE b.project_alias = ? LIMIT ?",
            (alias, limit + 1),
        ).fetchall()
        if len(binding_rows) > limit:
            raise ProjectDeleteLimitExceeded(limit_message)
        side_rows = connection.execute(
            _SIDE_TOPIC_SELECT
            + " WHERE parent_binding_id IN "
            "(SELECT binding_id FROM bindings WHERE project_alias = ?) LIMIT ?",
            (alias, limit + 1),
        ).fetchall()
        if len(side_rows) > limit:
            raise ProjectDeleteLimitExceeded(limit_message)
        side_by_id = {row["side_id"]: _side_topic(row) for row in side_rows}
        for side_id in extra_side_ids:
            if side_id in side_by_id:
                continue
            row = connection.execute(
                _SIDE_INVENTORY_SELECT + " WHERE st.side_id = ?", (side_id,)
            ).fetchone()
            if row is None or row["parent_project_alias"] not in {None, alias}:
                raise ProjectInventoryConflict(
                    f"Project {alias} 的关联 Side 已改变，请刷新后重新确认。"
                )
            side_by_id[side_id] = _side_topic(row)
            if len(side_by_id) > limit:
                raise ProjectDeleteLimitExceeded(limit_message)
        bindings = tuple(
            sorted(
                (_binding_inventory(row) for row in binding_rows),
                key=lambda item: item.binding.id,
            )
        )
        sides = tuple(
            sorted(side_by_id.values(), key=lambda side: side.id)
        )
        plan_rows = connection.execute(
            "SELECT plan_id, revision FROM schedule_plans WHERE project_alias=? "
            "AND deleted=0 ORDER BY plan_id LIMIT ?", (alias, limit + 1),
        ).fetchall()
        run_rows = connection.execute(
            "SELECT * FROM schedule_runs WHERE project_alias=? "
            "AND (barrier != 'released' OR error_code='publishing_unknown') "
            "AND (barrier != 'released' OR target_kind='new_topic') "
            "ORDER BY run_id LIMIT ?", (alias, limit + 1),
        ).fetchall()
        if len(plan_rows) > limit or len(run_rows) > limit:
            raise ProjectDeleteLimitExceeded(
                f"Project {alias} 的计划或未决调度交接超过单次上限 {limit}。"
            )
        scheduled_plans = tuple((row["plan_id"], row["revision"]) for row in plan_rows)
        scheduled_runs = tuple(_run(row) for row in run_rows)
        identity = {
            "project_alias": alias,
            "project_generation": project.generation,
            "worktrees": [(item.id, item.revision, item.creation_state) for item in worktrees],
            "bindings": [
                [
                    item.binding.id, item.scope.scope_key, item.scope.app_id,
                    item.scope.chat_id, item.scope.kind.value, item.scope.topic_id,
                    item.binding.native_thread_id,
                ]
                for item in bindings
            ],
            "sides": [
                [
                    side.id, side.app_id, side.chat_id, side.topic_id,
                    side.root_message_id, side.parent_binding_id,
                ]
                for side in sides
            ],
            "scheduled_plans": scheduled_plans,
            "scheduled_runs": [
                [run.id, run.plan_id, run.plan_revision, run.app_id, run.chat_id,
                 run.project_alias, run.phase, run.root_message_id, run.topic_id,
                 run.origin_message_id, run.binding_id, run.initial_turn_id]
                for run in scheduled_runs
            ],
        }
        fingerprint = hashlib.sha256(
            json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        return ProjectDeleteSnapshot(
            project, bindings, sides, fingerprint, scheduled_plans, scheduled_runs,
            worktrees,
        )

    def begin_project_delete(
        self,
        *,
        alias: str,
        expected_revision: int,
        expected_inventory_fingerprint: str,
        limit: int = PROJECT_DELETE_LIMIT,
        extra_side_ids: tuple[str, ...] = (),
    ) -> ProjectDeleteSnapshot:
        with self._lock:
            with self._transaction():
                self.require_project_not_deleting(alias)
                snapshot = self._project_delete_snapshot(
                    self._connection, alias, limit=limit, extra_side_ids=extra_side_ids,
                    creating_worktrees=frozenset(self.worktrees._creating),
                )
                if snapshot.project.revision != expected_revision:
                    raise ProjectRevisionConflict(alias)
                if snapshot.fingerprint != expected_inventory_fingerprint:
                    raise ProjectInventoryConflict(
                        f"Project {alias} 的关联会话已改变，请刷新后重新确认。"
                    )
                self._connection.execute(
                    "UPDATE projects SET enabled = 0, revision = revision + 1, "
                    "updated_at = ? WHERE alias = ? AND revision = ? AND deleted = 0",
                    (_now(), alias, expected_revision),
                )
                self.schedules._tombstone(
                    "project_alias = ?", (alias,), self._wall_clock(),
                )
                reserved = ProjectDeleteSnapshot(
                    self.get_project(alias), snapshot.bindings, snapshot.sides,
                    snapshot.fingerprint, snapshot.scheduled_plans,
                    snapshot.scheduled_runs,
                    snapshot.worktrees,
                )
            self._project_delete_intents[alias] = reserved
            return reserved

    def release_project_delete(self, *, alias: str, expected_revision: int) -> None:
        with self._lock:
            intent = self._project_delete_intents.get(alias)
            if intent is None:
                return
            if intent.project.revision != expected_revision:
                raise ProjectRevisionConflict(alias)
            del self._project_delete_intents[alias]

    def finish_project_delete(
        self,
        *,
        alias: str,
        expected_revision: int,
        expected_inventory_fingerprint: str,
    ) -> None:
        with self._lock:
            with self._transaction():
                intent = self._project_delete_intents.get(alias)
                if intent is None:
                    raise ProjectInventoryConflict(f"Project {alias} 没有进行中的删除。")
                project = self.get_project(alias)
                if (
                    project.revision != expected_revision
                    or intent.project.revision != expected_revision
                ):
                    raise ProjectRevisionConflict(alias)
                if intent.fingerprint != expected_inventory_fingerprint:
                    raise ProjectInventoryConflict(alias)
                if self._connection.execute(
                    "SELECT 1 FROM bindings WHERE project_alias = ? LIMIT 1", (alias,)
                ).fetchone() is not None:
                    raise ProjectInventoryConflict(f"Project {alias} 仍有关联 Sessions。")
                if self._connection.execute(
                    "SELECT 1 FROM schedule_runs WHERE project_alias=? "
                    "AND (barrier != 'released' OR error_code='publishing_unknown') "
                    "LIMIT 1", (alias,),
                ).fetchone() is not None:
                    raise ProjectInventoryConflict(
                        f"Project {alias} 仍有未完成或未知的定时创建交接。"
                    )
                for item in intent.bindings:
                    if self._connection.execute(
                        "SELECT 1 FROM side_topics WHERE parent_binding_id = ? "
                        "AND state IN ('creating', 'open') LIMIT 1",
                        (item.binding.id,),
                    ).fetchone() is not None:
                        raise ProjectInventoryConflict(f"Project {alias} 仍有未关闭的 Side Topics。")
                for side in intent.sides:
                    if not self.get_side_topic(side.id).state.terminal:
                        raise ProjectInventoryConflict(
                            f"Project {alias} 仍有未关闭的 Side Topics。"
                        )
                self._connection.execute(
                    "UPDATE projects SET deleted = 1, enabled = 0, "
                    "revision = revision + 1, updated_at = ? WHERE alias = ?",
                    (_now(), alias),
                )
            del self._project_delete_intents[alias]

    def create_side_topic(
        self,
        *,
        app_id: str,
        chat_id: str,
        source_message_id: str,
        parent_binding_id: str,
        creator_id: str,
        requires_mention: bool,
    ) -> SideTopicRecord:
        values = (
            app_id,
            chat_id,
            source_message_id,
            parent_binding_id,
            creator_id,
        )
        if not all(isinstance(value, str) and value for value in values):
            raise ValueError("Side Topic identity fields must not be empty")
        if not isinstance(requires_mention, bool):
            raise ValueError("requires_mention must be boolean")
        existing = self.side_topic_for_source(
            app_id=app_id,
            source_message_id=source_message_id,
        )
        if existing is not None:
            _require_same_side_reservation(
                existing,
                chat_id=chat_id,
                parent_binding_id=parent_binding_id,
                creator_id=creator_id,
                requires_mention=requires_mention,
            )
            return existing
        side_id = self._id_factory()
        now = _now()
        try:
            with self._transaction():
                parent = self._connection.execute(
                    "SELECT project_alias FROM bindings WHERE binding_id = ?",
                    (parent_binding_id,),
                ).fetchone()
                if parent is not None:
                    self.require_project_not_deleting(parent["project_alias"])
                else:
                    for intent in self._project_delete_intents.values():
                        if any(
                            item.binding.id == parent_binding_id
                            for item in intent.bindings
                        ) or any(
                            side.parent_binding_id == parent_binding_id
                            for side in intent.sides
                        ):
                            raise ProjectDeleting(
                                f"Project {intent.project.alias} 正在删除，请稍后刷新。"
                            )
                self._connection.execute(
                    """
                    INSERT INTO side_topics(
                        side_id, app_id, chat_id, topic_id, root_message_id,
                        source_message_id, parent_binding_id, creator_id,
                        requires_mention, state, created_at, updated_at
                    ) VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?, 'creating', ?, ?)
                    """,
                    (
                        side_id,
                        app_id,
                        chat_id,
                        source_message_id,
                        parent_binding_id,
                        creator_id,
                        int(requires_mention),
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError as error:
            existing = self.side_topic_for_source(
                app_id=app_id,
                source_message_id=source_message_id,
            )
            if existing is not None:
                _require_same_side_reservation(
                    existing,
                    chat_id=chat_id,
                    parent_binding_id=parent_binding_id,
                    creator_id=creator_id,
                    requires_mention=requires_mention,
                )
                return existing
            raise SideTopicConflict("Side Topic identity is already reserved") from error
        return self.get_side_topic(side_id)

    def set_side_topic_root(
        self,
        side_id: str,
        root_message_id: str,
    ) -> SideTopicRecord:
        if not root_message_id:
            raise ValueError("root_message_id must not be empty")
        with self._transaction():
            row = self._connection.execute(
                "SELECT root_message_id, state FROM side_topics WHERE side_id = ?",
                (side_id,),
            ).fetchone()
            if row is None:
                raise SideTopicNotFound(side_id)
            if row["root_message_id"] == root_message_id:
                return self.get_side_topic(side_id)
            if row["root_message_id"] is not None or row["state"] != "creating":
                raise SideTopicConflict("Side Topic root is write-once while creating")
            try:
                self._connection.execute(
                    """
                    UPDATE side_topics
                    SET root_message_id = ?, updated_at = ?
                    WHERE side_id = ?
                    """,
                    (root_message_id, _now(), side_id),
                )
            except sqlite3.IntegrityError as error:
                raise SideTopicConflict("Side Topic root is already reserved") from error
        return self.get_side_topic(side_id)

    def open_side_topic(self, side_id: str, topic_id: str) -> SideTopicRecord:
        if not topic_id:
            raise ValueError("topic_id must not be empty")
        with self._transaction():
            row = self._connection.execute(
                """
                SELECT topic_id, root_message_id, state
                FROM side_topics WHERE side_id = ?
                """,
                (side_id,),
            ).fetchone()
            if row is None:
                raise SideTopicNotFound(side_id)
            if row["state"] == "open" and row["topic_id"] == topic_id:
                return self.get_side_topic(side_id)
            if (
                row["state"] != "creating"
                or row["root_message_id"] is None
                or row["topic_id"] not in {None, topic_id}
            ):
                raise SideTopicConflict("Side Topic cannot transition to open")
            try:
                self._connection.execute(
                    """
                    UPDATE side_topics
                    SET topic_id = ?, state = 'open', updated_at = ?
                    WHERE side_id = ?
                    """,
                    (topic_id, _now(), side_id),
                )
            except sqlite3.IntegrityError as error:
                raise SideTopicConflict("Side Topic is already reserved") from error
        return self.get_side_topic(side_id)

    def set_side_topic_topic(
        self,
        side_id: str,
        topic_id: str,
    ) -> SideTopicRecord:
        if not topic_id:
            raise ValueError("topic_id must not be empty")
        with self._transaction():
            row = self._connection.execute(
                """
                SELECT topic_id, root_message_id, state
                FROM side_topics WHERE side_id = ?
                """,
                (side_id,),
            ).fetchone()
            if row is None:
                raise SideTopicNotFound(side_id)
            if row["topic_id"] == topic_id:
                return self.get_side_topic(side_id)
            if (
                row["state"] != "creating"
                or row["root_message_id"] is None
                or row["topic_id"] is not None
            ):
                raise SideTopicConflict(
                    "Side Topic ID is write-once after its root is known"
                )
            try:
                self._connection.execute(
                    """
                    UPDATE side_topics
                    SET topic_id = ?, updated_at = ?
                    WHERE side_id = ?
                    """,
                    (topic_id, _now(), side_id),
                )
            except sqlite3.IntegrityError as error:
                raise SideTopicConflict("Side Topic ID is already reserved") from error
        return self.get_side_topic(side_id)

    def transition_side_topic(
        self,
        side_id: str,
        state: SideTopicState,
    ) -> SideTopicRecord:
        if not state.terminal:
            raise ValueError("Side Topic transition target must be terminal")
        with self._transaction():
            row = self._connection.execute(
                "SELECT state FROM side_topics WHERE side_id = ?",
                (side_id,),
            ).fetchone()
            if row is None:
                raise SideTopicNotFound(side_id)
            current = SideTopicState(row["state"])
            if current is state:
                return self.get_side_topic(side_id)
            if current.terminal:
                raise SideTopicConflict(
                    f"Side Topic is already terminal: {current.value}"
                )
            self._connection.execute(
                """
                UPDATE side_topics SET state = ?, updated_at = ?
                WHERE side_id = ?
                """,
                (state.value, _now(), side_id),
            )
        return self.get_side_topic(side_id)

    def touch_side_topic(self, side_id: str) -> SideTopicRecord:
        with self._transaction():
            cursor = self._connection.execute(
                """
                UPDATE side_topics SET updated_at = ?
                WHERE side_id = ? AND state = 'open'
                """,
                (_now(), side_id),
            )
            if cursor.rowcount != 1:
                row = self._connection.execute(
                    "SELECT 1 FROM side_topics WHERE side_id = ?",
                    (side_id,),
                ).fetchone()
                if row is None:
                    raise SideTopicNotFound(side_id)
                raise SideTopicConflict("Side Topic is not open")
        return self.get_side_topic(side_id)

    def get_side_topic(self, side_id: str) -> SideTopicRecord:
        with self._lock:
            row = self._connection.execute(
                _SIDE_TOPIC_SELECT + " WHERE side_id = ?",
                (side_id,),
            ).fetchone()
        if row is None:
            raise SideTopicNotFound(side_id)
        return _side_topic(row)

    def side_topic_for_source(
        self,
        *,
        app_id: str,
        source_message_id: str,
    ) -> SideTopicRecord | None:
        with self._lock:
            row = self._connection.execute(
                _SIDE_TOPIC_SELECT
                + " WHERE app_id = ? AND source_message_id = ?",
                (app_id, source_message_id),
            ).fetchone()
        return _side_topic(row) if row is not None else None

    def side_topic_for_message(
        self,
        *,
        app_id: str,
        chat_id: str,
        topic_id: str | None,
        root_message_id: str | None = None,
    ) -> SideTopicRecord | None:
        topic_record: SideTopicRecord | None = None
        root_record: SideTopicRecord | None = None
        with self._lock:
            if topic_id:
                row = self._connection.execute(
                    _SIDE_TOPIC_SELECT
                    + " WHERE app_id = ? AND chat_id = ? AND topic_id = ?",
                    (app_id, chat_id, topic_id),
                ).fetchone()
                if row is not None:
                    topic_record = _side_topic(row)
            if root_message_id:
                row = self._connection.execute(
                    _SIDE_TOPIC_SELECT
                    + " WHERE app_id = ? AND chat_id = ? AND root_message_id = ?",
                    (app_id, chat_id, root_message_id),
                ).fetchone()
                if row is not None:
                    root_record = _side_topic(row)

        if topic_record is not None:
            if root_message_id is None:
                return topic_record
            if root_record is None or root_record.id != topic_record.id:
                raise SideTopicConflict(
                    "Side topic and root message identities do not match"
                )
            return topic_record
        if root_record is not None:
            if topic_id is not None and root_record.topic_id is not None:
                raise SideTopicConflict(
                    "Side root message belongs to a different known topic"
                )
            return root_record
        return None

    async def query_bindings(
        self,
        *,
        query: BindingQuery = BindingQuery(),
        cursor: BindingCursor | None = None,
        limit: int = 25,
        deadline_seconds: float = 0.5,
    ) -> BindingPage:
        """Read one global Binding inventory page off the shared event loop."""

        page_limit = _validate_page_limit(limit, maximum=100)
        statement, parameters = _binding_inventory_statement(
            query=query,
            cursor=cursor,
            limit=page_limit + 1,
        )
        rows = await self._read_rows(
            statement,
            parameters,
            deadline_seconds=deadline_seconds,
        )
        has_more = len(rows) > page_limit
        selected = rows[:page_limit]
        items = tuple(_binding_inventory(row) for row in selected)
        next_cursor = None
        if has_more and selected:
            last = selected[-1]
            next_cursor = BindingCursor(last["created_at"], last["binding_id"])
        return BindingPage(items=items, next_cursor=next_cursor)

    async def query_bindings_by_native_thread_ids(
        self,
        *,
        thread_ids: tuple[str, ...],
        query: BindingQuery = BindingQuery(),
        deadline_seconds: float = 0.5,
    ) -> tuple[BindingInventoryRecord, ...]:
        """Join one native page to this instance's filtered Bindings off-loop."""

        if not isinstance(thread_ids, tuple) or len(thread_ids) > 100:
            raise ValueError("native Thread lookup requires at most 100 IDs")
        if any(not isinstance(thread_id, str) or not thread_id for thread_id in thread_ids):
            raise ValueError("native Thread IDs must be non-empty strings")
        if not thread_ids:
            return ()
        unique_ids = tuple(dict.fromkeys(thread_ids))
        # native_thread_id is unique, so this bound cannot truncate matching rows.
        statement, parameters = _binding_inventory_statement(
            query=query, cursor=None, limit=len(unique_ids), thread_ids=unique_ids,
        )

        def operation(connection: sqlite3.Connection) -> tuple[BindingInventoryRecord, ...]:
            rows = connection.execute(statement, parameters).fetchall()
            return tuple(_binding_inventory(row) for row in rows)

        return await self._submit_query(operation, deadline_seconds=deadline_seconds)

    async def query_binding_candidates(
        self,
        *,
        query: BindingQuery = BindingQuery(),
        deadline_seconds: float = 0.5,
        limit: int = 100_000,
    ) -> tuple[BindingInventoryRecord, ...]:
        """Read one bounded local inventory for an external metadata join.

        Filtering and the overflow check share one read snapshot. Never return
        an apparently complete, truncated inventory for global sorting.
        """

        candidate_limit = _validate_page_limit(limit, maximum=100_000)
        statement, parameters = _binding_inventory_statement(
            query=query, cursor=None, limit=candidate_limit + 1,
        )

        def operation(connection: sqlite3.Connection) -> tuple[BindingInventoryRecord, ...]:
            rows = connection.execute(statement, parameters).fetchall()
            if len(rows) > candidate_limit:
                raise BindingQueryLimitExceeded("Binding candidates exceed the bounded inventory limit")
            # Large candidate inventories are also decoded on the reader worker,
            # not on the shared application event loop.
            return tuple(_binding_inventory(row) for row in rows)

        return await self._submit_query(operation, deadline_seconds=deadline_seconds)

    async def query_side_topics(
        self,
        *,
        query: SideTopicQuery = SideTopicQuery(),
        cursor: SideTopicCursor | None = None,
        limit: int = 25,
        deadline_seconds: float = 0.5,
        extra_side_ids: tuple[str, ...] = (),
    ) -> SideTopicPage:
        """Read one global Side Topic inventory page off the event loop."""

        page_limit = _validate_page_limit(limit, maximum=100)
        statement, parameters = _side_inventory_statement(
            query=query,
            cursor=cursor,
            limit=page_limit + 1,
            extra_side_ids=extra_side_ids,
        )
        rows = await self._read_rows(
            statement,
            parameters,
            deadline_seconds=deadline_seconds,
        )
        has_more = len(rows) > page_limit
        selected = rows[:page_limit]
        items = tuple(_side_inventory(row) for row in selected)
        next_cursor = None
        if has_more and selected:
            last = selected[-1]
            next_cursor = SideTopicCursor(
                last["created_at"], last["side_id"],
                last["updated_at"] if query.sort_by == "updated_at" else None,
            )
        return SideTopicPage(items=items, next_cursor=next_cursor)

    async def query_project_aggregates(
        self,
        *,
        cursor: str | None = None,
        limit: int = 25,
        deadline_seconds: float = 0.5,
    ) -> ProjectAggregatePage:
        """Read Project rows with Channel-owned Binding aggregates."""

        page_limit = _validate_page_limit(limit)
        where = " WHERE p.deleted = 0"
        parameters: list[object] = []
        if cursor is not None:
            if not cursor:
                raise ValueError("Project cursor must not be empty")
            where += " AND p.alias > ?"
            parameters.append(cursor)
        parameters.append(page_limit + 1)
        rows = await self._read_rows(
            _PROJECT_AGGREGATE_SELECT
            + where
            + " GROUP BY p.alias ORDER BY p.alias LIMIT ?",
            parameters,
            deadline_seconds=deadline_seconds,
        )
        has_more = len(rows) > page_limit
        selected = rows[:page_limit]
        items = tuple(_project_aggregate(row) for row in selected)
        next_cursor = selected[-1]["alias"] if has_more and selected else None
        return ProjectAggregatePage(items=items, next_cursor=next_cursor)

    async def project_aliases_for_native_threads(
        self,
        thread_ids: Sequence[str],
        *,
        expected_projects: Sequence[ProjectAggregate] = (),
        deadline_seconds: float = 0.5,
    ) -> dict[str, str]:
        """Map a bounded native catalog snapshot back to Channel Projects."""

        unique = tuple(dict.fromkeys(thread_ids))
        if len(unique) > 100_000:
            raise ValueError("native Thread lookup exceeds the bounded catalog limit")
        if any(not isinstance(thread_id, str) or not thread_id for thread_id in unique):
            raise ValueError("native Thread IDs must be non-empty strings")
        if not unique:
            return {}

        def operation(connection: sqlite3.Connection) -> dict[str, str]:
            connection.execute("BEGIN")
            try:
                # Counts and native-ID membership must describe the same local
                # snapshot, including across lookup chunks and concurrent writes.
                for expected in expected_projects:
                    row = connection.execute(
                        _PROJECT_AGGREGATE_SELECT
                        + " WHERE p.deleted = 0 AND p.alias = ? GROUP BY p.alias",
                        (expected.project.alias,),
                    ).fetchone()
                    if row is None or _project_aggregate(row) != expected:
                        raise ValueError("Project inventory changed during native lookup")
                result: dict[str, str] = {}
                for offset in range(0, len(unique), 500):
                    chunk = unique[offset : offset + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = connection.execute(
                        "SELECT native_thread_id, project_alias FROM bindings "
                        f"WHERE native_thread_id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    result.update(
                        (row["native_thread_id"], row["project_alias"]) for row in rows
                    )
                return result
            finally:
                connection.rollback()

        return await self._submit_query(
            operation,
            deadline_seconds=deadline_seconds,
        )

    async def _read_rows(
        self,
        statement: str,
        parameters: Sequence[object] = (),
        *,
        deadline_seconds: float,
    ) -> list[sqlite3.Row]:
        def operation(connection: sqlite3.Connection) -> list[sqlite3.Row]:
            return connection.execute(statement, tuple(parameters)).fetchall()

        result = await self._submit_query(
            operation,
            deadline_seconds=deadline_seconds,
        )
        return result

    async def _submit_query(
        self,
        operation: Callable[[sqlite3.Connection], "_QueryResult"],
        *,
        deadline_seconds: float,
    ) -> "_QueryResult":
        if not math.isfinite(deadline_seconds) or deadline_seconds <= 0:
            raise ValueError("query deadline must be positive and finite")
        deadline = time.monotonic() + deadline_seconds
        with self._query_state_lock:
            if self._query_closing:
                raise BindingQueryClosed("Binding Store query reader is closed")
            if len(self._query_futures) >= _ADMIN_QUERY_CAPACITY:
                raise BindingQueryBusy("Admin query capacity is full")
            future = self._query_executor.submit(
                self._execute_query,
                operation,
                deadline,
            )
            self._query_futures.add(future)
        future.add_done_callback(self._query_finished)
        wrapped = asyncio.wrap_future(future)
        wrapped.add_done_callback(_consume_query_exception)
        # wait() never cancels the worker future. Keep counting queued work even
        # after its caller leaves: cancelling it would leave executor queue items
        # behind while returning capacity early, allowing an unbounded backlog.
        remaining = deadline - time.monotonic()
        if remaining > 0:
            done, _ = await asyncio.wait((wrapped,), timeout=remaining)
            if done:
                return wrapped.result()
        if future.done():
            return future.result()
        raise BindingQueryTimeout("Binding Store query exceeded its deadline")

    def _execute_query(
        self,
        operation: Callable[[sqlite3.Connection], "_QueryResult"],
        deadline: float,
    ) -> "_QueryResult":
        expired = False

        def progress() -> int:
            nonlocal expired
            expired = time.monotonic() >= deadline
            return int(expired)

        connection = self._query_connection or self._connection
        lock = self._lock if self._query_connection is None else nullcontext()
        with lock:
            if time.monotonic() >= deadline:
                raise BindingQueryTimeout("Binding Store query exceeded its deadline")
            connection.set_progress_handler(progress, 100)
            try:
                result = operation(connection)
                # Short statements may not reach the progress callback interval.
                if time.monotonic() >= deadline:
                    raise BindingQueryTimeout("Binding Store query exceeded its deadline")
                return result
            except sqlite3.OperationalError as error:
                message = str(error).lower()
                if expired or "interrupted" in message:
                    raise BindingQueryTimeout(
                        "Binding Store query exceeded its deadline"
                    ) from error
                if "locked" in message or "busy" in message:
                    raise BindingQueryBusy("Binding Store query reader is busy") from error
                raise
            finally:
                connection.set_progress_handler(None, 0)

    def _query_finished(
        self,
        future: concurrent.futures.Future[object],
    ) -> None:
        with self._query_state_lock:
            self._query_futures.discard(future)

    async def drain_queries(self) -> None:
        """Wait for every already-submitted Admin read, including cancelled callers."""

        while True:
            with self._query_state_lock:
                futures = tuple(self._query_futures)
            if not futures:
                return
            wrapped = [asyncio.wrap_future(future) for future in futures]
            for waiter in wrapped:
                waiter.add_done_callback(_consume_query_exception)
            await asyncio.wait(wrapped)

    async def aclose(self) -> None:
        """Close query admission, drain it, then close both owned connections."""

        with self._query_state_lock:
            if self._closed:
                return
            self._query_closing = True
        await self.drain_queries()
        if self._query_connection is not None:
            await asyncio.wrap_future(
                self._query_executor.submit(self._query_connection.close)
            )
            self._query_connection = None
        await asyncio.to_thread(
            self._query_executor.shutdown,
            wait=True,
            cancel_futures=False,
        )
        with self._lock:
            self._connection.close()
        with self._query_state_lock:
            self._closed = True

    def seen(self, key: str) -> bool:
        now = self._wall_clock()
        with self._lock:
            row = self._connection.execute(
                "SELECT expires_at FROM dedup_keys WHERE dedup_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return False
            if row["expires_at"] <= now:
                self._connection.execute(
                    "DELETE FROM dedup_keys WHERE dedup_key = ?",
                    (key,),
                )
                return False
            return True

    def mark(self, key: str, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        now = self._wall_clock()
        with self._transaction():
            self._connection.execute(
                "DELETE FROM dedup_keys WHERE rowid IN ("
                "SELECT rowid FROM dedup_keys WHERE expires_at <= ? "
                "ORDER BY expires_at LIMIT ?)", (now, _DEDUP_EXPIRY_BATCH),
            )
            self._connection.execute(
                """
                INSERT INTO dedup_keys(dedup_key, expires_at) VALUES (?, ?)
                ON CONFLICT(dedup_key) DO UPDATE SET expires_at = excluded.expires_at
                WHERE dedup_keys.expires_at != excluded.expires_at
                """,
                (key, now + ttl_seconds),
            )

    def close(self) -> None:
        """Synchronous compatibility close; async services should await ``aclose``."""

        with self._query_state_lock:
            if self._closed:
                return
            self._query_closing = True
            futures = tuple(self._query_futures)
        try:
            for future in futures:
                try:
                    future.result()
                except Exception:
                    pass
        finally:
            if self._query_connection is not None:
                self._query_executor.submit(self._query_connection.close).result()
                self._query_connection = None
            self._query_executor.shutdown(wait=True, cancel_futures=False)
            with self._lock:
                self._connection.close()
            with self._query_state_lock:
                self._closed = True

    def _transaction(self):
        return _Transaction(self._connection, self._lock)


class _Transaction:
    def __init__(self, connection: sqlite3.Connection, lock: threading.RLock) -> None:
        self._connection = connection
        self._lock = lock

    def __enter__(self) -> None:
        self._lock.acquire()
        try:
            self._connection.execute("BEGIN IMMEDIATE")
        except BaseException:
            self._lock.release()
            raise

    def __exit__(self, exc_type, _exc, _tb) -> None:
        try:
            try:
                if exc_type is None:
                    self._connection.execute("COMMIT")
            finally:
                # A failed COMMIT can leave the transaction open, while a
                # statement in the body can already have rolled it back.
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
        finally:
            self._lock.release()


_QueryResult = TypeVar("_QueryResult")


def _consume_query_exception(future: asyncio.Future[object]) -> None:
    # A timed-out/cancelled caller may no longer be awaiting this result.
    if not future.cancelled():
        future.exception()


_COMPATIBLE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS bindings_working_cwd ON bindings(working_cwd, binding_id)",
    """
    CREATE INDEX IF NOT EXISTS bindings_global_created
    ON bindings(created_at DESC, binding_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS bindings_project_created
    ON bindings(project_alias, created_at DESC, binding_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS bindings_scope_created
    ON bindings(scope_key, created_at DESC, binding_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS scopes_kind_chat_topic
    ON scopes(kind, chat_id, topic_id, scope_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS scopes_chat_topic_kind
    ON scopes(chat_id, topic_id, kind, scope_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS side_topics_global_created
    ON side_topics(created_at DESC, side_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS side_topics_state_created
    ON side_topics(state, created_at DESC, side_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS side_topics_global_updated
    ON side_topics(updated_at DESC, side_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS side_topics_state_updated
    ON side_topics(state, updated_at DESC, side_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS side_topics_chat_topic_created
    ON side_topics(chat_id, topic_id, created_at DESC, side_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS side_topics_parent_created
    ON side_topics(parent_binding_id, created_at DESC, side_id DESC)
    """,
)


_BINDING_SELECT = """
    SELECT
        b.binding_id,
        b.scope_key,
        b.project_alias,
        b.native_thread_id,
        b.working_cwd,
        b.worktree_id,
        b.model_id,
        b.effort_id,
        b.service_tier_id,
        b.settings_revision,
        b.message_context_mode,
        b.context_anchor_message_id,
        b.context_anchor_create_time_ms,
        b.context_revision,
        b.task_reactions_enabled,
        b.progress_card_enabled,
        b.completion_mention_enabled, b.process_enabled, b.progress_card_settings_json,
        b.feedback_revision,
        b.creator_id,
        b.created_at,
        b.activated_at,
        b.ever_activated,
        CASE WHEN s.active_binding_id = b.binding_id THEN 1 ELSE 0 END AS active
    FROM bindings b
    JOIN scopes s ON s.scope_key = b.scope_key
"""


_SCOPE_SELECT = """
    SELECT
        scope_key, app_id, chat_id, kind, topic_id,
        active_binding_id, updated_at
    FROM scopes
"""


_PROJECT_SELECT = """
    SELECT alias, cwd, enabled, revision, created_at, updated_at, deleted, generation
    FROM projects
"""


_BINDING_INVENTORY_SELECT = """
    SELECT
        b.binding_id,
        b.scope_key,
        b.project_alias,
        b.native_thread_id,
        b.working_cwd,
        b.worktree_id,
        b.model_id,
        b.effort_id,
        b.service_tier_id,
        b.settings_revision,
        b.message_context_mode,
        b.context_anchor_message_id,
        b.context_anchor_create_time_ms,
        b.context_revision,
        b.task_reactions_enabled,
        b.progress_card_enabled,
        b.completion_mention_enabled, b.process_enabled, b.progress_card_settings_json,
        b.feedback_revision,
        b.creator_id,
        b.created_at,
        b.activated_at,
        b.ever_activated,
        CASE WHEN s.active_binding_id = b.binding_id THEN 1 ELSE 0 END AS active,
        s.scope_key AS scope_scope_key,
        s.app_id AS scope_app_id,
        s.chat_id AS scope_chat_id,
        s.kind AS scope_kind,
        s.topic_id AS scope_topic_id,
        s.active_binding_id AS scope_active_binding_id,
        s.updated_at AS scope_updated_at
    FROM bindings b
    JOIN scopes s ON s.scope_key = b.scope_key
"""


_SIDE_INVENTORY_SELECT = """
    SELECT
        st.side_id, st.app_id, st.chat_id, st.topic_id, st.root_message_id,
        st.source_message_id, st.parent_binding_id, st.creator_id,
        st.requires_mention, st.state, st.created_at, st.updated_at,
        b.project_alias AS parent_project_alias
    FROM side_topics st
    LEFT JOIN bindings b ON b.binding_id = st.parent_binding_id
"""


_PROJECT_AGGREGATE_SELECT = """
    SELECT
        p.alias, p.cwd, p.enabled, p.revision, p.created_at, p.updated_at, p.deleted, p.generation,
        COUNT(b.binding_id) AS binding_count,
        COALESCE(SUM(CASE WHEN b.binding_id IS NOT NULL
                         AND b.native_thread_id IS NULL THEN 1 ELSE 0 END), 0)
            AS lazy_binding_count,
        COALESCE(SUM(CASE WHEN b.native_thread_id IS NOT NULL THEN 1 ELSE 0 END), 0)
            AS materialized_binding_count,
        MAX(CASE WHEN b.ever_activated = 1 THEN b.activated_at END)
            AS last_activated_at
    FROM projects p
    LEFT JOIN bindings b ON b.project_alias = p.alias
"""


_SIDE_TOPIC_SELECT = """
    SELECT
        side_id, app_id, chat_id, topic_id, root_message_id,
        source_message_id, parent_binding_id, creator_id,
        requires_mention, state, created_at, updated_at
    FROM side_topics
"""


def _binding(row: sqlite3.Row) -> ThreadBinding:
    settings_values = (
        row["model_id"],
        row["effort_id"],
        row["service_tier_id"],
    )
    if all(value is None for value in settings_values):
        settings = None
    elif all(isinstance(value, str) and value for value in settings_values):
        settings = BindingTurnSettings(*settings_values)
    else:
        raise RuntimeError("Binding contains partial Turn settings")
    settings_revision = row["settings_revision"]
    if not isinstance(settings_revision, int) or settings_revision < 1:
        raise RuntimeError("Binding contains an invalid settings revision")
    message_context_mode = _mention_context_mode(row["message_context_mode"])
    context_anchor = _message_context_anchor(
        row["context_anchor_message_id"],
        row["context_anchor_create_time_ms"],
    )
    if (
        message_context_mode is MentionContextMode.CURRENT_ONLY
        and context_anchor is not None
    ) or (
        message_context_mode is MentionContextMode.CATCH_UP
        and context_anchor is None
    ):
        raise RuntimeError("Binding contains inconsistent mention context")
    context_revision = row["context_revision"]
    if not isinstance(context_revision, int) or context_revision < 1:
        raise RuntimeError("Binding contains an invalid context revision")
    # Schema v7 retains the historical task_reactions_enabled storage name;
    # ADR 0051 narrows that value to the optional THINKING reaction pulse.
    feedback_values = (
        row["task_reactions_enabled"],
        row["progress_card_enabled"],
        row["completion_mention_enabled"],
        row["process_enabled"],
    )
    if not all(
        isinstance(value, int) and value in {0, 1}
        for value in feedback_values
    ):
        raise RuntimeError("Binding contains invalid task feedback")
    task_feedback = BindingTaskFeedback(
        reaction_pulse_enabled=bool(feedback_values[0]),
        progress_card_enabled=bool(feedback_values[1]),
        completion_mention_enabled=bool(feedback_values[2]),
        process_enabled=bool(feedback_values[3]),
        progress_card_settings=_progress_card_settings(row["progress_card_settings_json"]),
    )
    feedback_revision = row["feedback_revision"]
    if not isinstance(feedback_revision, int) or feedback_revision < 1:
        raise RuntimeError("Binding contains an invalid feedback revision")
    ever_activated = row["ever_activated"]
    if not isinstance(ever_activated, int) or ever_activated not in {0, 1}:
        raise RuntimeError("Binding contains an invalid activation flag")
    return ThreadBinding(
        id=row["binding_id"],
        scope_key=row["scope_key"],
        project_alias=row["project_alias"],
        native_thread_id=row["native_thread_id"],
        turn_settings=settings,
        settings_revision=settings_revision,
        creator_id=row["creator_id"],
        active=bool(row["active"]),
        created_at=row["created_at"],
        activated_at=(row["activated_at"] if ever_activated else None),
        message_context_mode=message_context_mode,
        context_anchor=context_anchor,
        context_revision=context_revision,
        task_feedback=task_feedback,
        feedback_revision=feedback_revision,
        working_cwd=row["working_cwd"],
        worktree_id=row["worktree_id"],
    )


def _scope_record(row: sqlite3.Row, *, prefix: str = "") -> ScopeRecord:
    return ScopeRecord(
        scope_key=row[prefix + "scope_key"],
        app_id=row[prefix + "app_id"],
        chat_id=row[prefix + "chat_id"],
        kind=ScopeKind(row[prefix + "kind"]),
        topic_id=row[prefix + "topic_id"],
        active_binding_id=row[prefix + "active_binding_id"],
        updated_at=row[prefix + "updated_at"],
    )


def _binding_inventory(row: sqlite3.Row) -> BindingInventoryRecord:
    return BindingInventoryRecord(
        binding=_binding(row),
        scope=_scope_record(row, prefix="scope_"),
    )


def _settings_values(
    settings: BindingTurnSettings | None,
) -> tuple[str | None, str | None, str | None]:
    if settings is None:
        return (None, None, None)
    return (settings.model_id, settings.effort_id, settings.service_tier_id)


def _feedback_values(
    feedback: BindingTaskFeedback,
) -> tuple[int, int, int, int, str]:
    if not isinstance(feedback, BindingTaskFeedback):
        raise ValueError("task feedback must be a BindingTaskFeedback")
    return (
        int(feedback.reaction_pulse_enabled),
        int(feedback.progress_card_enabled),
        int(feedback.completion_mention_enabled),
        int(feedback.process_enabled),
        json.dumps(
            feedback.progress_card_settings.to_dict() if feedback.progress_card_settings is not None else None,
            separators=(",", ":"),
        ),
    )


def _progress_card_settings(raw: str) -> ProgressCardSettings | None:
    try:
        value = json.loads(raw)
        return ProgressCardSettings.from_dict(value) if value is not None else None
    except (TypeError, ValueError) as error:
        raise RuntimeError("Binding contains invalid progress card settings") from error


def _mention_context_mode(value: object) -> MentionContextMode:
    try:
        return MentionContextMode(value)
    except (TypeError, ValueError) as error:
        raise RuntimeError(
            "Binding contains an invalid mention context mode"
        ) from error


def _message_context_anchor(
    message_id: object,
    create_time_ms: object,
) -> MessageContextAnchor | None:
    if message_id is None and create_time_ms is None:
        return None
    try:
        return MessageContextAnchor(
            message_id=message_id,
            create_time_ms=create_time_ms,
        )
    except (TypeError, ValueError) as error:
        raise RuntimeError("Binding contains an invalid context anchor") from error


def _context_values(
    anchor: MessageContextAnchor | None,
) -> tuple[str | None, int | None]:
    if anchor is None:
        return (None, None)
    if not isinstance(anchor, MessageContextAnchor):
        raise ValueError("context anchor must be a MessageContextAnchor")
    return (anchor.message_id, anchor.create_time_ms)


def _validate_context_state(
    *,
    scope_kind: ScopeKind,
    mode: MentionContextMode,
    anchor: MessageContextAnchor | None,
) -> None:
    if not isinstance(mode, MentionContextMode):
        raise ValueError("message context mode must be a MentionContextMode")
    _context_values(anchor)
    if mode is MentionContextMode.CURRENT_ONLY:
        if anchor is not None:
            raise ValueError("current-only context must not have an anchor")
        return
    if scope_kind is ScopeKind.DIRECT:
        raise ValueError("direct Binding cannot use catch-up context")
    if anchor is None:
        raise ValueError("catch-up context requires an exact message anchor")


def _project_record(row: sqlite3.Row) -> ProjectRecord:
    return ProjectRecord(
        alias=row["alias"],
        cwd=row["cwd"],
        enabled=bool(row["enabled"]),
        revision=row["revision"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted=bool(row["deleted"]),
        generation=row["generation"],
    )


def _project_aggregate(row: sqlite3.Row) -> ProjectAggregate:
    return ProjectAggregate(
        project=_project_record(row),
        binding_count=row["binding_count"],
        lazy_binding_count=row["lazy_binding_count"],
        materialized_binding_count=row["materialized_binding_count"],
        last_activated_at=row["last_activated_at"],
    )


def _side_topic(row: sqlite3.Row) -> SideTopicRecord:
    return SideTopicRecord(
        id=row["side_id"],
        app_id=row["app_id"],
        chat_id=row["chat_id"],
        topic_id=row["topic_id"],
        root_message_id=row["root_message_id"],
        source_message_id=row["source_message_id"],
        parent_binding_id=row["parent_binding_id"],
        creator_id=row["creator_id"],
        requires_mention=bool(row["requires_mention"]),
        state=SideTopicState(row["state"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _side_inventory(row: sqlite3.Row) -> SideTopicInventoryRecord:
    return SideTopicInventoryRecord(
        side_topic=_side_topic(row),
        project_alias=row["parent_project_alias"],
    )


def _binding_inventory_statement(
    *,
    query: BindingQuery,
    cursor: BindingCursor | None,
    limit: int,
    thread_ids: tuple[str, ...] | None = None,
) -> tuple[str, list[object]]:
    if query.sort_direction not in ("asc", "desc"):
        raise ValueError("Binding sort direction is invalid")
    direction = query.sort_direction.upper()
    comparison = ">" if query.sort_direction == "asc" else "<"
    clauses: list[str] = []
    parameters: list[object] = []
    source = ""
    if thread_ids is not None:
        # Resolve the bounded native batch before applying local filters. A
        # flat WHERE lets SQLite prefer a Scope/Project index and scan its
        # entire inventory for every native page. The inner LIMIT prevents
        # flattening; native_thread_id is unique, so no requested row is lost.
        source = (
            "WITH bindings AS (SELECT * FROM main.bindings b "
            "WHERE b.native_thread_id IN (" + ",".join("?" for _ in thread_ids)
            + ") LIMIT ?) "
        )
        parameters.extend(thread_ids)
        parameters.append(len(thread_ids))
    if query.app_id is not None:
        _require_query_value("App ID", query.app_id)
        clauses.append("s.app_id = ?")
        parameters.append(query.app_id)
    if query.search is not None:
        _require_query_value("Binding search", query.search)
        fields = ("b.binding_id", "b.project_alias", "s.chat_id", "s.topic_id")
        clauses.append("(" + " OR ".join(f"instr(lower({field}), lower(?)) > 0" for field in fields) + ")")
        parameters.extend(query.search for _ in fields)
    if query.project_alias is not None:
        _require_query_value("Project alias", query.project_alias)
        clauses.append("b.project_alias = ?")
        parameters.append(query.project_alias)
    if query.scope_kind is not None:
        if not isinstance(query.scope_kind, ScopeKind):
            raise ValueError("Scope kind is invalid")
        clauses.append("s.kind = ?")
        parameters.append(query.scope_kind.value)
    if query.project_aliases is not None:
        if not query.project_aliases:
            raise ValueError("Project alias filter must not be empty")
        for alias in query.project_aliases:
            _require_query_value("Project alias", alias)
        clauses.append(
            "b.project_alias IN (" + ",".join("?" for _ in query.project_aliases) + ")"
        )
        parameters.extend(query.project_aliases)
    if query.scope_kinds is not None:
        if not query.scope_kinds or any(
            not isinstance(kind, ScopeKind) for kind in query.scope_kinds
        ):
            raise ValueError("Scope kinds filter is invalid")
        clauses.append(
            "s.kind IN (" + ",".join("?" for _ in query.scope_kinds) + ")"
        )
        parameters.extend(kind.value for kind in query.scope_kinds)
    if query.chat_id is not None:
        _require_query_value("chat ID", query.chat_id)
        clauses.append("s.chat_id = ?")
        parameters.append(query.chat_id)
    if query.topic_id is not None:
        _require_query_value("topic ID", query.topic_id)
        clauses.append("s.topic_id = ?")
        parameters.append(query.topic_id)
    if query.identity is not None:
        _require_query_value("Binding identity", query.identity)
        clauses.append("(b.binding_id = ? OR b.native_thread_id = ?)")
        parameters.extend((query.identity, query.identity))
    if query.materialized is not None:
        if not isinstance(query.materialized, bool):
            raise ValueError("materialized filter must be boolean")
        clauses.append(
            "b.native_thread_id IS NOT NULL"
            if query.materialized
            else "b.native_thread_id IS NULL"
        )
    if query.current is not None:
        if not isinstance(query.current, bool):
            raise ValueError("current filter must be boolean")
        clauses.append(
            "s.active_binding_id = b.binding_id"
            if query.current
            else "(s.active_binding_id IS NULL OR s.active_binding_id != b.binding_id)"
        )
    if query.created_from is not None:
        _require_query_value("created-from time", query.created_from)
        clauses.append("b.created_at >= ?")
        parameters.append(query.created_from)
    if query.created_before is not None:
        _require_query_value("created-before time", query.created_before)
        clauses.append("b.created_at < ?")
        parameters.append(query.created_before)
    if cursor is not None:
        clauses.append(
            f"(b.created_at, b.binding_id) {comparison} (?, ?)"
        )
        parameters.extend((cursor.created_at, cursor.binding_id))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    parameters.append(limit)
    return (
        source + _BINDING_INVENTORY_SELECT
        + where
        + f" ORDER BY b.created_at {direction}, b.binding_id {direction} LIMIT ?",
        parameters,
    )


def _side_inventory_statement(
    *,
    query: SideTopicQuery,
    cursor: SideTopicCursor | None,
    limit: int,
    extra_side_ids: tuple[str, ...] = (),
) -> tuple[str, list[object]]:
    if query.sort_by not in ("created_at", "updated_at"):
        raise ValueError("Side Topic sort field is invalid")
    if query.sort_direction not in ("asc", "desc"):
        raise ValueError("Side Topic sort direction is invalid")
    direction = query.sort_direction.upper()
    comparison = ">" if query.sort_direction == "asc" else "<"
    sort_column = "st." + query.sort_by
    clauses: list[str] = []
    parameters: list[object] = []
    for label, column, value in (
        ("parent Binding ID", "st.parent_binding_id", query.parent_binding_id),
        ("app ID", "st.app_id", query.app_id),
        ("chat ID", "st.chat_id", query.chat_id),
        ("topic ID", "st.topic_id", query.topic_id),
        ("root message ID", "st.root_message_id", query.root_message_id),
    ):
        if value is not None:
            _require_query_value(label, value)
            clauses.append(column + " = ?")
            parameters.append(value)
    projects = query.project_aliases
    if query.project_alias is not None:
        projects = (query.project_alias,)
    if projects is not None:
        if not isinstance(projects, tuple) or not projects:
            raise ValueError("Side Project aliases must be a non-empty tuple")
        for alias in projects:
            _require_query_value("Project alias", alias)
        selected = tuple(sorted(set(projects)))
        project_clause = "b.project_alias IN (" + ",".join("?" for _ in selected) + ")"
        parameters.extend(selected)
        if extra_side_ids:
            project_clause += " OR st.side_id IN (" + ",".join("?" for _ in extra_side_ids) + ")"
            parameters.extend(extra_side_ids)
        clauses.append("(" + project_clause + ")")
    states = (query.state,) if query.state is not None else query.states
    if states is not None:
        if not isinstance(states, tuple) or not states or any(
            not isinstance(state, SideTopicState) for state in states
        ):
            raise ValueError("Side Topic state is invalid")
        selected_states = tuple(sorted({state.value for state in states}))
        clauses.append("st.state IN (" + ",".join("?" for _ in selected_states) + ")")
        parameters.extend(selected_states)
    if query.created_from is not None:
        _require_query_value("created-from time", query.created_from)
        clauses.append("st.created_at >= ?")
        parameters.append(query.created_from)
    if query.created_before is not None:
        _require_query_value("created-before time", query.created_before)
        clauses.append("st.created_at < ?")
        parameters.append(query.created_before)
    if cursor is not None:
        cursor_time = cursor.updated_at if query.sort_by == "updated_at" else cursor.created_at
        _require_query_value("Side Topic cursor time", cursor_time)
        clauses.append(
            f"({sort_column}, st.side_id) {comparison} (?, ?)"
        )
        parameters.extend((cursor_time, cursor.side_id))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    parameters.append(limit)
    return (
        _SIDE_INVENTORY_SELECT
        + where
        + f" ORDER BY {sort_column} {direction}, st.side_id {direction} LIMIT ?",
        parameters,
    )


def _validate_page_limit(limit: int, *, maximum: int = 50) -> int:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= maximum
    ):
        raise ValueError(f"page size must be between 1 and {maximum}")
    return limit


def _require_query_value(label: str, value: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must not be empty")


def _require_exact_scope(row: sqlite3.Row, scope: FeishuScope) -> None:
    actual = (
        row["scope_key"],
        row["app_id"],
        row["chat_id"],
        row["kind"],
        row["topic_id"],
    )
    expected = (
        scope.key,
        scope.app_id,
        scope.chat_id,
        scope.kind.value,
        scope.topic_id,
    )
    if actual != expected:
        raise ScopeConflict("Scope key is already bound to different identity")


def _require_same_side_reservation(
    record: SideTopicRecord,
    *,
    chat_id: str,
    parent_binding_id: str,
    creator_id: str,
    requires_mention: bool,
) -> None:
    if (
        record.chat_id != chat_id
        or record.parent_binding_id != parent_binding_id
        or record.creator_id != creator_id
        or record.requires_mention is not requires_mention
    ):
        raise SideTopicConflict(
            "Side source message is already reserved with different identity"
        )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")
