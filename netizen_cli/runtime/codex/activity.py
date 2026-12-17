"""Decode pinned Codex notification and item shapes into safe Activity values."""

from __future__ import annotations

from openai_codex.generated.v2_all import (
    AgentMessageThreadItem,
    AsyncUserInputQuestion,
    CollabAgentToolCallThreadItem,
    CommandExecutionThreadItem,
    ContextCompactionThreadItem,
    DynamicToolCallThreadItem,
    EnteredReviewModeThreadItem,
    ExitedReviewModeThreadItem,
    FileChangeThreadItem,
    FileIdThreadItem,
    FindInPageWebSearchAction,
    ImageGenerationThreadItem,
    ImageViewThreadItem,
    ItemCompletedNotification,
    ItemStartedNotification,
    ListFilesCommandAction,
    MessagePhase,
    McpToolCallThreadItem,
    OpenPageWebSearchAction,
    ReadCommandAction,
    SearchCommandAction,
    SearchWebSearchAction,
    SleepThreadItem,
    SubAgentActivityThreadItem,
    ThreadItem,
    TurnCompletedNotification,
    TurnPlanStep,
    TurnPlanUpdatedNotification,
    TurnStartedNotification,
    WebSearchThreadItem,
)
from openai_codex.models import Notification

from ...domain import ActiveState, GoalOperationState
from ...progress_card_settings import ProgressCardSettings
from ...turn_activity import (
    TurnActivityEvent, TurnActivityKind, TurnActivityNotificationProjection,
    TurnActivityProjectionUnavailable, TurnActivityStatus, TurnPlanStepSnapshot, TurnPlanStepState,
    _validate_exact_id, bounded_activity_text, operation_summary, sanitize_activity_operation_text,
    sanitize_activity_text,
)
from ...user_questions import QuestionRequest, UserQuestion
from .partials import project_partial_answer
from ..contracts import GoalActivitySnapshot, TurnActivitySnapshot


_ITEM_STARTED_METHOD = "item/started"
_ITEM_COMPLETED_METHOD = "item/completed"
_PLAN_METHOD = "turn/plan/updated"
_TURN_STARTED_METHOD = "turn/started"
_TURN_COMPLETED_METHOD = "turn/completed"

def project_turn_activity_notification(
    notification: object,
    *,
    expected_thread_id: str,
    expected_turn_id: str | None,
    progress_card_settings: ProgressCardSettings = ProgressCardSettings(),
) -> TurnActivityNotificationProjection:
    """Project one raw notification into a safe internal control event.

    Exact Turn and item identities remain process-local so consumers can reject
    stale events and deduplicate stable answers. Activity strips item identities;
    answers preserve their identity and full text. Neither exposes tool payloads.
    """

    if type(notification) is not Notification:
        raise TurnActivityProjectionUnavailable(
            "native Turn notification item shape changed"
        )
    _validate_exact_id(expected_thread_id, label="Thread")
    if expected_turn_id is not None:
        _validate_exact_id(expected_turn_id, label="Turn")

    method = notification.method
    payload = notification.payload
    if method == _TURN_STARTED_METHOD:
        if type(payload) is not TurnStartedNotification:
            raise TurnActivityProjectionUnavailable("Turn started payload shape changed")
        turn_id = _turn_identity(payload.thread_id, payload.turn.id, expected_thread_id)
        if turn_id is None:
            return TurnActivityNotificationProjection()
        return TurnActivityNotificationProjection(turn_id=turn_id, turn_started=True)
    if method == _TURN_COMPLETED_METHOD:
        if type(payload) is not TurnCompletedNotification:
            raise TurnActivityProjectionUnavailable("Turn completed payload shape changed")
        turn_id = _turn_identity(payload.thread_id, payload.turn.id, expected_thread_id)
        if turn_id is None or (
            expected_turn_id is not None and turn_id != expected_turn_id
        ):
            return TurnActivityNotificationProjection()
        return TurnActivityNotificationProjection(turn_id=turn_id, turn_completed=True)
    if method == _PLAN_METHOD:
        if type(payload) is not TurnPlanUpdatedNotification:
            raise TurnActivityProjectionUnavailable("Turn plan payload shape changed")
        turn_id = _turn_identity(payload.thread_id, payload.turn_id, expected_thread_id)
        if turn_id is None or (
            expected_turn_id is not None and turn_id != expected_turn_id
        ):
            return TurnActivityNotificationProjection()
        return TurnActivityNotificationProjection(
            turn_id=turn_id,
            plan_updated=True,
            steps=project_plan_steps(payload.plan),
        )
    if method not in {_ITEM_STARTED_METHOD, _ITEM_COMPLETED_METHOD}:
        return TurnActivityNotificationProjection()

    expected_payload_type = (
        ItemStartedNotification
        if method == _ITEM_STARTED_METHOD
        else ItemCompletedNotification
    )
    if type(payload) is not expected_payload_type:
        raise TurnActivityProjectionUnavailable("Turn item payload shape changed")
    turn_id = _turn_identity(payload.thread_id, payload.turn_id, expected_thread_id)
    if turn_id is None or (
        expected_turn_id is not None and turn_id != expected_turn_id
    ):
        return TurnActivityNotificationProjection()
    if type(payload.item) is not ThreadItem:
        raise TurnActivityProjectionUnavailable("native Thread item shape changed")
    completed = method == _ITEM_COMPLETED_METHOD
    event_timestamp_ms = payload.completed_at_ms if isinstance(payload, ItemCompletedNotification) else payload.started_at_ms
    if (
        isinstance(event_timestamp_ms, bool)
        or not isinstance(event_timestamp_ms, int)
        or event_timestamp_ms < 0
    ):
        raise TurnActivityProjectionUnavailable(
            "native Turn item lifecycle timestamp changed"
        )
    event = _project_item(
        payload.item.root,
        completed=completed,
        event_timestamp_ms=event_timestamp_ms,
        progress_card_settings=progress_card_settings,
    )
    try:
        partial_answer = (
            project_partial_answer(
                payload.item.root, thread_id=expected_thread_id, turn_id=turn_id,
            ) if completed else None
        )
    except ValueError as error:
        raise TurnActivityProjectionUnavailable(
            "native partial answer identity changed"
        ) from error
    return TurnActivityNotificationProjection(
        turn_id=turn_id,
        event=event,
        question=project_question(payload.item.root) if completed else None,
        partial_answer=partial_answer,
    )


