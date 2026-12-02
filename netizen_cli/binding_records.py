"""Channel database records, queries and errors shared by the stores."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Literal, cast

from .domain import FeishuScope, MentionContextMode, MessageContextAnchor, ScopeKind
from .progress_card_settings import ProgressCardSettings
from .schedules.models import Run
from .thread_binding import BindingTaskFeedback, BindingTurnSettings, ThreadBinding
from .worktrees.models import WorktreeRecord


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
            # SQLite values are validated by the anchor constructor.
            message_id=cast(str, message_id),
            create_time_ms=cast(int, create_time_ms),
        )
    except (TypeError, ValueError) as error:
        raise RuntimeError("Binding contains an invalid context anchor") from error


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")
