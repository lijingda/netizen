"""Shared Activity values, validation and safe display text for reply cards."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from .partial_answers import PartialAnswer
from .progress_card_settings import ProgressCardSettings
from .user_questions import QuestionRequest


ACTIVITY_COMMENTARY_LIMIT = 4
ACTIVITY_OPERATION_LIMIT = 8
ACTIVITY_PLAN_LIMIT = 12
ACTIVITY_TEXT_LIMIT = 160
ACTIVITY_OPERATION_TEXT_LIMIT = 120
ACTIVITY_TEXT_HARD_LIMIT = 320
ACTIVITY_OPERATION_TEXT_HARD_LIMIT = 240
ACTIVITY_TAB_SPACES = 4
SIDE_ACTIVITY_QUEUE_HIGH_WATER = 4_096

_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?:api[ _-]?key|access[ _-]?token|refresh[ _-]?token|"
    r"auth(?:entication|orization)?|bearer|cookie|credential|password|"
    r"passwd|secret|session[ _-]?token|密码|口令|密钥|令牌|凭据|授权|认证)"
    r"[\"']?\s*(?:=|:|：|(?<![A-Za-z0-9_])is(?![A-Za-z0-9_]))"
    r"\s*[^\s,;，；]+"
)
_SECRET_FLAG = re.compile(
    r"(?i)(?<!\S)--(?:api[ _-]?key|access[ _-]?token|refresh[ _-]?token|"
    r"session[ _-]?token|token|password|passwd|secret|credential|cookie)"
    r"(?:\s+|=)\S+"
)
_URL_SECRET_QUERY = re.compile(
    r"(?i)[?&](?:token|key|signature|sig|x-amz-signature)=[^\s&#]+"
)
_BEARER_TOKEN = re.compile(
    r"(?i)(?<![A-Za-z0-9_])bearer(?![A-Za-z0-9_])\s+\S+"
)
_PEM = re.compile(r"-----BEGIN [^-]+-----", re.IGNORECASE)
_URL_CREDENTIAL = re.compile(
    r"(?i)(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9+.-]*://"
    r"[^\s/@:]*:[^\s/@]+@"
)
_KNOWN_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])(?:AKIA[0-9A-Z]{16}|"
    r"(?:sk|gh[pousr])[-_][A-Za-z0-9_-]{16,}|"
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
    r"(?![A-Za-z0-9_])"
)
_TIME_VALUE = (
    r"\d+(?:\.\d+)?\s*(?:milliseconds?|seconds?|minutes?|hours?|"
    r"ms|s|m|h|毫秒|秒钟?|分钟?|小时)(?![A-Za-z0-9_])"
)
_ELAPSED = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9_])(?:elapsed|worked\s+for)"
    r"(?![A-Za-z0-9_])|(?:耗时|用时))"
    r"\s*[:=：]?\s*" + _TIME_VALUE
)
_PERCENT = re.compile(r"(?<!\d)\d{1,3}(?:[.．]\d+)?\s*[%％]")
_ETA = re.compile(
    r"(?i)(?<![A-Za-z0-9_])ETA(?![A-Za-z0-9_])"
    r"\s*[:=：]?\s*" + _TIME_VALUE
)


class TurnActivityProjectionUnavailable(RuntimeError):
    """An allowlisted native notification no longer has its pinned shape."""


class TurnPlanStepState(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "inProgress"
    COMPLETED = "completed"


class TurnActivityKind(str, Enum):
    COMMENTARY = "commentary"
    COMMAND = "command"
    TOOL = "tool"
    FILE_CHANGE = "fileChange"
    WEB_SEARCH = "webSearch"
    IMAGE = "image"
    SUBAGENT = "subagent"
    REVIEW = "review"
    COMPACTION = "compaction"


ACTIVITY_DETAIL_KINDS = frozenset(
    {TurnActivityKind.COMMAND, TurnActivityKind.FILE_CHANGE, TurnActivityKind.WEB_SEARCH}
)


class TurnActivityStatus(str, Enum):
    IN_PROGRESS = "inProgress"
    COMPLETED = "completed"
    FAILED = "failed"
    DECLINED = "declined"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True, slots=True)
class TurnPlanStepSnapshot:
    step: str
    status: TurnPlanStepState


@dataclass(frozen=True, slots=True)
class TurnActivityEvent:
    item_id: str
    kind: TurnActivityKind
    status: TurnActivityStatus
    event_timestamp_ms: int
    text: str | None = None
    count: int = 1

    def __post_init__(self) -> None:
        _validate_exact_id(self.item_id, label="item")
        _validate_timestamp_ms(self.event_timestamp_ms)
        _validate_activity_text(self.kind, self.text)
        if isinstance(self.count, bool) or not isinstance(self.count, int) or self.count < 0:
            raise ValueError("activity count must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class TurnActivityEntrySnapshot:
    """One identity-free activity row safe to hand to the Channel layer."""

    kind: TurnActivityKind
    status: TurnActivityStatus
    event_timestamp_ms: int
    text: str | None = None
    count: int = 1
    sequence: int = 0
    segment: int = 0

    def __post_init__(self) -> None:
        _validate_timestamp_ms(self.event_timestamp_ms)
        _validate_activity_text(self.kind, self.text)
        if isinstance(self.count, bool) or not isinstance(self.count, int) or self.count < 0:
            raise ValueError("activity count must be a non-negative integer")
        for value in (self.sequence, self.segment):
            if type(value) is not int or value < 0:
                raise ValueError("activity order must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class TurnActivityNotificationProjection:
    turn_id: str | None = None
    turn_started: bool = False
    turn_completed: bool = False
    plan_updated: bool = False
    steps: tuple[TurnPlanStepSnapshot, ...] = ()
    event: TurnActivityEvent | None = None
    question: QuestionRequest | None = None
    partial_answer: PartialAnswer | None = None

    def __post_init__(self) -> None:
        if self.turn_id is not None:
            _validate_exact_id(self.turn_id, label="Turn")
        if self.turn_id is None and (
            self.turn_started
            or self.turn_completed
            or self.plan_updated
            or self.event is not None
            or self.question is not None
            or self.partial_answer is not None
        ):
            raise ValueError("activity projection requires an exact Turn ID")
        if not self.plan_updated and self.steps:
            raise ValueError("activity plan steps require a full plan replacement")


def activity_operation_label(kind: str, text: str | None, count: int) -> str:
    labels = {
        TurnActivityKind.COMMAND.value: "执行命令",
        TurnActivityKind.TOOL.value: "调用工具",
        TurnActivityKind.FILE_CHANGE.value: "修改文件",
        TurnActivityKind.WEB_SEARCH.value: "搜索网页",
        TurnActivityKind.IMAGE.value: "处理图片",
        TurnActivityKind.SUBAGENT.value: "子任务",
        TurnActivityKind.REVIEW.value: "代码审查",
        TurnActivityKind.COMPACTION.value: "压缩上下文",
    }
    label = labels.get(kind, "执行操作")
    if kind in ACTIVITY_DETAIL_KINDS and text:
        label = text
    if kind in {
        TurnActivityKind.FILE_CHANGE.value,
        TurnActivityKind.SUBAGENT.value,
    } and count != 1:
        label += f"（{max(0, count)} 项）"
    if kind == TurnActivityKind.TOOL.value and text:
        label += f"：{text}"
    return label


def sanitize_activity_text(
    value: str, *, limit: int = ACTIVITY_TEXT_LIMIT,
) -> str | None:
    """Retain useful commentary/checklist text while filtering credentials and estimates."""

    normalized = normalize_activity_text_layout(value)
    if not normalized.strip():
        return None
    redacted = _redact_activity_credentials(normalized)
    redacted = _ELAPSED.sub("[时间信息已隐藏]", redacted)
    redacted = _PERCENT.sub("[百分比已隐藏]", redacted)
    redacted = _ETA.sub("[时间估算已隐藏]", redacted)
    return bounded_activity_text(redacted, limit)


def sanitize_activity_operation_text(
    value: str, *, limit: int = ACTIVITY_OPERATION_TEXT_LIMIT
) -> str | None:
    """Bound a literal native-field preview without interpreting command syntax."""

    normalized = normalize_activity_text_layout(value)
    if not normalized.strip():
        return None
    # Filter before truncation so a clipped credential never becomes visible.
    redacted = _redact_activity_credentials(normalized)
    return bounded_activity_text(" ".join(redacted.split()), limit)


def _redact_activity_credentials(value: str) -> str:
    if (
        _SECRET_ASSIGNMENT.search(value)
        or _SECRET_FLAG.search(value)
        or _URL_SECRET_QUERY.search(value)
        or _BEARER_TOKEN.search(value)
        or _PEM.search(value)
        or _URL_CREDENTIAL.search(value)
    ):
        return "[敏感内容已隐藏]"
    return _KNOWN_TOKEN.sub("[敏感内容已隐藏]", value)


def bounded_activity_text(value: str, limit: int = ACTIVITY_TEXT_LIMIT) -> str:
    if len(value) > limit:
        return value[: limit - 1].rstrip() + "…"
    return value


def normalize_activity_text_layout(value: str) -> str:
    """Preserve supported Markdown layout and replace other controls."""

    if not isinstance(value, str):
        raise TurnActivityProjectionUnavailable("activity text shape changed")
    canonical = (
        value.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\t", " " * ACTIVITY_TAB_SPACES)
    )
    return "".join(
        character
        if character == "\n" or character.isprintable()
        else "�"
        for character in canonical
    )


def operation_summary(label: str, *details: str | None, limit: int) -> str:
    # Sanitize each native field before combining it with display labels.
    parts = [label]
    for detail in details:
        if detail is not None:
            safe = sanitize_activity_operation_text(detail, limit=limit)
            if safe:
                parts.append(safe)
    return bounded_activity_text(" · ".join(parts), limit)


def _validate_timestamp_ms(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("activity timestamp must be a non-negative integer")


def _validate_activity_text(
    kind: TurnActivityKind,
    value: str | None,
) -> None:
    if value is None:
        return
    if not isinstance(value, str) or not value:
        raise ValueError("activity text must be a non-empty string")
    if kind == TurnActivityKind.COMMENTARY and len(value) > ACTIVITY_TEXT_HARD_LIMIT:
        raise ValueError("activity text must be bounded")
    if kind in ACTIVITY_DETAIL_KINDS and len(value) > ACTIVITY_OPERATION_TEXT_HARD_LIMIT:
        raise ValueError("activity text must be bounded")
    if kind not in {
        TurnActivityKind.COMMENTARY,
        TurnActivityKind.TOOL,
        *ACTIVITY_DETAIL_KINDS,
    }:
        raise ValueError("activity text is unsupported for this kind")


def _validate_exact_id(value: str, *, label: str) -> None:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError(f"native {label} ID must be a non-empty trimmed string")


# Compatibility entry points for SDK probes and callers of the original module.
def project_turn_activity_notification(
    notification: object, *, expected_thread_id: str, expected_turn_id: str | None,
    progress_card_settings: ProgressCardSettings = ProgressCardSettings(),
) -> TurnActivityNotificationProjection:
    from .runtime.codex_activity import project_turn_activity_notification as decode

    return decode(notification, expected_thread_id=expected_thread_id, expected_turn_id=expected_turn_id,
                  progress_card_settings=progress_card_settings)


def project_plan_steps(items: object) -> tuple[TurnPlanStepSnapshot, ...]:
    from .runtime.codex_activity import project_plan_steps as decode

    return decode(items)


def project_question(item: object) -> QuestionRequest | None:
    from .runtime.codex_activity import project_question as decode

    return decode(item)