def project_question(item: object) -> QuestionRequest | None:
    """Project the native user-facing question fields, independently of Activity.

    Delivery and phase describe the message, not whether its structured questions
    should be shown. Preserve full question/option text for the answer protocol.
    """

    if type(item) is not AgentMessageThreadItem or not item.questions:
        return None
    if type(item.questions) is not list:
        raise TurnActivityProjectionUnavailable("native questions shape changed")
    try:
        _validate_exact_id(item.id, label="item")
    except ValueError as error:
        raise TurnActivityProjectionUnavailable("native question item ID changed") from error
    questions: list[UserQuestion] = []
    for question in item.questions:
        if (
            type(question) is not AsyncUserInputQuestion
            or not isinstance(question.title, str)
            or not question.title.strip()
            or (
                question.options is not None
                and (
                    type(question.options) is not list
                    or any(not isinstance(option, str) for option in question.options)
                )
            )
        ):
            raise TurnActivityProjectionUnavailable("native question fields changed")
        questions.append(UserQuestion(question.title, tuple(question.options or ())))
    return QuestionRequest(item.id, tuple(questions))


def project_plan_steps(items: object) -> tuple[TurnPlanStepSnapshot, ...]:
    if not isinstance(items, list):
        raise TurnActivityProjectionUnavailable("native Turn plan is not a list")
    steps: list[TurnPlanStepSnapshot] = []
    for item in items:
        if type(item) is not TurnPlanStep:
            raise TurnActivityProjectionUnavailable("native Turn plan step shape changed")
        step = item.step
        if not isinstance(step, str) or not step.strip():
            raise TurnActivityProjectionUnavailable("native Turn plan step is empty")
        status = getattr(item.status, "value", None)
        try:
            mapped = TurnPlanStepState(status)
        except (TypeError, ValueError) as error:
            raise TurnActivityProjectionUnavailable(
                "native Turn plan step status changed"
            ) from error
        safe_step = sanitize_activity_text(step)
        if safe_step is None:
            raise TurnActivityProjectionUnavailable("native Turn plan step is empty")
        steps.append(TurnPlanStepSnapshot(step=safe_step, status=mapped))
    return tuple(steps)


