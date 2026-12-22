"""Scheduled metadata using the BindingStore's writer, lock and transactions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..binding_records import ProjectConflict, ProjectDisabled, ProjectNotFound
from ..worktrees.models import WorktreeConflict, WorktreeNotFound
from ..session_settings import SessionSettings
from ..worktrees.policy import WorkspacePolicy

from .models import (
    Claim, MutationResult, Plan, Run, ScheduleBlockedUnknown, ScheduleConflict, ScheduleError,
    ScheduleNotFound, ScheduleRequestConflict, ScheduleRevisionConflict,
    ScheduleRule, ScheduleRunInProgress, has_trigger_opportunity,
)

if TYPE_CHECKING:
    from ..bindings import BindingStore


MAX_INSTRUCTIONS_JSON_BYTES = 48 * 1024
# Each indexed sweep reclaims only the oldest expired request receipts.
_REQUEST_EXPIRY_BATCH = 16


_RUN_TABLE = """CREATE TABLE schedule_runs (
        run_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES schedule_plans(plan_id),
        plan_revision INTEGER NOT NULL, due_at REAL NOT NULL,
        project_alias TEXT NOT NULL, app_id TEXT NOT NULL, chat_id TEXT NOT NULL,
        phase TEXT NOT NULL CHECK(phase IN ('claimed','publishing_topic','binding_ready','starting_turn','handed_off','released')),
        barrier TEXT NOT NULL CHECK(barrier IN ('held','unknown','released')),
        root_uuid TEXT NOT NULL UNIQUE, seed_uuid TEXT NOT NULL UNIQUE,
        root_message_id TEXT, topic_id TEXT, origin_message_id TEXT,
        binding_id TEXT, initial_turn_id TEXT, error_code TEXT, delivery_state TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL,
        missed_from REAL, missed_count INTEGER NOT NULL DEFAULT 0,
        binding_removed INTEGER NOT NULL DEFAULT 0 CHECK(binding_removed IN (0,1)),
        trigger_source TEXT NOT NULL DEFAULT 'scheduled' CHECK(trigger_source IN ('scheduled','manual')),
        target_kind TEXT NOT NULL DEFAULT 'new_topic' CHECK(target_kind IN ('new_topic','binding')),
        disposition TEXT CHECK(disposition IN ('started','steered')),
        worktree_id TEXT CHECK(worktree_id IS NULL OR (target_kind = 'new_topic' AND length(worktree_id) > 0)),
        self_reported_outcome TEXT CHECK (
            self_reported_outcome IS NULL OR (
                typeof(self_reported_outcome) = 'text'
                AND self_reported_outcome IN ('succeeded', 'failed')
                AND target_kind = 'new_topic'
                AND binding_id IS NOT NULL AND length(binding_id) > 0)),
        CHECK(target_kind = 'new_topic' OR binding_id IS NOT NULL),
        CHECK(disposition IS NULL OR (target_kind = 'binding' AND initial_turn_id IS NOT NULL AND barrier = 'released'))
    )"""
_RUN_INDEXES = (
    "CREATE UNIQUE INDEX schedule_runs_due ON schedule_runs(plan_id, due_at) WHERE trigger_source = 'scheduled'",
    "CREATE INDEX schedule_runs_plan ON schedule_runs(plan_id, due_at DESC, run_id DESC)",
    "CREATE UNIQUE INDEX schedule_runs_binding ON schedule_runs(binding_id) WHERE binding_id IS NOT NULL AND target_kind = 'new_topic'",
    "CREATE UNIQUE INDEX schedule_runs_root ON schedule_runs(app_id, chat_id, root_message_id) WHERE root_message_id IS NOT NULL AND target_kind = 'new_topic'",
    "CREATE UNIQUE INDEX schedule_runs_topic ON schedule_runs(app_id, chat_id, topic_id) WHERE topic_id IS NOT NULL AND target_kind = 'new_topic'",
    "CREATE INDEX schedule_runs_binding_target ON schedule_runs(binding_id) WHERE target_kind = 'binding'",
    "CREATE INDEX schedule_runs_project_pending ON schedule_runs(project_alias, run_id) WHERE barrier != 'released' OR error_code = 'publishing_unknown'",
    "CREATE UNIQUE INDEX schedule_runs_barrier ON schedule_runs(plan_id) WHERE barrier != 'released'",
)
SCHEMA = (
    """CREATE TABLE schedule_plans (
        plan_id TEXT PRIMARY KEY, revision INTEGER NOT NULL CHECK(revision >= 1),
        name TEXT NOT NULL, instructions TEXT NOT NULL, project_alias TEXT NOT NULL,
        app_id TEXT NOT NULL, chat_id TEXT NOT NULL, schedule_json TEXT,
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), next_due_at REAL,
        processed_through REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
        source TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1)),
        session_settings_json TEXT,
        workspace_json TEXT,
        auto_archive INTEGER NOT NULL DEFAULT 0 CHECK(
            typeof(auto_archive) = 'integer' AND auto_archive IN (0,1)
            AND (auto_archive = 0 OR (target_kind = 'new_topic' AND deleted = 0))),
        target_kind TEXT NOT NULL DEFAULT 'new_topic' CHECK(target_kind IN ('new_topic','binding')),
        target_binding_id TEXT,
        CHECK((target_kind = 'new_topic' AND target_binding_id IS NULL) OR
              (target_kind = 'binding' AND target_binding_id IS NOT NULL AND session_settings_json IS NULL)),
        CHECK(deleted = 0 OR (enabled = 0 AND instructions = '' AND schedule_json IS NULL))
    )""",
    "CREATE INDEX schedule_plans_due ON schedule_plans(app_id, enabled, next_due_at) WHERE deleted = 0",
    "CREATE INDEX schedule_plans_project ON schedule_plans(project_alias, deleted)",
    "CREATE INDEX schedule_plans_binding_target ON schedule_plans(target_binding_id) WHERE target_kind = 'binding' AND deleted = 0",
    _RUN_TABLE,
    *_RUN_INDEXES,
    """CREATE TABLE schedule_requests (
        request_id TEXT PRIMARY KEY, operation TEXT NOT NULL, payload_digest TEXT NOT NULL,
        plan_id TEXT NOT NULL, revision INTEGER NOT NULL, expires_at REAL NOT NULL,
        run_id TEXT
    )""",
    "CREATE INDEX schedule_requests_expiry ON schedule_requests(expires_at)",
)
TABLE_COLUMNS = {
    "schedule_plans": {
        "plan_id", "revision", "name", "instructions", "project_alias", "app_id", "chat_id",
        "schedule_json", "enabled", "next_due_at", "processed_through", "created_at",
        "updated_at", "source", "deleted", "session_settings_json", "target_kind", "target_binding_id", "workspace_json", "auto_archive",
    },
    "schedule_runs": {
        "run_id", "plan_id", "plan_revision", "due_at", "project_alias", "app_id", "chat_id",
        "phase", "barrier", "root_uuid", "seed_uuid", "root_message_id", "topic_id",
        "origin_message_id", "binding_id", "initial_turn_id", "error_code", "delivery_state",
        "created_at", "updated_at", "missed_from", "missed_count", "binding_removed", "trigger_source", "target_kind", "disposition", "worktree_id", "self_reported_outcome",
    },
    "schedule_requests": {"request_id", "operation", "payload_digest", "plan_id", "revision", "expires_at", "run_id"},
}
_RUN_UNIQUE_INDEXES = {
    "schedule_runs_due": (("plan_id", "due_at"), "trigger_source = 'scheduled'"),
    "schedule_runs_binding": (("binding_id",), "binding_id is not null and target_kind = 'new_topic'"),
    "schedule_runs_root": (("app_id", "chat_id", "root_message_id"), "root_message_id is not null and target_kind = 'new_topic'"),
    "schedule_runs_topic": (("app_id", "chat_id", "topic_id"), "topic_id is not null and target_kind = 'new_topic'"),
    "schedule_runs_barrier": (("plan_id",), "barrier != 'released'"),
}
PHASES = {name: index for index, name in enumerate(("claimed", "publishing_topic", "binding_ready", "starting_turn", "handed_off", "released"))}


def create_schema(connection: sqlite3.Connection) -> None:
    for statement in SCHEMA:
        connection.execute(statement)


def require_schema(connection: sqlite3.Connection) -> None:
    _require_table_schema(connection)
    outcome = next(row for row in connection.execute("PRAGMA table_info(schedule_runs)") if row["name"] == "self_reported_outcome")
    if outcome["type"].upper() != "TEXT" or outcome["notnull"] or outcome["dflt_value"] is not None:
        raise RuntimeError("current scheduling self-assessment has invalid shape")
    trigger = next(row for row in connection.execute("PRAGMA table_info(schedule_runs)") if row["name"] == "trigger_source")
    if trigger["type"].upper() != "TEXT" or trigger["notnull"] != 1 or trigger["dflt_value"] != "'scheduled'":
        raise RuntimeError("current scheduling trigger source has invalid shape")
    if connection.execute("SELECT 1 FROM schedule_runs WHERE trigger_source NOT IN ('scheduled','manual') LIMIT 1").fetchone():
        raise RuntimeError("current scheduling trigger source values are invalid")
    request_run = next(row for row in connection.execute("PRAGMA table_info(schedule_requests)") if row["name"] == "run_id")
    if request_run["type"].upper() != "TEXT" or request_run["notnull"] != 0:
        raise RuntimeError("current scheduling request Run reference has invalid shape")
    columns = {row["name"]: row for row in connection.execute("PRAGMA table_info(schedule_plans)")}
    auto_archive = columns["auto_archive"]
    if auto_archive["type"].upper() != "INTEGER" or auto_archive["notnull"] != 1 or auto_archive["dflt_value"] != "0":
        raise RuntimeError("current scheduling auto archive has invalid shape")
    if connection.execute(
        "SELECT 1 FROM schedule_plans WHERE typeof(auto_archive) != 'integer' OR auto_archive NOT IN (0,1) "
        "OR (auto_archive != 0 AND (target_kind != 'new_topic' OR deleted != 0)) LIMIT 1"
    ).fetchone():
        raise RuntimeError("current scheduling auto archive values are invalid")
    if "session_settings_json" not in columns or columns["session_settings_json"]["type"].upper() != "TEXT":
        raise RuntimeError("current Channel database is missing scheduled session settings")
    for table in ("schedule_plans", "schedule_runs"):
        target = next(row for row in connection.execute(f"PRAGMA table_info({table})") if row["name"] == "target_kind")
        if target["type"].upper() != "TEXT" or target["notnull"] != 1 or target["dflt_value"] != "'new_topic'":
            raise RuntimeError("current scheduling target kind has invalid shape")
        if connection.execute(f"SELECT 1 FROM {table} WHERE target_kind NOT IN ('new_topic','binding') LIMIT 1").fetchone():
            raise RuntimeError("current scheduling target kind values are invalid")
    if connection.execute(
        "SELECT 1 FROM schedule_runs WHERE (target_kind='binding' AND (binding_id IS NULL OR binding_id='')) "
        "OR (disposition IS NOT NULL AND (disposition NOT IN ('started','steered') OR target_kind!='binding' "
        "OR initial_turn_id IS NULL OR initial_turn_id='' OR barrier!='released')) LIMIT 1"
    ).fetchone():
        raise RuntimeError("current scheduling input receipt is invalid")
    for row in connection.execute("SELECT deleted, session_settings_json, workspace_json, target_kind, target_binding_id FROM schedule_plans"):
        raw = row["session_settings_json"]
        if (row["target_kind"] == "binding") != bool(row["target_binding_id"]):
            raise RuntimeError("current scheduling target identity is invalid")
        if row["target_kind"] == "binding":
            if raw is not None or row["workspace_json"] is not None:
                raise RuntimeError("current Binding plan retains session settings or workspace policy")
            continue
        if row["deleted"]:
            if raw is not None or row["workspace_json"] is not None:
                raise RuntimeError("current deleted plan retains session settings or workspace policy")
            continue
        try:
            SessionSettings.from_dict(json.loads(raw))
            WorkspacePolicy.from_dict(json.loads(row["workspace_json"]))
        except (TypeError, ValueError) as error:
            raise RuntimeError("current scheduled session settings or workspace policy are invalid") from error


def _require_table_schema(connection: sqlite3.Connection) -> None:
    primary_keys = {"schedule_plans": "plan_id", "schedule_runs": "run_id", "schedule_requests": "request_id"}
    for table, required in TABLE_COLUMNS.items():
        schema = connection.execute(f"PRAGMA table_info({table})").fetchall()
        columns = {row["name"] for row in schema}
        if not required <= columns:
            raise RuntimeError(f"current Channel database is missing {table} columns")
        if {row["name"] for row in schema if row["pk"]} != {primary_keys[table]}:
            raise RuntimeError(f"current scheduling primary key has invalid shape: {table}")
    foreign_keys = connection.execute("PRAGMA foreign_key_list(schedule_runs)").fetchall()
    if len(foreign_keys) != 1 or any(
        foreign_keys[0][key] != value for key, value in {
            "table": "schedule_plans", "from": "plan_id", "to": "plan_id",
            "on_update": "NO ACTION", "on_delete": "NO ACTION",
        }.items()
    ):
        raise RuntimeError("current scheduling plan foreign key has invalid shape")
    indexes = {
        row["name"]: row for row in connection.execute("PRAGMA index_list(schedule_runs)")
    }
    full_unique_keys = set()
    for name, index in indexes.items():
        # Names come from SQLite, but are quoted as identifiers nonetheless.
        quoted = '"' + name.replace('"', '""') + '"'
        columns = tuple(row["name"] for row in connection.execute(f"PRAGMA index_info({quoted})"))
        if index["unique"] and not index["partial"]:
            full_unique_keys.add(columns)
        expected = _RUN_UNIQUE_INDEXES.get(name)
        if expected is not None:
            sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()[0]
            normalized = " ".join((sql or "").lower().split())
            predicate = normalized.partition(" where ")[2]
            if not index["unique"] or not index["partial"] or columns != expected[0] or predicate != expected[1]:
                raise RuntimeError(f"current scheduling identity index has invalid shape: {name}")
    missing = _RUN_UNIQUE_INDEXES.keys() - indexes.keys()
    if missing:
        raise RuntimeError("current scheduling identity indexes are missing: " + ", ".join(sorted(missing)))
    required_unique = {("run_id",), ("root_uuid",), ("seed_uuid",)}
    if ("plan_id", "due_at") in full_unique_keys:
        raise RuntimeError("current scheduling occurrence uniqueness excludes manual runs")
    if not required_unique <= full_unique_keys:
        raise RuntimeError("current scheduling occurrence or publication UUID uniqueness is missing")


def _json(value: object) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, OverflowError) as error:
        raise ScheduleError("管理参数必须是有效 JSON，数值必须有限。") from error


def _plan(row: sqlite3.Row) -> Plan:
    return Plan(
        id=row["plan_id"], revision=row["revision"], name=row["name"],
        instructions=row["instructions"], project_alias=row["project_alias"],
        app_id=row["app_id"], chat_id=row["chat_id"],
        schedule=ScheduleRule.from_dict(json.loads(row["schedule_json"])) if row["schedule_json"] else None,
        enabled=bool(row["enabled"]), next_due_at=row["next_due_at"],
        processed_through=row["processed_through"], created_at=row["created_at"],
        updated_at=row["updated_at"], source=row["source"], deleted=bool(row["deleted"]),
        session_settings=(SessionSettings.from_dict(json.loads(row["session_settings_json"]))
                          if row["session_settings_json"] is not None
                          else SessionSettings() if row["target_kind"] == "new_topic" else None),
        target_kind=row["target_kind"], target_binding_id=row["target_binding_id"],
        workspace=(WorkspacePolicy.from_dict(json.loads(row["workspace_json"]))
                   if not row["deleted"] and row["target_kind"] == "new_topic" else None),
        auto_archive=bool(row["auto_archive"]),
    )


def _run(row: sqlite3.Row) -> Run:
    fields = dict(row)
    fields["id"] = fields.pop("run_id")
    fields["binding_removed"] = bool(fields["binding_removed"])
    return Run(**fields)


def _has_trigger(
    schedule_json: str | None, enabled: int, next_due_at: float | None,
    processed_through: float | None, now: float,
) -> bool:
    rule = ScheduleRule.from_dict(json.loads(schedule_json)) if schedule_json is not None else None
    return has_trigger_opportunity(
        rule, enabled=bool(enabled), next_due_at=next_due_at,
        processed_through=processed_through, now=now,
    )


def register_query_functions(connection: sqlite3.Connection) -> None:
    connection.create_function("netizen_schedule_has_trigger", 5, _has_trigger, deterministic=True)


class ScheduleStore:
    """A component of one Store; never opens or owns a database connection."""

    def __init__(self, owner: BindingStore) -> None:
        self.owner = owner
        register_query_functions(self._db)

    @property
    def _db(self) -> sqlite3.Connection:
        return self.owner._connection

    def _now(self, now: float | None) -> float:
        return self.owner._wall_clock() if now is None else now

    def _project(self, alias: str) -> None:
        self.owner.require_project_not_deleting(alias)
        if not self.owner.get_project(alias).enabled:
            raise ProjectDisabled(alias)

    def _require_checked_workspace(self, plan: Plan, checked_revision: int) -> None:
        """Close async validation races in this mutation's existing transaction."""

        try:
            self.owner.require_project_not_deleting(plan.project_alias)
            project = self.owner.get_project(plan.project_alias)
            if type(checked_revision) is not int or project.revision != checked_revision or not project.enabled:
                raise ProjectConflict("Project 已被修改或停用。")
        except (ProjectConflict, ProjectNotFound) as cause:
            error = ScheduleConflict("Project 已不可用于此计划，请刷新后重试。")
            error.code = "project_unavailable"
            raise error from cause
        if plan.workspace is None or plan.workspace.mode != "existing":
            return
        try:
            assert plan.workspace.worktree_id is not None
            record = self.owner.worktrees.get(plan.workspace.worktree_id)
            self.owner.worktrees.require_bindable(record.id, project=project, cwd=record.cwd)
        except (WorktreeConflict, WorktreeNotFound) as cause:
            error = ScheduleConflict("计划的 worktree 已不可用，请刷新并重新选择。")
            error.code = "workspace_unavailable"
            raise error from cause

    def binding_target_error(self, plan: Plan) -> str | None:
        """Project eligibility from exact ownership and the live Scope pointer."""
        if plan.target_kind != "binding":
            return None
        return self._binding_target_error(plan.target_binding_id, plan.project_alias, plan.app_id, plan.chat_id)

    def _binding_target_error(self, binding_id: str | None, project_alias: str, app_id: str, chat_id: str) -> str | None:
        with self.owner._lock:
            row = self._db.execute(
                "SELECT b.project_alias, s.app_id, s.chat_id, s.active_binding_id "
                "FROM bindings b JOIN scopes s ON s.scope_key=b.scope_key WHERE b.binding_id=?",
                (binding_id,),
            ).fetchone()
            if row is None:
                return "target_missing"
            if (row["project_alias"], row["app_id"], row["chat_id"]) != (project_alias, app_id, chat_id):
                return "target_mismatch"
            return None if row["active_binding_id"] == binding_id else "target_inactive"

    def require_binding_target(self, plan: Plan, *, require_active: bool = True) -> None:
        reason = self.binding_target_error(plan)
        if reason is not None and (require_active or reason != "target_inactive"):
            error = ScheduleConflict("目标会话不可用、已切换或已归档，请恢复原会话后再执行。")
            error.code = reason
            raise error

    def _request(self, request_id: str, operation: str, payload: object, now: float) -> MutationResult | None:
        if not isinstance(request_id, str) or not request_id or len(request_id) > 200:
            raise ScheduleError("写操作需要稳定的 request_id（最多 200 字符）。")
        self._db.execute(
            "DELETE FROM schedule_requests WHERE rowid IN ("
            "SELECT rowid FROM schedule_requests WHERE expires_at <= ? "
            "ORDER BY expires_at LIMIT ?)", (now, _REQUEST_EXPIRY_BATCH),
        )
        digest = hashlib.sha256(_json(payload).encode()).hexdigest()
        row = self._db.execute("SELECT * FROM schedule_requests WHERE request_id = ?", (request_id,)).fetchone()
        if row is not None and row["expires_at"] <= now:
            # Exact expiry also applies to keys beyond this sweep's batch.
            self._db.execute("DELETE FROM schedule_requests WHERE request_id = ?", (request_id,))
            return None
        if row is not None:
            if row["operation"] != operation or row["payload_digest"] != digest:
                raise ScheduleRequestConflict("request_id 已用于不同的操作，请核查原操作。")
            return MutationResult(row["plan_id"], row["revision"], True, row["run_id"])
        return None

    def _remember(self, request_id: str, operation: str, payload: object, result: MutationResult, now: float) -> None:
        self._db.execute(
            "INSERT INTO schedule_requests(request_id,operation,payload_digest,plan_id,revision,expires_at,run_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (request_id, operation, hashlib.sha256(_json(payload).encode()).hexdigest(), result.plan_id, result.revision, now + 7 * 86400, result.run_id),
        )

    def lookup_request(self, request_id: str, operation: str, payload: object, *, now: float | None = None) -> MutationResult | None:
        with self.owner._transaction():
            return self._request(request_id, operation, payload, self._now(now))

    @staticmethod
    def _validate(plan: Plan, now: float, *, require_future: bool = True) -> None:
        for name, value, maximum in (("名称", plan.name, 200), ("执行指令", plan.instructions, 32000), ("Project", plan.project_alias, 200), ("App ID", plan.app_id, 200), ("群 ID", plan.chat_id, 200)):
            if not isinstance(value, str) or not value.strip() or len(value) > maximum:
                raise ScheduleError(f"{name}不能为空且不能超过 {maximum} 字符。")
        if len(_json(plan.instructions).encode("utf-8")) > MAX_INSTRUCTIONS_JSON_BYTES:
            raise ScheduleError("执行指令过长，请缩短或引用文件/文档。")
        if type(plan.enabled) is not bool or not isinstance(plan.schedule, ScheduleRule):
            raise ScheduleError("计划需要有效规则和布尔 enabled。")
        if type(plan.auto_archive) is not bool:
            raise ScheduleError("auto_archive 必须是布尔值。")
        if plan.target_kind == "new_topic":
            if (plan.target_binding_id is not None or not isinstance(plan.session_settings, SessionSettings)
                    or not isinstance(plan.workspace, WorkspacePolicy)):
                raise ScheduleError("新话题计划需要独立会话设置与 worktree 使用方式，不能指定原会话。")
        elif plan.target_kind == "binding":
            if (not isinstance(plan.target_binding_id, str) or not plan.target_binding_id
                    or plan.session_settings is not None or plan.workspace is not None or plan.auto_archive):
                raise ScheduleError("原会话计划需要明确目标会话，并沿用该会话设置与工作目录。")
        else:
            raise ScheduleError("执行目标仅支持新话题或原会话。")
        if not isinstance(plan.source, str) or len(plan.source) > 1000:
            raise ScheduleError("来源说明最多 1000 字符。")
        boundary = max(now, plan.processed_through) if plan.processed_through is not None else now
        if require_future and plan.schedule.next_after(boundary) is None:
            raise ScheduleError("计划没有可用的未来触发时间；请调整时间后启用。")
        # Saving a definition must not succeed and then fail when the response
        # renders its common three-occurrence preview.
        plan.schedule.preview(boundary)

    def create(self, *, name: str, instructions: str, project_alias: str, app_id: str, chat_id: str, schedule: ScheduleRule, request_id: str, workspace: WorkspacePolicy | None, enabled: bool = True, source: str = "", now: float | None = None, request_payload: object | None = None, session_settings: SessionSettings | None = SessionSettings(), target_kind: str = "new_topic", target_binding_id: str | None = None, checked_project_revision: int | None = None, auto_archive: bool = False) -> MutationResult:
        now = self._now(now)
        if session_settings is not None and not isinstance(session_settings, SessionSettings):
            raise ScheduleError("计划需要有效的会话设置。")
        if workspace is not None and not isinstance(workspace, WorkspacePolicy):
            raise ScheduleError("计划需要有效的 worktree 使用方式。")
        payload = dict(name=name, instructions=instructions, project_alias=project_alias, app_id=app_id, chat_id=chat_id, schedule=schedule.to_dict(), enabled=enabled, source=source, target_kind=target_kind, target_binding_id=target_binding_id)
        payload["session_settings"] = session_settings.to_dict() if session_settings is not None else None
        payload["workspace"] = workspace.to_dict() if workspace is not None else None
        payload["auto_archive"] = auto_archive
        if request_payload is not None:
            payload = request_payload
        with self.owner._transaction():
            if result := self._request(request_id, "create", payload, now):
                return result
            plan = Plan(str(uuid.uuid4()), 1, name, instructions, project_alias, app_id, chat_id, schedule, enabled, schedule.next_after(now) if enabled else None, None, now, now, source, session_settings=session_settings, target_kind=target_kind, target_binding_id=target_binding_id, workspace=workspace, auto_archive=auto_archive)
            self._validate(plan, now)
            self._project(project_alias)
            if checked_project_revision is not None:
                self._require_checked_workspace(plan, checked_project_revision)
            self.require_binding_target(plan, require_active=False)
            self._db.execute(
                "INSERT INTO schedule_plans(plan_id,revision,name,instructions,project_alias,app_id,chat_id,schedule_json,enabled,next_due_at,processed_through,created_at,updated_at,source,deleted,session_settings_json,target_kind,target_binding_id,workspace_json,auto_archive) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
                (plan.id, 1, name, instructions, project_alias, app_id, chat_id, _json(schedule.to_dict()), int(enabled), plan.next_due_at, None, now, now, source, _json(session_settings.to_dict()) if session_settings is not None else None, target_kind, target_binding_id, _json(workspace.to_dict()) if workspace is not None else None, int(auto_archive)),
            )
            result = MutationResult(plan.id, 1)
            self._remember(request_id, "create", payload, result, now)
            return result

    def update(self, plan_id: str, *, expected_revision: int, request_id: str, changes: dict[str, Any], now: float | None = None, request_payload: object | None = None, checked_project_revision: int | None = None, expected_project_revision: int | None = None) -> MutationResult:
        allowed = {"name", "instructions", "project_alias", "chat_id", "schedule", "enabled", "session_settings", "target_kind", "target_binding_id", "workspace", "auto_archive"}
        if not isinstance(changes, dict) or not changes or set(changes) - allowed:
            raise ScheduleError("更新字段为空或包含不可修改字段。")
        if "schedule" in changes and not isinstance(changes["schedule"], ScheduleRule):
            raise ScheduleError("更新需要完整的时间规则。")
        if "session_settings" in changes and changes["session_settings"] is not None and not isinstance(changes["session_settings"], SessionSettings):
            raise ScheduleError("更新需要完整的会话设置，原会话目标使用 null。")
        if "workspace" in changes and changes["workspace"] is not None and not isinstance(changes["workspace"], WorkspacePolicy):
            raise ScheduleError("更新需要完整的 worktree 使用方式，原会话目标使用 null。")
        changes = dict(changes)
        payload_changes = {key: value.to_dict() if isinstance(value, (ScheduleRule, SessionSettings, WorkspacePolicy)) else value for key, value in changes.items()}
        payload = dict(plan_id=plan_id, expected_revision=expected_revision, changes=payload_changes)
        if expected_project_revision is not None:
            payload["expected_project_revision"] = expected_project_revision
        if request_payload is not None:
            payload = request_payload
        now = self._now(now)
        with self.owner._transaction():
            if result := self._request(request_id, "update", payload, now):
                return result
            current = self.get(plan_id)
            if type(expected_revision) is not int or current.revision != expected_revision:
                raise ScheduleRevisionConflict("计划已经修改，请刷新后重试。")
            if any(field in changes and changes[field] != getattr(current, field)
                   for field in ("target_kind", "target_binding_id")):
                raise ScheduleConflict("计划的执行目标类型和原会话不可修改，请新建计划。")
            changed = replace(current, **changes, revision=current.revision + 1, updated_at=now)
            if expected_project_revision is not None:
                # Explicit form identity is independent of workspace validity:
                # metadata edits may retain an unavailable saved workspace.
                project = self.owner.get_project(changed.project_alias)
                if type(expected_project_revision) is not int or project.revision != expected_project_revision:
                    error = ScheduleConflict("Project 已改变，请重新加载 worktree 选项。")
                    error.code = "project_changed"
                    raise error
            schedule_changed = changed.schedule != current.schedule
            enabled_changed = changed.enabled != current.enabled
            enabling = enabled_changed and changed.enabled
            # A full form may carry unchanged fields. Only a real enable or a
            # new once time requires the future; editing a recurring cutoff may
            # intentionally end future triggering.
            self._validate(
                changed, now,
                require_future=enabling or (schedule_changed and isinstance(changed.schedule, ScheduleRule) and changed.schedule.kind == "once"),
            )
            self.require_binding_target(changed, require_active=False)
            if changed.project_alias != current.project_alias or enabling:
                self._project(changed.project_alias)
            else:
                self.owner.require_project_not_deleting(changed.project_alias)
                self.owner.get_project(changed.project_alias)
            if checked_project_revision is not None:
                self._require_checked_workspace(changed, checked_project_revision)
            assert changed.schedule is not None
            boundary = max(now, current.processed_through if current.processed_through is not None else now)
            if schedule_changed or enabled_changed:
                due = changed.schedule.next_after(boundary) if changed.enabled else None
            else:
                # Metadata-only changes must not erase an unclaimed occurrence
                # that is still within the normal scheduler grace period.
                due = current.next_due_at
            self._db.execute(
                "UPDATE schedule_plans SET revision=?, name=?, instructions=?, project_alias=?, chat_id=?, schedule_json=?, enabled=?, next_due_at=?, updated_at=?, session_settings_json=?, target_kind=?, target_binding_id=?, workspace_json=?, auto_archive=? WHERE plan_id=?",
                (changed.revision, changed.name, changed.instructions, changed.project_alias, changed.chat_id, _json(changed.schedule.to_dict()), int(changed.enabled), due, now, _json(changed.session_settings.to_dict()) if changed.session_settings is not None else None, changed.target_kind, changed.target_binding_id, _json(changed.workspace.to_dict()) if changed.workspace is not None else None, int(changed.auto_archive), plan_id),
            )
            result = MutationResult(plan_id, changed.revision)
            self._remember(request_id, "update", payload, result, now)
            return result

    def delete(self, plan_id: str, *, expected_revision: int, request_id: str, now: float | None = None, request_payload: object | None = None) -> MutationResult:
        now = self._now(now)
        payload = dict(plan_id=plan_id, expected_revision=expected_revision)
        if request_payload is not None:
            payload = request_payload
        with self.owner._transaction():
            if result := self._request(request_id, "delete", payload, now):
                return result
            current = self.get(plan_id)
            self.owner.require_project_not_deleting(current.project_alias)
            if type(expected_revision) is not int or current.revision != expected_revision:
                raise ScheduleRevisionConflict("计划已经修改，请刷新后重试。")
            self._tombstone("plan_id = ?", (plan_id,), now)
            result = MutationResult(plan_id, current.revision + 1)
            self._remember(request_id, "delete", payload, result, now)
            return result

    def _tombstone(self, where: str, parameters: tuple[object, ...], now: float) -> None:
        self._db.execute(
            "UPDATE schedule_plans SET deleted=1, enabled=0, name='', instructions='', schedule_json=NULL, session_settings_json=NULL, workspace_json=NULL, auto_archive=0, source='', next_due_at=NULL, revision=revision+1, updated_at=? WHERE deleted=0 AND " + where,
            (now, *parameters),
        )

    def get(self, plan_id: str, *, include_deleted: bool = False) -> Plan:
        with self.owner._lock:
            row = self._db.execute("SELECT * FROM schedule_plans WHERE plan_id=?" + ("" if include_deleted else " AND deleted=0"), (plan_id,)).fetchone()
            if row is None:
                raise ScheduleNotFound("定时计划不存在或已删除。")
            return _plan(row)

    async def list(self, *, app_id: str, chat_id: str | None = None, project_alias: str | None = None, enabled: bool | None = None, ended: bool | None = None, now: float | None = None, name: str | None = None, after: str | None = None, limit: int = 20, target_kind: str | None = None, target_binding_id: str | None = None, deadline_seconds: float = 2.0) -> tuple[Plan, ...]:
        if type(limit) is not int or not 1 <= limit <= 1001:
            raise ScheduleError("列表数量必须在 1 到 1001 之间。")
        if ended is not None and type(ended) is not bool:
            raise ScheduleError("ended 必须为 true、false 或 null。")
        where, values = ["app_id=?", "deleted=0"], [app_id]
        for key, value in (("chat_id", chat_id), ("project_alias", project_alias), ("enabled", enabled), ("target_kind", target_kind), ("target_binding_id", target_binding_id)):
            if value is not None:
                where.append(f"{key}=?")
                values.append(value)
        if ended is not None:
            # The same pure time calculation serves list filtering and the
            # management projection. Any pending Run keeps the plan unfinished,
            # even when a more recent occurrence was skipped. Filter before LIMIT.
            where.append(
                "(netizen_schedule_has_trigger(schedule_json, enabled, next_due_at, processed_through, ?) = 0 "
                "AND NOT EXISTS (SELECT 1 FROM schedule_runs WHERE schedule_runs.plan_id=schedule_plans.plan_id "
                "AND barrier != 'released')) = ?"
            )
            values.extend((self._now(now), ended))
        if after:
            where.append("plan_id > ?")
            values.append(after)
        if name is not None:
            where.append("instr(name, ?) > 0")
            values.append(name)
        def operation(connection: sqlite3.Connection) -> tuple[Plan, ...]:
            rows = connection.execute("SELECT * FROM schedule_plans WHERE " + " AND ".join(where) + " ORDER BY plan_id LIMIT ?", (*values, limit)).fetchall()
            return tuple(_plan(row) for row in rows)

        return await self.owner._submit_query(operation, deadline_seconds=deadline_seconds)

    def due_plan_keys(self, *, app_id: str, now: float | None = None, limit: int = 100,
                      after: tuple[float, str] | None = None) -> tuple[tuple[float, str], ...]:
        """Page through due plans without decoding them, so one bad row cannot hide the rest."""
        seek = " AND (next_due_at, plan_id) > (?, ?)" if after else ""
        with self.owner._lock:
            rows = self._db.execute("SELECT next_due_at, plan_id FROM schedule_plans WHERE app_id=? AND deleted=0 AND enabled=1 AND next_due_at <= ?"
                                    + seek + " ORDER BY next_due_at, plan_id LIMIT ?", (app_id, self._now(now), *(after or ()), limit)).fetchall()
            return tuple((row["next_due_at"], row["plan_id"]) for row in rows)

    def get_run(self, run_id: str) -> Run:
        with self.owner._lock:
            row = self._db.execute("SELECT * FROM schedule_runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise ScheduleNotFound("定时执行不存在。")
            return _run(row)

    def new_topic_run_for_binding(self, binding_id: str) -> Run | None:
        with self.owner._lock:
            row = self._db.execute(
                "SELECT * FROM schedule_runs WHERE binding_id=? AND target_kind='new_topic'",
                (binding_id,),
            ).fetchone()
            return _run(row) if row is not None else None

    def record_self_reported_outcome(self, run_id: str, binding_id: str, outcome: str) -> bool:
        if outcome not in ("succeeded", "failed"):
            raise ValueError("invalid scheduled Run outcome")
        with self.owner._transaction():
            updated = self._db.execute(
                "UPDATE schedule_runs SET self_reported_outcome=?, updated_at=? "
                "WHERE run_id=? AND binding_id=? AND target_kind='new_topic' AND binding_removed=0",
                (outcome, self._now(None), run_id, binding_id),
            )
            return updated.rowcount == 1

    def list_runs(self, plan_id: str, *, after: str | None = None, limit: int = 20) -> tuple[Run, ...]:
        if type(limit) is not int or not 1 <= limit <= 1001:
            raise ScheduleError("列表数量必须在 1 到 1001 之间。")
        where, values = "plan_id=?", [plan_id]
        with self.owner._lock:
            if after:
                cursor = self.get_run(after)
                if cursor.plan_id != plan_id:
                    raise ScheduleError("执行游标不属于该计划。")
                where += " AND (due_at < ? OR (due_at = ? AND run_id < ?))"
                values.extend((cursor.due_at, cursor.due_at, cursor.id))
            rows = self._db.execute("SELECT * FROM schedule_runs WHERE " + where + " ORDER BY due_at DESC, run_id DESC LIMIT ?", (*values, limit)).fetchall()
            return tuple(_run(row) for row in rows)

    def pending_for_plan(self, plan_id: str) -> Run | None:
        with self.owner._lock:
            row = self._db.execute("SELECT * FROM schedule_runs WHERE plan_id=? AND barrier != 'released' LIMIT 1", (plan_id,)).fetchone()
            return _run(row) if row else None

    def project_pending_runs(self, alias: str) -> tuple[Run, ...]:
        with self.owner._lock:
            rows = self._db.execute(
                "SELECT * FROM schedule_runs WHERE project_alias=? "
                "AND (barrier != 'released' OR error_code='publishing_unknown') "
                "AND (barrier != 'released' OR target_kind='new_topic') "
                "ORDER BY run_id", (alias,),
            ).fetchall()
            return tuple(_run(row) for row in rows)

    def pending_runs(self) -> tuple[Run, ...]:
        with self.owner._lock:
            rows = self._db.execute(
                "SELECT * FROM schedule_runs WHERE barrier != 'released' ORDER BY due_at, run_id",
            ).fetchall()
            return tuple(_run(row) for row in rows)

    def pending_route(self, *, app_id: str, chat_id: str, topic_id: str | None = None, root_message_id: str | None = None) -> Run | None:
        if not topic_id and not root_message_id:
            return None
        with self.owner._lock:
            row = self._db.execute(
                "SELECT * FROM schedule_runs WHERE app_id=? AND chat_id=? AND target_kind='new_topic' AND barrier != 'released' AND phase IN ('claimed','publishing_topic','binding_ready','starting_turn') AND (topic_id=? OR root_message_id=?) LIMIT 1",
                (app_id, chat_id, topic_id, root_message_id),
            ).fetchone()
            return _run(row) if row else None

    def _insert_run(self, plan: Plan, due_at: float, now: float, *, reason: str | None = None, missed_from: float | None = None, missed_count: int = 0, trigger_source: str = "scheduled") -> Run:
        run_id = str(uuid.uuid4())
        topic_id = None
        if plan.target_binding_id is not None:
            row = self._db.execute(
                "SELECT s.topic_id FROM bindings b JOIN scopes s ON s.scope_key=b.scope_key WHERE b.binding_id=?",
                (plan.target_binding_id,),
            ).fetchone()
            topic_id = row["topic_id"] if row else None
        self._db.execute(
            "INSERT INTO schedule_runs(run_id,plan_id,plan_revision,due_at,project_alias,app_id,chat_id,phase,barrier,root_uuid,seed_uuid,error_code,created_at,updated_at,missed_from,missed_count,trigger_source,target_kind,binding_id,topic_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, plan.id, plan.revision, due_at, plan.project_alias, plan.app_id, plan.chat_id, "released" if reason else "claimed", "released" if reason else "held", str(uuid.uuid4()), str(uuid.uuid4()), reason, now, now, missed_from, missed_count, trigger_source, plan.target_kind, plan.target_binding_id, topic_id),
        )
        return self.get_run(run_id)

    def claim_manual(self, plan_id: str, *, app_id: str, expected_revision: int, request_id: str, request_payload: object | None = None, now: float | None = None,
                     validate: Callable[[Plan], None] | None = None) -> tuple[MutationResult, Claim | None]:
        """Claim the saved plan once without consuming a scheduled occurrence."""
        now = self._now(now)
        payload = request_payload if request_payload is not None else dict(
            plan_id=plan_id, app_id=app_id, expected_revision=expected_revision,
        )
        with self.owner._transaction():
            if result := self._request(request_id, "run_now", payload, now):
                return result, None
            plan = self.get(plan_id)
            if plan.app_id != app_id:
                raise ScheduleNotFound("定时计划不存在或已删除。")
            if type(expected_revision) is not int or plan.revision != expected_revision:
                raise ScheduleRevisionConflict("计划已经修改，请刷新后重试。")
            self._project(plan.project_alias)
            self.require_binding_target(plan)
            if validate:
                validate(plan)
            pending = self.pending_for_plan(plan.id)
            if pending is not None:
                if pending.barrier == "unknown":
                    raise ScheduleBlockedUnknown("上次执行状态待确认，请先刷新核查后再运行。")
                raise ScheduleRunInProgress("该计划已有一次执行尚未结束，请结束后再运行。")
            run = self._insert_run(plan, now, now, trigger_source="manual")
            result = MutationResult(plan.id, plan.revision, run_id=run.id)
            self._remember(request_id, "run_now", payload, result, now)
            self._prune(plan.id)
            return result, Claim(run, plan)

    def claim_due(self, plan_id: str, *, app_id: str, now: float | None = None, recover: bool = False,
                  validate: Callable[[Plan], None] | None = None) -> Claim | None:
        now = self._now(now)
        with self.owner._transaction():
            plan = self.get(plan_id, include_deleted=True)
            due = plan.next_due_at
            if plan.deleted or not plan.enabled or plan.app_id != app_id or due is None or due > now:
                return None
            if validate:
                validate(plan)
            assert plan.schedule is not None
            self.owner.require_project_not_deleting(plan.project_alias)
            high = plan.processed_through
            if high is not None and due <= high:
                self._db.execute("UPDATE schedule_plans SET next_due_at=? WHERE plan_id=?", (plan.schedule.next_after(max(now, high)), plan.id))
                return None
            last, count = plan.schedule.through(due, now)
            if count == 0:
                self._db.execute("UPDATE schedule_plans SET next_due_at=NULL WHERE plan_id=?", (plan.id,))
                return None
            reason: str | None = None
            if recover or now - last > 60:
                reason = "missed"
            else:
                # Persist one compact range for older points, claim only the
                # latest eligible occurrence within the one-minute grace.
                if count > 1:
                    previous, older_count = plan.schedule.through(due, last - 0.000001)
                    self._insert_run(plan, previous, now, reason="missed", missed_from=due, missed_count=older_count)
                project = self.owner.get_project(plan.project_alias, include_deleted=True)
                pending = self._db.execute("SELECT barrier FROM schedule_runs WHERE plan_id=? AND barrier != 'released' LIMIT 1", (plan.id,)).fetchone()
                if not project.enabled or project.deleted:
                    reason = "project_disabled"
                elif target_error := self.binding_target_error(plan):
                    reason = target_error
                elif pending:
                    reason = "blocked_unknown" if pending["barrier"] == "unknown" else "skipped_busy"
            run = self._insert_run(plan, last, now, reason=reason, missed_from=due if reason == "missed" else None, missed_count=count if reason == "missed" else 0)
            self._db.execute(
                "UPDATE schedule_plans SET next_due_at=?, processed_through=? WHERE plan_id=?",
                (plan.schedule.next_after(max(now, last)), last, plan.id),
            )
            self._prune(plan.id)
            return Claim(run, plan) if reason is None else None

    def _set_run(self, run_id: str, **changes: Any) -> Run:
        allowed = {"phase", "barrier", "root_message_id", "topic_id", "origin_message_id", "binding_id", "initial_turn_id", "error_code", "delivery_state", "binding_removed", "disposition", "worktree_id"}
        if set(changes) - allowed:
            raise ScheduleError("不支持的执行阶段字段。")
        current = self.get_run(run_id)
        if "phase" in changes:
            phase = changes["phase"]
            if phase not in PHASES:
                raise ScheduleError("无效交接阶段。")
            if PHASES[phase] < PHASES[current.phase]:
                changes.pop("phase")
        if "barrier" in changes and changes["barrier"] not in {"held", "unknown", "released"}:
            raise ScheduleError("无效调度 barrier。")
        if current.barrier == "released":
            changes.pop("barrier", None)
        for field in ("root_message_id", "topic_id", "origin_message_id", "binding_id", "initial_turn_id", "worktree_id"):
            if field in changes:
                value, previous = changes[field], getattr(current, field)
                if not isinstance(value, str) or not value or (previous is not None and previous != value):
                    raise ScheduleConflict(f"{field} 是不可替换的 exact identity。")
        if "worktree_id" in changes and current.target_kind != "new_topic":
            raise ScheduleConflict("原会话执行不能保存独立 worktree 回执。")
        if "binding_removed" in changes and (type(changes["binding_removed"]) is not bool or (current.binding_removed and not changes["binding_removed"])):
            raise ScheduleConflict("会话移除事实不可撤销。")
        if "disposition" in changes and (
            current.target_kind != "binding" or changes["disposition"] not in {"started", "steered"}
            or (current.disposition is not None and changes["disposition"] != current.disposition)
        ):
            raise ScheduleConflict("输入接收回执不可替换。")
        if changes.get("barrier") == "released" and not (
            current.target_kind == "binding" and (current.disposition or changes.get("disposition"))
        ):
            changes["phase"] = "released"
        if changes:
            changes["updated_at"] = self._now(None)
            self._db.execute("UPDATE schedule_runs SET " + ",".join(f"{key}=?" for key in changes) + " WHERE run_id=?", (*changes.values(), run_id))
        return self.get_run(run_id)

    def transition_run(self, run_id: str, changes: Callable[[Run], dict[str, object]]) -> Run:
        """Validate the prior phase and commit the resulting facts in one transaction."""
        with self.owner._transaction():
            return self._set_run(run_id, **changes(self.get_run(run_id)))

    def set_run(self, run_id: str, **changes: Any) -> Run:
        try:
            with self.owner._transaction():
                run = self._set_run(run_id, **changes)
                if "delivery_state" in changes:
                    self._prune(run.plan_id)
                return run
        except sqlite3.IntegrityError as error:
            raise ScheduleConflict("交接引用已属于其他定时执行或阶段不合法。") from error

    def begin_publication(self, run_id: str) -> Run:
        """Reserve the only publisher before its first external side effect."""
        with self.owner._transaction():
            run = self.get_run(run_id)
            if (
                run.phase != "claimed" or run.barrier != "held"
                or any((run.root_message_id, run.origin_message_id, run.initial_turn_id))
                or (run.target_kind == "new_topic" and any((run.topic_id, run.binding_id)))
            ):
                raise ScheduleConflict("该次定时执行已经进入发布交接。")
            return self._set_run(run_id, phase="publishing_topic")

    def begin_binding_submission(self, run_id: str, binding_id: str) -> Run:
        """Validate the frozen target immediately before ordinary input admission."""
        with self.owner._transaction():
            run = self.get_run(run_id)
            if (run.target_kind != "binding" or run.binding_id != binding_id
                or run.barrier != "held" or run.phase != "publishing_topic"
                or not run.origin_message_id or run.initial_turn_id is not None):
                raise ScheduleConflict("原会话输入交接不匹配。")
            self._project(run.project_alias)
            reason = self._binding_target_error(binding_id, run.project_alias, run.app_id, run.chat_id)
            if reason is not None:
                error = ScheduleConflict("定时任务的原会话已切换、归档或删除，本次未提交。")
                error.code = reason
                raise error
            scope = self.owner.get_scope(self.owner.get(binding_id).scope_key)
            if scope.topic_id != run.topic_id:
                raise ScheduleConflict("定时任务的原会话位置不匹配。")
            return self._set_run(run_id, phase="starting_turn")

    def finish_binding_submission(self, run_id: str, turn_id: str, disposition: str) -> Run:
        """Persist an exact accepted input receipt; future occurrences are independent."""
        with self.owner._transaction():
            run = self.get_run(run_id)
            if run.target_kind != "binding" or run.phase not in {"starting_turn", "handed_off", "released"}:
                raise ScheduleConflict("原会话输入接收回执不匹配。")
            run = self._set_run(run_id, initial_turn_id=turn_id, disposition=disposition,
                                phase="handed_off", barrier="released",
                                error_code=None if run.error_code == "input_unknown" else run.error_code)
            self._prune(run.plan_id)
            return run

    def abandon_pending_deliveries(self) -> None:
        """Startup only: a previous process's final receipt cannot be resumed."""
        with self.owner._transaction():
            rows = self._db.execute(
                "SELECT DISTINCT plan_id FROM schedule_runs "
                "WHERE target_kind='new_topic' AND initial_turn_id IS NOT NULL AND delivery_state IS NULL"
            ).fetchall()
            self._db.execute(
                "UPDATE schedule_runs SET delivery_state='unknown', updated_at=? "
                "WHERE target_kind='new_topic' AND initial_turn_id IS NOT NULL AND delivery_state IS NULL",
                (self._now(None),),
            )
            for row in rows:
                self._prune(row["plan_id"])

    def release(self, run_id: str, *, error_code: str | None = None) -> Run:
        """Caller must possess no-start, exact terminal, or lifecycle proof."""
        with self.owner._transaction():
            changes: dict[str, Any] = {"barrier": "released"}
            if error_code is not None:
                changes["error_code"] = error_code
            run = self._set_run(run_id, **changes)
            self._prune(run.plan_id)
            return run

    def _release_binding(self, binding_id: str, *, binding_removed: bool) -> None:
        rows = self._db.execute(
            "SELECT run_id,plan_id FROM schedule_runs WHERE binding_id=? AND target_kind='new_topic'",
            (binding_id,),
        ).fetchall()
        if binding_removed:
            rows.extend(self._db.execute(
                "SELECT run_id,plan_id FROM schedule_runs WHERE binding_id=? AND target_kind='binding'",
                (binding_id,),
            ).fetchall())
        for row in rows:
            self._set_run(row["run_id"], barrier="released", binding_removed=binding_removed)
            self._prune(row["plan_id"])
        if binding_removed:
            self._tombstone("target_kind='binding' AND target_binding_id=?", (binding_id,), self._now(None))

    def _resume_binding(self, binding_id: str) -> None:
        """Within activation's transaction, discard due points from the inactive interval."""
        now = self._now(None)
        rows = self._db.execute(
            "SELECT * FROM schedule_plans WHERE target_kind='binding' AND target_binding_id=? "
            "AND deleted=0 AND enabled=1 AND next_due_at <= ?", (binding_id, now),
        ).fetchall()
        for row in rows:
            plan = _plan(row)
            assert plan.schedule is not None and plan.next_due_at is not None
            last, count = plan.schedule.through(plan.next_due_at, now)
            high = max(last, plan.processed_through) if plan.processed_through is not None else last
            if count and (plan.processed_through is None or last > plan.processed_through):
                self._insert_run(plan, last, now, reason="missed", missed_from=plan.next_due_at, missed_count=count)
            self._db.execute(
                "UPDATE schedule_plans SET processed_through=?, next_due_at=? WHERE plan_id=?",
                (high, plan.schedule.next_after(max(now, high)), plan.id),
            )
            self._prune(plan.id)

    def _prune(self, plan_id: str) -> None:
        self._db.execute(
            "DELETE FROM schedule_runs WHERE plan_id=? AND barrier='released' "
            "AND (target_kind='binding' OR COALESCE(error_code, '') != 'publishing_unknown') "
            "AND (target_kind='binding' OR initial_turn_id IS NULL OR delivery_state IS NOT NULL) "
            "AND run_id NOT IN (SELECT run_id FROM schedule_runs WHERE plan_id=? "
            "AND barrier='released' AND (target_kind='binding' OR COALESCE(error_code, '') != 'publishing_unknown') "
            "AND (target_kind='binding' OR initial_turn_id IS NULL OR delivery_state IS NOT NULL) "
            "ORDER BY due_at DESC, run_id DESC LIMIT 100)",
            (plan_id, plan_id),
        )
