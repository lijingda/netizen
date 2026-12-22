"""Route the existing Codex consumer into the ordinary and feature-specific sinks."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import cache

from ...channel.reply_events import (
    CompletionKind, FeatureCompletion, PresentationKey, ReplyTarget, RunEnded, TurnResult, terminal_view,
)
from ...completion_mention import valid_completion_mention_user_id
from ...domain import ScheduledBindingOrigin, ScheduledOrigin, SessionAgentOrigin
from ...error_messages import describe_error
from ...file_evidence import FileEvidence
from ...ordinary_sessions import OrdinaryCompletionHandler, OrdinaryConclusion
from .activity import goal_reply_activity
from .contracts import CompletionHandler, RuntimeOutcome
from .errors import native_turn_failure
from .files import completed_file_evidence
from ..contracts import (
    GoalOutcome,
    GoalFinalizationStatus, GoalStateUnknown, SideTurnOutcome, TerminalStateUnknown,
    TurnObservationUnavailableOutcome, TurnOutcome,
)

CodexFeatureEvent = FeatureCompletion


def native_failure_detail(result: object | None) -> str | None:
    error = getattr(result, "error", None)
    return describe_error(native_turn_failure(error)) if error is not None else None


def outcome_file_evidence(outcome: TurnOutcome | SideTurnOutcome | GoalOutcome) -> FileEvidence:
    if isinstance(outcome, GoalOutcome):
        if outcome.final_physical_turn_id is None or outcome.final_turn_status != "completed":
            return FileEvidence()
        return completed_file_evidence(
            final_items=outcome.final_items, children=outcome.patch_children, turn_diff=outcome.turn_diff,
        )
    if outcome.error is not None or outcome.status != "completed":
        return FileEvidence()
    return completed_file_evidence(
        outcome.result, children=outcome.patch_children,
        turn_diff=outcome.turn_diff if isinstance(outcome, TurnOutcome) else None,
    )


def lazy_file_evidence(outcome: TurnOutcome | SideTurnOutcome | GoalOutcome) -> Callable[[], FileEvidence]:
    @cache
    def read() -> FileEvidence:
        return outcome_file_evidence(outcome)

    return read


def ordinary_conclusion(turn: TurnOutcome) -> OrdinaryConclusion:
    return OrdinaryConclusion(
        binding_id=turn.binding_id, thread_id=turn.thread_id, turn_id=turn.turn_id,
        owner_id=turn.owner_id, origin=turn.origin, status=turn.status,
        final_response=turn.final_response, file_evidence=lazy_file_evidence(turn), cwd=turn.cwd,
        execution_unknown=isinstance(turn.error, TerminalStateUnknown),
        error_detail=describe_error(turn.error) if turn.error is not None else None,
        native_failure_detail=native_failure_detail(turn.result),
        background_cleanup_requested=turn.background_cleanup_requested,
        task_feedback=turn.task_feedback, feedback_revision=turn.feedback_revision,
        activity=turn.activity, partial_answers=turn.partial_answers,
    )


def _task_has_error(outcome: OrdinaryConclusion | SideTurnOutcome | TurnOutcome) -> bool:
    if isinstance(outcome, OrdinaryConclusion):
        return outcome.error_detail is not None
    return outcome.error is not None


def _task_interruption_text(outcome: OrdinaryConclusion | SideTurnOutcome) -> str:
    if outcome.background_cleanup_requested:
        message = (
            "Codex Turn 已中断；已请求清理该 Thread 中已登记的后台终端。"
            "前台工具进程不受此接口保证，可能仍在运行。"
        )
    else:
        message = (
            "Codex Turn 已中断；本服务未请求清理已登记的后台终端。"
            "前台工具进程可能仍在运行。"
        )
    detail = (outcome.native_failure_detail if isinstance(outcome, OrdinaryConclusion)
              else native_failure_detail(outcome.result))
    if detail is not None:
        message += f"\n中断原因：{detail}"
    return message


def _task_failure_text(outcome: OrdinaryConclusion | SideTurnOutcome, *, goal: bool) -> str:
    if isinstance(outcome, OrdinaryConclusion):
        detail = outcome.error_detail or outcome.native_failure_detail
    elif outcome.error is not None:
        detail = describe_error(outcome.error)
    else:
        detail = native_failure_detail(outcome.result)
    if detail is None:
        detail = describe_error(RuntimeError(outcome.final_response or f"Codex Turn 状态为 {outcome.status!r}。"))
    message = f"任务未完成：{detail}"
    if not goal and isinstance(outcome, OrdinaryConclusion) and outcome.status == "failed":
        message += (
            "\n本轮已结束，原会话及上下文仍保留；"
            "可发送“继续”或调整 /config 后重试。"
        )
    elif isinstance(outcome, SideTurnOutcome) and outcome.status == "failed":
        message += "\n本轮已结束，可发送“继续”重试。"
    return message


def outcome_completion_mention_user_id(
    outcome: OrdinaryConclusion | SideTurnOutcome | TurnOutcome,
) -> str | None:
    """Mention the captured task initiator once, only on a known task ending.

    Completion origins may be bot-authored Side seeds or Goal cards. The native
    operation's owner is captured at admission and is unchanged by steer.
    Scheduled initial Turns have an automatic owner, not a human addressee.
    """
    if (
        not outcome.task_feedback.completion_mention_enabled
        or isinstance(outcome.origin, (ScheduledOrigin, ScheduledBindingOrigin, SessionAgentOrigin))
        or outcome.background_cleanup_requested
    ):
        return None
    if isinstance(outcome, SideTurnOutcome) and (
        outcome.error is not None or outcome.stop_requested
    ):
        # A failed terminal carries result.error. A stream error leaves execution unknown.
        return None
    elif outcome.status == "interrupted" or (
        not _task_has_error(outcome) and outcome.status not in {"completed", "failed"}
    ):
        return None
    return valid_completion_mention_user_id(outcome.owner_id)


def _goal_turn_id(outcome: GoalOutcome) -> str:
    return outcome.logical_turn_id or outcome.final_physical_turn_id or "goal"


def _reply_target(outcome: OrdinaryConclusion | TurnOutcome | SideTurnOutcome | GoalOutcome) -> ReplyTarget:
    if isinstance(outcome, GoalOutcome):
        key = PresentationKey(outcome.binding_id, outcome.thread_id, _goal_turn_id(outcome))
    elif isinstance(outcome, SideTurnOutcome):
        key = PresentationKey(outcome.side_id, outcome.thread_id, outcome.turn_id, side=True)
    else:
        key = PresentationKey(outcome.binding_id, outcome.thread_id, outcome.turn_id)
    return ReplyTarget(key, outcome.origin)


def goal_conclusion(outcome: GoalOutcome) -> OrdinaryConclusion:
    # The SDK logical stream is one reply lifecycle. Its identifier is only
    # the presenter key; Files always retain the verified final physical ID.
    terminal = outcome.final_physical_turn_id is not None and outcome.final_turn_status in {
        "completed",
        "interrupted",
        "failed",
    }
    response = outcome.final_response if terminal else None
    error = outcome.error or (None if terminal else GoalStateUnknown("Goal 终态尚未确认。"))
    if terminal:
        # An uncertain control receipt must not hide an independently
        # confirmed final answer, nor reinterpret its files as logical-ID files.
        notices = []
        if error is not None:
            notices.append(f"Goal 操作结果未确认：{describe_error(error)}")
            error = None
        if outcome.finalization is GoalFinalizationStatus.UNKNOWN:
            detail = (
                describe_error(outcome.finalization_error)
                if outcome.finalization_error
                else "自动结束结果未确认"
            )
            notices.append(f"Goal 已完成，但自动结束结果未确认：{detail}")
        if notices:
            response = "\n\n".join(filter(None, [response, *notices]))
    return OrdinaryConclusion(
        binding_id=outcome.binding_id,
        thread_id=outcome.thread_id,
        turn_id=_goal_turn_id(outcome),
        owner_id=outcome.owner_id,
        origin=outcome.origin,
        cwd=outcome.cwd,
        status=outcome.final_turn_status if terminal else None,
        final_response=response,
        error_detail=describe_error(error) if error is not None else None,
        native_failure_detail=outcome.native_failure_detail if terminal else None,
        execution_unknown=not terminal and isinstance(outcome.error, (GoalStateUnknown, TerminalStateUnknown)),
        background_cleanup_requested=outcome.background_cleanup_requested,
        task_feedback=(
            outcome.task_feedback
            if terminal and outcome.error is None
            else replace(outcome.task_feedback, completion_mention_enabled=False)
        ),
        feedback_revision=outcome.feedback_revision,
        activity=None if outcome.activity is None else goal_reply_activity(outcome.activity),
        partial_answers=outcome.partial_answers,
    )


def codex_result(native: OrdinaryConclusion | SideTurnOutcome | GoalOutcome) -> TurnResult:
    if isinstance(native, GoalOutcome):
        outcome: OrdinaryConclusion | SideTurnOutcome = goal_conclusion(native)
    else:
        outcome = native
    target = _reply_target(native)
    key = target.key
    notice = outcome.terminal_notice if isinstance(outcome, OrdinaryConclusion) else None
    status, content = terminal_view(
        outcome.status, _task_has_error(outcome),
        failure=lambda: notice or _task_failure_text(outcome, goal=isinstance(native, GoalOutcome)),
        interruption=lambda: notice or _task_interruption_text(outcome),
        answer=outcome.final_response, empty="任务已结束，未产生文本回复。",
    )
    if isinstance(native, OrdinaryConclusion):
        evidence = native.file_evidence
    else:
        evidence = lazy_file_evidence(native)
    # The existing Goal tap attributes these items to this exact stream. Only
    # their display key is shared; item identity retains the native physical ID.
    parts = tuple(
        target.partial(p, presentation_id=key.turn_id if isinstance(native, GoalOutcome) else None)
        for p in outcome.partial_answers
    )
    return TurnResult(
        target=target,
        execution_unknown=outcome.execution_unknown,
        status=status,
        content=content,
        final_response=outcome.final_response,
        task_feedback=outcome.task_feedback,
        cwd=outcome.cwd,
        activity=outcome.activity,
        partials=parts,
        file_evidence=evidence,
        file_binding_id=outcome.parent_binding_id if isinstance(outcome, SideTurnOutcome) else outcome.binding_id,
        physical_turn_id=(native.final_physical_turn_id or key.turn_id)
        if isinstance(native, GoalOutcome)
        else key.turn_id,
        allow_suppression=not isinstance(native, GoalOutcome)
        or (
            native.error is None
            and native.finalization_error is None
            and native.finalization is not GoalFinalizationStatus.UNKNOWN
        ),
        end=RunEnded(target, status, outcome_completion_mention_user_id(outcome)),
    )


def codex_completion_handler(
    ordinary: OrdinaryCompletionHandler,
    feature: Callable[[CodexFeatureEvent], Awaitable[None]],
    projection_failed: Callable[[ReplyTarget, CompletionKind], Awaitable[None]],
) -> CompletionHandler:
    async def dispatch(outcome: RuntimeOutcome) -> None:
        if isinstance(outcome, TurnOutcome):
            try:
                conclusion = ordinary_conclusion(outcome)
            except BaseException:
                await projection_failed(_reply_target(outcome), "ordinary")
                raise
            await ordinary(conclusion)
        elif isinstance(outcome, (GoalOutcome, SideTurnOutcome)):
            try:
                result = codex_result(outcome)
            except BaseException:
                await projection_failed(_reply_target(outcome), "feature")
                raise
            await feature(result)
        elif isinstance(outcome, TurnObservationUnavailableOutcome):
            await ordinary(outcome)
        else:
            await feature(outcome)

    return dispatch