def _project_item(
    item: object,
    *,
    completed: bool,
    event_timestamp_ms: int,
    progress_card_settings: ProgressCardSettings,
) -> TurnActivityEvent | None:
    lifecycle_status = (
        TurnActivityStatus.COMPLETED
        if completed
        else TurnActivityStatus.IN_PROGRESS
    )
    if type(item) is AgentMessageThreadItem:
        if not completed or item.phase is not MessagePhase.commentary:
            return None
        text = sanitize_activity_text(
            item.text, limit=progress_card_settings.commentary_max_chars,
        )
        if text is None:
            return None
        return TurnActivityEvent(
            item_id=item.id,
            kind=TurnActivityKind.COMMENTARY,
            status=TurnActivityStatus.COMPLETED,
            event_timestamp_ms=event_timestamp_ms,
            text=text,
        )
    if type(item) is CommandExecutionThreadItem:
        return _status_event(
            item.id,
            TurnActivityKind.COMMAND,
            item.status,
            lifecycle_status,
            event_timestamp_ms=event_timestamp_ms,
            text=_command_activity_summary(
                item, limit=progress_card_settings.operation_max_chars,
            ),
        )
    if type(item) is McpToolCallThreadItem:
        return _status_event(
            item.id,
            TurnActivityKind.TOOL,
            item.status,
            lifecycle_status,
            event_timestamp_ms=event_timestamp_ms,
            text=_tool_name(item.tool),
        )
    if type(item) is DynamicToolCallThreadItem:
        tool = _tool_name(item.tool)
        namespace = item.namespace
        if namespace:
            namespace = _tool_name(namespace)
            tool = f"{namespace}.{tool}"
        return _status_event(
            item.id,
            TurnActivityKind.TOOL,
            item.status,
            lifecycle_status,
            event_timestamp_ms=event_timestamp_ms,
            text=tool,
        )
    if type(item) is SleepThreadItem:
        # Persistent Turns wait through the native sleep tool. Show only its
        # tool name; the requested duration is a tool argument and stays out.
        return _status_event(
            item.id,
            TurnActivityKind.TOOL,
            None,
            lifecycle_status,
            event_timestamp_ms=event_timestamp_ms,
            text="sleep",
        )
    if type(item) is FileChangeThreadItem:
        return _status_event(
            item.id,
            TurnActivityKind.FILE_CHANGE,
            item.status,
            lifecycle_status,
            event_timestamp_ms=event_timestamp_ms,
            text=_file_change_activity_summary(
                item, limit=progress_card_settings.operation_max_chars,
            ),
            count=len(item.changes),
        )
    if type(item) is WebSearchThreadItem:
        return TurnActivityEvent(
            item.id,
            TurnActivityKind.WEB_SEARCH,
            lifecycle_status,
            event_timestamp_ms,
            text=_web_search_activity_summary(
                item, limit=progress_card_settings.operation_max_chars,
            ),
        )
    if type(item) is ImageGenerationThreadItem or type(item) is FileIdThreadItem or type(item) is ImageViewThreadItem:
        # Generated images arrive inline (``result``) or, once App Server has
        # stored them as attachments, by ``fileId``. Both are one image step.
        status = None if isinstance(item, ImageViewThreadItem) else item.status
        return _status_event(
            item.id,
            TurnActivityKind.IMAGE,
            status,
            lifecycle_status,
            event_timestamp_ms=event_timestamp_ms,
        )
    if type(item) is CollabAgentToolCallThreadItem:
        count = max(len(item.receiver_thread_ids), len(item.agents_states), 1)
        return _status_event(
            item.id,
            TurnActivityKind.SUBAGENT,
            item.status,
            lifecycle_status,
            event_timestamp_ms=event_timestamp_ms,
            count=count,
        )
    if type(item) is SubAgentActivityThreadItem:
        # The SDK emits started/completed item envelopes for these activity
        # records. A completed child must not briefly appear to be running
        # when its activity record first arrives.
        status = {
            "interrupted": TurnActivityStatus.INTERRUPTED,
            "completed": TurnActivityStatus.COMPLETED,
        }.get(getattr(item.kind, "value", ""), lifecycle_status)
        return TurnActivityEvent(
            item.id,
            TurnActivityKind.SUBAGENT,
            status,
            event_timestamp_ms,
        )
    if type(item) is EnteredReviewModeThreadItem or type(item) is ExitedReviewModeThreadItem:
        return TurnActivityEvent(
            item.id,
            TurnActivityKind.REVIEW,
            lifecycle_status,
            event_timestamp_ms,
        )
    if type(item) is ContextCompactionThreadItem:
        return TurnActivityEvent(
            item.id,
            TurnActivityKind.COMPACTION,
            lifecycle_status,
            event_timestamp_ms,
        )
    return None


def _status_event(
    item_id: str,
    kind: TurnActivityKind,
    native_status: object,
    lifecycle_status: TurnActivityStatus,
    *,
    event_timestamp_ms: int,
    text: str | None = None,
    count: int = 1,
) -> TurnActivityEvent:
    value = getattr(native_status, "value", native_status)
    try:
        status = TurnActivityStatus(value)
    except (TypeError, ValueError):
        status = lifecycle_status
    return TurnActivityEvent(
        item_id,
        kind,
        status,
        event_timestamp_ms,
        text=text,
        count=count,
    )


def _command_activity_summary(item: CommandExecutionThreadItem, *, limit: int) -> str:
    summary = None
    # commandActions is Codex's best-effort classification. Do not build a
    # second shell parser, infer purposes, or summarize composite commands.
    if len(item.command_actions) == 1:
        action = item.command_actions[0].root
        if type(action) is ReadCommandAction and action.path.root.strip():
            summary = operation_summary("读取文件", action.path.root, limit=limit)
        elif (
            type(action) is ListFilesCommandAction
            and action.path
            and action.path.strip()
        ):
            summary = operation_summary("列出文件", action.path, limit=limit)
        elif type(action) is SearchCommandAction and (
            (action.query and action.query.strip()) or (action.path and action.path.strip())
        ):
            summary = operation_summary("搜索内容", action.query, action.path, limit=limit)
    if summary is None:
        summary = operation_summary("执行命令", item.command, limit=limit)
    if item.exit_code is not None and item.exit_code != 0:
        suffix = f" · 退出码 {item.exit_code}"
        summary = (
            bounded_activity_text(summary, max(1, limit - len(suffix)))
            + suffix
        )
    return summary


def _file_change_activity_summary(item: FileChangeThreadItem, *, limit: int) -> str | None:
    if not item.changes:
        return None
    labels = {"add": "新增", "delete": "删除", "update": "更新"}
    changes = []
    for change in item.changes[:3]:
        kind = change.kind.root
        label = labels.get(kind.type, "修改")
        path = change.path
        if kind.type == "update" and kind.move_path:
            path += f" → {kind.move_path}"
        safe_path = sanitize_activity_operation_text(path, limit=limit)
        changes.append(f"{label} {safe_path}" if safe_path else label)
    detail = "、".join(changes) + ("、…" if len(item.changes) > 3 else "")
    return operation_summary("修改文件", detail, limit=limit)


def _web_search_activity_summary(item: WebSearchThreadItem, *, limit: int) -> str:
    action = item.action.root if item.action is not None else None
    if type(action) is OpenPageWebSearchAction:
        return operation_summary("打开网页", action.url or item.query, limit=limit)
    if type(action) is FindInPageWebSearchAction:
        return operation_summary(
            "查找网页内容", action.pattern, action.url or item.query, limit=limit,
        )
    if type(action) is SearchWebSearchAction:
        queries = [query for query in (action.queries or ()) if query.strip()]
        if queries:
            detail = "、".join(
                sanitize_activity_operation_text(query, limit=limit) or ""
                for query in queries[:3]
            ) + ("、…" if len(queries) > 3 else "")
            return operation_summary("搜索网页", detail, limit=limit)
        return operation_summary("搜索网页", action.query or item.query, limit=limit)
    return operation_summary("搜索网页", item.query, limit=limit)


def _tool_name(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise TurnActivityProjectionUnavailable("native tool name shape changed")
    return value


def _turn_identity(
    actual_thread_id: object,
    actual_turn_id: object,
    expected_thread_id: str,
) -> str | None:
    if actual_thread_id != expected_thread_id:
        return None
    if not isinstance(actual_turn_id, str) or not actual_turn_id:
        raise TurnActivityProjectionUnavailable("native Turn ID shape changed")
    return actual_turn_id


def goal_reply_activity(snapshot: GoalActivitySnapshot) -> TurnActivitySnapshot:
    return TurnActivitySnapshot(
        binding_id=snapshot.binding_id, thread_id=snapshot.thread_id,
        turn_id=snapshot.logical_turn_id, revision=snapshot.revision,
        state=(
            ActiveState.OBSERVATION_UNAVAILABLE if snapshot.state is GoalOperationState.UNKNOWN
            else ActiveState.STOPPING if snapshot.state is GoalOperationState.PAUSING
            else ActiveState.RUNNING
        ),
        steer_count=0, plan_available=snapshot.plan_available,
        plan_generated=snapshot.plan_generated, plan_may_be_stale=False,
        physical_turn_id=snapshot.physical_turn_id,
        process_items=snapshot.process_items,
        steps=snapshot.steps, commentary=snapshot.commentary,
        operations=snapshot.operations, partial_answers=snapshot.partial_answers,
        progress_card_settings=snapshot.progress_card_settings,
    )
