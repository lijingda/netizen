from __future__ import annotations

import asyncio
import itertools
import tempfile
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from openai_codex import (
    AsyncTurnHandle,
    CodexError,
    ExternalMessage,
    ImageInput,
    InternalRpcError,
    InvalidParamsError,
    InvalidRequestError,
    MethodNotFoundError,
    ServerBusyError,
    SkillInput,
    TextInput,
    TransportClosedError,
)
from openai_codex.generated.v2_all import ItemCompletedNotification
from openai_codex.types import (
    Notification,
    ThreadItem,
    ThreadTokenUsageUpdatedNotification,
    Turn,
    TurnCompletedNotification,
    TurnError,
)

from netizen_cli.runtime.codex.native_inputs import CodexSkillSelection
from netizen_cli.bindings import (
    BindingConflict,
    BindingNotFound,
    BindingStore,
    BindingTaskFeedback,
    BindingTurnSettings,
    SideTopicState,
)
from netizen_cli.runtime.codex.runtime import (
    ActiveState,
    ExternalGoalActive,
    GoalFinalizationStatus,
    GoalNotFound,
    GoalOperationState,
    GoalStateUnknown,
    NativeThreadCatalogState,
    NativeThreadMetadata,
    CompactionFailed,
    CompactionOutcome,
    CompactionStateUnknown,
    ContextWindowUsage,
    ContextBoundaryCommitFailed,
    ContextAnchorRequired,
    ContextCursorCommit,
    CodexRuntime,
    RuntimeClosed,
    ScheduledTurnReadError,
    ReleaseDisposition,
    SideCloseFailed,
    SideSessionConflict,
    SideSessionState,
    SideStartFailed,
    SideTurnActivitySnapshot,
    SideTurnOutcome,
    SkillReferenceError,
    SubmissionAdmission,
    SteerRace,
    StopDisposition,
    SubmitDisposition,
    TerminalCleanupFailed,
    ThreadActivityChanged,
    ThreadActivityDiscardedOutcome,
    ThreadCompactStartFailed,
    ThreadCompacting,
    ThreadDeleteUnavailable,
    ThreadDeleteTargetChanged,
    ThreadGoalActive,
    ThreadBackgroundTerminalsActive,
    ThreadCatalogDeadlineExceeded,
    ThreadCatalogError,
    ThreadLifecycleError,
    ThreadLifecycleState,
    ThreadLifecycleStateUnknown,
    ThreadNotMaterialized,
    ThreadOccupied,
    InputTooLarge,
    ModelProviderRejected,
    ThreadReleaseError,
    ThreadRestoreRejected,
    ThreadRunningConfiguration,
    ThreadSubscriptionState,
    ThreadStopping,
    TurnInterruptFailed,
    TurnObservationUnavailable,
    TurnObservationUnavailableOutcome,
    TurnStartFailed,
    TurnOutcome,
)
from netizen_cli.domain import (
    FeishuScope,
    MentionContextMode,
    MessageContextAnchor,
    ScopeKind,
)
from netizen_cli.model_settings import DEFAULT_EFFORT_ID, ModelCatalogError
from netizen_cli.runtime.codex.channel import codex_channel_modules
from netizen_cli.runtime.codex.ordinary import CodexOrdinarySessions
from netizen_cli.channel_app import ChannelApplication
from netizen_cli.channel.reply_suppression import ReplySuppression
from netizen_cli.runtime.codex.sdk_gap_adapter import (
    DiscoveredSkill,
    GoalMutationRejected,
    GoalMutationStateUnknown,
    GoalPauseAck,
    GoalStatus,
    GoalStreamTerminal,
    SkillCatalogSnapshot,
    ThreadDeleteRejected,
    ThreadUnsubscribeStateUnknown,
    ThreadUnsubscribeStatus,
)
from netizen_cli.runtime.contracts import GoalOutcome, GoalSnapshot, TaskPatchChildren, TurnPatchBatch
from netizen_cli.partial_answers import PartialAnswer
from netizen_cli.prompt_inputs import PreparedPrompt, PromptImage
from netizen_cli.runtime.codex.turn_plan_observer import (
    TurnActivityObservation,
    TurnPlanStepSnapshot,
    TurnPlanStepState,
)
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.turn_activity import (
    SIDE_ACTIVITY_QUEUE_HIGH_WATER,
    TurnActivityEvent,
    TurnActivityKind,
    TurnActivityNotificationProjection,
    TurnActivityStatus,
)
from netizen_cli.user_questions import (
    BindingQuestionTarget,
    QuestionRequest,
    SideQuestionTarget,
    UserQuestion,
)


# Allow expected asynchronous progress on busy CI runners.
EXPECTED_PROGRESS_TIMEOUT = 5.0


@dataclass
class FakeStatus:
    value: str


_STREAM_END = object()


def reply_suppression_app(runtime, store, app_id):
    from netizen_cli.backends import BackendPolicy

    suppression = ReplySuppression()
    runtime.set_input_received_handler(suppression.discard_physical_turn)
    return SimpleNamespace(
        _modules=codex_channel_modules(runtime), _ordinary=CodexOrdinarySessions(runtime),
        _bindings=store, _app_id=app_id,
        _reply_suppression=suppression, _policy=BackendPolicy("codex"),
    )


async def suppress_current_reply(app, thread_id, physical_turn_id):
    return await ChannelApplication.suppress_reply(
        app, source_thread_id=thread_id, source_turn_id=physical_turn_id,
    )


def provider_error() -> InvalidRequestError:
    return InvalidRequestError(-32600, "provider rejected", data={
        "type": "modelProviderMismatch", "modelProvider": "provider-a",
        "currentModelProvider": "provider-b",
    })


def oversized_error() -> InvalidParamsError:
    return InvalidParamsError(-32602, "opaque", data={
        "input_error_code": "input_too_large", "actual_chars": 12345, "max_chars": 6789,
    })


def input_rejections():
    return ((provider_error(), ModelProviderRejected), (oversized_error(), InputTooLarge))


def steer_failures():
    return (
        *input_rejections(),
        (InvalidParamsError(-32602, "input_too_large", data={}), InvalidParamsError),
        (TransportClosedError("steer response lost"), TransportClosedError),
    )


class FakeTurnHandle:
    def __init__(
        self,
        thread_id: str,
        turn_id: str,
        events: list[tuple[str, str]],
    ) -> None:
        self.thread_id = thread_id
        self.id = turn_id
        self.events = events
        self.steers: list[object] = []
        self.interrupt_count = 0
        self.complete_on_interrupt = True
        self.interrupt_errors: list[BaseException] = []
        self.record = SimpleNamespace(
            id=turn_id,
            status=FakeStatus("inProgress"),
            error=None,
            started_at=1,
            completed_at=None,
            duration_ms=None,
            items=[],
        )
        self.steer_error: BaseException | None = None
        self.steer_gate: asyncio.Event | None = None
        self.steer_started = asyncio.Event()
        self.run_calls = 0
        self.stream_calls = 0
        self.notifications: asyncio.Queue[object] = asyncio.Queue()

    async def steer(self, input: object) -> object:
        if self.steer_error is not None:
            raise self.steer_error
        self.steers.append(input)
        self.steer_started.set()
        if self.steer_gate is not None:
            await self.steer_gate.wait()
        return object()

    async def interrupt(self) -> object:
        self.events.append(("interrupt", self.thread_id))
        self.interrupt_count += 1
        if self.interrupt_errors:
            raise self.interrupt_errors.pop(0)
        if self.complete_on_interrupt:
            self.record.status.value = "interrupted"
            self.record.completed_at = 2
            self.notifications.put_nowait(_STREAM_END)
        return object()

    async def run(self) -> object:
        self.run_calls += 1
        # Use the public SDK collector, including its exception on failed Turns.
        return await AsyncTurnHandle.run(self)

    async def stream(self):
        self.stream_calls += 1
        while True:
            notification = await self.notifications.get()
            if notification is _STREAM_END:
                if self.record.status.value != "inProgress":
                    for item in self.record.items:
                        yield Notification("item/completed", ItemCompletedNotification(
                            threadId=self.thread_id, turnId=self.id, item=item, completedAtMs=2,
                        ))
                    yield Notification("turn/completed", TurnCompletedNotification(
                        threadId=self.thread_id,
                        turn=Turn.model_validate({
                            "id": self.id, "status": self.record.status.value, "items": [],
                            "error": self.record.error, "startedAt": self.record.started_at,
                            "completedAt": self.record.completed_at,
                        }),
                    ))
                return
            if isinstance(notification, BaseException):
                raise notification
            yield notification

    def complete(self, status: str = "completed", response: str | None = None) -> None:
        self.record.status.value = status
        self.record.completed_at = 2
        if status == "completed":
            self.record.items = [ThreadItem.model_validate({
                "type": "agentMessage", "id": f"answer-{self.id}",
                "text": response or f"done:{self.id}", "phase": "final_answer",
            })]
        self.notifications.put_nowait(_STREAM_END)

    def fail(self, message: str, code: str | None = None) -> None:
        self.record.status.value = "failed"
        self.record.error = TurnError.model_validate({"message": message, "codexErrorInfo": code})
        self.record.completed_at = 2
        self.notifications.put_nowait(_STREAM_END)


def token_usage_notification(
    *,
    thread_id: str = "native-1",
    turn_id: str = "turn-1",
    used_tokens: int = 25_000,
    lifetime_tokens: int = 90_000,
    context_window_tokens: int | None = 100_000,
) -> Notification:
    def breakdown(total_tokens: int) -> dict[str, int]:
        return {
            "cachedInputTokens": 1_000,
            "inputTokens": total_tokens - 2_000,
            "outputTokens": 1_000,
            "reasoningOutputTokens": 1_000,
            "totalTokens": total_tokens,
        }

    payload = ThreadTokenUsageUpdatedNotification.model_validate(
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "tokenUsage": {
                "last": breakdown(used_tokens),
                "total": breakdown(lifetime_tokens),
                "modelContextWindow": context_window_tokens,
            },
        }
    )
    return Notification("thread/tokenUsage/updated", payload)


def turn_diff_notification(
    diff: str,
    *,
    thread_id: str = "native-1",
    turn_id: str = "turn-1",
) -> Notification:
    return Notification(
        "turn/diff/updated",
        SimpleNamespace(
            thread_id=thread_id,
            turn_id=turn_id,
            diff=diff,
        ),
    )


def completed_file_change(item_id: str) -> ThreadItem:
    return ThreadItem.model_validate(
        {
            "type": "fileChange",
            "id": item_id,
            "status": "completed",
            "changes": [
                {
                    "path": f"{item_id}.txt",
                    "diff": "added line\n",
                    "kind": {"type": "add"},
                }
            ],
        }
    )


def completed_question(request: QuestionRequest) -> ThreadItem:
    return ThreadItem.model_validate(
        {
            "type": "agentMessage",
            "id": request.item_id,
            "text": "Choose before proceeding",
            "phase": "final_answer",
            "questions": [
                {"title": question.title, "options": list(question.options)}
                for question in request.questions
            ],
        }
    )


class FakeThread:
    def __init__(
        self,
        thread_id: str,
        codex: "FakeCodex",
        *,
        ephemeral: bool = False,
        forked_from_id: str | None = None,
    ) -> None:
        self.id = thread_id
        self.codex = codex
        self.ephemeral = ephemeral
        self.forked_from_id = forked_from_id

    async def turn(self, input: object, **kwargs: object) -> FakeTurnHandle:
        entered = self.codex.turn_entered.get(self.id)
        if entered is not None:
            entered.set()
        gate = self.codex.turn_gates.get(self.id)
        if gate is not None:
            await gate.wait()
        handle_thread_id = self.codex.handle_thread_id_override or self.id
        handle = FakeTurnHandle(
            handle_thread_id,
            f"turn-{len(self.codex.handles) + 1}",
            self.codex.events,
        )
        self.codex.turn_inputs.append((self.id, input))
        self.codex.turn_calls.append((self.id, input, kwargs))
        self.codex.handles.append(handle)
        if self.codex.turn_errors_after_start:
            raise self.codex.turn_errors_after_start.pop(0)
        if self.codex.complete_immediately:
            for notification in self.codex.immediate_notifications:
                handle.notifications.put_nowait(notification)
            handle.complete()
        return handle

    async def compact(self) -> object:
        self.codex.compact_calls.append(self.id)
        record = SimpleNamespace(
            id=f"compact-{len(self.codex.compact_records) + 1}",
            status=FakeStatus("inProgress"),
            error=None,
            started_at=1,
            completed_at=None,
            duration_ms=None,
            items=(
                [
                    SimpleNamespace(
                        root=SimpleNamespace(type="contextCompaction")
                    )
                ]
                if self.codex.compact_item_visible
                else []
            ),
        )
        self.codex.compact_records.append((self.id, record))
        if self.codex.compact_errors_after_start:
            raise self.codex.compact_errors_after_start.pop(0)
        if self.codex.complete_compact_immediately:
            record.status.value = "completed"
            record.completed_at = 2
        return object()

    async def set_name(self, name: str) -> object:
        self.codex.set_name_calls.append((self.id, name))
        if self.codex.set_name_errors:
            raise self.codex.set_name_errors.pop(0)
        return object()

    async def read(self, *, include_turns: bool = False) -> object:
        self.codex.read_calls.append((self.id, include_turns))
        scheduled_error = self.codex.read_errors_by_call.pop(
            len(self.codex.read_calls),
            None,
        )
        if scheduled_error is not None:
            raise scheduled_error
        if include_turns and self.codex.full_read_errors:
            raise self.codex.full_read_errors.pop(0)
        if self.codex.read_errors:
            raise self.codex.read_errors.pop(0)
        if self.codex.read_gate is not None:
            await self.codex.read_gate.wait()
        turns = [
            handle.record
            for handle in self.codex.handles
            if handle.thread_id == self.id
        ]
        turns.extend(
            record
            for thread_id, record in self.codex.compact_records
            if thread_id == self.id
        )
        turns.extend(
            record
            for thread_id, record in self.codex.goal_turns
            if thread_id == self.id
        )
        if include_turns and self.codex.omit_agent_items_full_reads > 0:
            self.codex.omit_agent_items_full_reads -= 1
            turns = [
                SimpleNamespace(
                    id=turn.id,
                    status=turn.status,
                    error=turn.error,
                    started_at=turn.started_at,
                    completed_at=turn.completed_at,
                    duration_ms=turn.duration_ms,
                    items=[],
                )
                for turn in turns
            ]
        if self.codex.read_statuses:
            status_type = self.codex.read_statuses.pop(0)
        else:
            status_type = (
                "active"
                if any(turn.status.value == "inProgress" for turn in turns)
                else "idle"
            )
        return SimpleNamespace(
            thread=SimpleNamespace(
                id=self.id,
                status=SimpleNamespace(root=SimpleNamespace(type=status_type)),
                turns=turns if include_turns else [],
                history_mode=self.codex.history_mode,
                ephemeral=self.ephemeral,
                forked_from_id=self.forked_from_id,
                path=f"/tmp/{self.id}.jsonl",
                cwd=self.codex.thread_cwds.get(self.id, str(Path.cwd())),
            )
        )


class FakeCodex:
    def __init__(self) -> None:
        self.next_thread = 1
        self.thread_cwds: dict[str, str] = {}
        self.start_kwargs: list[dict[str, object]] = []
        self.resume_calls: list[tuple[str, dict[str, object]]] = []
        self.turn_inputs: list[tuple[str, object]] = []
        self.turn_calls: list[tuple[str, object, dict[str, object]]] = []
        self.handles: list[FakeTurnHandle] = []
        self.complete_immediately = False
        self.immediate_notifications: list[object] = []
        self.read_calls: list[tuple[str, bool]] = []
        self.read_errors: list[BaseException] = []
        self.read_errors_by_call: dict[int, BaseException] = {}
        self.full_read_errors: list[BaseException] = []
        self.omit_agent_items_full_reads = 0
        self.history_mode = "paginated"
        self.read_statuses: list[str] = []
        self.read_gate: asyncio.Event | None = None
        self.events: list[tuple[str, str]] = []
        self.handle_thread_id_override: str | None = None
        self.resume_thread_id_override: str | None = None
        self.start_errors: list[BaseException] = []
        self.resume_errors: list[BaseException] = []
        self.resume_gate: asyncio.Event | None = None
        self.turn_errors_after_start: list[BaseException] = []
        self.compact_calls: list[str] = []
        self.compact_records: list[tuple[str, SimpleNamespace]] = []
        self.compact_errors_after_start: list[BaseException] = []
        self.complete_compact_immediately = False
        self.compact_item_visible = True
        self.goal_turns: list[tuple[str, SimpleNamespace]] = []
        self.model_response: object = SimpleNamespace(data=[])
        self.model_calls = 0
        self.thread_list_calls: list[dict[str, object]] = []
        self.thread_list_pages: list[object] = [
            SimpleNamespace(data=[], next_cursor=None)
        ]
        self.set_name_calls: list[tuple[str, str]] = []
        self.set_name_errors: list[BaseException] = []
        self.archive_calls: list[str] = []
        self.archive_errors: list[BaseException] = []
        self.unarchive_calls: list[str] = []
        self.unarchive_errors: list[BaseException] = []
        self.fork_calls: list[tuple[str, dict[str, object]]] = []
        self.fork_errors: list[BaseException] = []
        self.turn_entered: dict[str, asyncio.Event] = {}
        self.turn_gates: dict[str, asyncio.Event] = {}

    def finish_compaction(
        self,
        *,
        status: str = "completed",
        message: str | None = None,
    ) -> None:
        record = self.compact_records[-1][1]
        record.status.value = status
        record.completed_at = 2
        if status == "failed":
            record.error = SimpleNamespace(message=message or "compact failed")

    async def thread_start(self, **kwargs: object) -> FakeThread:
        self.start_kwargs.append(kwargs)
        if self.start_errors:
            raise self.start_errors.pop(0)
        thread = FakeThread(f"native-{self.next_thread}", self)
        self.thread_cwds[thread.id] = str(kwargs.get("cwd", Path.cwd()))
        self.next_thread += 1
        return thread

    async def thread_resume(self, thread_id: str, **kwargs: object) -> FakeThread:
        self.resume_calls.append((thread_id, kwargs))
        if self.resume_gate is not None:
            await self.resume_gate.wait()
        if self.resume_errors:
            raise self.resume_errors.pop(0)
        return FakeThread(self.resume_thread_id_override or thread_id, self)

    async def thread_list(self, **kwargs: object) -> object:
        self.thread_list_calls.append(kwargs)
        return self.thread_list_pages.pop(0)

    async def thread_archive(self, thread_id: str) -> object:
        self.archive_calls.append(thread_id)
        if self.archive_errors:
            raise self.archive_errors.pop(0)
        return object()

    async def thread_unarchive(self, thread_id: str) -> FakeThread:
        self.unarchive_calls.append(thread_id)
        if self.unarchive_errors:
            raise self.unarchive_errors.pop(0)
        return FakeThread(thread_id, self)

    async def thread_fork(
        self,
        thread_id: str,
        **kwargs: object,
    ) -> FakeThread:
        self.fork_calls.append((thread_id, kwargs))
        if self.fork_errors:
            raise self.fork_errors.pop(0)
        self.thread_cwds[f"side-{len(self.fork_calls)}"] = self.thread_cwds.get(thread_id, str(Path.cwd()))
        return FakeThread(
            f"side-{len(self.fork_calls)}",
            self,
            ephemeral=True,
            forked_from_id=thread_id,
        )

    async def models(self, *, include_hidden: bool = False) -> object:
        self.model_calls += 1
        self.last_include_hidden = include_hidden
        return self.model_response


class FakeTerminalCleanup:
    def __init__(self, events: list[tuple[str, str]]) -> None:
        self.events = events
        self.calls: list[str] = []
        self.failures: list[BaseException] = []

    async def clean_thread(self, thread_id: str) -> None:
        self.events.append(("cleanup", thread_id))
        self.calls.append(thread_id)
        if self.failures:
            raise self.failures.pop(0)


class FakeSideThreadControl:
    def __init__(self) -> None:
        self.inject_calls: list[str] = []
        self.inject_parents: dict[str, str] = {}
        self.unsubscribe_calls: list[str] = []
        self.inject_failures: list[BaseException] = []
        self.unsubscribe_failures: list[BaseException] = []
        self.unsubscribe_status = ThreadUnsubscribeStatus.UNSUBSCRIBED

    async def inject_boundary(self, thread_id: str, *, parent_thread_id: str) -> None:
        self.inject_calls.append(thread_id)
        self.inject_parents[thread_id] = parent_thread_id
        if self.inject_failures:
            raise self.inject_failures.pop(0)

    async def unsubscribe(self, thread_id: str) -> ThreadUnsubscribeStatus:
        self.unsubscribe_calls.append(thread_id)
        if self.unsubscribe_failures:
            raise self.unsubscribe_failures.pop(0)
        return self.unsubscribe_status


class FakeThreadSubscriptionControl:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.statuses: list[ThreadUnsubscribeStatus] = []
        self.errors: list[BaseException] = []
        self.entered = asyncio.Event()
        self.gate: asyncio.Event | None = None

    async def unsubscribe(self, thread_id: str) -> ThreadUnsubscribeStatus:
        self.calls.append(thread_id)
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.errors:
            raise self.errors.pop(0)
        if self.statuses:
            return self.statuses.pop(0)
        return ThreadUnsubscribeStatus.UNSUBSCRIBED


class FakeBackgroundTerminalInspector:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.results: list[bool] = []
        self.errors: list[BaseException] = []

    async def has_running(self, thread_id: str) -> bool:
        self.calls.append(thread_id)
        if self.errors:
            raise self.errors.pop(0)
        if self.results:
            return self.results.pop(0)
        return False


class FakeSkillCatalog:
    def __init__(self, skills: tuple[DiscoveredSkill, ...]) -> None:
        self.skills = skills
        self.errors: tuple[str, ...] = ()
        self.calls: list[tuple[Path, bool]] = []
        self.called = asyncio.Event()
        self.gate: asyncio.Event | None = None

    async def list(
        self,
        cwd: Path,
        *,
        force_reload: bool = True,
    ) -> SkillCatalogSnapshot:
        self.calls.append((cwd, force_reload))
        self.called.set()
        if self.gate is not None:
            await self.gate.wait()
        return SkillCatalogSnapshot(cwd.resolve(), self.skills, self.errors)


def fake_skills() -> tuple[DiscoveredSkill, ...]:
    return (
        DiscoveredSkill(
            "code-review",
            "/tmp/code-review/SKILL.md",
            True,
        ),
        DiscoveredSkill(
            "test-triage",
            "/tmp/test-triage/SKILL.md",
            True,
        ),
    )


def goal_snapshot(
    status: GoalStatus,
    *,
    objective: str = "ship safely",
    thread_id: str = "native-1",
    created_at: int = 1,
) -> GoalSnapshot:
    return GoalSnapshot(
        thread_id=thread_id,
        objective=objective,
        status=status,
        token_budget=None,
        tokens_used=1,
        time_used_seconds=1,
        created_at=created_at,
        updated_at=2,
    )


class FakeGoalHandle:
    def __init__(self, control: "FakeGoalControl", turn_id: str) -> None:
        self.control = control
        self.thread_id = "native-1"
        self.id = turn_id
        self.terminal = asyncio.Event()
        self.closed = False
        self.pause_calls = 0
        self.interrupt_calls = 0
        self.pause_errors: list[BaseException] = []
        self.pause_started = asyncio.Event()
        self.pause_gate: asyncio.Event | None = None
        self.terminal_logical_turn_id: str | None = None
        self.turn_diff: str | None = None
        self.activity_sink = None
        self.activity_updates: list[TurnActivityNotificationProjection] = []
        self.steers: list[tuple[str, object]] = []
        self.steer_error: BaseException | None = None
        self.steer_gate: asyncio.Event | None = None
        self.steer_started = asyncio.Event()
        self.steer_accept_before_wait = False
        self.wait_terminal_calls = 0
        self.record = SimpleNamespace(
            id=turn_id,
            status=FakeStatus("inProgress"),
            error=None,
            started_at=1,
            completed_at=None,
            duration_ms=None,
            items=[],
        )
        control.codex.goal_turns.append((self.thread_id, self.record))

    def fail_activity(self):
        sink, self.activity_sink = self.activity_sink, None
        sink(None)

    def current_physical_turn_id(self) -> str | None:
        return self.record.id if self.record.status.value == "inProgress" else None

    def is_finished(self) -> bool:
        return self.terminal.is_set()

    async def steer(self, input: object, *, expected_turn_id: str) -> object:
        self.steers.append((expected_turn_id, input))
        if self.steer_accept_before_wait:
            if self.current_physical_turn_id() != expected_turn_id:
                raise InvalidRequestError(-32600, "active Turn changed")
        self.steer_started.set()
        if self.steer_gate is not None:
            await self.steer_gate.wait()
        if self.steer_error is not None:
            raise self.steer_error
        if (
            not self.steer_accept_before_wait
            and self.current_physical_turn_id() != expected_turn_id
        ):
            raise InvalidRequestError(-32600, "active Turn changed")
        return SimpleNamespace(turn_id=expected_turn_id)

    async def wait_terminal(
        self, activity_sink=None, *, progress_card_settings=ProgressCardSettings(),
    ) -> GoalStreamTerminal:
        self.progress_card_settings = progress_card_settings
        self.wait_terminal_calls += 1
        self.activity_sink = activity_sink
        if activity_sink is not None:
            activity_sink(
                TurnActivityNotificationProjection(
                    turn_id=self.id,
                    turn_started=True,
                )
            )
            for update in self.activity_updates:
                activity_sink(update)
        await self.terminal.wait()
        self.activity_sink = None
        return GoalStreamTerminal(
            self.terminal_logical_turn_id or self.id,
            self.record.id,
            self.record.status.value,
            self.turn_diff,
        )

    def emit_activity(self, update: TurnActivityNotificationProjection) -> None:
        sink = self.activity_sink
        if sink is None:
            self.activity_updates.append(update)
        else:
            sink(update)

    async def pause(self) -> GoalPauseAck:
        self.pause_calls += 1
        self.pause_started.set()
        if self.pause_gate is not None:
            await self.pause_gate.wait()
        if self.pause_errors:
            raise self.pause_errors.pop(0)
        self.control.persisted = goal_snapshot(
            GoalStatus.PAUSED,
            objective=self.control.persisted.objective,
        )
        if self.current_physical_turn_id() is None:
            return GoalPauseAck(self.control.persisted, None, False)
        self.record.status.value = "interrupted"
        self.record.completed_at = 2
        self.terminal.set()
        return GoalPauseAck(self.control.persisted, self.record.id, True)

    async def aclose(self) -> None:
        self.closed = True
        self.terminal.set()

    async def interrupt(self) -> str | None:
        self.interrupt_calls += 1
        turn_id = self.current_physical_turn_id()
        self.record.status.value = "interrupted"
        self.record.completed_at = 2
        self.terminal.set()
        return turn_id

    def finish(
        self,
        *,
        goal_status: GoalStatus | None = GoalStatus.COMPLETE,
        turn_status: str = "completed",
        response: str = "goal done",
    ) -> None:
        if goal_status is not None:
            self.control.persisted = goal_snapshot(
                goal_status,
                objective=self.control.persisted.objective,
            )
        self.record.status.value = turn_status
        self.record.completed_at = 2
        self.record.items = [
            SimpleNamespace(
                root=SimpleNamespace(
                    type="agentMessage",
                    text=response,
                    phase=FakeStatus("final_answer"),
                )
            )
        ]
        self.terminal.set()

    def rollover(self, turn_id: str) -> None:
        self.record.status.value = "completed"
        self.record.completed_at = 2
        self.record = SimpleNamespace(
            id=turn_id,
            status=FakeStatus("inProgress"),
            error=None,
            started_at=2,
            completed_at=None,
            duration_ms=None,
            items=[],
        )
        self.control.codex.goal_turns.append((self.thread_id, self.record))


class FakeGoalControl:
    def __init__(self, codex: FakeCodex) -> None:
        self.codex = codex
        self.persisted: GoalSnapshot | None = None
        self.handles: list[FakeGoalHandle] = []
        self.get_calls: list[str] = []
        self.start_calls: list[tuple[str, str]] = []
        self.resume_calls: list[str] = []
        self.clear_calls: list[str] = []
        self.pause_calls: list[str] = []
        self.activate_calls: list[str] = []
        self.start_errors: list[BaseException] = []

    async def get(self, thread_id: str) -> GoalSnapshot | None:
        self.get_calls.append(thread_id)
        return self.persisted

    async def start(self, thread_id: str, objective: str) -> FakeGoalHandle:
        self.start_calls.append((thread_id, objective))
        if self.start_errors:
            raise self.start_errors.pop(0)
        self.persisted = goal_snapshot(GoalStatus.ACTIVE, objective=objective)
        handle = FakeGoalHandle(self, f"goal-turn-{len(self.handles) + 1}")
        self.handles.append(handle)
        return handle

    async def resume(self, thread_id: str) -> FakeGoalHandle:
        self.resume_calls.append(thread_id)
        assert self.persisted is not None
        self.persisted = goal_snapshot(
            GoalStatus.ACTIVE,
            objective=self.persisted.objective,
        )
        handle = FakeGoalHandle(self, f"goal-turn-{len(self.handles) + 1}")
        self.handles.append(handle)
        return handle

    async def clear(self, thread_id: str) -> bool:
        self.clear_calls.append(thread_id)
        self.persisted = None
        return True

    async def pause(self, thread_id: str) -> GoalSnapshot:
        self.pause_calls.append(thread_id)
        assert self.persisted is not None
        self.persisted = goal_snapshot(GoalStatus.PAUSED, objective=self.persisted.objective)
        return self.persisted

    async def activate(self, thread_id: str) -> GoalSnapshot:
        self.activate_calls.append(thread_id)
        assert self.persisted is not None
        self.persisted = goal_snapshot(GoalStatus.ACTIVE, objective=self.persisted.objective)
        return self.persisted


class FakeThreadDeleteControl:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.errors: list[BaseException] = []

    async def delete(self, thread_id: str) -> None:
        self.calls.append(thread_id)
        if self.errors:
            raise self.errors.pop(0)


class FakeTurnPlanObserver:
    def __init__(self) -> None:
        self.events: dict[str, list[tuple[str, str, object]]] = {}
        self.calls: list[tuple[str, str, int]] = []
        self.settings_calls: list[ProgressCardSettings] = []
        self.error: BaseException | None = None
        self.next_cursor_override: int | None = None
        self.retained_count_override: int | None = None

    def append(
        self,
        *,
        thread_id: str,
        turn_id: str,
        steps: tuple[TurnPlanStepSnapshot, ...],
    ) -> None:
        self.events.setdefault(turn_id, []).append((thread_id, "plan", steps))

    def append_activity(
        self,
        *,
        thread_id: str,
        turn_id: str,
        event: TurnActivityEvent,
    ) -> None:
        self.events.setdefault(turn_id, []).append((thread_id, "activity", event))

    def complete(self, *, thread_id: str, turn_id: str) -> None:
        self.events.setdefault(turn_id, []).append((thread_id, "terminal", None))

    def append_question(self, *, thread_id: str, turn_id: str, request) -> None:
        self.events.setdefault(turn_id, []).append((thread_id, "question", request))

    def append_partial(self, answer: PartialAnswer) -> None:
        self.events.setdefault(answer.turn_id, []).append((answer.thread_id, "partial", answer))

    def observe(
        self,
        *,
        thread_id: str,
        turn_id: str,
        after_cursor: int,
        progress_card_settings: ProgressCardSettings = ProgressCardSettings(),
    ) -> TurnActivityObservation:
        self.settings_calls.append(progress_card_settings)
        self.calls.append((thread_id, turn_id, after_cursor))
        if self.error is not None:
            raise self.error
        events = self.events.get(turn_id, [])
        latest_steps: tuple[TurnPlanStepSnapshot, ...] = ()
        latest_cursor: int | None = None
        activity_events: list[TurnActivityEvent] = []
        questions = []
        partial_answers = []
        turn_completed = False
        for cursor, (event_thread_id, kind, value) in enumerate(events, start=1):
            if cursor <= after_cursor or event_thread_id != thread_id:
                continue
            if kind == "plan":
                latest_steps = value
                latest_cursor = cursor
            elif kind == "activity":
                activity_events.append(value)
            elif kind == "question":
                questions.append(value)
            elif kind == "partial":
                partial_answers.append(value)
            elif kind == "terminal":
                turn_completed = True
        return TurnActivityObservation(
            next_cursor=(
                len(events)
                if self.next_cursor_override is None
                else self.next_cursor_override
            ),
            plan_updated=latest_cursor is not None,
            plan_cursor=latest_cursor,
            steps=latest_steps,
            events=tuple(activity_events),
            questions=tuple(questions),
            partial_answers=tuple(partial_answers),
            turn_completed=turn_completed,
            retained_count=(
                len(events)
                if self.retained_count_override is None
                else self.retained_count_override
            ),
        )


class SideRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.enterContext(patch("netizen_cli.runtime.limits.INTERRUPTION_CONFIRMATION_SECONDS", 0.001))
        self.next_id = 0

        def make_id() -> str:
            self.next_id += 1
            return f"record-{self.next_id}"

        self.store = BindingStore(id_factory=make_id)
        self.codex = FakeCodex()
        self.cleanup = FakeTerminalCleanup(self.codex.events)
        self.side_control = FakeSideThreadControl()
        self.outcomes: list[object] = []
        self.progress_card_defaults = ProgressCardSettings()

        async def capture(outcome: object) -> None:
            self.outcomes.append(outcome)

        self.runtime = CodexRuntime(
            codex=self.codex,
            bindings=self.store,
            terminal_cleanup=self.cleanup,
            side_boundary_control=self.side_control,
            thread_subscription_control=self.side_control,
            progress_card_defaults=lambda: self.progress_card_defaults,
            on_completion=capture,
            poll_interval_seconds=0,
            side_idle_seconds=60,
            automatic_thread_naming=False,
        )
        self.input_received = Mock()
        self.runtime.set_input_received_handler(self.input_received)
        self.cwd_context = tempfile.TemporaryDirectory()
        self.cwd = Path(self.cwd_context.name)
        self.scope = FeishuScope("cli_test", "oc_side", ScopeKind.DIRECT)
        self.store.bootstrap_project(alias="test", cwd=str(self.cwd))

    async def asyncTearDown(self) -> None:
        try:
            await self.runtime.interrupt_all()
        except BaseException:
            pass
        if not await self.runtime.wait_idle(timeout=0.1):
            await self.runtime.cancel_tasks()
        else:
            await self.runtime.cancel_tasks()
        self.store.close()
        self.cwd_context.cleanup()

    def materialized_binding(
        self,
        *,
        task_feedback: BindingTaskFeedback = BindingTaskFeedback(),
        native_thread_id: str = "native-parent",
    ):
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_owner",
            task_feedback=task_feedback,
        )
        self.store.assign_native_thread_id(binding.id, native_thread_id)
        self.codex.thread_cwds[native_thread_id] = str(self.cwd)
        return self.store.get(binding.id)

    async def open_side(self):
        binding = self.materialized_binding()
        return await self.open_side_for_binding(binding)

    async def open_side_for_binding(self, binding, *, source: str | None = None):
        self.codex.thread_cwds.setdefault(binding.native_thread_id, str(self.cwd))
        record = self.store.create_side_topic(
            app_id=self.scope.app_id,
            chat_id=self.scope.chat_id,
            source_message_id=source or f"om-source-{self.next_id}",
            parent_binding_id=binding.id,
            creator_id="ou_owner",
            requires_mention=False,
        )
        snapshot = await self.runtime.create_side(
            side_id=record.id,
            binding=binding,
            cwd=self.cwd,
            creator_id="ou_owner",
        )
        record = self.store.set_side_topic_root(record.id, f"om-root-{record.id}")
        topic_id = f"omt-{record.id}"
        snapshot = await self.runtime.attach_side_topic(
            side_id=record.id,
            topic_id=topic_id,
            root_message_id=record.root_message_id or "",
        )
        record = self.store.open_side_topic(record.id, topic_id)
        return binding, record, snapshot

    def install_model_catalog(self) -> object:
        effort = SimpleNamespace(value="dynamic-effort")
        self.codex.model_response = SimpleNamespace(
            data=[
                SimpleNamespace(
                    id="catalog-model",
                    model="wire-model",
                    display_name="Catalog Model",
                    description="dynamic",
                    is_default=True,
                    default_reasoning_effort=effort,
                    default_service_tier=None,
                    supported_reasoning_efforts=[
                        SimpleNamespace(
                            reasoning_effort=effort,
                            description="dynamic effort",
                        )
                    ],
                    service_tiers=[
                        SimpleNamespace(
                            id="priority-v2",
                            name="Fast v2",
                            description="dynamic tier",
                        )
                    ],
                )
            ],
            next_cursor=None,
        )
        return effort

    async def finish_side_turn(
        self,
        submission,
        *,
        response: str = "done",
        items: tuple[ThreadItem, ...] = (),
    ) -> None:
        handle = next(
            handle
            for handle in reversed(self.codex.handles)
            if handle.id == submission.turn_id
        )
        handle.complete(response=response)
        handle.record.items[:0] = items
        observer = self.runtime._turn_plan_observer
        if isinstance(observer, FakeTurnPlanObserver):
            observer.complete(thread_id=handle.thread_id, turn_id=handle.id)
        release = submission.release_receipt_attempt
        assert release is not None
        release()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))

    async def test_create_uses_exact_ephemeral_fork_and_fixed_boundary(self) -> None:
        binding, record, snapshot = await self.open_side()

        self.assertEqual(
            self.codex.fork_calls,
            [(binding.native_thread_id, {"ephemeral": True, "include_turns": False})],
        )
        self.assertEqual(self.side_control.inject_calls, [snapshot.thread_id])
        self.assertEqual(self.side_control.inject_parents[snapshot.thread_id], binding.native_thread_id)
        self.assertEqual(self.runtime.side_snapshot_for_thread(snapshot.thread_id), snapshot)
        self.assertIsNone(self.runtime.side_snapshot_for_thread(binding.native_thread_id))
        self.assertEqual(snapshot.parent_binding_id, binding.id)
        self.assertEqual(snapshot.topic_id, record.topic_id)
        self.assertEqual(snapshot.state, SideSessionState.OPEN)

    async def test_side_outcome_keeps_its_own_verdict_across_a_held_receipt(self) -> None:
        from netizen_cli.runtime.codex.reply_events import CodexReplyEvents

        _, record, _ = await self.open_side()
        async with asyncio.timeout(3):
            first = await self.runtime.submit_side(side_id=record.id, input="A", owner_id="owner", origin=object())
            self.codex.handles[-1].complete(response="A")
            while self.runtime.side_snapshot(record.id).turn_id is not None:
                await asyncio.sleep(0)
            second = await self.runtime.submit_side(side_id=record.id, input="B", owner_id="owner", origin=object())
            self.codex.handles[-1].notifications.put_nowait(OSError("drain lost"))
            second.release_receipt_attempt()
            while not self.outcomes:
                await asyncio.sleep(0)
            first.release_receipt_attempt()
            self.assertTrue(await self.runtime.wait_idle(timeout=2))
        reasons = {row.turn_id: CodexReplyEvents.result(row).process_reason
                   for row in self.outcomes if isinstance(row, SideTurnOutcome)}
        self.assertEqual(reasons, {first.turn_id: "done", second.turn_id: "timeout"})

    async def test_interrupted_side_with_native_error_keeps_terminal_and_admission(self) -> None:
        _binding, record, snapshot = await self.open_side()
        submission = await self.runtime.submit_side(
            side_id=record.id, input="first", owner_id="ou_owner", origin=object(),
        )
        handle = self.codex.handles[-1]
        native_error = TurnError.model_validate({
            "message": "stopped after repeated denials", "codexErrorInfo": "tooManyDenials",
        })
        handle.record.error = native_error
        handle.complete(status="interrupted")
        submission.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

        outcome = self.outcomes[-1]
        self.assertEqual(outcome.status, "interrupted")
        self.assertIsNone(outcome.error)
        self.assertIs(outcome.result.error, native_error)
        self.assertIsNone(self.runtime.side_snapshot(record.id).turn_id)
        self.assertEqual(self.runtime.side_snapshot(record.id).state, SideSessionState.OPEN)
        self.assertTrue(self.runtime._accepting)
        follow_up = await self.runtime.submit_side(
            side_id=record.id, input="continue", owner_id="ou_owner", origin=object(),
        )
        self.assertEqual(follow_up.thread_id, snapshot.thread_id)
        await self.finish_side_turn(follow_up)

    async def test_native_rejection_keeps_side_open_and_idle(self) -> None:
        binding, record, snapshot = await self.open_side()
        session = self.runtime._sides[record.id]
        for error, expected in input_rejections():
            with self.subTest(rejection=expected):
                with patch.object(session.thread, "turn", side_effect=error) as turn:
                    with self.assertRaises(expected):
                        await self.runtime.submit_side(
                            side_id=record.id, input="blocked", owner_id="ou_owner", origin=object(),
                        )
                turn.assert_awaited_once()
                self.assertEqual(self.runtime.side_snapshot(record.id).state, SideSessionState.OPEN)
                self.assertIsNone(session.active)
                self.assertFalse(session.turn_start_state_unknown)
                self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.OPEN)
                self.assertTrue(self.runtime._accepting)
                self.assertEqual(self.codex.handles, [])
        parent = await self.runtime.submit(
            binding=binding, cwd=self.cwd, input="independent", owner_id="ou_owner", origin=object(),
        )
        self.codex.handles[-1].complete()
        parent.release_receipt_attempt()
        followup = await self.runtime.submit_side(
            side_id=record.id, input="retry", owner_id="ou_owner", origin=object(),
        )
        self.assertEqual(followup.thread_id, snapshot.thread_id)
        followup.release_receipt_attempt()
        self.codex.handles[-1].complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_provider_rejection_on_side_parent_does_not_fork(self) -> None:
        binding = self.materialized_binding()
        self.codex.resume_errors.append(provider_error())
        with self.assertRaises(ModelProviderRejected):
            await self.open_side_for_binding(binding)
        self.assertEqual(self.codex.fork_calls, [])
        self.assertEqual(self.runtime._sides, {})
        self.assertTrue(self.runtime._accepting)
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-parent")

    async def test_occupied_parent_rejects_side_before_fork_without_closing_service(
        self,
    ) -> None:
        binding = self.materialized_binding()
        self.codex.resume_errors.append(InvalidRequestError(
            -32600, "thread native-parent already has an active writer",
        ))

        with self.assertRaises(ThreadOccupied):
            await self.open_side_for_binding(binding)

        self.assertEqual(self.codex.resume_calls, [
            ("native-parent", {"include_turns": False}),
        ])
        self.assertEqual(self.codex.fork_calls, [])
        self.assertEqual(self.side_control.inject_calls, [])
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-parent")
        self.assertEqual(self.store.active_binding(self.scope.key).id, binding.id)
        self.assertTrue(self.runtime._accepting)

    async def test_submit_side_renders_prepared_image_at_thread_turn(self) -> None:
        _binding, record, snapshot = await self.open_side()
        image = PromptImage("attached diagram", "data:image/png;base64,AA==")
        prompt = PreparedPrompt("describe the diagram", (image,))
        submission = await self.runtime.submit_side(
            side_id=record.id, input=prompt, owner_id="ou_owner", origin=object(),
        )
        await self.finish_side_turn(submission)
        self.assertEqual(self.codex.turn_inputs, [(snapshot.thread_id, [
            TextInput(image.label), ImageInput(image.data_url), TextInput(prompt.text),
        ])])

    async def test_three_turns_reuse_one_thread_and_running_input_steers(self) -> None:
        _binding, record, snapshot = await self.open_side()

        first = await self.runtime.submit_side(
            side_id=record.id,
            input="first",
            owner_id="ou_one",
            origin=SimpleNamespace(message_id="om-first"),
        )
        steered = await self.runtime.submit_side(
            side_id=record.id,
            input="adjust",
            owner_id="ou_two",
            origin=SimpleNamespace(message_id="om-steer"),
        )
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(self.codex.handles[-1].steers, ["adjust"])
        self.input_received.assert_called_once_with(first.thread_id, first.turn_id, first.turn_id)
        await self.finish_side_turn(first, response="one")

        second = await self.runtime.submit_side(
            side_id=record.id,
            input="second",
            owner_id="ou_one",
            origin=SimpleNamespace(message_id="om-second"),
        )
        await self.finish_side_turn(second, response="two")
        third = await self.runtime.submit_side(
            side_id=record.id,
            input="third",
            owner_id="ou_one",
            origin=SimpleNamespace(message_id="om-third"),
        )
        await self.finish_side_turn(third, response="three")

        self.assertEqual(
            [thread_id for thread_id, _input, _kwargs in self.codex.turn_calls],
            [snapshot.thread_id] * 3,
        )
        side_outcomes = [
            outcome
            for outcome in self.outcomes
            if isinstance(outcome, SideTurnOutcome)
        ]
        self.assertEqual([item.final_response for item in side_outcomes], ["one", "two", "three"])
        self.assertTrue(all(not item.stop_requested for item in side_outcomes))
        self.assertTrue(all(handle.stream_calls == 1 for handle in self.codex.handles))
        self.assertTrue(all(handle.run_calls == 0 for handle in self.codex.handles))
        self.input_received.assert_called_once_with(first.thread_id, first.turn_id, first.turn_id)

    async def test_side_submission_admission_rejects_idle_running_idle_aba(self) -> None:
        _binding, record, _snapshot = await self.open_side()
        stale = await self.runtime.capture_side_submission_admission(record.id)
        first = await self.runtime.submit_side(
            side_id=record.id,
            input="first",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-first"),
        )
        await self.finish_side_turn(first)

        with self.assertRaises(SteerRace):
            await self.runtime.submit_side(
                side_id=record.id,
                input="stale",
                owner_id="ou_owner",
                origin=SimpleNamespace(message_id="om-stale"),
                admission=stale,
            )
        self.assertEqual(len(self.codex.turn_calls), 1)
        self.input_received.assert_not_called()

    async def test_side_submission_rechecks_global_admission_inside_lock(self) -> None:
        _binding, record, _snapshot = await self.open_side()
        admission = await self.runtime.capture_side_submission_admission(record.id)
        lock = self.runtime._side_lock(record.id)
        await lock.acquire()
        try:
            pending = asyncio.create_task(
                self.runtime.submit_side(
                    side_id=record.id,
                    input="must not start",
                    owner_id="ou_owner",
                    origin=SimpleNamespace(message_id="om-late"),
                    admission=admission,
                )
            )
            await asyncio.sleep(0)
            self.runtime.close_admission()
        finally:
            lock.release()

        with self.assertRaises(RuntimeClosed):
            await pending
        self.assertEqual(self.codex.turn_calls, [])

    async def test_received_side_input_clears_suppression_before_native_receipt(self) -> None:
        _, record, _ = await self.open_side()
        first = await self.runtime.submit_side(
            side_id=record.id, input="first", owner_id="ou_owner", origin=object(),
        )
        app = reply_suppression_app(self.runtime, self.store, self.scope.app_id)
        await suppress_current_reply(app, first.thread_id, first.turn_id)
        handle = self.codex.handles[-1]
        handle.steer_gate = asyncio.Event()
        pending = asyncio.create_task(self.runtime.submit_side(
            side_id=record.id, input="adjust", owner_id="ou_owner", origin=object(),
        ))
        try:
            await asyncio.wait_for(handle.steer_started.wait(), timeout=1)
            self.assertFalse(app._reply_suppression.is_suppressed(first.thread_id, first.turn_id, first.turn_id))
            result = await suppress_current_reply(app, first.thread_id, first.turn_id)
            self.assertTrue(result["suppressed"])
        finally:
            handle.steer_gate.set()
        await pending
        self.assertTrue(app._reply_suppression.is_suppressed(first.thread_id, first.turn_id, first.turn_id))
        await self.finish_side_turn(first)

    async def test_received_side_input_failure_and_cancellation_do_not_restore_suppression(self) -> None:
        _, record, _ = await self.open_side()
        first = await self.runtime.submit_side(
            side_id=record.id, input="first", owner_id="ou_owner", origin=object(),
        )
        first.release_receipt_attempt()
        handle = self.codex.handles[-1]
        app = reply_suppression_app(self.runtime, self.store, self.scope.app_id)
        for failure in (TransportClosedError("response lost"), asyncio.CancelledError()):
            with self.subTest(failure=type(failure).__name__):
                await suppress_current_reply(app, first.thread_id, first.turn_id)
                entered, release = asyncio.Event(), asyncio.Event()

                async def steer(_input):
                    entered.set()
                    await release.wait()
                    raise failure

                with patch.object(handle, "steer", side_effect=steer):
                    pending = asyncio.create_task(self.runtime.submit_side(
                        side_id=record.id, input="adjust", owner_id="ou_owner", origin=object(),
                    ))
                    try:
                        await asyncio.wait_for(entered.wait(), timeout=1)
                        self.assertFalse(app._reply_suppression.is_suppressed(
                            first.thread_id, first.turn_id, first.turn_id,
                        ))
                    finally:
                        if isinstance(failure, asyncio.CancelledError):
                            pending.cancel()
                        else:
                            release.set()
                    with self.assertRaises(type(failure)):
                        await pending
                self.assertFalse(app._reply_suppression.is_suppressed(first.thread_id, first.turn_id, first.turn_id))
        handle.complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_cancelled_side_steer_closes_service_admission(self) -> None:
        _binding, record, _snapshot = await self.open_side()
        first = await self.runtime.submit_side(
            side_id=record.id,
            input="first",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-first"),
        )
        assert first.release_receipt_attempt is not None
        first.release_receipt_attempt()
        handle = self.codex.handles[-1]
        handle.steer_gate = asyncio.Event()
        steering = asyncio.create_task(
            self.runtime.submit_side(
                side_id=record.id,
                input="unknown steer",
                owner_id="ou_owner",
                origin=SimpleNamespace(message_id="om-steer"),
            )
        )
        await handle.steer_started.wait()
        steering.cancel()

        with self.assertRaises(asyncio.CancelledError):
            await steering
        self.assertEqual(
            self.runtime.side_snapshot(record.id).state,
            SideSessionState.CLOSING,
        )
        with self.assertRaises(RuntimeClosed):
            await self.runtime.capture_side_submission_admission(record.id)
        self.input_received.assert_called_once_with(first.thread_id, first.turn_id, first.turn_id)

    async def test_side_steer_error_preserves_running_side_and_other_inputs(self) -> None:
        binding, record, _ = await self.open_side()
        first = await self.runtime.submit_side(
            side_id=record.id, input="first", owner_id="ou_owner", origin=object(),
        )
        handle = self.codex.handles[-1]
        for failure, expected in steer_failures():
            with self.subTest(error=expected):
                self.input_received.reset_mock()
                with patch.object(handle, "steer", side_effect=failure) as steer:
                    with self.assertRaises(expected) as caught:
                        await self.runtime.submit_side(
                            side_id=record.id, input="adjust", owner_id="ou_owner", origin=object(),
                        )
                    self.assertIs(caught.exception.__cause__ or caught.exception, failure)
                    steer.assert_awaited_once_with("adjust")
                self.assertEqual(self.runtime.side_snapshot(record.id).state, SideSessionState.OPEN)
                self.assertEqual(self.runtime._sides[record.id].active.steer_count, 0)
                self.assertEqual(self.runtime.side_snapshot(record.id).turn_id, first.turn_id)
                self.assertTrue(self.runtime._accepting)
                self.input_received.assert_called_once_with(first.thread_id, first.turn_id, first.turn_id)
        parent = await self.runtime.submit(
            binding=binding, cwd=self.cwd, input="independent input",
            owner_id="ou_owner", origin=object(),
        )
        self.assertEqual(parent.disposition, SubmitDisposition.STARTED)
        self.codex.handles[-1].complete()
        parent.release_receipt_attempt()
        await self.finish_side_turn(first)

    async def test_exact_side_stop_rejects_replacement_turn_and_idle_aba(self) -> None:
        _binding, record, initial = await self.open_side()
        self.assertEqual(await self.runtime.stop_side(
            record.id, expected_revision=initial.revision, expected_turn_id=None,
        ), StopDisposition.NOT_RUNNING)
        first = await self.runtime.submit_side(
            side_id=record.id, input="first", owner_id="ou_owner", origin=object(),
        )
        observed = self.runtime.side_snapshot(record.id)
        await self.finish_side_turn(first)
        with self.assertRaises(SideSessionConflict):
            await self.runtime.stop_side(
                record.id, expected_revision=initial.revision, expected_turn_id=None,
            )
        second = await self.runtime.submit_side(
            side_id=record.id, input="replacement", owner_id="ou_owner", origin=object(),
        )
        replacement = self.codex.handles[-1]
        with self.assertRaises(SideSessionConflict):
            await self.runtime.stop_side(
                record.id, expected_revision=observed.revision,
                expected_turn_id=observed.turn_id,
            )
        self.assertEqual(replacement.interrupt_count, 0)
        latest = self.runtime.side_snapshot(record.id)
        self.assertEqual(await self.runtime.stop_side(
            record.id, expected_revision=latest.revision, expected_turn_id=latest.turn_id,
        ), StopDisposition.REQUESTED)
        self.assertEqual(replacement.interrupt_count, 1)
        await self.finish_side_turn(second)

    async def test_exact_side_stop_rechecks_revision_after_waiting_for_side_lock(self) -> None:
        _binding, record, initial = await self.open_side()
        side_lock = self.runtime._side_lock(record.id)
        await side_lock.acquire()
        entered = asyncio.Event()

        async def request_stop():
            entered.set()
            return await self.runtime.stop_side(
                record.id, expected_revision=initial.revision, expected_turn_id=None,
            )

        stop = asyncio.create_task(request_stop())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            session = self.runtime._sides[record.id]
            session.state = SideSessionState.CLOSING
            session.revision += 1
        finally:
            side_lock.release()
        with self.assertRaises(SideSessionConflict):
            await stop
        self.assertEqual(await self.runtime.stop_side(record.id), StopDisposition.STOPPING)

    async def test_stop_cleans_current_turn_but_side_accepts_another_turn(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.materialized_binding(
            task_feedback=BindingTaskFeedback(progress_card_enabled=True),
        )
        _binding, record, snapshot = await self.open_side_for_binding(binding)
        first = await self.runtime.submit_side(
            side_id=record.id,
            input="first",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-first"),
        )
        assert first.release_receipt_attempt is not None
        first.release_receipt_attempt()
        handle = self.codex.handles[-1]
        await asyncio.sleep(0)
        self.assertEqual(handle.stream_calls, 0)

        cancelled_ack = asyncio.get_running_loop().create_future()
        cancelled_ack.cancel()

        before_stop = []

        async def acknowledge():
            before_stop.append((handle.interrupt_count, tuple(self.cleanup.calls)))
            await cancelled_ack

        self.assertEqual(
            await self.runtime.stop_side(record.id, acknowledge=acknowledge),
            StopDisposition.REQUESTED,
        )
        self.assertEqual(handle.interrupt_count, 1)
        self.assertEqual(before_stop, [(0, ())])
        self.assertEqual(handle.stream_calls, 0)
        observer.complete(
            thread_id=snapshot.thread_id,
            turn_id=first.turn_id,
        )
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(self.cleanup.calls, [snapshot.thread_id])
        self.assertIsNone(self.runtime.side_snapshot(record.id).turn_id)

        second = await self.runtime.submit_side(
            side_id=record.id,
            input="after stop",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-second"),
        )
        await self.finish_side_turn(second)
        self.assertEqual(len(self.codex.turn_calls), 2)

    async def test_stop_cleanup_failure_retry_releases_the_active_slot(self) -> None:
        _binding, record, snapshot = await self.open_side()
        submission = await self.runtime.submit_side(
            side_id=record.id,
            input="first",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-first"),
        )
        assert submission.release_receipt_attempt is not None
        submission.release_receipt_attempt()
        self.cleanup.failures.append(RuntimeError("cleanup response lost"))

        with self.assertRaises(TerminalCleanupFailed):
            await self.runtime.stop_side(record.id)
        self.assertFalse(await self.runtime.wait_idle(timeout=0.02))
        self.assertEqual(self.runtime.side_snapshot(record.id).turn_id, "turn-1")

        self.assertEqual(
            await self.runtime.stop_side(record.id),
            StopDisposition.REQUESTED,
        )
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertEqual(
            self.cleanup.calls,
            [snapshot.thread_id, snapshot.thread_id],
        )
        self.assertIsNone(self.runtime.side_snapshot(record.id).turn_id)

    async def test_repeat_interrupt_rejection_after_exact_terminal_still_cleans(
        self,
    ) -> None:
        _binding, record, snapshot = await self.open_side()
        submission = await self.runtime.submit_side(
            side_id=record.id,
            input="first",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-first"),
        )
        assert submission.release_receipt_attempt is not None
        submission.release_receipt_attempt()
        handle = self.codex.handles[-1]
        handle.interrupt_errors.extend(
            (RuntimeError("response lost"), RuntimeError("already terminal"))
        )

        with self.assertRaises(TurnInterruptFailed):
            await self.runtime.stop_side(record.id)
        handle.complete(status="interrupted")
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._sides[record.id].active.terminal_observed:
                await asyncio.sleep(0)

        self.assertEqual(
            await self.runtime.stop_side(record.id),
            StopDisposition.REQUESTED,
        )
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertEqual(self.cleanup.calls, [snapshot.thread_id])
        self.assertIsNone(self.runtime.side_snapshot(record.id).turn_id)

    async def test_side_turn_start_response_loss_closes_service_without_release(
        self,
    ) -> None:
        _binding, record, snapshot = await self.open_side()
        self.codex.turn_errors_after_start.append(RuntimeError("response lost"))

        with self.assertRaisesRegex(SideStartFailed, "请重启服务"):
            await self.runtime.submit_side(
                side_id=record.id,
                input="unknown",
                owner_id="ou_owner",
                origin=SimpleNamespace(message_id="om-unknown"),
            )

        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(self.codex.handles[0].record.status.value, "inProgress")
        self.assertEqual(
            self.runtime.side_snapshot(record.id).state,
            SideSessionState.CLOSING,
        )
        self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.OPEN)
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(self.side_control.unsubscribe_calls, [])
        with self.assertRaisesRegex(SideCloseFailed, "请重启服务"):
            await self.runtime.close_side(record.id)
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(self.side_control.unsubscribe_calls, [])
        self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.OPEN)
        with self.assertRaises(RuntimeClosed):
            await self.runtime.capture_side_submission_admission(record.id)
        self.assertEqual(snapshot.thread_id, self.runtime.side_snapshot(record.id).thread_id)

    async def test_idle_close_cleans_unsubscribes_and_leaves_tombstone(self) -> None:
        _binding, record, snapshot = await self.open_side()

        outcome = await self.runtime.close_side(record.id)

        self.assertEqual(outcome.state, SideTopicState.CLOSED)
        self.assertEqual(self.cleanup.calls, [snapshot.thread_id])
        self.assertEqual(self.side_control.unsubscribe_calls, [snapshot.thread_id])
        self.assertEqual(
            self.store.get_side_topic(record.id).state,
            SideTopicState.CLOSED,
        )
        with self.assertRaisesRegex(LookupError, record.id):
            self.runtime.side_snapshot(record.id)

    async def test_close_drain_timeout_keeps_native_turn_and_route_open(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.materialized_binding(
            task_feedback=BindingTaskFeedback(progress_card_enabled=True),
        )
        _binding, record, snapshot = await self.open_side_for_binding(binding)
        submission = await self.runtime.submit_side(
            side_id=record.id,
            input="still running",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-running"),
        )
        assert submission.release_receipt_attempt is not None
        submission.release_receipt_attempt()
        handle = self.codex.handles[-1]
        handle.complete_on_interrupt = False

        with patch(
            "netizen_cli.runtime.limits.SIDE_CLOSE_DRAIN_TIMEOUT_SECONDS",
            0.01,
        ), self.assertRaisesRegex(SideCloseFailed, "终态未确认"):
            await self.runtime.close_side(record.id)

        self.assertEqual(handle.record.status.value, "inProgress")
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(self.side_control.unsubscribe_calls, [])
        self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.OPEN)
        self.assertEqual(
            self.runtime.side_snapshot(record.id).state,
            SideSessionState.CLOSING,
        )
        # Closing stops display observation and waits on the sole SDK drain;
        # entering that drain is not evidence that the Turn has terminated.
        self.assertEqual(handle.stream_calls, 1)

        handle.complete(status="interrupted")
        observer.complete(
            thread_id=snapshot.thread_id,
            turn_id=submission.turn_id,
        )
        outcome = await self.runtime.close_side(record.id)
        self.assertEqual(outcome.state, SideTopicState.CLOSED)
        self.assertEqual(handle.stream_calls, 1)

    async def test_close_takes_over_stop_cleanup_debt(self) -> None:
        _binding, record, snapshot = await self.open_side()
        submission = await self.runtime.submit_side(
            side_id=record.id,
            input="first",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-first"),
        )
        assert submission.release_receipt_attempt is not None
        submission.release_receipt_attempt()
        self.cleanup.failures.append(RuntimeError("cleanup response lost"))

        with self.assertRaises(TerminalCleanupFailed):
            await self.runtime.stop_side(record.id)
        outcome = await self.runtime.close_side(record.id)

        self.assertEqual(outcome.state, SideTopicState.CLOSED)
        self.assertEqual(
            self.cleanup.calls,
            [snapshot.thread_id, snapshot.thread_id],
        )
        self.assertEqual(self.side_control.unsubscribe_calls, [snapshot.thread_id])

    async def test_close_captures_stop_intent_when_turn_wins_interrupt_race(self) -> None:
        binding = self.materialized_binding()
        for status in ("completed", "failed"):
            with self.subTest(status=status):
                _binding, record, snapshot = await self.open_side_for_binding(binding)
                submission = await self.runtime.submit_side(
                    side_id=record.id,
                    input="first",
                    owner_id="ou_initiator",
                    origin=SimpleNamespace(message_id=f"om-{status}"),
                )
                assert submission.release_receipt_attempt is not None
                submission.release_receipt_attempt()
                handle = self.codex.handles[-1]

                async def complete_during_interrupt() -> object:
                    # A successful interrupt RPC cannot guarantee which
                    # terminal status the concurrently ending Turn reports.
                    handle.complete(status=status)
                    return object()

                handle.interrupt = complete_during_interrupt
                lifecycle = await self.runtime.close_side(record.id)
                outcome = next(
                    item for item in reversed(self.outcomes)
                    if isinstance(item, SideTurnOutcome) and item.side_id == record.id
                )

                self.assertEqual(lifecycle.state, SideTopicState.CLOSED)
                self.assertEqual(outcome.status, status)
                self.assertEqual(outcome.owner_id, "ou_initiator")
                self.assertTrue(outcome.stop_requested)
                # close still drains delivery before cleanup. Do not overload
                # its existing exact-RPC-success field with the stop intent.
                self.assertFalse(outcome.background_cleanup_requested)
                self.assertIn(snapshot.thread_id, self.cleanup.calls)
                self.assertIn(snapshot.thread_id, self.side_control.unsubscribe_calls)

    async def test_cleanup_and_unsubscribe_failures_remain_retryable(self) -> None:
        _binding, record, snapshot = await self.open_side()
        self.cleanup.failures.append(RuntimeError("cleanup lost"))

        with self.assertRaises(SideCloseFailed):
            await self.runtime.close_side(record.id)
        self.assertEqual(
            self.runtime.side_snapshot(record.id).state,
            SideSessionState.CLOSING,
        )
        self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.OPEN)
        self.assertEqual(self.side_control.unsubscribe_calls, [])

        self.side_control.unsubscribe_failures.append(RuntimeError("reply lost"))
        with self.assertRaises(SideCloseFailed):
            await self.runtime.close_side(record.id)
        self.assertEqual(self.cleanup.calls, [snapshot.thread_id, snapshot.thread_id])
        self.assertEqual(self.side_control.unsubscribe_calls, [snapshot.thread_id])
        self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.OPEN)

        outcome = await self.runtime.close_side(record.id)
        self.assertEqual(outcome.state, SideTopicState.CLOSED)
        self.assertEqual(self.cleanup.calls, [snapshot.thread_id, snapshot.thread_id])
        self.assertEqual(
            self.side_control.unsubscribe_calls,
            [snapshot.thread_id, snapshot.thread_id],
        )

    async def test_stream_failure_cannot_be_reported_closed_without_terminal(
        self,
    ) -> None:
        _binding, record, _snapshot = await self.open_side()
        submission = await self.runtime.submit_side(
            side_id=record.id,
            input="fail",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-fail"),
        )
        self.codex.handles[-1].notifications.put_nowait(RuntimeError("stream lost"))
        assert submission.release_receipt_attempt is not None
        submission.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

        self.assertEqual(
            self.runtime.side_snapshot(record.id).state,
            SideSessionState.CLOSING,
        )
        with self.assertRaises(RuntimeClosed):
            await self.runtime.submit_side(
                side_id=record.id,
                input="must not start",
                owner_id="ou_owner",
                origin=SimpleNamespace(message_id="om-late"),
            )
        with self.assertRaisesRegex(SideCloseFailed, "请重启服务"):
            await self.runtime.close_side(record.id)
        self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.OPEN)
        self.assertEqual(self.side_control.unsubscribe_calls, [])
        with self.assertRaises(RuntimeClosed):
            await self.runtime.capture_submission_admission(
                self.store.get(record.parent_binding_id).id
            )

    async def test_parent_running_is_allowed_but_parent_stopping_is_rejected(self) -> None:
        binding = self.materialized_binding()
        parent = await self.runtime.submit(
            binding=binding,
            cwd=self.cwd,
            input="parent",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-parent"),
        )
        record = self.store.create_side_topic(
            app_id=self.scope.app_id,
            chat_id=self.scope.chat_id,
            source_message_id="om-side-running",
            parent_binding_id=binding.id,
            creator_id="ou_owner",
            requires_mention=False,
        )

        snapshot = await self.runtime.create_side(
            side_id=record.id,
            binding=binding,
            cwd=self.cwd,
            creator_id="ou_owner",
        )
        self.assertEqual(snapshot.parent_thread_id, parent.thread_id)

        parent_handle = self.codex.handles[0]
        parent_handle.complete_on_interrupt = False
        await self.runtime.stop(binding.id)
        second_record = self.store.create_side_topic(
            app_id=self.scope.app_id,
            chat_id=self.scope.chat_id,
            source_message_id="om-side-stopping",
            parent_binding_id=binding.id,
            creator_id="ou_owner",
            requires_mention=False,
        )
        with self.assertRaises(ThreadStopping):
            await self.runtime.create_side(
                side_id=second_record.id,
                binding=binding,
                cwd=self.cwd,
                creator_id="ou_owner",
            )

        parent_handle.complete(status="interrupted")
        assert parent.release_receipt_attempt is not None
        parent.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

    async def test_side_can_fork_a_parent_after_a_failed_turn(self) -> None:
        self.codex.read_statuses.append("systemError")
        binding, record, snapshot = await self.open_side()
        self.assertEqual(snapshot.parent_binding_id, binding.id)
        self.assertEqual(snapshot.state, SideSessionState.OPEN)
        await self.runtime.close_side(record.id)

    async def test_external_active_parent_fails_closed_before_fork(self) -> None:
        binding = self.materialized_binding()
        record = self.store.create_side_topic(
            app_id=self.scope.app_id,
            chat_id=self.scope.chat_id,
            source_message_id="om-side-external",
            parent_binding_id=binding.id,
            creator_id="ou_owner",
            requires_mention=False,
        )
        self.codex.read_statuses.append("active")

        with self.assertRaises(ThreadRunningConfiguration):
            await self.runtime.create_side(
                side_id=record.id,
                binding=binding,
                cwd=self.cwd,
                creator_id="ou_owner",
            )
        self.assertEqual(self.codex.fork_calls, [])
        subscription = self.runtime.thread_subscription_snapshot(binding.id)
        assert subscription is not None
        self.assertEqual(subscription.thread_id, binding.native_thread_id)
        self.assertEqual(subscription.state, ThreadSubscriptionState.SUBSCRIBED)

    async def test_boundary_injection_failure_compensates_without_registering(self) -> None:
        binding = self.materialized_binding()
        record = self.store.create_side_topic(
            app_id=self.scope.app_id,
            chat_id=self.scope.chat_id,
            source_message_id="om-side-inject-fail",
            parent_binding_id=binding.id,
            creator_id="ou_owner",
            requires_mention=False,
        )
        self.side_control.inject_failures.append(RuntimeError("response lost"))

        with self.assertRaises(SideStartFailed):
            await self.runtime.create_side(
                side_id=record.id,
                binding=binding,
                cwd=self.cwd,
                creator_id="ou_owner",
            )
        self.assertEqual(self.side_control.unsubscribe_calls, ["side-1"])
        with self.assertRaisesRegex(LookupError, record.id):
            self.runtime.side_snapshot(record.id)

    async def test_boundary_and_unsubscribe_unknown_retain_retry_slot(self) -> None:
        binding = self.materialized_binding()
        record = self.store.create_side_topic(
            app_id=self.scope.app_id,
            chat_id=self.scope.chat_id,
            source_message_id="om-side-double-unknown",
            parent_binding_id=binding.id,
            creator_id="ou_owner",
            requires_mention=False,
        )
        self.side_control.inject_failures.append(RuntimeError("inject lost"))
        self.side_control.unsubscribe_failures.append(RuntimeError("unsubscribe lost"))

        with self.assertRaisesRegex(SideStartFailed, "请重启服务"):
            await self.runtime.create_side(
                side_id=record.id,
                binding=binding,
                cwd=self.cwd,
                creator_id="ou_owner",
            )

        snapshot = self.runtime.side_snapshot(record.id)
        self.assertEqual(snapshot.state, SideSessionState.CLOSING)
        self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.CREATING)
        with self.assertRaises(RuntimeClosed):
            await self.runtime.capture_side_submission_admission(record.id)
        outcome = await self.runtime.close_side(
            record.id,
            state=SideTopicState.FAILED,
        )
        self.assertEqual(outcome.state, SideTopicState.FAILED)
        self.assertEqual(self.side_control.unsubscribe_calls, ["side-1", "side-1"])

    async def test_fork_response_loss_closes_service_admission(self) -> None:
        binding = self.materialized_binding()
        record = self.store.create_side_topic(
            app_id=self.scope.app_id,
            chat_id=self.scope.chat_id,
            source_message_id="om-side-fork-unknown",
            parent_binding_id=binding.id,
            creator_id="ou_owner",
            requires_mention=False,
        )
        self.codex.fork_errors.append(RuntimeError("fork response lost"))

        with self.assertRaisesRegex(SideStartFailed, "请重启服务"):
            await self.runtime.create_side(
                side_id=record.id,
                binding=binding,
                cwd=self.cwd,
                creator_id="ou_owner",
            )
        with self.assertRaises(RuntimeClosed):
            await self.runtime.capture_submission_admission(binding.id)

    async def test_idle_expiry_is_not_part_of_wait_idle(self) -> None:
        await self.runtime.cancel_tasks()

        async def capture(outcome: object) -> None:
            self.outcomes.append(outcome)

        self.runtime = CodexRuntime(
            codex=self.codex,
            bindings=self.store,
            terminal_cleanup=self.cleanup,
            side_boundary_control=self.side_control,
            thread_subscription_control=self.side_control,
            on_completion=capture,
            poll_interval_seconds=0,
            side_idle_seconds=0.01,
            automatic_thread_naming=False,
        )
        _binding, record, snapshot = await self.open_side()

        self.assertTrue(await self.runtime.wait_idle(timeout=0.001))
        for _ in range(100):
            if self.store.get_side_topic(record.id).state is SideTopicState.EXPIRED:
                break
            await asyncio.sleep(0.002)
        self.assertEqual(
            self.store.get_side_topic(record.id).state,
            SideTopicState.EXPIRED,
        )
        self.assertEqual(self.side_control.unsubscribe_calls, [snapshot.thread_id])

    async def test_shutdown_interrupts_active_side_before_unsubscribe(self) -> None:
        _binding, record, snapshot = await self.open_side()
        unsubscribe = self.side_control.unsubscribe

        async def ordered_unsubscribe(thread_id: str) -> ThreadUnsubscribeStatus:
            self.codex.events.append(("unsubscribe", thread_id))
            return await unsubscribe(thread_id)

        self.side_control.unsubscribe = ordered_unsubscribe  # type: ignore[method-assign]
        submission = await self.runtime.submit_side(
            side_id=record.id,
            input="running",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-running"),
        )
        assert submission.release_receipt_attempt is not None
        submission.release_receipt_attempt()

        await self.runtime.interrupt_all()

        self.assertEqual(
            self.codex.events,
            [
                ("interrupt", snapshot.thread_id),
                ("cleanup", snapshot.thread_id),
                ("unsubscribe", snapshot.thread_id),
            ],
        )
        self.assertEqual(self.side_control.unsubscribe_calls, [snapshot.thread_id])
        self.assertEqual(
            self.store.get_side_topic(record.id).state,
            SideTopicState.EXPIRED,
        )

    async def test_side_snapshots_parent_turn_settings_once_at_creation(self) -> None:
        effort = self.install_model_catalog()
        feedback = BindingTaskFeedback(
            reaction_pulse_enabled=True,
            progress_card_enabled=True,
            progress_card_settings=ProgressCardSettings(),
        )
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_owner",
            turn_settings=BindingTurnSettings(
                "catalog-model",
                "dynamic-effort",
                "priority-v2",
            ),
            task_feedback=feedback,
        )
        self.store.assign_native_thread_id(binding.id, "native-parent")
        binding = self.store.get(binding.id)
        _binding, record, _snapshot = await self.open_side_for_binding(binding)
        self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=binding.settings_revision,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=None,
            task_feedback=BindingTaskFeedback(),
            message_context_mode=binding.message_context_mode,
            context_anchor=None,
        )

        first = await self.runtime.submit_side(
            side_id=record.id,
            input="first",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-first"),
        )
        await self.finish_side_turn(first)
        second = await self.runtime.submit_side(
            side_id=record.id,
            input="second",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-second"),
        )
        await self.finish_side_turn(second)

        expected = {
            "model": "wire-model",
            "effort": effort,
            "service_tier": "priority-v2",
        }
        self.assertEqual([call[2] for call in self.codex.turn_calls], [expected, expected])
        self.assertEqual(self.codex.model_calls, 1)
        self.assertEqual(first.task_feedback, feedback)
        self.assertEqual(second.task_feedback, feedback)
        outcomes = [
            item for item in self.outcomes if isinstance(item, SideTurnOutcome)
        ]
        self.assertEqual([item.task_feedback for item in outcomes], [feedback, feedback])

    async def test_side_replaces_persistent_effort_with_a_bounded_one(self) -> None:
        cases = (
            ("low", ("low", "medium", "persistent"), "persistent", "low"),
            ("low", ("low", "medium", "persistent"), "medium", "medium"),
            ("persistent", ("low", "medium", "persistent"), DEFAULT_EFFORT_ID, "medium"),
            ("persistent", ("persistent", "high", "low"), "persistent", "high"),
            ("none", ("low", "medium", "persistent"), "persistent", "medium"),
            ("persistent", ("persistent",), "persistent", None),
        )
        for index, (default, supported, chosen, expected) in enumerate(cases):
            with self.subTest(default=default, supported=supported, chosen=chosen):
                self.install_model_catalog()
                model = self.codex.model_response.data[0]
                model.default_reasoning_effort = SimpleNamespace(value=default)
                model.supported_reasoning_efforts = [
                    SimpleNamespace(reasoning_effort=SimpleNamespace(value=item), description=item)
                    for item in supported
                ]
                settings = BindingTurnSettings("catalog-model", chosen, "priority-v2")
                binding = self.store.create_channel_binding(
                    scope=self.scope, project_alias="test", creator_id="ou_owner", turn_settings=settings,
                )
                self.store.assign_native_thread_id(binding.id, f"native-parent-{index}")
                binding = self.store.get(binding.id)
                self.codex.fork_calls.clear()
                self.codex.turn_calls.clear()
                if expected is None:
                    record = self.store.create_side_topic(
                        app_id=self.scope.app_id, chat_id=self.scope.chat_id,
                        source_message_id=f"om-side-persistent-{index}", parent_binding_id=binding.id,
                        creator_id="ou_owner", requires_mention=False,
                    )
                    with self.assertRaisesRegex(ModelCatalogError, "只支持 persistent"):
                        await self.runtime.create_side(
                            side_id=record.id, binding=binding, cwd=self.cwd, creator_id="ou_owner",
                        )
                    self.assertEqual(self.codex.fork_calls, [])
                    continue
                _binding, record, _snapshot = await self.open_side_for_binding(binding)
                submission = await self.runtime.submit_side(
                    side_id=record.id, input="question", owner_id="ou_owner",
                    origin=SimpleNamespace(message_id=f"om-question-{index}"),
                )
                await self.finish_side_turn(submission)
                (_thread_id, _input, overrides), = self.codex.turn_calls
                self.assertEqual(
                    (overrides["model"], overrides["effort"].value, overrides["service_tier"]),
                    ("wire-model", expected, "priority-v2"),
                )
                self.assertEqual(self.store.get(binding.id).turn_settings, settings)

    async def test_side_freezes_global_progress_defaults_at_creation(self) -> None:
        first_settings = ProgressCardSettings(organization="time", operation_limit=16)
        self.progress_card_defaults = first_settings
        binding = self.materialized_binding()
        _, first_record, _ = await self.open_side_for_binding(binding, source="first-side")
        binding = self.store.set_configuration(
            binding_id=binding.id, expected_settings_revision=binding.settings_revision,
            expected_feedback_revision=binding.feedback_revision, expected_context_revision=binding.context_revision,
            settings=binding.turn_settings, task_feedback=replace(binding.task_feedback, process_enabled=False),
            message_context_mode=binding.message_context_mode, context_anchor=None,
        )
        second_settings = ProgressCardSettings(commentary_limit=8)
        self.progress_card_defaults = second_settings
        for prompt in ("first turn", "second turn"):
            submission = await self.runtime.submit_side(
                side_id=first_record.id, input=prompt, owner_id="ou_owner", origin=object(),
            )
            self.assertEqual(submission.task_feedback.progress_card_settings, first_settings)
            self.assertEqual(
                self.runtime.side_turn_activity(first_record.id).progress_card_settings,
                first_settings,
            )
            await self.finish_side_turn(submission)

        _, second_record, _ = await self.open_side_for_binding(binding, source="second-side")
        submission = await self.runtime.submit_side(
            side_id=second_record.id, input="new side", owner_id="ou_owner", origin=object(),
        )
        self.assertEqual(submission.task_feedback.progress_card_settings, second_settings.without_content())
        self.assertIsNone(self.store.get(binding.id).task_feedback.progress_card_settings)
        await self.finish_side_turn(submission)

    async def test_side_creation_rejects_feedback_change_during_resolution(self) -> None:
        self.install_model_catalog()
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_owner",
            turn_settings=BindingTurnSettings(
                "catalog-model",
                "dynamic-effort",
                "priority-v2",
            ),
        )
        self.store.assign_native_thread_id(binding.id, "native-parent")
        binding = self.store.get(binding.id)
        record = self.store.create_side_topic(
            app_id=self.scope.app_id,
            chat_id=self.scope.chat_id,
            source_message_id="om-side-feedback-race",
            parent_binding_id=binding.id,
            creator_id="ou_owner",
            requires_mention=False,
        )
        read_catalog = self.runtime.model_catalog

        async def catalog_before_feedback_change():
            catalog = await read_catalog()
            current = self.store.get(binding.id)
            self.store.set_configuration(
                binding_id=binding.id,
                expected_settings_revision=current.settings_revision,
                expected_context_revision=current.context_revision,
                expected_feedback_revision=current.feedback_revision,
                settings=current.turn_settings,
                task_feedback=BindingTaskFeedback(progress_card_enabled=True),
                message_context_mode=current.message_context_mode,
                context_anchor=None,
            )
            return catalog

        self.runtime.model_catalog = catalog_before_feedback_change  # type: ignore[method-assign]

        with self.assertRaisesRegex(SteerRace, "任务反馈配置已变化"):
            await self.runtime.create_side(
                side_id=record.id,
                binding=binding,
                cwd=self.cwd,
                creator_id="ou_owner",
            )

        self.assertEqual(self.codex.fork_calls, [])

    async def test_side_progress_tracks_plan_steer_and_terminal_snapshot(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        settings = ProgressCardSettings(organization="time", operation_limit=16)
        feedback = BindingTaskFeedback(progress_card_enabled=True, progress_card_settings=settings)
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_owner",
            task_feedback=feedback,
        )
        self.store.assign_native_thread_id(binding.id, "native-parent")
        binding = self.store.get(binding.id)
        _binding, record, snapshot = await self.open_side_for_binding(binding)

        current = self.store.get(binding.id)
        self.store.set_configuration(
            binding_id=current.id,
            expected_settings_revision=current.settings_revision,
            expected_context_revision=current.context_revision,
            expected_feedback_revision=current.feedback_revision,
            settings=current.turn_settings, task_feedback=BindingTaskFeedback(),
            message_context_mode=current.message_context_mode, context_anchor=None,
        )
        started = await self.runtime.submit_side(
            side_id=record.id,
            input="first",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-first"),
        )
        handle = self.codex.handles[-1]
        await asyncio.sleep(0)
        self.assertEqual(handle.stream_calls, 0)
        initial = self.runtime.side_turn_activity(
            record.id,
            thread_id=started.thread_id,
            turn_id=started.turn_id,
            refresh_plan=True,
        )
        self.assertIsInstance(initial, SideTurnActivitySnapshot)
        observer.append(
            thread_id=snapshot.thread_id,
            turn_id=started.turn_id,
            steps=(
                TurnPlanStepSnapshot(
                    "inspect",
                    TurnPlanStepState.IN_PROGRESS,
                ),
            ),
        )
        observer.append_activity(
            thread_id=snapshot.thread_id,
            turn_id=started.turn_id,
            event=TurnActivityEvent(
                item_id="side-tool",
                kind=TurnActivityKind.TOOL,
                status=TurnActivityStatus.COMPLETED,
                event_timestamp_ms=40,
                text="side.search",
            ),
        )
        with_plan = self.runtime.side_turn_activity(
            record.id,
            thread_id=started.thread_id,
            turn_id=started.turn_id,
            refresh_plan=True,
        )
        assert with_plan is not None
        self.assertEqual([item.step for item in with_plan.steps], ["inspect"])
        self.assertEqual(
            [
                (item.text, item.event_timestamp_ms)
                for item in with_plan.operations
            ],
            [("side.search", 40)],
        )

        steered = await self.runtime.submit_side(
            side_id=record.id,
            input="adjust",
            owner_id="ou_other",
            origin=SimpleNamespace(message_id="om-steer"),
        )
        self.assertEqual(steered.task_feedback, feedback)
        after_steer = self.runtime.side_turn_activity(record.id)
        assert after_steer is not None
        self.assertEqual(after_steer.steer_count, 1)
        self.assertTrue(after_steer.plan_may_be_stale)

        observer.append(
            thread_id=snapshot.thread_id,
            turn_id=started.turn_id,
            steps=(
                TurnPlanStepSnapshot(
                    "inspect",
                    TurnPlanStepState.COMPLETED,
                ),
            ),
        )
        await self.finish_side_turn(started)
        self.assertEqual(handle.stream_calls, 1)

        outcome = next(
            item
            for item in reversed(self.outcomes)
            if isinstance(item, SideTurnOutcome)
        )
        self.assertEqual(outcome.parent_binding_id, binding.id)
        self.assertEqual(outcome.cwd, self.cwd)
        self.assertEqual(outcome.task_feedback, feedback)
        assert outcome.activity is not None
        self.assertEqual(outcome.activity.progress_card_settings, settings)
        self.assertTrue(all(call == settings for call in observer.settings_calls))
        self.assertEqual(outcome.activity.side_id, record.id)
        self.assertEqual(outcome.activity.steer_count, 1)
        self.assertFalse(outcome.activity.plan_may_be_stale)
        self.assertEqual(outcome.activity.steps[0].status, TurnPlanStepState.COMPLETED)

    async def test_hidden_side_activity_does_not_advance_revision(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        settings = ProgressCardSettings(show_commentary=False, show_operations=False, show_plan=False)
        binding = self.materialized_binding(task_feedback=BindingTaskFeedback(
            progress_card_enabled=True, progress_card_settings=settings,
        ))
        _, record, _ = await self.open_side_for_binding(binding)
        started = await self.runtime.submit_side(
            side_id=record.id, input="work", owner_id="ou_owner", origin=object(),
        )
        initial = self.runtime.side_turn_activity(record.id, refresh_plan=True)
        observer.append(
            thread_id=started.thread_id, turn_id=started.turn_id,
            steps=(TurnPlanStepSnapshot("hidden plan", TurnPlanStepState.IN_PROGRESS),),
        )
        for kind in (TurnActivityKind.COMMENTARY, TurnActivityKind.COMMAND):
            observer.append_activity(
                thread_id=started.thread_id, turn_id=started.turn_id,
                event=TurnActivityEvent(kind.value, kind, TurnActivityStatus.COMPLETED, 1,
                                        text="hidden progress" if kind is TurnActivityKind.COMMENTARY else None),
            )
        hidden = self.runtime.side_turn_activity(record.id, refresh_plan=True)
        self.assertEqual(hidden.revision, initial.revision)
        self.assertTrue(hidden.plan_generated)
        self.assertEqual(len(hidden.commentary), 1)
        self.assertEqual(len(hidden.operations), 1)
        observer.error = RuntimeError("activity unavailable")
        unavailable = self.runtime.side_turn_activity(record.id, refresh_plan=True)
        self.assertFalse(unavailable.plan_available)
        self.assertEqual(unavailable.revision, hidden.revision + 1)
        await self.finish_side_turn(started)

    async def test_side_completion_seen_before_rejected_steer_still_delivers_once(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.materialized_binding(
            task_feedback=BindingTaskFeedback(progress_card_enabled=True)
        )
        _, record, _ = await self.open_side_for_binding(binding)
        started = await self.runtime.submit_side(
            side_id=record.id, input="first", owner_id="ou_owner", origin=object()
        )
        started.release_receipt_attempt()
        handle = self.codex.handles[-1]
        await asyncio.sleep(0)
        self.assertEqual(handle.stream_calls, 0)

        # Completion arrives between consumer polls; the user's next input
        # observes it first, then native steer rejects the completed Turn.
        handle.complete(response="first result")
        observer.complete(thread_id=started.thread_id, turn_id=started.turn_id)
        handle.steer_error = InvalidRequestError(-32600, "already completed")
        with self.assertRaises(SteerRace):
            await self.runtime.submit_side(
                side_id=record.id, input="next", owner_id="ou_owner", origin=object()
            )
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(len(self.outcomes), 1)
        self.assertEqual(self.outcomes[0].result.final_response, "first result")
        self.input_received.assert_called_once_with(started.thread_id, started.turn_id, started.turn_id)

        # The remembered notification belongs only to that physical Turn.
        following = await self.runtime.submit_side(
            side_id=record.id, input="next", owner_id="ou_owner", origin=object()
        )
        following_handle = self.codex.handles[-1]
        await asyncio.sleep(0)
        self.assertEqual(following_handle.stream_calls, 0)
        await self.finish_side_turn(following)
        self.assertEqual(following_handle.stream_calls, 1)
        self.assertEqual(len(self.outcomes), 2)

    async def test_side_observed_completion_only_triggers_the_unique_consumer(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.materialized_binding(
            task_feedback=BindingTaskFeedback(progress_card_enabled=True)
        )
        _, record, _ = await self.open_side_for_binding(binding)
        started = await self.runtime.submit_side(
            side_id=record.id, input="work", owner_id="ou_owner", origin=object()
        )
        started.release_receipt_attempt()
        handle = self.codex.handles[-1]
        observer.complete(thread_id=started.thread_id, turn_id=started.turn_id)
        self.runtime.side_turn_activity(record.id, refresh_plan=True)
        await asyncio.sleep(0)
        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(self.outcomes, [])
        self.assertIsNotNone(self.runtime._sides[record.id].active)
        self.assertFalse(self.runtime._sides[record.id].active.terminal_observed)

        handle.complete(response="authoritative result")
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(self.outcomes[0].result.final_response, "authoritative result")

    async def test_side_patch_children_use_completed_items_without_progress(self) -> None:
        _binding, record, _snapshot = await self.open_side()
        started = await self.runtime.submit_side(
            side_id=record.id,
            input="edit with children",
            owner_id="ou_owner",
            origin=object(),
        )
        handle = self.codex.handles[-1]
        root_patch = completed_file_change("side-root")
        children = TaskPatchChildren(
            batches=(TurnPatchBatch("child", "child-turn", self.cwd, (root_patch,)),)
        )
        with patch(
            "netizen_cli.runtime.codex.observation.collect_turn_patch_children",
            new_callable=AsyncMock,
            return_value=children,
        ) as collect:
            handle.complete(response="side final")
            handle.record.items.insert(0, root_patch)
            started.release_receipt_attempt()
            self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, SideTurnOutcome)
        self.assertIs(outcome.patch_children, children)
        self.assertFalse(outcome.task_feedback.progress_card_enabled)
        self.assertIsNotNone(outcome.activity)
        self.assertIsNone(outcome.error)
        collect.assert_awaited_once_with(
            self.codex,
            thread_id=started.thread_id,
            turn_id=started.turn_id,
            items=tuple(handle.record.items),
        )
        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(handle.run_calls, 0)

    async def test_side_patch_collection_failure_preserves_completed_result(self) -> None:
        _binding, record, _snapshot = await self.open_side()
        started = await self.runtime.submit_side(
            side_id=record.id,
            input="edit with children",
            owner_id="ou_owner",
            origin=object(),
        )
        with patch(
            "netizen_cli.runtime.codex.observation.collect_turn_patch_children",
            new_callable=AsyncMock,
            side_effect=RuntimeError("child read unavailable"),
        ) as collect, self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            await self.finish_side_turn(started, response="side final")

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, SideTurnOutcome)
        self.assertEqual(outcome.result.final_response, "side final")
        self.assertIsNone(outcome.error)
        self.assertFalse(outcome.patch_children.complete)
        collect.assert_awaited_once()
        self.assertEqual(self.runtime.side_snapshot(record.id).state, SideSessionState.OPEN)

    async def test_noncompleted_side_turns_do_not_collect_patch_children(self) -> None:
        _binding, record, _snapshot = await self.open_side()
        for status in ("failed", "interrupted"):
            with self.subTest(status=status), patch(
                "netizen_cli.runtime.codex.observation.collect_turn_patch_children",
                new_callable=AsyncMock,
            ) as collect:
                started = await self.runtime.submit_side(
                    side_id=record.id,
                    input=f"finish {status}",
                    owner_id="ou_owner",
                    origin=object(),
                )
                self.codex.handles[-1].complete(status=status)
                started.release_receipt_attempt()
                self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
                collect.assert_not_awaited()
                self.assertEqual(self.outcomes[-1].result.status.value, status)

    async def test_side_terminal_presentation_failure_preserves_result_and_admission(self) -> None:
        binding, record, _ = await self.open_side()
        self.runtime.set_question_handler(AsyncMock())
        item = ThreadItem.model_validate({
            "type": "agentMessage", "id": "answer", "text": "native answer",
        })
        for target in ("_supplement_partial_answers", "_deliver_question"):
            with self.subTest(target=target):
                started = await self.runtime.submit_side(
                    side_id=record.id, input="work", owner_id="ou_owner", origin=object(),
                )
                session = self.runtime._sides[record.id]
                active = session.active
                handle = self.codex.handles[-1]
                with (
                    patch.object(self.runtime, target, side_effect=AttributeError("private detail")),
                    patch("netizen_cli.runtime.codex.sides.project_question", return_value=object()),
                    self.assertLogs("netizen_cli.codex_runtime", level="WARNING") as logs,
                ):
                    await self.finish_side_turn(started, response="native answer", items=(item,))

                outcome = self.outcomes[-1]
                self.assertTrue(active.terminal_observed)
                self.assertEqual(outcome.final_response, "native answer")
                self.assertEqual(outcome.status, "completed")
                self.assertIsNone(outcome.error)
                self.assertIsNone(session.active)
                self.assertFalse(session.turn_terminal_state_unknown)
                self.assertEqual(session.state, SideSessionState.OPEN)
                self.assertTrue(self.runtime._accepting)
                self.assertEqual(handle.stream_calls, 1)
                self.assertEqual(handle.run_calls, 0)
                log = logs.records[-1]
                self.assertEqual((log.side_id, log.turn_id, log.error_type),
                                 (record.id, started.turn_id, "AttributeError"))
                self.assertNotIn("private detail", "\n".join(logs.output))

        await self.runtime.capture_submission_admission(binding.id)
        await self.runtime.close_side(record.id)
        self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.CLOSED)

    async def test_side_partial_answers_survive_high_water_and_terminal_backfill(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        _, record, _ = await self.open_side()
        started = await self.runtime.submit_side(
            side_id=record.id, input="work", owner_id="ou_owner", origin=object(),
        )
        first = PartialAnswer(started.thread_id, started.turn_id, "p1", "first stable")
        observer.append_partial(first)
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while self.runtime.side_turn_activity(record.id).partial_answers != (first,):
                await asyncio.sleep(0)
        observer.retained_count_override = SIDE_ACTIVITY_QUEUE_HIGH_WATER
        observer.next_cursor_override = SIDE_ACTIVITY_QUEUE_HIGH_WATER
        handle = self.codex.handles[-1]
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
                while handle.stream_calls != 1:
                    await asyncio.sleep(0)
        calls = len(observer.calls)
        self.runtime.side_turn_activity(record.id, refresh_plan=True)
        self.assertEqual(len(observer.calls), calls)
        items = tuple(ThreadItem.model_validate({
            "type": "agentMessage", "id": item_id, "phase": "partial_answer", "text": text,
        }) for item_id, text in (("p1", "first stable"), ("p2", "after fallback")))
        await self.finish_side_turn(started, response="separate final", items=items)
        outcome = self.outcomes[-1]
        self.assertEqual(outcome.partial_answers, (
            first, PartialAnswer(started.thread_id, started.turn_id, "p2", "after fallback"),
        ))
        self.assertEqual(outcome.final_response, "separate final")
        self.assertIsNotNone(outcome.activity)
        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(handle.run_calls, 0)
        self.assertFalse(any(include_turns for _, include_turns in self.codex.read_calls))

    async def test_side_failed_turn_backfills_answers_and_releases_only_the_turn(self) -> None:
        from netizen_cli.runtime.codex.replies import codex_result

        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        _, record, _ = await self.open_side()
        started = await self.runtime.submit_side(
            side_id=record.id, input="work", owner_id="ou_owner", origin=object(),
        )
        handle = self.codex.handles[-1]
        reads_before = list(self.codex.read_calls)
        first = PartialAnswer(started.thread_id, started.turn_id, "p1", "observed stable answer")
        observer.append_partial(first)
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while self.runtime.side_turn_activity(record.id).partial_answers != (first,):
                await asyncio.sleep(0)

        observer.retained_count_override = SIDE_ACTIVITY_QUEUE_HIGH_WATER
        observer.next_cursor_override = SIDE_ACTIVITY_QUEUE_HIGH_WATER
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
                while not handle.stream_calls:
                    await asyncio.sleep(0)
        calls = len(observer.calls)
        handle.record.items.append(ThreadItem.model_validate({
            "type": "agentMessage", "id": "p2", "phase": "partial_answer", "text": "after fallback",
        }))
        handle.fail("native failure after partial", "serverOverloaded")
        started.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        outcome = self.outcomes[-1]
        self.assertEqual(outcome.status, "failed")
        self.assertIsNone(outcome.error)
        self.assertFalse(outcome.execution_unknown)
        self.assertEqual(outcome.result.error, handle.record.error)
        self.assertEqual(outcome.partial_answers, (
            first, PartialAnswer(started.thread_id, started.turn_id, "p2", "after fallback"),
        ))
        event = codex_result(outcome)
        self.assertEqual((event.process_reason, event.mention_user_id), ("error", "ou_owner"))
        self.assertIn("Codex 错误码 serverOverloaded：native failure after partial", event.content)
        self.assertIsNone(codex_result(replace(outcome, stop_requested=True)).mention_user_id)
        self.assertEqual((handle.stream_calls, handle.run_calls), (1, 0))
        self.assertEqual(self.codex.read_calls, reads_before)
        self.assertEqual(len(observer.calls), calls)
        snapshot = self.runtime.side_snapshot(record.id)
        self.assertEqual((snapshot.state, snapshot.turn_id), (SideSessionState.OPEN, None))
        self.assertIsNotNone(self.runtime._sides[record.id].idle_task)
        self.runtime._turn_plan_observer = None
        following = await self.runtime.submit_side(
            side_id=record.id, input="continue", owner_id="ou_owner", origin=object(),
        )
        self.assertEqual(following.thread_id, started.thread_id)
        await self.finish_side_turn(following)
        self.assertEqual((await self.runtime.close_side(record.id)).state, SideTopicState.CLOSED)

    async def test_side_stream_ending_without_exact_terminal_closes_admission(self) -> None:
        from netizen_cli.runtime.codex.replies import codex_result

        _, record, _ = await self.open_side()
        started = await self.runtime.submit_side(
            side_id=record.id, input="work", owner_id="ou_owner", origin=object(),
        )
        handle = self.codex.handles[-1]
        for thread, turn in ((started.thread_id, "other"), ("other", started.turn_id)):
            handle.notifications.put_nowait(Notification("turn/completed", TurnCompletedNotification(
                threadId=thread, turn=Turn.model_validate({"id": turn, "status": "completed", "items": []}),
            )))
        handle.notifications.put_nowait(_STREAM_END)
        started.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        outcome = self.outcomes[-1]
        self.assertTrue(outcome.execution_unknown)
        self.assertIsNone(outcome.result)
        self.assertIsNone(codex_result(outcome).mention_user_id)
        self.assertEqual(self.runtime.side_snapshot(record.id).state, SideSessionState.CLOSING)
        with self.assertRaises(RuntimeClosed):
            await self.runtime.capture_submission_admission(record.parent_binding_id)

    async def test_side_sdk_result_keeps_async_user_messages_out_of_the_answer(self) -> None:
        _, record, _ = await self.open_side()
        started = await self.runtime.submit_side(
            side_id=record.id, input="work", owner_id="ou_owner", origin=object(),
        )
        handle = self.codex.handles[-1]
        final = ThreadItem.model_validate({
            "type": "agentMessage", "id": "msg-final", "phase": "final_answer", "text": "done",
        })
        sent = ThreadItem.model_validate({
            "type": "agentMessage", "id": "call-sent", "phase": "final_answer",
            "delivery": "async", "text": "blocked on access",
        })

        handle.complete()
        handle.record.items = [final, sent]
        started.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, SideTurnOutcome)
        self.assertIsNone(outcome.error)
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(outcome.final_response, "done")
        self.assertEqual(outcome.partial_answers, (
            PartialAnswer(started.thread_id, started.turn_id, "call-sent", "blocked on access"),
        ))
        self.assertEqual(handle.stream_calls, 1)

    async def test_disabled_side_progress_still_observes_answer_notifications(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        _binding, record, _snapshot = await self.open_side()
        started = await self.runtime.submit_side(
            side_id=record.id,
            input="quiet",
            owner_id="ou_owner",
            origin=SimpleNamespace(message_id="om-quiet"),
        )
        await self.finish_side_turn(started)

        self.assertTrue(observer.calls)
        outcome = next(
            item
            for item in reversed(self.outcomes)
            if isinstance(item, SideTurnOutcome)
        )
        self.assertEqual(outcome.task_feedback, BindingTaskFeedback(
            progress_card_settings=ProgressCardSettings(),
        ))
        self.assertIsNotNone(outcome.activity)

    async def test_side_questions_share_observer_with_or_without_progress(self) -> None:
        for progress_enabled in (False, True):
            with self.subTest(progress_enabled=progress_enabled):
                observer = FakeTurnPlanObserver()
                self.runtime._turn_plan_observer = observer
                received = asyncio.Event()
                handler = AsyncMock(side_effect=lambda *_: received.set())
                self.runtime.set_question_handler(handler)
                binding = self.materialized_binding(
                    task_feedback=BindingTaskFeedback(
                        progress_card_enabled=progress_enabled,
                    ),
                    native_thread_id=f"native-parent-{progress_enabled}",
                )
                _, record, _ = await self.open_side_for_binding(binding)
                origin = object()
                request = QuestionRequest("same-item", (UserQuestion("Choose", ("A", "B")),))
                for turn_number in range(2):
                    received.clear()
                    started = await self.runtime.submit_side(
                        side_id=record.id,
                        input="ask as needed",
                        owner_id="ou_owner",
                        origin=origin,
                    )
                    handle = self.codex.handles[-1]
                    for _ in range(2):
                        observer.append_question(
                            thread_id=started.thread_id, turn_id=started.turn_id,
                            request=request,
                        )
                    observer.append_question(
                        thread_id="another-thread", turn_id=started.turn_id,
                        request=QuestionRequest("foreign-thread", (UserQuestion("Wrong Thread"),)),
                    )
                    observer.append_question(
                        thread_id=started.thread_id, turn_id="another-turn",
                        request=QuestionRequest("foreign-turn", (UserQuestion("Wrong Turn"),)),
                    )
                    # Question sends do not wait for the initial task receipt.
                    # This checks ordering, not subsecond CI scheduling latency.
                    await asyncio.wait_for(received.wait(), timeout=2)
                    self.assertEqual(handle.stream_calls, 0)
                    self.assertEqual(handler.await_count, turn_number + 1)
                    self.assertEqual(
                        handler.await_args.args,
                        (SideQuestionTarget(record.id), origin, request, "ou_owner", self.cwd),
                    )
                    await self.finish_side_turn(started, items=(completed_question(request),))
                    self.assertEqual(handle.stream_calls, 1)
                    self.assertEqual(handle.run_calls, 0)
                    self.assertEqual(handler.await_count, turn_number + 1)
                    self.assertIsNotNone(self.outcomes[-1].activity)
                self.assertTrue(all(
                    thread_id == started.thread_id
                    for thread_id, _, _ in observer.calls
                ))

    async def test_side_terminal_questions_precede_the_unique_authoritative_drain(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        received = asyncio.Event()
        handler = AsyncMock(side_effect=lambda *_: received.set())
        self.runtime.set_question_handler(handler)
        _, record, _ = await self.open_side()
        started = await self.runtime.submit_side(
            side_id=record.id, input="work", owner_id="ou_owner", origin=object(),
        )
        started.release_receipt_attempt()
        handle = self.codex.handles[-1]
        request = QuestionRequest("terminal-question", (UserQuestion("Next step?"),))
        observer.append_question(
            thread_id=started.thread_id, turn_id=started.turn_id, request=request,
        )
        observer.complete(thread_id=started.thread_id, turn_id=started.turn_id)
        await asyncio.wait_for(received.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)

        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(self.outcomes, [])
        self.assertFalse(self.runtime._sides[record.id].active.terminal_observed)
        # The observer is no longer a reader once the unique drain is running.
        calls_before = list(observer.calls)
        observer.append_question(
            thread_id=started.thread_id, turn_id=started.turn_id,
            request=QuestionRequest("late-question", (UserQuestion("Too late"),)),
        )
        self.runtime.side_turn_activity(record.id, refresh_plan=True)
        self.assertEqual(observer.calls, calls_before)

        handle.complete(response="authoritative result")
        handle.record.items.insert(0, completed_question(request))
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        handler.assert_awaited_once()
        self.assertEqual(handler.await_args.args[2], request)
        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(self.outcomes[0].result.final_response, "authoritative result")

    async def test_side_question_observer_fallback_keeps_one_consumer_without_progress(
        self,
    ) -> None:
        for mode in ("unavailable", "failure", "high-water"):
            with self.subTest(mode=mode):
                observer = FakeTurnPlanObserver()
                if mode == "failure":
                    observer.error = RuntimeError("observer unavailable")
                elif mode == "high-water":
                    observer.retained_count_override = SIDE_ACTIVITY_QUEUE_HIGH_WATER
                    observer.next_cursor_override = SIDE_ACTIVITY_QUEUE_HIGH_WATER
                self.runtime._turn_plan_observer = (
                    None if mode == "unavailable" else observer
                )
                handler = AsyncMock()
                self.runtime.set_question_handler(handler)
                binding = self.materialized_binding(
                    native_thread_id=f"native-parent-{mode}",
                )
                _, record, _ = await self.open_side_for_binding(binding)
                origin = object()
                started = await self.runtime.submit_side(
                    side_id=record.id, input="work", owner_id="ou_owner", origin=origin,
                )
                handle = self.codex.handles[-1]
                retained = QuestionRequest("retained-question", (UserQuestion("Choose"),))
                late = QuestionRequest("late-question", (UserQuestion("Next step?", ("A", "B")),))
                if mode == "high-water":
                    observer.append_question(
                        thread_id=started.thread_id, turn_id=started.turn_id,
                        request=retained,
                    )
                if mode == "unavailable":
                    await asyncio.sleep(0)
                else:
                    with self.assertLogs("netizen_cli.codex_runtime", level="WARNING") as logs:
                        await asyncio.sleep(0)
                    expected_log = "fixed high water" if mode == "high-water" else "observation unavailable"
                    self.assertTrue(any(expected_log in line for line in logs.output))
                self.assertEqual(handle.stream_calls, 1)
                self.assertFalse(self.runtime._sides[record.id].active.activity_observation_enabled)
                observer.append_question(
                    thread_id=started.thread_id, turn_id=started.turn_id,
                    request=late,
                )
                calls_before = list(observer.calls)
                self.runtime.side_turn_activity(record.id, refresh_plan=True)
                self.assertEqual(observer.calls, calls_before)
                expected = [retained, late] if mode == "high-water" else [late]
                await self.finish_side_turn(
                    started,
                    items=tuple(completed_question(request) for request in (*expected, late)),
                )
                self.assertEqual(handle.stream_calls, 1)
                self.assertEqual(handle.run_calls, 0)
                self.assertEqual(
                    [call.args for call in handler.await_args_list],
                    [(SideQuestionTarget(record.id), origin, request, "ou_owner", self.cwd) for request in expected],
                )
                self.assertIsNone(self.outcomes[-1].error)
                self.assertEqual(self.runtime.side_snapshot(record.id).state, SideSessionState.OPEN)

    async def test_side_result_question_projection_failure_is_display_only(self) -> None:
        handler = AsyncMock()
        self.runtime.set_question_handler(handler)
        _, record, _ = await self.open_side()
        origin = object()
        started = await self.runtime.submit_side(
            side_id=record.id, input="work", owner_id="ou_owner", origin=origin,
        )
        malformed = completed_question(QuestionRequest("bad-question", (UserQuestion("Choose"),)))
        malformed.root.questions[0].title = " "
        request = QuestionRequest("valid-question", (UserQuestion("Continue?"),))

        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            await self.finish_side_turn(started, items=(malformed, completed_question(request)))

        handler.assert_awaited_once_with(SideQuestionTarget(record.id), origin, request, "ou_owner", self.cwd)
        self.assertIsNone(self.outcomes[-1].error)
        self.assertEqual(self.outcomes[-1].result.status.value, "completed")
        self.assertEqual(self.runtime.side_snapshot(record.id).state, SideSessionState.OPEN)
        following = await self.runtime.submit_side(
            side_id=record.id, input="continue", owner_id="ou_owner", origin=object(),
        )
        await self.finish_side_turn(following)

    async def test_side_question_send_failure_preserves_stop_and_following_turn(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        handler = AsyncMock(side_effect=RuntimeError("card unavailable"))
        self.runtime.set_question_handler(handler)
        _, record, _ = await self.open_side()
        started = await self.runtime.submit_side(
            side_id=record.id, input="work", owner_id="ou_owner", origin=object(),
        )
        started.release_receipt_attempt()
        handle = self.codex.handles[-1]
        request = QuestionRequest("question-one", (UserQuestion("Choose"),))
        handle.record.items.append(completed_question(request))
        observer.append_question(
            thread_id=started.thread_id, turn_id=started.turn_id, request=request,
        )
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            self.assertEqual(
                await self.runtime.stop_side(record.id), StopDisposition.REQUESTED,
            )
            observer.complete(thread_id=started.thread_id, turn_id=started.turn_id)
            self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(self.outcomes[-1].result.status.value, "interrupted")
        self.assertIsNone(self.outcomes[-1].error)
        self.assertEqual(self.runtime.side_snapshot(record.id).state, SideSessionState.OPEN)
        handler.assert_awaited_once()

        following = await self.runtime.submit_side(
            side_id=record.id, input="continue", owner_id="ou_owner", origin=object(),
        )
        self.assertEqual(following.thread_id, started.thread_id)
        await self.finish_side_turn(following)
        self.assertIsNone(self.outcomes[-1].error)

    async def test_side_close_stops_new_question_observation_without_waiting_for_send(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        sending, cancelled = asyncio.Event(), asyncio.Event()

        async def send(*_):
            sending.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        handler = AsyncMock(side_effect=send)
        self.runtime.set_question_handler(handler)
        _, record, _ = await self.open_side()
        started = await self.runtime.submit_side(
            side_id=record.id, input="work", owner_id="ou_owner", origin=object(),
        )
        handle = self.codex.handles[-1]
        observer.append_question(
            thread_id=started.thread_id, turn_id=started.turn_id,
            request=QuestionRequest("question-one", (UserQuestion("Choose"),)),
        )
        await asyncio.wait_for(sending.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)
        active = self.runtime._sides[record.id].active
        interrupt = handle.interrupt

        async def interrupt_with_late_question():
            calls_before = list(observer.calls)
            observer.append_question(
                thread_id=started.thread_id, turn_id=started.turn_id,
                request=QuestionRequest("late-question", (UserQuestion("Too late"),)),
            )
            self.runtime._refresh_turn_activity(active)
            self.assertEqual(observer.calls, calls_before)
            handle.record.items.append(completed_question(
                QuestionRequest("late-question", (UserQuestion("Too late"),)),
            ))
            return await interrupt()

        with patch.object(handle, "interrupt", side_effect=interrupt_with_late_question):
            outcome = await asyncio.wait_for(self.runtime.close_side(record.id), timeout=0.2)
        self.assertEqual(outcome.state, SideTopicState.CLOSED)
        self.assertEqual(handle.stream_calls, 1)
        self.assertFalse(cancelled.is_set())
        handler.assert_awaited_once()
        # In-flight sends remain bounded, service-owned best-effort work.
        await self.runtime.cancel_tasks()
        self.assertTrue(cancelled.is_set())

    async def test_side_offered_step_survives_position_thirteen(self):
        from netizen_cli.channel.reply_events import PresentationKey
        from tests.support.process_transport import check_displaced_step

        self.runtime._turn_plan_observer = observer = FakeTurnPlanObserver()
        _, record, _ = await self.open_side()
        sub = await self.runtime.submit_side(side_id=record.id, input="work", owner_id="ou_owner", origin=object())
        def observe(steps):
            observer.append(thread_id=sub.thread_id, turn_id=sub.turn_id, steps=steps)
            return self.runtime.side_turn_activity(record.id, refresh_plan=True)
        try:
            await check_displaced_step(self, PresentationKey(record.id, sub.thread_id, sub.turn_id, True), observe)
        finally:
            await self.finish_side_turn(sub)

    async def test_side_retains_command_after_drain_failure_while_steer_holds_the_lock(self):
        await self.check_retained_side_drain(fails=True)

    async def test_side_retains_command_after_freshness_read_sees_high_water_and_completion(self):
        await self.check_retained_side_drain(fails=False)

    async def check_retained_side_drain(self, *, fails):
        from netizen_cli.runtime.codex.reply_events import CodexReplyEvents
        from netizen_cli.channel.reply_events import PresentationKey
        from tests.support.channel_fixtures import channel_fixture
        from tests.support.channel_messages import FakeMessage
        from tests.support.process_transport import ProcessTransport

        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding, record, _ = await self.open_side()
        origin = FakeMessage("side", message_id="in", chat_id=self.scope.chat_id, thread_id=record.topic_id,
                             raw={"root_id": record.root_message_id})
        start = await self.runtime.submit_side(side_id=record.id, input="work", owner_id="ou_owner", origin=origin)
        key = PresentationKey(record.id, start.thread_id, start.turn_id, True)
        handle = self.codex.handles[-1]
        observer.append_activity(thread_id=start.thread_id, turn_id=start.turn_id,
            event=TurnActivityEvent("read", TurnActivityKind.COMMAND, TurnActivityStatus.IN_PROGRESS, 1, text="Read"))
        drain, release = asyncio.Event(), asyncio.Event()
        stream = handle.stream
        async def held():
            drain.set()
            if fails:
                raise RuntimeError("drain failed")
            await release.wait()
            async for event in stream():
                yield event
        async with channel_fixture() as fx, asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            wire = ProcessTransport([])
            presenter = fx.app._progress_cards
            presenter._process_port = wire.port
            mid = "synthetic-process-1"
            fx.channel.fetched_messages[mid] = {"code": 0, "data": {"items": [{
                "message_id": mid, "chat_id": self.scope.chat_id, "thread_id": record.topic_id,
                "root_id": record.root_message_id, "parent_id": "in", "deleted": False,
            }]}}
            opened = CodexReplyEvents(codex_channel_modules(self.runtime), CodexOrdinarySessions(self.runtime)).opened(
                key, origin, BindingTaskFeedback(), root_message_id=record.root_message_id,
                reply=AsyncMock(), reply_partial=AsyncMock())
            with patch.object(handle, "stream", held):
                steer = None
                if fails:
                    handle.steer_gate = asyncio.Event()
                    steer = asyncio.create_task(self.runtime.submit_side(side_id=record.id, input="steer",
                                                                          owner_id="ou_owner", origin=origin))
                    await handle.steer_started.wait()
                else:
                    observer.retained_count_override = observer.next_cursor_override = SIDE_ACTIVITY_QUEUE_HIGH_WATER
                observer.complete(thread_id=start.thread_id, turn_id=start.turn_id)
                if not fails:
                    self.runtime.side_turn_activity(record.id, refresh_plan=True)
                try:
                    await drain.wait()
                    self.assertEqual(len(opened.observe().snapshot.process_items), 1)
                    await presenter.open(opened)
                    state = presenter._process[key]
                    await state.ready.wait()
                    self.assertFalse(wire.completed)
                finally:
                    if steer is not None:
                        handle.steer_gate.set()
                        await steer
                    else:
                        handle.complete()
                    release.set()
                    start.release_receipt_attempt()
                await self.runtime.wait_idle()
                outcome = self.outcomes[-1]
                self.assertEqual(outcome.execution_unknown, fails)
                await fx.app.handle_completion(outcome)
                await state.task
                wire.assert_retained_completion(self, "timeout" if fails else "done")

    async def test_side_activity_observer_failure_and_high_water_fall_back(
        self,
    ) -> None:
        for mode in ("failure", "high-water"):
            with self.subTest(mode=mode):
                observer = FakeTurnPlanObserver()
                if mode == "failure":
                    observer.error = RuntimeError("observer unavailable")
                else:
                    observer.retained_count_override = SIDE_ACTIVITY_QUEUE_HIGH_WATER
                    observer.next_cursor_override = SIDE_ACTIVITY_QUEUE_HIGH_WATER
                self.runtime._turn_plan_observer = observer
                feedback = BindingTaskFeedback(progress_card_enabled=True)
                binding = self.store.create_channel_binding(
                    scope=FeishuScope(
                        "cli_test",
                        f"oc_{mode}",
                        ScopeKind.DIRECT,
                    ),
                    project_alias="test",
                    creator_id="ou_owner",
                    task_feedback=feedback,
                )
                self.store.assign_native_thread_id(
                    binding.id,
                    f"native-parent-{mode}",
                )
                binding = self.store.get(binding.id)
                _binding, record, _snapshot = await self.open_side_for_binding(
                    binding,
                    source=f"om-{mode}",
                )

                if mode == "failure":
                    with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
                        started = await self.runtime.submit_side(
                            side_id=record.id,
                            input="work",
                            owner_id="ou_owner",
                            origin=object(),
                        )
                        await asyncio.sleep(0)
                else:
                    with self.assertLogs("netizen_cli.codex_runtime", level="WARNING") as logs:
                        started = await self.runtime.submit_side(
                            side_id=record.id,
                            input="work",
                            owner_id="ou_owner",
                            origin=object(),
                        )
                        await asyncio.sleep(0)
                    self.assertTrue(any("fixed high water" in line for line in logs.output))
                    self.assertFalse(any("observation unavailable" in line for line in logs.output))
                handle = self.codex.handles[-1]
                self.assertEqual(handle.stream_calls, 1)
                await self.finish_side_turn(started)

    async def test_side_absolute_cursor_is_not_the_retained_notification_count(self) -> None:
        observer = FakeTurnPlanObserver()
        observer.next_cursor_override = SIDE_ACTIVITY_QUEUE_HIGH_WATER + 10
        observer.retained_count_override = 1
        self.runtime._turn_plan_observer = observer
        binding = self.materialized_binding(
            task_feedback=BindingTaskFeedback(progress_card_enabled=True)
        )
        _binding, record, _snapshot = await self.open_side_for_binding(binding)
        started = await self.runtime.submit_side(
            side_id=record.id,
            input="work",
            owner_id="ou_owner",
            origin=object(),
        )
        handle = self.codex.handles[-1]
        await asyncio.sleep(0)
        self.assertTrue(observer.calls)
        self.assertEqual(handle.stream_calls, 0)
        # Let the normal observer-failure fallback finish this test's stream.
        observer.error = RuntimeError("observation ended")
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            await self.finish_side_turn(started)

    async def test_multiple_sides_on_one_parent_run_without_cross_side_lock(self) -> None:
        binding = self.materialized_binding()
        _binding, first_record, first_snapshot = await self.open_side_for_binding(
            binding,
            source="om-first-side",
        )
        _binding, second_record, second_snapshot = await self.open_side_for_binding(
            binding,
            source="om-second-side",
        )
        first_entered = asyncio.Event()
        second_entered = asyncio.Event()
        release_first = asyncio.Event()
        self.codex.turn_entered[first_snapshot.thread_id] = first_entered
        self.codex.turn_entered[second_snapshot.thread_id] = second_entered
        self.codex.turn_gates[first_snapshot.thread_id] = release_first

        first_task = asyncio.create_task(
            self.runtime.submit_side(
                side_id=first_record.id,
                input="one",
                owner_id="ou_one",
                origin=SimpleNamespace(message_id="om-one"),
            )
        )
        await asyncio.wait_for(first_entered.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)
        second_task = asyncio.create_task(
            self.runtime.submit_side(
                side_id=second_record.id,
                input="two",
                owner_id="ou_two",
                origin=SimpleNamespace(message_id="om-two"),
            )
        )
        observed_second_while_first_blocked = False
        try:
            await asyncio.wait_for(second_entered.wait(), timeout=0.2)
            observed_second_while_first_blocked = True
        except TimeoutError:
            pass
        finally:
            release_first.set()
        first, second = await asyncio.gather(first_task, second_task)

        self.assertTrue(observed_second_while_first_blocked)
        self.assertNotEqual(first_snapshot.thread_id, second_snapshot.thread_id)
        self.assertEqual(
            {first.thread_id, second.thread_id},
            {first_snapshot.thread_id, second_snapshot.thread_id},
        )
        self.codex.handles[-2].complete(response="one")
        self.codex.handles[-1].complete(response="two")
        assert first.release_receipt_attempt is not None
        assert second.release_receipt_attempt is not None
        first.release_receipt_attempt()
        second.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

    async def test_persistence_failure_retains_closing_session_for_retry(self) -> None:
        _binding, record, snapshot = await self.open_side()
        with patch.object(
            self.store,
            "transition_side_topic",
            side_effect=RuntimeError("sqlite unavailable"),
        ):
            with self.assertRaises(SideCloseFailed):
                await self.runtime.close_side(record.id)

        self.assertEqual(
            self.runtime.side_snapshot(record.id).state,
            SideSessionState.CLOSING,
        )
        self.assertEqual(self.store.get_side_topic(record.id).state, SideTopicState.OPEN)
        self.assertEqual(self.side_control.unsubscribe_calls, [snapshot.thread_id])

        outcome = await self.runtime.close_side(record.id)
        self.assertEqual(outcome.state, SideTopicState.CLOSED)
        self.assertEqual(
            self.side_control.unsubscribe_calls,
            [snapshot.thread_id, snapshot.thread_id],
        )


class ThreadSubscriptionRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.enterContext(patch("netizen_cli.runtime.limits.INTERRUPTION_CONFIRMATION_SECONDS", 0.001))
        self.next_id = 0

        def make_id() -> str:
            self.next_id += 1
            return f"release-binding-{self.next_id}"

        self.store = BindingStore(id_factory=make_id)
        self.codex = FakeCodex()
        self.cleanup = FakeTerminalCleanup(self.codex.events)
        self.subscription = FakeThreadSubscriptionControl()
        self.inspector = FakeBackgroundTerminalInspector()
        self.runtime = self._new_runtime(idle_seconds=0.05)
        self.scope = FeishuScope("cli_test", "oc_release", ScopeKind.DIRECT)
        self.cwd_context = tempfile.TemporaryDirectory()
        self.cwd = Path(self.cwd_context.name)
        self.store.bootstrap_project(alias="test", cwd=str(self.cwd))

    def _new_runtime(self, *, idle_seconds: float) -> CodexRuntime:
        return CodexRuntime(
            codex=self.codex,
            bindings=self.store,
            terminal_cleanup=self.cleanup,
            thread_subscription_control=self.subscription,
            background_terminal_inspector=self.inspector,
            poll_interval_seconds=0,
            ordinary_thread_idle_seconds=idle_seconds,
            automatic_thread_naming=False,
        )

    async def asyncTearDown(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.store.close()
        self.cwd_context.cleanup()

    def binding(self, *, scope: FeishuScope | None = None):
        return self.store.create_channel_binding(
            scope=scope or self.scope,
            project_alias="test",
            creator_id="ou_user",
        )

    async def _complete_turn(self, binding) -> object:
        submission = await self.runtime.submit(
            binding=binding,
            cwd=self.cwd,
            input="release me",
            owner_id="ou_user",
            origin=object(),
        )
        assert submission.release_receipt_attempt is not None
        submission.release_receipt_attempt()
        self.codex.handles[-1].complete(response="released")
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        return self.store.get(binding.id)

    async def _wait_for_calls(self, expected: int, *, timeout: float = EXPECTED_PROGRESS_TIMEOUT) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while len(self.subscription.calls) < expected:
            if asyncio.get_running_loop().time() >= deadline:
                self.fail(
                    f"expected {expected} unsubscribe calls, got "
                    f"{self.subscription.calls!r}"
                )
            await asyncio.sleep(0.002)

    async def _wait_for_inspections(
        self,
        expected: int,
        *,
        timeout: float = EXPECTED_PROGRESS_TIMEOUT,
    ) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while len(self.inspector.calls) < expected:
            if asyncio.get_running_loop().time() >= deadline:
                self.fail(
                    f"expected {expected} inspector calls, got "
                    f"{self.inspector.calls!r}"
                )
            await asyncio.sleep(0.002)

    async def _wait_for_reads(self, expected: int, *, timeout: float = EXPECTED_PROGRESS_TIMEOUT) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while len(self.codex.read_calls) < expected:
            if asyncio.get_running_loop().time() >= deadline:
                self.fail(
                    f"expected {expected} Thread reads, got "
                    f"{self.codex.read_calls!r}"
                )
            await asyncio.sleep(0.002)

    async def test_active_idle_release_is_transient_and_same_id_resumes(self) -> None:
        binding = await self._complete_turn(self.binding())
        snapshot = self.runtime.thread_subscription_snapshot(binding.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASE_PENDING)
        self.assertGreater(snapshot.release_in_seconds or 0, 0)
        self.assertTrue(await self.runtime.wait_idle(timeout=0.001))

        await self._wait_for_calls(1)
        snapshot = self.runtime.thread_subscription_snapshot(binding.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASED)
        self.assertEqual(self.inspector.calls, [binding.native_thread_id])
        self.assertEqual(self.cleanup.calls, [])

        second = await self.runtime.submit(
            binding=binding,
            cwd=self.cwd,
            input="same history",
            owner_id="ou_user",
            origin=object(),
        )
        self.assertEqual(self.codex.resume_calls[-1][0], binding.native_thread_id)
        self.assertEqual(second.thread_id, binding.native_thread_id)
        assert second.release_receipt_attempt is not None
        second.release_receipt_attempt()
        self.codex.handles[-1].complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

    async def test_running_binding_switched_away_releases_only_at_terminal(self) -> None:
        first = self.binding()
        submission = await self.runtime.submit(
            binding=first,
            cwd=self.cwd,
            input="still running",
            owner_id="ou_user",
            origin=object(),
        )
        assert submission.release_receipt_attempt is not None
        submission.release_receipt_attempt()
        second = self.binding()
        await self.runtime.active_binding_changed(first.id, second.id)
        await asyncio.sleep(0.01)
        self.assertEqual(self.subscription.calls, [])

        self.codex.handles[-1].complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        await self._wait_for_calls(1)
        self.assertEqual(self.subscription.calls, [submission.thread_id])

    async def test_native_active_and_background_terminal_both_defer(self) -> None:
        binding = await self._complete_turn(self.binding())
        self.codex.read_statuses.extend(["active", "idle", "idle"])
        self.inspector.results.extend([True, False])

        await self._wait_for_inspections(1)
        self.assertEqual(self.subscription.calls, [])
        await self._wait_for_calls(1)
        self.assertGreaterEqual(len(self.inspector.calls), 2)
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(self.subscription.calls, [binding.native_thread_id])

    async def test_system_error_still_checks_background_work_before_release(self) -> None:
        self.runtime = self._new_runtime(idle_seconds=10)
        binding = await self._complete_turn(self.binding())
        thread = FakeThread(binding.native_thread_id, self.codex)
        with patch("netizen_cli.runtime.codex.state.AsyncThread", return_value=thread):
            for running, expected in ((True, "active"), (False, "idle")):
                with self.subTest(running=running):
                    self.codex.read_statuses.append("systemError")
                    self.inspector.results = [running]
                    usage = await self.runtime.worktree_usage(binding.id)
                    self.assertEqual(usage, {"cwd": str(self.cwd), "status": expected})
        self.inspector.results = [True, False]
        self.codex.read_statuses.extend(["systemError", "systemError"])
        with self.assertRaises(ThreadBackgroundTerminalsActive):
            await self.runtime.release_exact(binding.id)
        self.assertEqual(self.subscription.calls, [])
        self.assertEqual(await self.runtime.release_exact(binding.id), ReleaseDisposition.RELEASED)
        self.assertEqual(self.subscription.calls, [binding.native_thread_id])

    async def test_read_not_loaded_defers_without_claiming_release(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.runtime = self._new_runtime(idle_seconds=10)
        binding = await self._complete_turn(self.binding())
        self.codex.read_statuses.append("notLoaded")

        with self.assertRaisesRegex(ThreadReleaseError, "notLoaded"):
            await self.runtime.release_exact(binding.id)

        snapshot = self.runtime.thread_subscription_snapshot(binding.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASE_PENDING)
        self.assertGreater(snapshot.release_in_seconds or 0, 0)
        self.assertEqual(self.subscription.calls, [])
        self.assertIsNotNone(self.runtime._subscriptions[binding.id].thread)

    async def test_inspector_error_defers_without_cleanup(self) -> None:
        self.inspector.errors.append(RuntimeError("list unavailable"))
        binding = await self._complete_turn(self.binding())

        await self._wait_for_inspections(1)
        self.assertEqual(self.subscription.calls, [])
        await self._wait_for_calls(1)
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(self.subscription.calls, [binding.native_thread_id])

    async def test_disproven_archive_rearms_the_release_that_expired_during_it(self) -> None:
        self.runtime = self._new_runtime(idle_seconds=10)
        binding = await self._complete_turn(self.binding())
        record = self.runtime._subscriptions[binding.id]

        async def archive(_thread_id: str) -> None:
            # Expire the timer exactly while the archive holds the lifecycle.
            await self.runtime._release_subscription_after_delay(record, record.generation, 0, True)
            self.assertEqual(record.state, ThreadSubscriptionState.SUBSCRIBED)
            self.runtime._ordinary_thread_idle_seconds = 0.001
            raise RuntimeError("lost response")

        with (
            patch.object(self.codex, "thread_archive", archive),
            patch.object(self.runtime, "thread_catalog_state", return_value=NativeThreadCatalogState.ACTIVE),
            self.assertRaises(ThreadLifecycleError),
        ):
            await self.runtime.archive_exact(binding.id)

        await self._wait_for_calls(1)
        self.assertEqual(self.subscription.calls, ["native-1"])

    async def test_unsubscribe_unknown_waits_a_full_window_then_converges(self) -> None:
        self.subscription.errors.append(
            ThreadUnsubscribeStateUnknown("response lost")
        )
        binding = await self._complete_turn(self.binding())

        await self._wait_for_calls(1)
        snapshot = self.runtime.thread_subscription_snapshot(binding.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASE_UNKNOWN)
        self.assertGreater(snapshot.release_in_seconds or 0, 0)
        await self._wait_for_calls(2)
        snapshot = self.runtime.thread_subscription_snapshot(binding.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASED)

    async def test_unsubscribe_unknown_survives_deferred_preconditions(self) -> None:
        # Script both deferrals while the first unsubscribe is held, then hold
        # each retry in its precondition read. Assertions observe the state the
        # previous deferral left, independent of the 50 ms retry window.
        self.subscription.errors.append(
            ThreadUnsubscribeStateUnknown("response lost")
        )
        self.subscription.gate = asyncio.Event()
        binding = await self._complete_turn(self.binding())
        await asyncio.wait_for(self.subscription.entered.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)

        reads_before = len(self.codex.read_calls)
        inspections_before = len(self.inspector.calls)
        self.codex.read_gate = asyncio.Event()
        self.codex.read_statuses.append("notLoaded")
        self.inspector.results.append(True)
        self.subscription.gate.set()

        async def held_retry(reads: int, inspections: int) -> None:
            await self._wait_for_reads(reads)
            snapshot = self.runtime.thread_subscription_snapshot(binding.id)
            assert snapshot is not None
            self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASE_UNKNOWN)
            self.assertEqual(len(self.inspector.calls), inspections)
            self.assertEqual(len(self.subscription.calls), 1)

        def release_read(*, hold_next: bool) -> None:
            held = self.codex.read_gate
            assert held is not None
            self.codex.read_gate = asyncio.Event() if hold_next else None
            held.set()

        # Retry after the unknown result; it will read notLoaded and defer.
        await held_retry(reads_before + 1, inspections_before)
        release_read(hold_next=True)
        # Retry after notLoaded; it will find a running background terminal.
        await held_retry(reads_before + 2, inspections_before)
        release_read(hold_next=True)
        # Retry after the terminal deferral; it may now release.
        await held_retry(reads_before + 3, inspections_before + 1)
        release_read(hold_next=False)

        await self._wait_for_calls(2)
        snapshot = self.runtime.thread_subscription_snapshot(binding.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASED)

    async def test_unsubscribe_unknown_survives_local_busy_slot(self) -> None:
        self.subscription.errors.append(
            ThreadUnsubscribeStateUnknown("response lost")
        )
        binding = await self._complete_turn(self.binding())
        await self._wait_for_calls(1)
        self.runtime._lifecycles[binding.id] = SimpleNamespace(
            state=ThreadLifecycleState.RENAMING
        )

        await asyncio.sleep(0.06)

        snapshot = self.runtime.thread_subscription_snapshot(binding.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASE_UNKNOWN)
        self.assertIsNone(snapshot.release_in_seconds)
        self.assertEqual(len(self.subscription.calls), 1)

        self.runtime._lifecycles.pop(binding.id)
        async with self.runtime._lock(binding.id):
            self.runtime._schedule_known_subscription_locked(
                binding.id,
                binding.native_thread_id,
            )
        await self._wait_for_calls(2)

    async def test_cancelled_release_read_rearms_full_window(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.runtime = self._new_runtime(idle_seconds=10)
        binding = await self._complete_turn(self.binding())
        reads_before = len(self.codex.read_calls)
        self.codex.read_gate = asyncio.Event()
        task = asyncio.create_task(self.runtime.release_exact(binding.id))
        await self._wait_for_reads(reads_before + 1)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.codex.read_gate = None

        snapshot = self.runtime.thread_subscription_snapshot(binding.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASE_PENDING)
        self.assertGreater(snapshot.release_in_seconds or 0, 0)
        self.assertIsNotNone(self.runtime._subscriptions[binding.id].idle_task)

    async def test_cancelled_unsubscribe_rearms_unknown_window(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.runtime = self._new_runtime(idle_seconds=10)
        binding = await self._complete_turn(self.binding())
        self.subscription.gate = asyncio.Event()
        task = asyncio.create_task(self.runtime.release_exact(binding.id))
        await asyncio.wait_for(self.subscription.entered.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.subscription.gate = None

        snapshot = self.runtime.thread_subscription_snapshot(binding.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASE_UNKNOWN)
        self.assertGreater(snapshot.release_in_seconds or 0, 0)
        self.assertIsNotNone(self.runtime._subscriptions[binding.id].idle_task)

    async def test_explicit_release_refuses_busy_and_registered_terminal(self) -> None:
        lazy = self.binding()
        self.assertEqual(
            await self.runtime.release_exact(lazy.id),
            ReleaseDisposition.NOT_MATERIALIZED,
        )
        running = await self.runtime.submit(
            binding=lazy,
            cwd=self.cwd,
            input="busy",
            owner_id="ou_user",
            origin=object(),
        )
        with self.assertRaises(ThreadRunningConfiguration):
            await self.runtime.release_exact(lazy.id)
        assert running.release_receipt_attempt is not None
        running.release_receipt_attempt()
        self.codex.handles[-1].complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

        self.codex.read_statuses.append("active")
        with self.assertRaises(ThreadReleaseError):
            await self.runtime.release_exact(lazy.id)
        self.assertEqual(self.inspector.calls, [])

        self.inspector.results.append(True)
        with self.assertRaises(ThreadBackgroundTerminalsActive):
            await self.runtime.release_exact(lazy.id)
        self.assertEqual(self.subscription.calls, [])
        self.assertEqual(self.cleanup.calls, [])

        self.inspector.results.append(False)
        self.assertEqual(
            await self.runtime.release_exact(lazy.id),
            ReleaseDisposition.RELEASED,
        )

    async def test_explicit_release_refuses_every_local_operation_slot(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.runtime = self._new_runtime(idle_seconds=10)
        binding = await self._complete_turn(self.binding())

        self.runtime._compacting[binding.id] = object()
        with self.assertRaises(ThreadCompacting):
            await self.runtime.release_exact(binding.id)
        self.runtime._compacting.pop(binding.id)

        self.runtime._goals[binding.id] = SimpleNamespace(
            state=GoalOperationState.RUNNING, observation_unavailable=False,
        )
        with self.assertRaises(ThreadGoalActive):
            await self.runtime.release_exact(binding.id)
        self.runtime._goals.pop(binding.id)

        self.runtime._lifecycles[binding.id] = SimpleNamespace(
            state=ThreadLifecycleState.RENAMING
        )
        with self.assertRaises(ThreadLifecycleError):
            await self.runtime.release_exact(binding.id)
        self.runtime._lifecycles.pop(binding.id)

        self.assertEqual(
            await self.runtime.release_exact(binding.id),
            ReleaseDisposition.RELEASED,
        )

    async def test_exact_release_targets_an_inactive_subscription(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.runtime = self._new_runtime(idle_seconds=10)
        first = await self._complete_turn(self.binding())
        second = self.binding()

        disposition = await self.runtime.release_exact(first.id)

        self.assertEqual(disposition, ReleaseDisposition.RELEASED)
        self.assertEqual(self.subscription.calls, [first.native_thread_id])
        self.assertEqual(self.inspector.calls, [first.native_thread_id])
        self.assertEqual(self.store.active_binding(self.scope.key).id, second.id)

    async def test_restore_without_activation_immediately_releases_subscription(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-archived")
        other = self.binding()

        restored = await self.runtime.restore_exact(binding.id)
        await self._wait_for_calls(1)

        self.assertFalse(restored.active)
        self.assertEqual(self.store.active_binding(self.scope.key).id, other.id)
        self.assertEqual(self.subscription.calls, ["native-archived"])
        self.assertEqual(self.codex.thread_list_calls, [])

    async def test_activate_serializes_with_stale_inactive_release_timer(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.runtime = self._new_runtime(idle_seconds=10)
        binding = await self._complete_turn(self.binding())
        self.binding()
        resume_entered = asyncio.Event()
        release_resume = asyncio.Event()

        async def blocked_resume(thread_id: str, **kwargs):
            self.codex.resume_calls.append((thread_id, kwargs))
            resume_entered.set()
            await release_resume.wait()
            return FakeThread(thread_id, self.codex)

        with patch.object(self.codex, "thread_resume", side_effect=blocked_resume):
            async with self.runtime._lock(binding.id):
                task = asyncio.create_task(self.runtime.activate_exact(binding.id))
                # Queue activation on the exact lock before scheduling an old
                # inactive timer. Both must serialize through that same lock.
                await asyncio.sleep(0)
                record = self.runtime._subscriptions[binding.id]
                self.runtime._schedule_subscription_release_locked(record, delay=0)
                old_timer = record.idle_task
            await asyncio.wait_for(resume_entered.wait(), timeout=1)
            release_resume.set()
            activated = await asyncio.wait_for(task, timeout=1)
            await asyncio.gather(old_timer, return_exceptions=True)

        self.assertTrue(activated.active)
        self.assertEqual(self.subscription.calls, [])
        snapshot = self.runtime.thread_subscription_snapshot(binding.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASE_PENDING)
        self.assertGreater(snapshot.release_in_seconds or 0, 1)

    async def test_restart_does_not_rebuild_subscription_or_timer(self) -> None:
        binding = await self._complete_turn(self.binding())
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        calls_before = tuple(self.subscription.calls)
        self.runtime = self._new_runtime(idle_seconds=0.01)

        self.assertIsNone(self.runtime.thread_subscription_snapshot(binding.id))
        self.assertEqual(
            await self.runtime.release_exact(binding.id),
            ReleaseDisposition.NOT_SUBSCRIBED,
        )
        await asyncio.sleep(0.02)
        self.assertEqual(tuple(self.subscription.calls), calls_before)
        self.assertEqual(self.codex.resume_calls, [])

    async def test_fast_a_b_a_switch_cancels_stale_immediate_release(self) -> None:
        first = await self._complete_turn(self.binding())
        second = self.binding()
        await self.runtime.active_binding_changed(first.id, second.id)
        self.store.activate(scope_key=self.scope.key, binding_id=first.id)
        await self.runtime.active_binding_changed(second.id, first.id)

        await asyncio.sleep(0.01)
        self.assertEqual(self.subscription.calls, [])
        snapshot = self.runtime.thread_subscription_snapshot(first.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASE_PENDING)
        await self._wait_for_calls(1)

    async def test_pointer_change_protects_current_before_previous_lock(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.runtime = self._new_runtime(idle_seconds=10)
        first = await self._complete_turn(self.binding())
        second = await self._complete_turn(self.binding())
        self.store.activate(scope_key=self.scope.key, binding_id=first.id)
        async with self.runtime._lock(second.id):
            self.runtime._schedule_subscription_release_locked(
                self.runtime._subscriptions[second.id],
                delay=0.2,
            )
        previous_lock = self.runtime._lock(first.id)
        await previous_lock.acquire()
        self.store.activate(scope_key=self.scope.key, binding_id=second.id)
        changed = asyncio.create_task(
            self.runtime.active_binding_changed(first.id, second.id)
        )
        try:
            await asyncio.sleep(0.01)
            snapshot = self.runtime.thread_subscription_snapshot(second.id)
            assert snapshot is not None
            self.assertGreater(snapshot.release_in_seconds or 0, 1)
            self.assertFalse(changed.done())
            self.assertEqual(self.subscription.calls, [])
        finally:
            previous_lock.release()
            await changed

    async def test_inactive_timer_rechecks_new_current_pointer(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.runtime = self._new_runtime(idle_seconds=10)
        first = await self._complete_turn(self.binding())
        second = await self._complete_turn(self.binding())
        self.store.activate(scope_key=self.scope.key, binding_id=first.id)
        async with self.runtime._lock(second.id):
            self.runtime._schedule_subscription_release_locked(
                self.runtime._subscriptions[second.id],
                delay=0.01,
            )
            inactive_timer = self.runtime._subscriptions[second.id].idle_task
            assert inactive_timer is not None
        self.store.activate(scope_key=self.scope.key, binding_id=second.id)

        # This timer rechecks the pointer and schedules a separate idle window.
        await asyncio.wait_for(asyncio.shield(inactive_timer), timeout=1.0)

        snapshot = self.runtime.thread_subscription_snapshot(second.id)
        assert snapshot is not None
        self.assertEqual(snapshot.state, ThreadSubscriptionState.RELEASE_PENDING)
        self.assertGreater(snapshot.release_in_seconds or 0, 1)
        self.assertEqual(self.subscription.calls, [])

    async def test_no_subscription_count_cap_or_lru_eviction(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.runtime = self._new_runtime(idle_seconds=10)
        bindings = []
        for index in range(12):
            scope = FeishuScope(
                "cli_test",
                f"oc_release_{index}",
                ScopeKind.DIRECT,
            )
            bindings.append(await self._complete_turn(self.binding(scope=scope)))

        self.assertEqual(len(self.runtime._subscriptions), len(bindings))
        self.assertEqual(self.subscription.calls, [])

    async def test_shutdown_cancels_release_timers_before_more_rpc(self) -> None:
        await self._complete_turn(self.binding())
        self.assertTrue(self.runtime._subscription_idle_tasks)
        await self.runtime.interrupt_all()
        self.assertFalse(self.runtime._subscription_idle_tasks)
        await asyncio.sleep(0.06)
        self.assertEqual(self.inspector.calls, [])
        self.assertEqual(self.subscription.calls, [])


class RestoreActivationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.cwd = Path(self.directory.name)
        self.store = BindingStore()
        self.store.bootstrap_project(alias="test", cwd=str(self.cwd))
        self.scope = FeishuScope("app", "group", ScopeKind.GROUP)
        self.codex = FakeCodex()
        self.runtime = CodexRuntime(
            codex=self.codex,
            bindings=self.store,
            terminal_cleanup=FakeTerminalCleanup(self.codex.events),
            thread_subscription_control=FakeThreadSubscriptionControl(),
            background_terminal_inspector=FakeBackgroundTerminalInspector(),
            ordinary_thread_idle_seconds=600,
            automatic_thread_naming=False,
        )

    async def asyncTearDown(self) -> None:
        self.runtime.close_admission()
        await self.runtime.cancel_tasks()
        self.store.close()
        self.directory.cleanup()

    def binding(self, native_id: str | None = None, *, catch_up: bool = False):
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="user",
            message_context_mode=(
                MentionContextMode.CATCH_UP if catch_up else MentionContextMode.CURRENT_ONLY
            ),
            context_anchor=MessageContextAnchor("old-boundary", 100) if catch_up else None,
        )
        if native_id is not None:
            self.store.assign_native_thread_id(binding.id, native_id)
        return self.store.get(binding.id)

    def assert_not_switched(self, target, other) -> None:
        self.assertEqual(self.store.active_binding(self.scope.key).id, other.id)
        retained = self.store.get(target.id)
        self.assertEqual(retained.native_thread_id, target.native_thread_id)
        self.assertEqual(retained.context_anchor, target.context_anchor)
        self.assertEqual(retained.context_revision, target.context_revision)

    async def assert_binding_local_unknown(self, target, other) -> None:
        self.assert_not_switched(target, other)
        self.assertEqual(
            self.runtime.lifecycle_state(target.id).state,
            ThreadLifecycleState.UNKNOWN,
        )
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.capture_submission_admission(target.id)
        await self.runtime.capture_submission_admission(other.id)
        self.assertTrue(self.runtime._accepting)

    async def test_success_registers_exact_resume_handle_without_list_or_read(self) -> None:
        target = self.binding("native-1")
        self.binding()
        returned = FakeThread("native-1", self.codex)
        with patch.object(self.codex, "thread_resume", return_value=returned) as resume:
            restored = await self.runtime.restore_as_current_exact(target.id)

        resume.assert_awaited_once_with("native-1", include_turns=False)
        self.assertTrue(restored.active)
        self.assertIs(self.runtime._subscriptions[target.id].thread, returned)
        self.assertEqual(self.codex.unarchive_calls, ["native-1"])
        self.assertEqual(self.codex.thread_list_calls, [])
        self.assertEqual(self.codex.read_calls, [])
        self.assertEqual(self.codex.turn_calls, [])

    async def test_verified_unarchive_rejections_each_continue_to_one_exact_resume(self) -> None:
        for index, message in enumerate((
            "no archived rollout found for thread id {id}",
            "thread {id} already has an active writer",
        )):
            with self.subTest(message=message):
                target = self.binding(f"native-{index}")
                self.binding()
                self.codex.unarchive_errors.append(InvalidRequestError(
                    -32600, message.format(id=target.native_thread_id),
                ))
                restored = await self.runtime.restore_as_current_exact(target.id)
                self.assertTrue(restored.active)
                self.assertIsNone(self.runtime.lifecycle_state(target.id))
                self.assertIsNotNone(self.runtime.thread_subscription_snapshot(target.id))

        self.assertEqual(self.codex.unarchive_calls, ["native-0", "native-1"])
        self.assertEqual(self.codex.resume_calls, [
            ("native-0", {"include_turns": False}),
            ("native-1", {"include_turns": False}),
        ])
        self.assertEqual(self.codex.thread_list_calls, [])
        self.assertEqual(self.codex.read_calls, [])
        self.assertEqual(self.codex.turn_calls, [])

    async def test_provider_restore_rejection_reports_unarchive_outcome(self) -> None:
        for unarchived in (False, True):
            for activate in (False, True):
                with self.subTest(unarchived=unarchived, activate=activate):
                    native_id = f"native-{unarchived}-{activate}"
                    target = self.binding(native_id, catch_up=True)
                    other = self.binding()
                    if not unarchived:
                        self.codex.unarchive_errors.append(InvalidRequestError(
                            -32600, f"no archived rollout found for thread id {native_id}",
                        ))
                    self.codex.resume_errors.append(provider_error())
                    with self.assertRaises(ThreadRestoreRejected) as raised:
                        if activate:
                            await self.runtime.restore_as_current_exact(
                                target.id, context_anchor=MessageContextAnchor("new", 200),
                            )
                        else:
                            await self.runtime.restore_exact(target.id)
                    self.assertEqual(raised.exception.unarchived, unarchived)
                    self.assertEqual("本次已解除归档" in str(raised.exception), unarchived)
                    self.assertIn("provider-a", str(raised.exception))
                    self.assertIn("provider-b", str(raised.exception))
                    self.assert_not_switched(target, other)
                    self.assertIsNone(self.runtime.lifecycle_state(target.id))
                    self.assertTrue(self.runtime._accepting)
        self.assertEqual(len(self.codex.unarchive_calls), 4)
        self.assertEqual(len(self.codex.resume_calls), 4)
        self.assertEqual(self.codex.read_calls, [])
        self.assertEqual(self.codex.thread_list_calls, [])

    async def test_verified_resume_rejections_keep_context_and_report_actual_phase(self) -> None:
        messages = (
            "no rollout found for thread id {id}",
            "thread {id} already has an active writer",
            "thread {id} is closing; retry thread/resume after the thread is closed",
            "session {id} is archived. Run `codex unarchive {id}` to unarchive it first.",
        )
        for unarchived in (False, True):
            for index, message in enumerate(messages):
                with self.subTest(unarchived=unarchived, message=message):
                    native_id = f"native-{unarchived}-{index}"
                    target = self.binding(native_id, catch_up=True)
                    other = self.binding()
                    if not unarchived:
                        self.codex.unarchive_errors.append(InvalidRequestError(
                            -32600, f"no archived rollout found for thread id {native_id}",
                        ))
                    self.codex.resume_errors.append(InvalidRequestError(
                        -32600, message.format(id=native_id),
                    ))
                    resumes = len(self.codex.resume_calls)
                    with self.assertRaises(ThreadRestoreRejected) as raised:
                        await self.runtime.restore_as_current_exact(
                            target.id, context_anchor=MessageContextAnchor("new", 200),
                        )
                    self.assertEqual(raised.exception.unarchived, unarchived)
                    if unarchived:
                        self.assertIn("已解除归档", str(raised.exception))
                    self.assertEqual(len(self.codex.resume_calls), resumes + 1)
                    self.assert_not_switched(target, other)
                    self.assertIsNone(self.runtime.lifecycle_state(target.id))
                    self.assertIsNone(self.runtime.thread_subscription_snapshot(target.id))
                    await self.runtime.capture_submission_admission(other.id)
                    self.assertTrue(self.runtime._accepting)

        self.assertEqual(len(self.codex.unarchive_calls), 8)
        self.assertEqual(len(self.codex.resume_calls), 8)
        self.assertEqual(self.codex.thread_list_calls, [])
        self.assertEqual(self.codex.read_calls, [])

    async def test_foreign_writer_rejection_allows_later_explicit_retry(self) -> None:
        target = self.binding("native-1")
        other = self.binding()
        writer = "thread native-1 already has an active writer"
        self.codex.unarchive_errors.append(InvalidRequestError(-32600, writer))
        self.codex.resume_errors.append(InvalidRequestError(-32600, writer))
        with self.assertRaises(ThreadRestoreRejected) as raised:
            await self.runtime.restore_as_current_exact(target.id)
        self.assertFalse(raised.exception.unarchived)
        self.assert_not_switched(target, other)
        self.assertEqual(self.codex.unarchive_calls, ["native-1"])
        self.assertEqual(len(self.codex.resume_calls), 1)

        restored = await self.runtime.restore_as_current_exact(target.id)
        self.assertTrue(restored.active)
        self.assertEqual(self.codex.unarchive_calls, ["native-1", "native-1"])
        self.assertEqual(len(self.codex.resume_calls), 2)

    async def test_restore_invalidates_prepared_start_and_steer_after_success_or_rejection(self) -> None:
        for running in (False, True):
            for rejected in (False, True):
                with self.subTest(running=running, rejected=rejected):
                    target = self.binding(None if running else f"idle-{rejected}")
                    handle = None
                    if running:
                        submission = await self.runtime.submit(
                            binding=target, cwd=self.cwd, input="original work",
                            owner_id="user", origin=object(),
                        )
                        submission.release_receipt_attempt()
                        handle = self.runtime._active[target.id].handle
                        target = self.store.get(target.id)
                    admission = await self.runtime.capture_submission_admission(target.id)
                    turn_calls = list(self.codex.turn_calls)
                    writer = f"thread {target.native_thread_id} already has an active writer"
                    self.codex.unarchive_errors.append(InvalidRequestError(-32600, writer))
                    if rejected:
                        self.codex.resume_errors.append(InvalidRequestError(-32600, writer))
                        with self.assertRaises(ThreadRestoreRejected):
                            await self.runtime.restore_as_current_exact(target.id)
                    else:
                        await self.runtime.restore_as_current_exact(target.id)

                    with self.assertRaises(SteerRace):
                        await self.runtime.submit(
                            binding=target, cwd=self.cwd, input="stale prepared input",
                            owner_id="user", origin=object(), admission=admission,
                        )
                    self.assertEqual(self.codex.turn_calls, turn_calls)
                    self.assertIsNone(self.runtime.lifecycle_state(target.id))
                    if handle is not None:
                        self.assertIs(self.runtime._active[target.id].handle, handle)
                        self.assertEqual(handle.steers, [])
                        self.assertEqual(handle.interrupt_count, 0)

    @staticmethod
    def uncertain_errors(message: str, native_id: str):
        return (
            TransportClosedError("response lost"),
            TimeoutError("deadline"),
            InvalidRequestError(-32600, "unrecognized error"),
            InvalidRequestError(-32600, message.replace(native_id, "wrong-id")),
            InvalidRequestError(-32600, "prefix " + message),
            InvalidRequestError(-32600, message + " suffix"),
            InvalidRequestError(-32603, message),
            InternalRpcError(-32600, message),
        )

    async def test_unverified_unarchive_errors_stop_before_resume_and_isolate_binding(self) -> None:
        for index in range(16):
            native_id = f"native-{index}"
            message = (
                f"no archived rollout found for thread id {native_id}"
                if index < 8 else
                f"thread {native_id} already has an active writer"
            )
            error = self.uncertain_errors(
                message, native_id,
            )[index % 8]
            with self.subTest(error=error):
                target = self.binding(native_id, catch_up=True)
                other = self.binding()
                self.codex.unarchive_errors.append(error)
                with self.assertRaises(ThreadLifecycleStateUnknown):
                    await self.runtime.restore_as_current_exact(
                        target.id, context_anchor=MessageContextAnchor("new", 200),
                    )
                await self.assert_binding_local_unknown(target, other)
                self.assertIsNone(self.runtime.thread_subscription_snapshot(target.id))

        self.assertEqual(len(self.codex.unarchive_calls), 16)
        self.assertEqual(self.codex.resume_calls, [])
        self.assertEqual(self.codex.thread_list_calls, [])
        self.assertEqual(self.codex.read_calls, [])

    async def test_unverified_resume_errors_stop_before_switch_and_isolate_binding(self) -> None:
        for index in range(8):
            native_id = f"native-{index}"
            error = self.uncertain_errors(
                f"no rollout found for thread id {native_id}", native_id,
            )[index]
            with self.subTest(error=error):
                target = self.binding(native_id, catch_up=True)
                other = self.binding()
                if index % 2:
                    self.codex.unarchive_errors.append(InvalidRequestError(
                        -32600, f"no archived rollout found for thread id {native_id}",
                    ))
                self.codex.resume_errors.append(error)
                with self.assertRaises(ThreadLifecycleStateUnknown) as raised:
                    await self.runtime.restore_as_current_exact(
                        target.id, context_anchor=MessageContextAnchor("new", 200),
                    )
                self.assertEqual("已解除归档" in str(raised.exception), not index % 2)
                await self.assert_binding_local_unknown(target, other)
                self.assertIsNone(self.runtime.thread_subscription_snapshot(target.id))

        self.assertEqual(len(self.codex.unarchive_calls), 8)
        self.assertEqual(len(self.codex.resume_calls), 8)
        self.assertEqual(self.codex.thread_list_calls, [])
        self.assertEqual(self.codex.read_calls, [])

    async def test_wrong_native_id_at_either_phase_never_switches_or_subscribes(self) -> None:
        for index, method in enumerate(("thread_unarchive", "thread_resume")):
            with self.subTest(method=method):
                target = self.binding(f"native-{index}")
                other = self.binding()
                resumes = len(self.codex.resume_calls)
                with patch.object(self.codex, method, return_value=FakeThread("wrong", self.codex)) as call:
                    with self.assertRaises(ThreadLifecycleStateUnknown):
                        await self.runtime.restore_as_current_exact(target.id)
                call.assert_awaited_once()
                if method == "thread_unarchive":
                    self.assertEqual(len(self.codex.resume_calls), resumes)
                await self.assert_binding_local_unknown(target, other)
                self.assertIsNone(self.runtime.thread_subscription_snapshot(target.id))

    async def test_cancellation_during_either_native_phase_keeps_binding_local_unknown(self) -> None:
        for index, method in enumerate(("thread_unarchive", "thread_resume")):
            with self.subTest(method=method):
                target = self.binding(f"native-{index}")
                other = self.binding()
                entered = asyncio.Event()

                async def block(*args, **kwargs):
                    entered.set()
                    await asyncio.Event().wait()

                with patch.object(self.codex, method, side_effect=block) as call:
                    pending = asyncio.create_task(self.runtime.restore_as_current_exact(target.id))
                    await asyncio.wait_for(entered.wait(), timeout=1)
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                call.assert_awaited_once()
                await self.assert_binding_local_unknown(target, other)
                self.assertIsNone(self.runtime.thread_subscription_snapshot(target.id))
        self.assertEqual(self.codex.resume_calls, [])

    async def test_cancellation_while_waiting_for_binding_lock_has_no_native_effect(self) -> None:
        target = self.binding("native-1")
        other = self.binding()
        entered = asyncio.Event()

        async def restore():
            entered.set()
            return await self.runtime.restore_as_current_exact(target.id)

        async with self.runtime._lock(target.id):
            pending = asyncio.create_task(restore())
            await asyncio.wait_for(entered.wait(), timeout=1)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assert_not_switched(target, other)
        self.assertIsNone(self.runtime.lifecycle_state(target.id))
        self.assertEqual(self.codex.unarchive_calls, [])
        self.assertEqual(self.codex.resume_calls, [])

    async def test_already_current_restore_keeps_advanced_context_boundary(self) -> None:
        target = self.binding("native-1", catch_up=True)
        target = self.store.commit_context_anchor(
            binding_id=target.id,
            expected_context_revision=target.context_revision,
            anchor=MessageContextAnchor("accepted-newer-input", 300),
        )
        for anchor in (MessageContextAnchor("old-card", 200), None):
            with self.subTest(anchor=anchor):
                self.codex.unarchive_errors.append(InvalidRequestError(
                    -32600, "thread native-1 already has an active writer",
                ))
                with patch.object(self.store, "activate", wraps=self.store.activate) as activate:
                    restored = await self.runtime.restore_as_current_exact(
                        target.id, context_anchor=anchor,
                    )
                activate.assert_not_called()
                self.assertTrue(restored.active)
                self.assertEqual(restored.context_anchor, target.context_anchor)
                self.assertEqual(restored.context_revision, target.context_revision)

    async def test_real_switch_validates_anchor_before_native_calls_then_commits(self) -> None:
        target = self.binding("native-1", catch_up=True)
        other = self.binding()
        with self.assertRaises(ContextAnchorRequired):
            await self.runtime.restore_as_current_exact(target.id)
        self.assert_not_switched(target, other)
        self.assertIsNone(self.runtime.lifecycle_state(target.id))
        self.assertEqual(self.codex.unarchive_calls, [])
        self.assertEqual(self.codex.resume_calls, [])
        anchor = MessageContextAnchor("card", 200)
        restored = await self.runtime.restore_as_current_exact(target.id, context_anchor=anchor)
        self.assertTrue(restored.active)
        self.assertEqual(restored.context_anchor, anchor)
        self.assertEqual(restored.context_revision, target.context_revision + 1)

    async def test_local_commit_failure_retains_subscription_and_does_not_claim_rollback(self) -> None:
        original = self.store.activate
        for after_commit in (False, True):
            with self.subTest(after_commit=after_commit):
                target = self.binding(f"native-{after_commit}", catch_up=True)
                other = self.binding()
                revision = self.runtime._admission_revision(target.id)

                def failing_activate(**kwargs):
                    self.assertIsNotNone(self.runtime.thread_subscription_snapshot(target.id))
                    if after_commit:
                        original(**kwargs)
                    raise RuntimeError("local commit or read failed")

                anchor = MessageContextAnchor("card", 200)
                with patch.object(self.store, "activate", side_effect=failing_activate):
                    with self.assertRaisesRegex(ThreadLifecycleStateUnknown, "本地切换结果未确认"):
                        await self.runtime.restore_as_current_exact(target.id, context_anchor=anchor)
                self.assertEqual(
                    self.store.active_binding(self.scope.key).id,
                    target.id if after_commit else other.id,
                )
                retained = self.store.get(target.id)
                self.assertEqual(retained.context_anchor, anchor if after_commit else target.context_anchor)
                self.assertEqual(
                    self.runtime.lifecycle_state(target.id).state,
                    ThreadLifecycleState.UNKNOWN,
                )
                self.assertGreater(self.runtime._admission_revision(target.id), revision)
                self.assertEqual(self.runtime._subscriptions[target.id].thread_id, target.native_thread_id)
                self.assertTrue(self.runtime._accepting)

    async def test_running_turn_rejoin_preserves_handle_observer_and_exact_turn(self) -> None:
        target = self.binding()
        submission = await self.runtime.submit(
            binding=target, cwd=self.cwd, input="work", owner_id="user", origin=object(),
        )
        submission.release_receipt_attempt()
        target = self.store.get(target.id)
        running = self.runtime._active[target.id]
        handle, observer = running.handle, running.task
        self.binding()
        self.codex.unarchive_errors.append(InvalidRequestError(
            -32600, f"thread {target.native_thread_id} already has an active writer",
        ))
        restored = await self.runtime.restore_as_current_exact(target.id)
        self.assertTrue(restored.active)
        self.assertIs(self.runtime._active[target.id], running)
        self.assertIs(running.handle, handle)
        self.assertIs(running.task, observer)
        self.assertEqual(self.runtime.active_turn(target.id).turn_id, submission.turn_id)
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(handle.interrupt_count, 0)

    async def test_stopping_and_unavailable_turns_reject_before_native_calls(self) -> None:
        target = self.binding()
        submission = await self.runtime.submit(
            binding=target, cwd=self.cwd, input="work", owner_id="user", origin=object(),
        )
        submission.release_receipt_attempt()
        target = self.store.get(target.id)
        running = self.runtime._active[target.id]
        other = self.binding()
        for state, expected_error in (
            (ActiveState.STOPPING, ThreadStopping),
            (ActiveState.OBSERVATION_UNAVAILABLE, TurnObservationUnavailable),
        ):
            with self.subTest(state=state):
                running.state = state
                with self.assertRaises(expected_error):
                    await self.runtime.restore_as_current_exact(target.id)
                self.assert_not_switched(target, other)
                self.assertIsNone(self.runtime.lifecycle_state(target.id))
        self.assertEqual(self.codex.unarchive_calls, [])
        self.assertEqual(self.codex.resume_calls, [])

    async def test_running_goal_rejoin_preserves_handle_observer_and_goal_policy(self) -> None:
        target = self.binding()
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        await self.runtime.start_goal(
            binding=target, cwd=self.cwd, objective="work", owner_id="user", origin=object(),
        )
        target = self.store.get(target.id)
        running = self.runtime._goals[target.id]
        handle, observer = running.handle, running.task
        reads = list(control.get_calls)
        self.binding()
        self.codex.unarchive_errors.append(InvalidRequestError(
            -32600, f"thread {target.native_thread_id} already has an active writer",
        ))
        restored = await self.runtime.restore_as_current_exact(target.id)
        self.assertTrue(restored.active)
        self.assertIs(self.runtime._goals[target.id], running)
        self.assertIs(running.handle, handle)
        self.assertIs(running.task, observer)
        self.assertEqual(control.get_calls, reads)
        self.assertEqual(control.resume_calls, [])
        self.assertEqual(len(control.handles), 1)

    async def test_nonrunning_or_unowned_goal_rejects_before_native_calls(self) -> None:
        target = self.binding()
        self.runtime._goal_control = FakeGoalControl(self.codex)
        await self.runtime.start_goal(
            binding=target, cwd=self.cwd, objective="work", owner_id="user", origin=object(),
        )
        target = self.store.get(target.id)
        other = self.binding()
        running = self.runtime._goals[target.id]
        handle = running.handle
        expected_errors = {
            GoalOperationState.STARTING: ThreadGoalActive,
            GoalOperationState.RUNNING: ThreadGoalActive,
            GoalOperationState.PAUSING: ThreadGoalActive,
            GoalOperationState.EXTERNAL_ACTIVE: ExternalGoalActive,
            GoalOperationState.UNKNOWN: GoalStateUnknown,
        }
        try:
            for state in GoalOperationState:
                with self.subTest(state=state):
                    running.state = state
                    running.handle = None if state is GoalOperationState.RUNNING else handle
                    expected_error = expected_errors[state]
                    with self.assertRaises(expected_error) as caught:
                        await self.runtime.restore_as_current_exact(target.id)
                    self.assertIs(type(caught.exception), expected_error)
                    self.assert_not_switched(target, other)
                    self.assertIsNone(self.runtime.lifecycle_state(target.id))
        finally:
            running.handle = handle
        self.assertEqual(self.codex.unarchive_calls, [])
        self.assertEqual(self.codex.resume_calls, [])

    async def test_compaction_rejects_before_native_calls(self) -> None:
        target = self.binding("native-1")
        other = self.binding()
        self.runtime._compacting[target.id] = SimpleNamespace()
        with self.assertRaises(ThreadCompacting):
            await self.runtime.restore_as_current_exact(target.id)
        self.assert_not_switched(target, other)
        self.assertIsNone(self.runtime.lifecycle_state(target.id))
        self.assertEqual(self.codex.unarchive_calls, [])
        self.assertEqual(self.codex.resume_calls, [])


class CodexRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.enterContext(patch("netizen_cli.runtime.limits.INTERRUPTION_CONFIRMATION_SECONDS", 0.001))
        self.ids = iter(["binding-1", "binding-2", "binding-3"])
        self.store = BindingStore(id_factory=lambda: next(self.ids))
        self.codex = FakeCodex()
        self.cleanup = FakeTerminalCleanup(self.codex.events)
        self.delete_control = FakeThreadDeleteControl()
        self.progress_card_defaults = ProgressCardSettings()
        self.outcomes: list[
            TurnOutcome
            | TurnObservationUnavailableOutcome
            | ThreadActivityDiscardedOutcome
            | CompactionOutcome
        ] = []

        async def capture(
            outcome: TurnOutcome
            | TurnObservationUnavailableOutcome
            | ThreadActivityDiscardedOutcome
            | CompactionOutcome,
        ) -> None:
            self.outcomes.append(outcome)

        self.runtime = CodexRuntime(
            codex=self.codex,
            bindings=self.store,
            terminal_cleanup=self.cleanup,
            thread_delete_control=self.delete_control,
            progress_card_defaults=lambda: self.progress_card_defaults,
            on_completion=capture,
            poll_interval_seconds=0,
        )
        self.input_received = Mock()
        self.runtime.set_input_received_handler(self.input_received)
        self.scope = FeishuScope("cli_test", "oc_chat", ScopeKind.DIRECT)
        self.cwd_context = tempfile.TemporaryDirectory()
        self.cwd = Path(self.cwd_context.name)
        self.store.bootstrap_project(alias="test", cwd=str(self.cwd))

    async def asyncTearDown(self) -> None:
        try:
            await self.runtime.interrupt_all()
        except Exception:
            pass
        if not await self.runtime.wait_idle(timeout=0.1):
            await self.runtime.cancel_tasks()
        self.store.close()
        self.cwd_context.cleanup()

    def binding(self, scope: FeishuScope | None = None):
        return self.store.create_channel_binding(
            scope=scope or self.scope,
            project_alias="test",
            creator_id="ou_user",
        )

    def catch_up_binding(self):
        scope = FeishuScope("cli_test", "oc_group", ScopeKind.GROUP)
        return self.store.create_channel_binding(
            scope=scope,
            project_alias="test",
            creator_id="ou_user",
            message_context_mode=MentionContextMode.CATCH_UP,
            context_anchor=MessageContextAnchor("om-lower", 1_000),
        )

    async def _configure_feedback(self, binding):
        return await self.runtime.configure_context_exact(
            binding_id=binding.id,
            expected_settings_revision=binding.settings_revision,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=binding.turn_settings,
            task_feedback=BindingTaskFeedback(True, True, False),
            message_context_mode=binding.message_context_mode,
            context_anchor=None,
        )

    async def test_thread_summary_reads_exact_id_without_history_or_resume(self) -> None:
        read = AsyncMock(return_value=SimpleNamespace(thread=SimpleNamespace(
            id="native-1", name="Existing empty Thread", preview="",
            updated_at=1_730_831_111,
            created_at=1_730_800_000,
        )))
        with patch("netizen_cli.runtime.codex.state.AsyncThread", return_value=SimpleNamespace(read=read)) as thread:
            metadata = await self.runtime.thread_summary("native-1")
        thread.assert_called_once_with(self.codex, "native-1")
        read.assert_awaited_once_with(include_turns=False)
        self.assertEqual(metadata, NativeThreadMetadata(
            "native-1", "Existing empty Thread", "", updated_at=1_730_831_111,
            created_at=1_730_800_000,
        ))
        self.assertEqual(self.codex.thread_list_calls, [])

    async def test_thread_summary_keeps_metadata_when_update_time_is_unavailable(self) -> None:
        for value in (None, True, "1730831111", -1, 1.5, 0):
            with self.subTest(updated_at=value), patch("netizen_cli.runtime.codex.state.AsyncThread") as thread:
                thread.return_value.read = AsyncMock(return_value=SimpleNamespace(
                    thread=SimpleNamespace(
                        id="native-1", name="Title", preview="preview", updated_at=value,
                    ),
                ))
                metadata = await self.runtime.thread_summary("native-1")
                self.assertEqual(metadata.name, "Title")
                self.assertEqual(metadata.preview, "preview")
                self.assertEqual(metadata.updated_at, 0 if type(value) is int and value == 0 else None)

    async def test_thread_summary_rejects_wrong_identity_and_invalid_metadata(self) -> None:
        for row in (
            SimpleNamespace(id="wrong", name=None, preview="preview"),
            SimpleNamespace(id="native-1", name=10, preview="preview"),
            SimpleNamespace(id="native-1", name=None, preview=None),
        ):
            with self.subTest(row=row), patch("netizen_cli.runtime.codex.state.AsyncThread") as thread:
                thread.return_value.read = AsyncMock(return_value=SimpleNamespace(thread=row))
                with self.assertRaises(ThreadCatalogError):
                    await self.runtime.thread_summary("native-1")

    async def test_thread_metadata_uses_paginated_public_history_list(self) -> None:
        self.codex.thread_list_pages = [
            SimpleNamespace(
                data=[
                    SimpleNamespace(
                        id="unrelated",
                        name=None,
                        preview="other",
                    )
                ],
                next_cursor="page-two",
            ),
            SimpleNamespace(
                data=[
                    SimpleNamespace(
                        id="native-2",
                        name=None,
                        preview="second prompt",
                    ),
                    SimpleNamespace(
                        id="native-1",
                        name="First title",
                        preview="first prompt",
                        updated_at=1_730_831_111,
                        created_at=1_730_800_000,
                    ),
                ],
                next_cursor="unused-page",
            ),
        ]

        metadata = await self.runtime.thread_metadata(("native-1", "native-2"))

        self.assertEqual(
            metadata,
            {
                "native-1": NativeThreadMetadata(
                    "native-1",
                    "First title",
                    "first prompt",
                    updated_at=1_730_831_111,
                    created_at=1_730_800_000,
                ),
                "native-2": NativeThreadMetadata(
                    "native-2",
                    None,
                    "second prompt",
                ),
            },
        )
        self.assertEqual(
            self.codex.thread_list_calls,
            [
                {
                    "archived": False,
                    "cursor": None,
                    "limit": 100,
                    "model_providers": [],
                },
                {
                    "archived": False,
                    "cursor": "page-two",
                    "limit": 100,
                    "model_providers": [],
                },
            ],
        )

    async def test_catalog_page_preserves_native_order_and_leaves_next_page_unread(self) -> None:
        for archived, sort_key, direction in (
            (False, "updated_at", "desc"), (True, "created_at", "asc"),
        ):
            with self.subTest(archived=archived, sort_key=sort_key):
                self.codex.thread_list_calls.clear()
                self.codex.thread_list_pages = [
                    SimpleNamespace(data=[
                        SimpleNamespace(id="native-z", name="Title", preview="delegation",
                                        updated_at=30, created_at=10),
                        SimpleNamespace(id="native-a", name=None, preview="",
                                        updated_at=20, created_at=15),
                    ], next_cursor="next-page"),
                    SimpleNamespace(data=[], next_cursor=None),
                ]
                page = await self.runtime.thread_catalog_page(
                    archived=archived, cursor="current-page", limit=2,
                    sort_key=sort_key, sort_direction=direction,
                )
                self.assertEqual(page.threads, (
                    NativeThreadMetadata("native-z", "Title", "delegation", updated_at=30, created_at=10),
                    NativeThreadMetadata("native-a", None, "", updated_at=20, created_at=15),
                ))
                self.assertEqual(page.next_cursor, "next-page")
                self.assertEqual(self.codex.thread_list_calls, [{
                    "archived": archived, "cursor": "current-page", "limit": 2,
                    "sort_key": sort_key, "sort_direction": direction,
                    "use_state_db_only": True, "model_providers": [],
                }])
                self.assertEqual(len(self.codex.thread_list_pages), 1)
        self.assertEqual(self.codex.resume_calls, [])

    async def test_catalog_search_uses_public_native_search_term_without_history_reads(self) -> None:
        self.codex.thread_list_pages = [SimpleNamespace(data=[], next_cursor=None)]
        await self.runtime.thread_catalog_page(archived=True, search_term="SDK upgrade")
        self.assertEqual(self.codex.thread_list_calls[-1]["search_term"], "SDK upgrade")
        self.assertTrue(self.codex.thread_list_calls[-1]["use_state_db_only"])
        self.assertEqual(self.codex.resume_calls, [])
        for query in ("", " ", 2):
            with self.assertRaises(ValueError):
                await self.runtime.thread_catalog_page(archived=False, search_term=query)

    async def test_catalog_page_rejects_malformed_or_nonadvancing_responses(self) -> None:
        row = SimpleNamespace(id="native-1", name=None, preview="preview")
        for data, next_cursor in (
            (None, None), ([row, row], None), ([row, row, row], None),
            ([SimpleNamespace(id="", name=None, preview="preview")], None),
            ([SimpleNamespace(id="native-1", name=10, preview="preview")], None),
            ([SimpleNamespace(id="native-1", name=None, preview=None)], None),
            ([row], ""), ([row], 5), ([row], "same-page"),
        ):
            with self.subTest(data=data, next_cursor=next_cursor):
                self.codex.thread_list_pages = [SimpleNamespace(data=data, next_cursor=next_cursor)]
                with self.assertRaises(ThreadCatalogError):
                    await self.runtime.thread_catalog_page(archived=False, cursor="same-page", limit=2)

    async def test_catalog_page_validates_options_before_sdk_access(self) -> None:
        for kwargs in (
            {"archived": 1}, {"limit": 0}, {"limit": True}, {"limit": 101},
            {"cursor": ""}, {"cursor": 1}, {"sort_key": "name"}, {"sort_direction": "backwards"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                await self.runtime.thread_catalog_page(**{"archived": False, **kwargs})
        self.assertEqual(self.codex.thread_list_calls, [])

    async def test_catalog_page_deadline_covers_native_request(self) -> None:
        loop = asyncio.get_running_loop()
        with self.assertRaises(ThreadCatalogDeadlineExceeded):
            await self.runtime.thread_catalog_page(archived=False, deadline=loop.time() - 1)
        self.assertEqual(self.codex.thread_list_calls, [])

        async def stalled(**kwargs):
            await asyncio.Event().wait()

        with patch.object(self.codex, "thread_list", side_effect=stalled) as read:
            with self.assertRaises(ThreadCatalogDeadlineExceeded):
                await self.runtime.thread_catalog_page(archived=False, deadline=loop.time() + 0.02)
            read.assert_awaited_once()

    async def test_catalog_page_wraps_sdk_and_transport_read_failures(self) -> None:
        for error in (
            CodexError("invalid protocol response"),
            InternalRpcError(-32603, "native directory unavailable"),
            ServerBusyError(-32000, "native server overloaded"),
            TransportClosedError("transport closed"),
            BrokenPipeError("transport pipe closed"),
        ):
            with (
                self.subTest(error=type(error).__name__),
                patch.object(self.codex, "thread_list", side_effect=error),
            ):
                with self.assertRaises(ThreadCatalogError) as caught:
                    await self.runtime.thread_catalog_page(archived=False)
                self.assertIs(type(caught.exception), ThreadCatalogError)
                self.assertIs(caught.exception.__cause__, error)

    async def test_catalog_page_preserves_cancellation_and_programming_errors(self) -> None:
        for error in (asyncio.CancelledError(), TypeError("unexpected argument")):
            with (
                self.subTest(error=type(error).__name__),
                patch.object(self.codex, "thread_list", side_effect=error),
            ):
                with self.assertRaises(type(error)) as caught:
                    await self.runtime.thread_catalog_page(archived=False)
                self.assertIs(caught.exception, error)

    async def test_archived_thread_metadata_uses_native_archived_filter(self) -> None:
        self.codex.thread_list_pages = [
            SimpleNamespace(
                data=[
                    SimpleNamespace(
                        id="native-1",
                        name="Archived",
                        preview="old task",
                    )
                ],
                next_cursor=None,
            )
        ]

        metadata = await self.runtime.thread_metadata(
            ("native-1",),
            archived=True,
        )

        self.assertEqual(metadata["native-1"].name, "Archived")
        self.assertEqual(
            self.codex.thread_list_calls,
            [
                {
                    "archived": True,
                    "cursor": None,
                    "limit": 100,
                    "model_providers": [],
                }
            ],
        )

    async def test_rename_uses_public_thread_handle_without_local_name_state(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)

        name = await self.runtime.rename_exact(binding.id, "  Release   review  ")

        self.assertEqual(name, "Release review")
        self.assertEqual(
            self.codex.set_name_calls,
            [("native-1", "Release review")],
        )
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))

    async def test_exact_rename_and_configure_accept_inactive_binding(self) -> None:
        first = self.binding()
        self.store.assign_native_thread_id(first.id, "native-1")
        second = self.binding()
        settings = BindingTurnSettings("model", "high", "priority")

        name = await self.runtime.rename_exact(first.id, " inactive ")
        configured = await self.runtime.configure_context_exact(
            binding_id=first.id,
            expected_settings_revision=1,
            expected_context_revision=first.context_revision,
            expected_feedback_revision=first.feedback_revision,
            settings=settings,
            task_feedback=first.task_feedback,
            message_context_mode=first.message_context_mode,
            context_anchor=None,
        )

        self.assertEqual(name, "inactive")
        self.assertEqual(configured.turn_settings, settings)
        self.assertFalse(configured.active)
        self.assertEqual(self.store.active_binding(self.scope.key).id, second.id)

    async def test_archive_retains_binding_and_clears_active_pointer(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        configured = BindingTurnSettings("model", "high", "priority")
        binding = self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=1,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=configured,
            task_feedback=binding.task_feedback,
            message_context_mode=binding.message_context_mode,
            context_anchor=None,
        )

        archived = await self.runtime.archive_exact(binding.id)

        self.assertEqual(self.codex.archive_calls, ["native-1"])
        self.assertFalse(archived.active)
        self.assertEqual(archived.turn_settings, configured)
        self.assertIsNone(self.store.active_binding(self.scope.key))
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")

    async def test_exact_archive_of_inactive_binding_preserves_current_pointer(self) -> None:
        first = self.binding()
        self.store.assign_native_thread_id(first.id, "native-1")
        second = self.binding()

        archived = await self.runtime.archive_exact(first.id)

        self.assertFalse(archived.active)
        self.assertEqual(self.codex.archive_calls, ["native-1"])
        self.assertEqual(self.store.active_binding(self.scope.key).id, second.id)

    async def test_archive_running_turn_delegates_without_local_stop(self) -> None:
        self.codex.read_gate = asyncio.Event()
        binding = self.binding()
        submission = await self.submit(binding)
        archived = await self.runtime.archive_exact(binding.id)

        self.assertFalse(archived.active)
        self.assertEqual(self.codex.archive_calls, [submission.thread_id])
        self.assertEqual(self.codex.handles[0].interrupt_count, 0)
        self.assertEqual(self.cleanup.calls, [])
        self.assertIsNone(self.runtime.active_turn(binding.id))
        await self.runtime.wait_idle()
        discarded = next(
            item
            for item in self.outcomes
            if isinstance(item, ThreadActivityDiscardedOutcome)
        )
        self.assertEqual(discarded.binding_id, binding.id)
        self.assertEqual(discarded.thread_id, submission.thread_id)
        self.assertEqual(discarded.turn_id, submission.turn_id)
        self.assertFalse(any(isinstance(item, TurnOutcome) for item in self.outcomes))

    async def test_archive_intent_stops_activity_reads_before_native_mutation(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        self.codex.read_gate = asyncio.Event()
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_user",
            task_feedback=BindingTaskFeedback(progress_card_enabled=True),
        )
        submission = await self.submit(binding)
        await asyncio.sleep(0)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def gated_archive(thread_id: str) -> object:
            self.codex.archive_calls.append(thread_id)
            entered.set()
            await release.wait()
            return object()

        self.codex.thread_archive = gated_archive  # type: ignore[method-assign]
        archiving = asyncio.create_task(self.runtime.archive_exact(binding.id))
        await entered.wait()
        calls_at_intent = len(observer.calls)
        observer.append_activity(
            thread_id=submission.thread_id,
            turn_id=submission.turn_id,
            event=TurnActivityEvent(
                item_id="late-command",
                kind=TurnActivityKind.COMMAND,
                status=TurnActivityStatus.IN_PROGRESS,
                event_timestamp_ms=1,
            ),
        )
        for _ in range(3):
            await asyncio.sleep(0)

        self.assertEqual(len(observer.calls), calls_at_intent)
        release.set()
        archived = await archiving
        self.assertFalse(archived.active)

    async def test_archive_reserves_binding_until_presenters_are_discarded(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        delivery_started = asyncio.Event()
        release_delivery = asyncio.Event()

        async def capture(outcome) -> None:
            self.outcomes.append(outcome)
            if isinstance(outcome, ThreadActivityDiscardedOutcome):
                delivery_started.set()
                await release_delivery.wait()

        self.runtime.set_completion_handler(capture)
        archiving = asyncio.create_task(self.runtime.archive_exact(binding.id))
        await asyncio.wait_for(delivery_started.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)

        lifecycle = self.runtime.lifecycle_state(binding.id)
        self.assertIsNotNone(lifecycle)
        self.assertEqual(lifecycle.state, ThreadLifecycleState.ARCHIVING)
        with self.assertRaises(ThreadLifecycleError):
            await self.runtime.capture_submission_admission(binding.id)

        release_delivery.set()
        archived = await archiving

        self.assertFalse(archived.active)
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertEqual(
            sum(
                isinstance(item, ThreadActivityDiscardedOutcome)
                for item in self.outcomes
            ),
            1,
        )

    async def test_archive_unavailable_turn_delegates_without_recovery_or_stop(
        self,
    ) -> None:
        self.codex.read_errors.extend(
            TransportClosedError(f"read failure {index}")
            for index in range(3)
        )
        binding = self.binding()
        submission = await self.submit(binding)
        submission.release_receipt_attempt()

        while True:
            active = self.runtime.active_turn(binding.id)
            if (
                active is not None
                and active.state is ActiveState.OBSERVATION_UNAVAILABLE
            ):
                break
            await asyncio.sleep(0)
        await self.runtime.wait_idle()
        reads_before = len(self.codex.read_calls)
        resumes_before = len(self.codex.resume_calls)

        archived = await self.runtime.archive_exact(binding.id)

        self.assertFalse(archived.active)
        self.assertEqual(self.codex.archive_calls, [submission.thread_id])
        self.assertEqual(len(self.codex.read_calls), reads_before)
        self.assertEqual(len(self.codex.resume_calls), resumes_before)
        self.assertEqual(self.codex.handles[0].interrupt_count, 0)
        self.assertEqual(self.cleanup.calls, [])
        self.assertIsNone(self.runtime.active_turn(binding.id))

    async def test_archive_running_goal_delegates_without_pause_or_cleanup(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="archive this active Goal",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        archived = await self.runtime.archive_exact(binding.id)
        await self.runtime.wait_idle()

        self.assertFalse(archived.active)
        self.assertEqual(self.codex.archive_calls, [submission.thread_id])
        self.assertEqual(control.handles[0].pause_calls, 0)
        self.assertTrue(control.handles[0].closed)
        self.assertEqual(self.cleanup.calls, [])
        self.assertIsNone(self.runtime.active_goal(binding.id))
        discarded = next(
            item
            for item in self.outcomes
            if isinstance(item, ThreadActivityDiscardedOutcome)
        )
        self.assertEqual(discarded.binding_id, binding.id)
        self.assertEqual(discarded.thread_id, submission.thread_id)
        self.assertEqual(discarded.turn_id, submission.logical_turn_id)

    async def test_delete_running_turn_delegates_without_local_stop(
        self,
    ) -> None:
        self.codex.read_gate = asyncio.Event()
        binding = self.binding()
        submission = await self.submit(binding)

        deleted = await self.runtime.delete_exact(
            binding.id,
            expected_native_thread_id=submission.thread_id,
        )

        self.assertEqual(deleted.id, binding.id)
        self.assertEqual(self.delete_control.calls, [submission.thread_id])
        self.assertEqual(self.codex.handles[0].interrupt_count, 0)
        self.assertEqual(self.cleanup.calls, [])
        self.assertIsNone(self.runtime.active_turn(binding.id))
        with self.assertRaises(BindingNotFound):
            self.store.get(binding.id)
        await self.runtime.wait_idle()

    async def test_delete_compacting_thread_delegates_without_terminal_wait(
        self,
    ) -> None:
        binding = self.binding()
        first = await self.submit(binding, "materialize before compaction")
        await self.finish(self.codex.handles[0], first)
        compact = await self.runtime.compact(
            binding=self.store.get(binding.id),
            owner_id="ou_user",
            origin=object(),
        )

        deleted = await self.runtime.delete_exact(
            binding.id,
            expected_native_thread_id=compact.thread_id,
        )
        await self.runtime.wait_idle()

        self.assertEqual(deleted.id, binding.id)
        self.assertEqual(self.delete_control.calls, [compact.thread_id])
        self.assertEqual(self.cleanup.calls, [])
        self.assertFalse(self.runtime.is_compacting(binding.id))

    async def test_lifecycle_reservation_blocks_only_the_target_binding(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        other = self.binding()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def blocked_delete(thread_id: str) -> None:
            self.delete_control.calls.append(thread_id)
            entered.set()
            await release.wait()

        with patch.object(
            self.delete_control,
            "delete",
            side_effect=blocked_delete,
        ):
            deleting = asyncio.create_task(
                self.runtime.delete_exact(
                    binding.id,
                    expected_native_thread_id="native-1",
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)
            with self.assertRaises(ThreadLifecycleError):
                await self.runtime.capture_submission_admission(binding.id)
            admission = await self.runtime.capture_submission_admission(other.id)
            self.assertEqual(admission.binding_id, other.id)
            release.set()
            deleted = await deleting

        self.assertEqual(deleted.id, binding.id)

    async def test_delete_stopping_turn_does_not_wait_for_terminal_proof(
        self,
    ) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        snapshot = self.runtime.binding_runtime_snapshot(binding.id)
        handle = self.codex.handles[0]
        handle.complete_on_interrupt = False

        self.assertEqual(
            await self.runtime.stop_exact(
                binding.id,
                expected_activity_revision=snapshot.activity_revision,
                expected_turn_id=submission.turn_id,
            ),
            StopDisposition.REQUESTED,
        )
        deleted = await self.runtime.delete_exact(
            binding.id,
            expected_native_thread_id=submission.thread_id,
        )

        self.assertEqual(deleted.id, binding.id)
        self.assertEqual(self.delete_control.calls, [submission.thread_id])
        self.assertEqual(handle.interrupt_count, 1)
        self.assertEqual(self.cleanup.calls, [submission.thread_id])
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        await self.runtime.wait_idle()

    async def test_delete_response_loss_keeps_binding_without_catalog_or_retry(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        self.delete_control.errors.append(RuntimeError("lost response"))

        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.delete_exact(
                binding.id, expected_native_thread_id="native-1",
            )

        self.assertEqual(self.delete_control.calls, ["native-1"])
        self.assertEqual(self.codex.thread_list_calls, [])
        self.assertEqual(self.codex.read_calls, [])
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")
        self.assertEqual(
            self.runtime.lifecycle_state(binding.id).state,
            ThreadLifecycleState.UNKNOWN,
        )
        self.assertTrue(self.runtime._accepting)

    async def test_archive_response_loss_commits_when_catalog_proves_archived(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        self.codex.archive_errors.append(RuntimeError("lost response"))

        with patch.object(
            self.runtime,
            "thread_catalog_state",
            return_value=NativeThreadCatalogState.ARCHIVED,
        ) as reconcile:
            archived = await self.runtime.archive_exact(binding.id)

        self.assertFalse(archived.active)
        self.assertEqual(self.codex.archive_calls, ["native-1"])
        reconcile.assert_awaited_once_with("native-1")
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))

    async def test_archive_response_loss_releases_reservation_when_still_active(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        self.codex.archive_errors.append(RuntimeError("lost response"))

        with (
            patch.object(
                self.runtime,
                "thread_catalog_state",
                return_value=NativeThreadCatalogState.ACTIVE,
            ) as reconcile,
            self.assertRaises(ThreadLifecycleError),
        ):
            await self.runtime.archive_exact(binding.id)

        self.assertEqual(self.codex.archive_calls, ["native-1"])
        reconcile.assert_awaited_once_with("native-1")
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")

    async def test_active_and_archived_delete_share_the_same_native_primitive(
        self,
    ) -> None:
        active = self.binding()
        self.store.assign_native_thread_id(active.id, "native-active")
        archived = self.binding()
        self.store.assign_native_thread_id(archived.id, "native-archived")

        await self.runtime.delete_exact(
            active.id,
            expected_native_thread_id="native-active",
        )
        await self.runtime.delete_archived_exact(
            archived.id,
            expected_native_thread_id="native-archived",
        )

        self.assertEqual(
            self.delete_control.calls,
            ["native-active", "native-archived"],
        )

    async def test_archive_response_loss_is_binding_local(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        self.codex.archive_errors.append(RuntimeError("lost response"))

        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.archive_exact(binding.id)

        self.assertTrue(self.store.get(binding.id).active)
        self.assertEqual(
            self.runtime.lifecycle_state(binding.id).state,
            ThreadLifecycleState.UNKNOWN,
        )
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.capture_submission_admission(binding.id)
        other = self.binding()
        admission = await self.runtime.capture_submission_admission(other.id)
        self.assertEqual(admission.binding_id, other.id)
        self.assertTrue(self.runtime._accepting)

    async def test_delete_lazy_binding_never_calls_native_delete(self) -> None:
        binding = self.binding()

        deleted = await self.runtime.delete_exact(
            binding.id,
            expected_native_thread_id=binding.native_thread_id,
        )

        self.assertEqual(deleted.id, binding.id)
        self.assertEqual(self.delete_control.calls, [])
        with self.assertRaises(BindingNotFound):
            self.store.get(binding.id)
        self.assertIsNone(self.store.active_binding(self.scope.key))

    async def test_exact_lazy_delete_never_reaches_materialized_adapter(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")

        with self.assertRaises(ThreadDeleteUnavailable):
            await self.runtime.delete_lazy_exact(binding.id)

        self.assertEqual(self.delete_control.calls, [])
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")

    async def test_stale_lazy_delete_snapshot_cannot_expand_to_native_delete(
        self,
    ) -> None:
        stale = self.binding()
        self.store.assign_native_thread_id(stale.id, "native-1")

        with self.assertRaises(ThreadDeleteTargetChanged):
            await self.runtime.delete_exact(
                stale.id,
                expected_native_thread_id=stale.native_thread_id,
            )

        self.assertEqual(self.delete_control.calls, [])
        self.assertEqual(self.store.get(stale.id).native_thread_id, "native-1")

    async def test_delete_native_ack_precedes_local_binding_delete(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)

        deleted = await self.runtime.delete_exact(
            binding.id,
            expected_native_thread_id=binding.native_thread_id,
        )

        self.assertEqual(deleted.id, binding.id)
        self.assertEqual(self.delete_control.calls, ["native-1"])
        with self.assertRaises(BindingNotFound):
            self.store.get(binding.id)

    async def test_delete_archived_does_not_preflight_native_catalog(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        archived = SimpleNamespace(
            id="native-1",
            name="Archived",
            preview="history",
        )
        self.codex.thread_list_pages = [
            SimpleNamespace(data=[], next_cursor=None),
            SimpleNamespace(data=[archived], next_cursor=None),
            SimpleNamespace(data=[], next_cursor=None),
            SimpleNamespace(data=[archived], next_cursor=None),
        ]

        deleted = await self.runtime.delete_archived_exact(
            binding.id,
            expected_native_thread_id="native-1",
        )

        self.assertEqual(deleted.id, binding.id)
        self.assertEqual(self.delete_control.calls, ["native-1"])
        self.assertEqual(self.codex.thread_list_calls, [])
        with self.assertRaises(BindingNotFound):
            self.store.get(binding.id)

    async def test_delete_archived_uses_same_primitive_even_if_catalog_changed(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        active = SimpleNamespace(id="native-1", name=None, preview="history")
        self.codex.thread_list_pages = [
            SimpleNamespace(data=[active], next_cursor=None),
            SimpleNamespace(data=[], next_cursor=None),
            SimpleNamespace(data=[active], next_cursor=None),
            SimpleNamespace(data=[], next_cursor=None),
        ]

        deleted = await self.runtime.delete_archived_exact(
            binding.id,
            expected_native_thread_id="native-1",
        )

        self.assertEqual(deleted.id, binding.id)
        self.assertEqual(self.delete_control.calls, ["native-1"])
        self.assertEqual(self.codex.thread_list_calls, [])

    async def test_delete_explicit_rejection_keeps_binding_without_catalog(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        for message in (
            "thread history is referenced by a fork",
            "no rollout found for thread id native-1",
        ):
            with self.subTest(message=message):
                self.delete_control.errors.append(ThreadDeleteRejected(message))
                with self.assertRaisesRegex(ThreadLifecycleError, "会话已保留"):
                    await self.runtime.delete_exact(
                        binding.id, expected_native_thread_id="native-1",
                    )
                self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")
                self.assertIsNone(self.runtime.lifecycle_state(binding.id))
                self.assertTrue(self.runtime._accepting)
        self.assertEqual(self.delete_control.calls, ["native-1", "native-1"])
        self.assertEqual(self.codex.thread_list_calls, [])
        self.assertEqual(self.codex.read_calls, [])

    def enable_subscription_release(self):
        subscription = FakeThreadSubscriptionControl()
        inspector = FakeBackgroundTerminalInspector()
        self.runtime._thread_subscription_control = subscription
        self.runtime._background_terminal_inspector = inspector
        self.runtime._ordinary_thread_idle_seconds = 3600
        self.addAsyncCleanup(self.runtime.cancel_tasks)
        return subscription, inspector

    async def test_delete_rejection_preserves_running_turn_for_steer_and_stop(self) -> None:
        subscription_control, inspector = self.enable_subscription_release()
        binding = self.binding()
        submission = await self.submit(binding)
        submission.release_receipt_attempt()
        active = self.runtime._active[binding.id]
        subscription = self.runtime._subscriptions[binding.id]
        task = active.task
        handle = self.codex.handles[0]
        self.delete_control.errors.append(ThreadDeleteRejected("fork references history"))

        with self.assertRaises(ThreadLifecycleError):
            await self.runtime.delete_exact(
                binding.id, expected_native_thread_id=submission.thread_id,
            )

        self.assertIs(self.runtime._active[binding.id], active)
        self.assertIs(active.task, task)
        self.assertFalse(task.done())
        self.assertTrue(active.activity_observation_enabled)
        self.assertIs(self.runtime._subscriptions[binding.id], subscription)
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertEqual(handle.interrupt_count, 0)
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(self.outcomes, [])
        self.assertEqual(self.store.get(binding.id).native_thread_id, submission.thread_id)

        steered = await self.submit(self.store.get(binding.id), "continue this exact turn")
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(steered.turn_id, submission.turn_id)
        self.assertEqual(handle.steers, ["continue this exact turn"])
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(subscription.state, ThreadSubscriptionState.SUBSCRIBED)
        self.assertIsNone(subscription.idle_task)
        self.assertIsNone(subscription.release_deadline)
        self.assertEqual(subscription_control.calls, [])
        self.assertEqual(inspector.calls, [])
        self.assertEqual(await self.runtime.stop(binding.id), StopDisposition.REQUESTED)
        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertEqual(handle.interrupt_count, 1)
        self.assertEqual(len(self.outcomes), 1)
        outcome = self.outcomes[0]
        self.assertIsInstance(outcome, TurnOutcome)
        self.assertEqual(outcome.turn_id, submission.turn_id)
        self.assertEqual(outcome.result.status.value, "interrupted")
        self.assertIsNone(self.runtime.active_turn(binding.id))

    async def test_delete_rejection_does_not_discard_completion_during_request(self) -> None:
        subscription_control, inspector = self.enable_subscription_release()
        binding = self.binding()
        submission = await self.submit(binding)
        submission.release_receipt_attempt()
        entered, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def capture(outcome) -> None:
            self.outcomes.append(outcome)
            if isinstance(outcome, TurnOutcome):
                completed.set()

        async def reject_after_completion(thread_id: str) -> None:
            self.delete_control.calls.append(thread_id)
            entered.set()
            await release.wait()
            raise ThreadDeleteRejected("fork references history")

        self.runtime.set_completion_handler(capture)
        with patch.object(self.delete_control, "delete", side_effect=reject_after_completion):
            deleting = asyncio.create_task(self.runtime.delete_exact(
                binding.id, expected_native_thread_id=submission.thread_id,
            ))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                self.codex.handles[0].complete(response="finished while deletion was pending")
                await asyncio.wait_for(completed.wait(), timeout=2)
                self.assertEqual(
                    self.runtime.lifecycle_state(binding.id).state,
                    ThreadLifecycleState.DELETING,
                )
            finally:
                release.set()
                with self.assertRaises(ThreadLifecycleError):
                    await deleting

        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertEqual(len(self.outcomes), 1)
        self.assertEqual(self.outcomes[0].turn_id, submission.turn_id)
        self.assertEqual(
            self.outcomes[0].result.final_response, "finished while deletion was pending",
        )
        self.assertEqual(self.store.get(binding.id).native_thread_id, submission.thread_id)
        subscription = self.runtime._subscriptions[binding.id]
        self.assertEqual(subscription.state, ThreadSubscriptionState.RELEASE_PENDING)
        self.assertIsNotNone(subscription.idle_task)
        self.assertFalse(subscription.idle_task.done())
        self.assertGreater(subscription.release_deadline, asyncio.get_running_loop().time())
        self.assertEqual(subscription_control.calls, [])
        self.assertEqual(inspector.calls, [])

    async def test_delete_results_after_idle_timer_expiry_rearm_only_explicit_rejection(self) -> None:
        subscription_control, inspector = self.enable_subscription_release()
        for native_error, expected_error, rearm in (
            (ThreadDeleteRejected("fork references history"), ThreadLifecycleError, True),
            (RuntimeError("delete response lost"), ThreadLifecycleStateUnknown, False),
        ):
            with self.subTest(rearm=rearm):
                entered, release = asyncio.Event(), asyncio.Event()
                timer_expiries = [asyncio.Event(), asyncio.Event()]
                timer_started = [asyncio.Event(), asyncio.Event()]
                scheduled_delays = []
                release_after_delay = self.runtime._release_subscription_after_delay
                calls_before = list(subscription_control.calls)
                inspections_before = list(inspector.calls)

                async def controlled_idle_timer(record, generation, delay, scheduled_active):
                    # Exercise the real expiry path, replacing only elapsed
                    # time with an explicit event for each scheduled timer.
                    index = len(scheduled_delays)
                    scheduled_delays.append(delay)
                    timer_started[index].set()
                    await timer_expiries[index].wait()
                    await release_after_delay(record, generation, 0, scheduled_active)

                async def delayed_delete(thread_id: str) -> None:
                    self.delete_control.calls.append(thread_id)
                    entered.set()
                    await release.wait()
                    raise native_error

                with (
                    patch.object(self.runtime, "_release_subscription_after_delay",
                                 side_effect=controlled_idle_timer),
                    patch.object(self.delete_control, "delete", side_effect=delayed_delete),
                ):
                    binding = self.binding()
                    submission = await self.submit(binding)
                    await self.finish(self.codex.handles[-1], submission)
                    record = self.runtime._subscriptions[binding.id]
                    first_timer = record.idle_task
                    self.assertIsNotNone(first_timer)
                    await asyncio.wait_for(timer_started[0].wait(), timeout=2)
                    deleting = asyncio.create_task(self.runtime.delete_exact(
                        binding.id, expected_native_thread_id=submission.thread_id,
                    ))
                    try:
                        await asyncio.wait_for(entered.wait(), timeout=2)
                        timer_expiries[0].set()
                        await asyncio.wait_for(first_timer, timeout=2)
                        self.assertEqual(record.state, ThreadSubscriptionState.SUBSCRIBED)
                        self.assertIsNone(record.idle_task)
                        self.assertIsNone(record.release_deadline)
                        self.assertEqual(subscription_control.calls, calls_before)
                        self.assertEqual(inspector.calls, inspections_before)
                    finally:
                        release.set()
                        with self.assertRaises(expected_error):
                            await deleting

                    if rearm:
                        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
                        self.assertEqual(record.state, ThreadSubscriptionState.RELEASE_PENDING)
                        second_timer = record.idle_task
                        self.assertIsNotNone(second_timer)
                        self.assertIsNot(second_timer, first_timer)
                        await asyncio.wait_for(timer_started[1].wait(), timeout=2)
                        self.assertEqual(scheduled_delays, [3600, 3600])
                        timer_expiries[1].set()
                        await asyncio.wait_for(second_timer, timeout=2)
                        self.assertEqual(record.state, ThreadSubscriptionState.RELEASED)
                        self.assertEqual(subscription_control.calls, calls_before + [submission.thread_id])
                        self.assertEqual(inspector.calls, inspections_before + [submission.thread_id])
                    else:
                        self.assertEqual(
                            self.runtime.lifecycle_state(binding.id).state,
                            ThreadLifecycleState.UNKNOWN,
                        )
                        self.assertEqual(record.state, ThreadSubscriptionState.SUBSCRIBED)
                        self.assertIsNone(record.idle_task)
                        self.assertIsNone(record.release_deadline)
                        self.assertEqual(scheduled_delays, [3600])
                        self.assertEqual(subscription_control.calls, calls_before)
                        self.assertEqual(inspector.calls, inspections_before)
                        with self.assertRaises(ThreadLifecycleStateUnknown):
                            await self.runtime.capture_submission_admission(binding.id)

    async def test_delete_rejection_after_native_shutdown_observes_terminal_and_resumes(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        submission.release_receipt_attempt()
        handle = self.codex.handles[0]

        async def shutdown_then_reject(thread_id: str) -> None:
            self.delete_control.calls.append(thread_id)
            # Some explicit delete failures occur after native shutdown. The
            # existing observer must consume the resulting terminal itself.
            handle.complete(status="interrupted")
            raise ThreadDeleteRejected("history removal rejected after shutdown")

        with patch.object(self.delete_control, "delete", side_effect=shutdown_then_reject):
            with self.assertRaises(ThreadLifecycleError):
                await self.runtime.delete_exact(
                    binding.id, expected_native_thread_id=submission.thread_id,
                )

        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertIsNone(self.runtime.active_turn(binding.id))
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertTrue(self.runtime._accepting)
        self.assertEqual(len(self.outcomes), 1)
        self.assertIsInstance(self.outcomes[0], TurnOutcome)
        self.assertEqual(self.outcomes[0].turn_id, submission.turn_id)
        self.assertEqual(self.outcomes[0].result.status.value, "interrupted")
        self.assertEqual(handle.interrupt_count, 0)
        self.assertEqual(self.cleanup.calls, [])

        continued = await self.submit(self.store.get(binding.id), "continue preserved history")
        self.assertEqual(continued.disposition, SubmitDisposition.STARTED)
        self.assertEqual(continued.thread_id, submission.thread_id)
        self.assertNotEqual(continued.turn_id, submission.turn_id)
        self.assertEqual(len(self.codex.start_kwargs), 1)
        await self.finish(self.codex.handles[-1], continued)
        self.assertEqual([outcome.turn_id for outcome in self.outcomes], [
            submission.turn_id, continued.turn_id,
        ])
        self.assertTrue(all(isinstance(outcome, TurnOutcome) for outcome in self.outcomes))

    async def test_delete_rejection_preserves_goal_consumer_and_finalization(self) -> None:
        binding, handle, submission = await self.start_fake_goal()
        active = self.runtime._goals[binding.id]
        task = active.task
        subscription = self.runtime._subscriptions[binding.id]
        self.delete_control.errors.append(ThreadDeleteRejected("fork references history"))

        with self.assertRaises(ThreadLifecycleError):
            await self.runtime.delete_exact(
                binding.id, expected_native_thread_id=submission.thread_id,
            )

        self.assertIs(self.runtime._goals[binding.id], active)
        self.assertIs(active.task, task)
        self.assertFalse(task.done())
        self.assertTrue(active.activity_observation_enabled)
        self.assertIs(self.runtime._subscriptions[binding.id], subscription)
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertFalse(handle.closed)
        self.assertEqual(handle.pause_calls, 0)
        self.assertEqual(self.outcomes, [])
        steered = await self.submit(binding, "continue the Goal")
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(handle.steers, [(submission.logical_turn_id, "continue the Goal")])

        handle.finish(response="preserved Goal completion")
        self.assertTrue(await self.runtime.wait_idle(timeout=2))
        self.assertEqual(len(self.outcomes), 1)
        outcome = self.outcomes[0]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.final_response, "preserved Goal completion")
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.CLEARED)
        self.assertEqual(handle.control.clear_calls, [submission.thread_id])
        self.assertIsNone(self.runtime.active_goal(binding.id))

    async def test_goal_retains_the_observed_command_after_tap_loss_and_rejected_delete(self):
        from netizen_cli.runtime.codex.reply_events import CodexReplyEvents
        from netizen_cli.channel.reply_events import PresentationKey
        from tests.support.channel_fixtures import channel_fixture
        from tests.support.channel_messages import FakeMessage
        from tests.support.process_transport import ProcessTransport

        binding, handle, submission = await self.start_fake_goal()
        key = PresentationKey(binding.id, submission.thread_id, submission.logical_turn_id)
        events = CodexReplyEvents(codex_channel_modules(self.runtime), CodexOrdinarySessions(self.runtime))
        opened = events.opened(key, FakeMessage("go", message_id="in"), BindingTaskFeedback(), goal=True,
                               reply=AsyncMock(), reply_partial=AsyncMock())
        async with channel_fixture() as fx, asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            wire = ProcessTransport([])
            presenter = fx.app._progress_cards
            presenter._process_port = wire.port
            polled = asyncio.Event()
            observe = opened.observe
            def read():
                polled.set()
                return observe()
            presenter._poll_seconds = .001
            await presenter.open(replace(opened, observe=read))
            handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id,
                event=TurnActivityEvent("read", TurnActivityKind.COMMAND, TurnActivityStatus.IN_PROGRESS, 1, text="Read")))
            retained = observe().snapshot.process_items
            handle.fail_activity()
            self.delete_control.errors.append(ThreadDeleteRejected("fork references history"))
            with self.assertRaises(ThreadLifecycleError):
                await self.runtime.delete_exact(binding.id, expected_native_thread_id=submission.thread_id)
            self.assertIsNone(handle.activity_sink)
            snapshot = observe().snapshot
            self.assertEqual(len(snapshot.process_items), 1)
            polled.clear()
            await polled.wait()
            writer = presenter._process[key]
            await writer.ready.wait()
            self.assertEqual(snapshot.process_items, retained)
            self.assertFalse(wire.completed)
            handle.finish(response="done")
            self.assertTrue(await self.runtime.wait_idle(timeout=2))
            await fx.app.handle_completion(replace(self.outcomes[-1], origin=opened.target.origin))
            await writer.task
            wire.assert_retained_completion(self, "done")

    async def test_goal_rollover_reuses_one_wire_step_after_an_empty_poll(self):
        from netizen_cli.runtime.codex.reply_events import CodexReplyEvents
        from netizen_cli.channel.reply_events import PresentationKey
        from tests.support.channel_fixtures import channel_fixture
        from tests.support.channel_messages import FakeMessage
        from tests.support.process_transport import ProcessTransport
        from tests.support.process_transport import check_pairs

        binding, handle, submission = await self.start_fake_goal()
        key = PresentationKey(binding.id, submission.thread_id, submission.logical_turn_id)
        opened = CodexReplyEvents(codex_channel_modules(self.runtime), CodexOrdinarySessions(self.runtime)).opened(
            key, FakeMessage("go", message_id="in"), BindingTaskFeedback(), goal=True, reply=AsyncMock(), reply_partial=AsyncMock())
        plan = (TurnPlanStepSnapshot("Inspect", TurnPlanStepState.IN_PROGRESS),)
        clock = [1_800_000_000]
        async with channel_fixture() as fx, asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            wire = ProcessTransport([])
            presenter = fx.app._progress_cards
            presenter._process_port = wire.port
            presenter._poll_seconds = .001
            presenter._clock = lambda: clock[0]
            polled = asyncio.Event()
            def read():
                polled.set()
                return opened.observe()
            def updates():
                return [check_pairs(args[1]) for name, args, _ in wire.events if name == "process.update"]
            with patch("netizen_cli.activity_accumulator.time", side_effect=lambda: clock[0]):
                handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id, plan_updated=True, steps=plan))
                await presenter.open(replace(opened, observe=read))
                state = presenter._process[key]
                await state.ready.wait()
                self.assertEqual(updates(), [({("step", "Inspect"): clock[0]}, set())])
                clock[0] += 1
                handle.rollover("next")
                handle.emit_activity(TurnActivityNotificationProjection(turn_id="next", turn_started=True))
                polled.clear()
                await polled.wait()
                clock[0] += 1
                handle.emit_activity(TurnActivityNotificationProjection(turn_id="next", plan_updated=True, steps=plan,
                    event=TurnActivityEvent("read", TurnActivityKind.COMMAND, TurnActivityStatus.IN_PROGRESS, 1, text="Read")))
                while len(updates()) < 2:
                    await asyncio.sleep(0)
                for starts, ends in updates():
                    self.assertEqual(starts[("step", "Inspect")], 1_800_000_000)
                    self.assertNotIn(("step", "Inspect"), ends)
                presenter.end_process_run(key, "done")
                await state.task
                starts, ends = updates()[-1]
                self.assertEqual(set(starts), ends)
                self.assertEqual(starts[("step", "Inspect")], 1_800_000_000)
                self.assertEqual(len(wire.completed), 1)
        handle.finish(response="done")
        self.assertTrue(await self.runtime.wait_idle(timeout=2))

    async def test_held_goal_delete_can_first_show_only_previously_observed_rows(self):
        from netizen_cli.runtime.codex.reply_events import CodexReplyEvents
        from netizen_cli.channel.reply_events import PresentationKey
        from tests.support.channel_fixtures import channel_fixture
        from tests.support.channel_messages import FakeMessage
        from tests.support.process_transport import ProcessTransport

        binding, handle, submission = await self.start_fake_goal()
        key = PresentationKey(binding.id, submission.thread_id, submission.logical_turn_id)
        origin = FakeMessage("go", message_id="in")
        opened = CodexReplyEvents(codex_channel_modules(self.runtime), CodexOrdinarySessions(self.runtime)).opened(
            key, origin, BindingTaskFeedback(), goal=True, reply=AsyncMock(), reply_partial=AsyncMock())
        entered, release, poll = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def reject(_):
            entered.set()
            await release.wait()
            raise ThreadDeleteRejected("fork references history")
        async with channel_fixture() as fx, asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            presenter = fx.app._progress_cards
            wire = ProcessTransport([])
            presenter._process_port = wire.port
            presenter._poll_seconds = .001
            initial = opened.observe()
            await presenter.open(replace(opened, observe=lambda: opened.observe() if poll.is_set() else initial))
            handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id,
                event=TurnActivityEvent("read-A", TurnActivityKind.COMMAND, TurnActivityStatus.IN_PROGRESS, 1, text="read A")))
            observed = opened.observe().snapshot
            with patch.object(self.delete_control, "delete", side_effect=reject):
                pending = asyncio.create_task(self.runtime.delete_exact(binding.id, expected_native_thread_id=submission.thread_id))
                try:
                    await entered.wait()
                    handle.rollover("B")
                    handle.emit_activity(TurnActivityNotificationProjection(turn_id="B", turn_started=True))
                    handle.emit_activity(TurnActivityNotificationProjection(turn_id="B",
                        event=TurnActivityEvent("read-B", TurnActivityKind.COMMAND, TurnActivityStatus.IN_PROGRESS, 2, text="read B")))
                    retained = opened.observe().snapshot
                    self.assertEqual(retained.physical_turn_id, observed.physical_turn_id)
                    self.assertEqual(retained.process_items, observed.process_items)
                    self.assertFalse(wire.events)
                    poll.set()
                    state = presenter._process[key]
                    await state.ready.wait()
                    self.assertFalse(wire.completed)
                finally:
                    release.set()
                    with self.assertRaises(ThreadLifecycleError):
                        await pending
            handle.finish(response="done")
            await self.runtime.wait_idle()
            await fx.app.handle_completion(replace(self.outcomes[-1], origin=origin))
            await state.task
            wire.assert_retained_completion(self, "done")

    async def test_ordinary_offered_step_survives_position_thirteen(self):
        from netizen_cli.channel.reply_events import PresentationKey
        from tests.support.process_transport import check_displaced_step

        self.runtime._turn_plan_observer = observer = FakeTurnPlanObserver()
        binding = self.binding()
        sub = await self.submit(binding)
        def observe(steps):
            observer.append(thread_id=sub.thread_id, turn_id=sub.turn_id, steps=steps)
            return self.runtime.turn_activity(binding.id, refresh_plan=True)
        try:
            await check_displaced_step(self, PresentationKey(binding.id, sub.thread_id, sub.turn_id), observe)
        finally:
            await self.finish(self.codex.handles[-1], sub)

    async def test_goal_offered_step_survives_position_thirteen(self):
        await self.check_displaced_goal_step(rollover=False)

    async def test_goal_offered_step_survives_position_thirteen_on_first_plan_after_rollover(self):
        await self.check_displaced_goal_step(rollover=True)

    async def check_displaced_goal_step(self, *, rollover):
        from netizen_cli.channel.app_values import _goal_reply_activity
        from netizen_cli.channel.reply_events import PresentationKey
        from tests.support.process_transport import check_displaced_step

        binding, handle, submission = await self.start_fake_goal()
        key = PresentationKey(binding.id, submission.thread_id, submission.logical_turn_id)
        def observe(steps):
            handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.record.id, plan_updated=True, steps=steps))
            return _goal_reply_activity(self.runtime.goal_activity(binding.id))
        def advance():
            handle.rollover("next")
            handle.emit_activity(TurnActivityNotificationProjection(turn_id="next", turn_started=True))
            return _goal_reply_activity(self.runtime.goal_activity(binding.id))
        try:
            await check_displaced_step(self, key, observe, advance if rollover else None)
        finally:
            handle.finish(response="done")
            await self.runtime.wait_idle()

    async def test_goal_terminal_uses_finished_checklist_rows_since_the_last_poll(self):
        from netizen_cli.runtime.codex.reply_events import CodexReplyEvents
        from netizen_cli.channel.reply_events import PresentationKey
        from tests.support.channel_fixtures import channel_fixture
        from tests.support.channel_messages import FakeMessage
        from tests.support.process_transport import ProcessTransport, check_pairs

        binding, handle, submission = await self.start_fake_goal()
        key = PresentationKey(binding.id, submission.thread_id, submission.logical_turn_id)
        origin = FakeMessage("go", message_id="in")
        opened = CodexReplyEvents(codex_channel_modules(self.runtime), CodexOrdinarySessions(self.runtime)).opened(
            key, origin, BindingTaskFeedback(), goal=True, reply=AsyncMock(), reply_partial=AsyncMock())
        start = 1_800_000_000
        clock = [start]
        async with channel_fixture() as fx, asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            wire = ProcessTransport([])
            presenter = fx.app._progress_cards
            presenter._process_port = wire.port
            presenter._clock = lambda: clock[0]
            presenter._poll_seconds = 60
            with patch("netizen_cli.activity_accumulator.time", side_effect=lambda: clock[0]):
                handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id, plan_updated=True,
                    steps=(TurnPlanStepSnapshot("Inspect", TurnPlanStepState.IN_PROGRESS),)))
                await presenter.open(opened)
                state = presenter._process[key]
                await state.ready.wait()
                clock[0] += 2
                handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id, plan_updated=True,
                    steps=tuple(TurnPlanStepSnapshot(name, TurnPlanStepState.COMPLETED) for name in ("Inspect", "Verify"))))
                clock[0] = start + 9
                handle.finish(response="done")
                await self.runtime.wait_idle()
                outcome = self.outcomes[-1]
                self.assertEqual([(row.text, row.finished_at) for row in outcome.activity.process_items],
                                 [("Inspect", start + 2), ("Verify", start + 2)])
                await fx.app.handle_completion(replace(outcome, origin=origin))
                await state.task
            frames = [args[1] for name, args, _ in wire.events if name == "process.update"]
            self.assertEqual(len(frames), 2)
            self.assertEqual(check_pairs(frames[0]), ({("step", "Inspect"): start}, set()))
            starts, ends = check_pairs(frames[-1])
            self.assertEqual(starts, {("step", "Inspect"): start, ("step", "Verify"): start + 2})
            self.assertEqual(ends, set(starts))
            self.assertEqual([int(frame["timestamp"]) for frame in frames[-1] if frame["event_type"] == "STEP_FINISHED"],
                             [start + 2, start + 2])
            self.assertEqual([args[1] for name, args, _ in wire.events if name == "process.complete"], ["done"])

    async def test_delete_rejection_preserves_compaction_observer_and_reservation(self) -> None:
        binding = self.binding()
        first = await self.submit(binding)
        await self.finish(self.codex.handles[0], first)
        compact = await self.runtime.compact(
            binding=self.store.get(binding.id), owner_id="ou_user", origin=object(),
        )
        compact.release_receipt_attempt()
        active = self.runtime._compacting[binding.id]
        task = active.task
        subscription = self.runtime._subscriptions[binding.id]
        self.delete_control.errors.append(ThreadDeleteRejected("fork references history"))

        with self.assertRaises(ThreadLifecycleError):
            await self.runtime.delete_exact(
                binding.id, expected_native_thread_id=compact.thread_id,
            )

        self.assertIs(self.runtime._compacting[binding.id], active)
        self.assertIs(active.task, task)
        self.assertFalse(task.done())
        self.assertIs(self.runtime._subscriptions[binding.id], subscription)
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertTrue(self.runtime.is_compacting(binding.id))
        with self.assertRaises(ThreadCompacting):
            await self.submit(self.store.get(binding.id), "must still wait for compaction")
        self.codex.finish_compaction()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))

        self.assertFalse(self.runtime.is_compacting(binding.id))
        self.assertEqual(len(self.outcomes), 2)
        self.assertIsInstance(self.outcomes[0], TurnOutcome)
        outcome = self.outcomes[1]
        self.assertIsInstance(outcome, CompactionOutcome)
        self.assertEqual(outcome.compact_turn_id, "compact-1")
        self.assertEqual(outcome.status, "completed")
        self.assertIsNone(outcome.error)

    async def test_delete_does_not_resume_or_read_before_native_mutation(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        self.codex.resume_errors.append(RuntimeError("must not resume"))

        deleted = await self.runtime.delete_exact(
            binding.id,
            expected_native_thread_id=binding.native_thread_id,
        )

        self.assertEqual(deleted.id, binding.id)
        self.assertEqual(self.delete_control.calls, ["native-1"])
        self.assertEqual(self.codex.resume_calls, [])
        self.assertEqual(self.codex.read_calls, [])
        with self.assertRaises(BindingNotFound):
            self.store.get(binding.id)
        self.assertTrue(self.runtime._accepting)

    async def test_delete_ignores_unrelated_thread_read_failures(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        self.codex.resume_errors.append(RuntimeError("resume failed"))
        deleted = await self.runtime.delete_exact(
            binding.id,
            expected_native_thread_id=binding.native_thread_id,
        )

        self.assertEqual(deleted.id, binding.id)
        self.assertEqual(self.delete_control.calls, ["native-1"])
        self.assertEqual(self.codex.resume_calls, [])
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertTrue(self.runtime._accepting)

    async def test_materialized_delete_is_unavailable_without_gap_contract(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        self.runtime._thread_delete_control = None

        with self.assertRaises(ThreadDeleteUnavailable):
            await self.runtime.delete_exact(
                binding.id,
                expected_native_thread_id=binding.native_thread_id,
            )

        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))

    async def test_delete_unknown_result_is_binding_local(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        self.delete_control.errors.append(RuntimeError("lost response"))

        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.delete_exact(
                binding.id,
                expected_native_thread_id=binding.native_thread_id,
            )

        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")
        lifecycle = self.runtime.lifecycle_state(binding.id)
        self.assertIsNotNone(lifecycle)
        self.assertEqual(lifecycle.state, ThreadLifecycleState.UNKNOWN)
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.capture_submission_admission(binding.id)
        self.assertTrue(self.runtime._accepting)

    async def test_delete_cancellation_retains_binding_local_unknown(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        self.delete_control.errors.append(asyncio.CancelledError())

        with self.assertRaises(asyncio.CancelledError):
            await self.runtime.delete_exact(
                binding.id,
                expected_native_thread_id=binding.native_thread_id,
            )

        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")
        self.assertEqual(
            self.runtime.lifecycle_state(binding.id).state,
            ThreadLifecycleState.UNKNOWN,
        )
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.capture_submission_admission(binding.id)
        before = self.store.get(binding.id)
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self._configure_feedback(before)
        self.assertEqual(self.store.get(binding.id), before)
        self.assertTrue(self.runtime._accepting)

    async def test_delete_local_commit_failure_is_binding_local(
        self,
    ) -> None:
        self.codex.read_gate = asyncio.Event()
        binding = self.binding()
        submission = await self.submit(binding)

        with patch.object(
            self.store,
            "delete_binding",
            side_effect=RuntimeError("sqlite commit lost"),
        ):
            with self.assertRaises(ThreadLifecycleStateUnknown):
                await self.runtime.delete_exact(
                    binding.id,
                    expected_native_thread_id=submission.thread_id,
                )

        await self.runtime.wait_idle()
        self.assertEqual(self.delete_control.calls, [submission.thread_id])
        self.assertEqual(
            self.store.get(binding.id).native_thread_id,
            submission.thread_id,
        )
        self.assertIsNone(self.runtime.active_turn(binding.id))
        self.assertTrue(
            any(
                isinstance(item, ThreadActivityDiscardedOutcome)
                for item in self.outcomes
            )
        )
        self.assertEqual(
            self.runtime.lifecycle_state(binding.id).state,
            ThreadLifecycleState.UNKNOWN,
        )
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.capture_submission_admission(binding.id)
        self.assertTrue(self.runtime._accepting)

    async def test_submit_rechecks_current_binding_after_goal_reconcile_await(self) -> None:
        first = self.binding()
        started = await self.submit(first, "materialize")
        await self.finish(self.codex.handles[0], started)
        second = self.binding()
        first = self.store.activate(
            scope_key=self.scope.key,
            binding_id=first.id,
        )
        admission = await self.runtime.capture_submission_admission(first.id)
        reconcile_started = asyncio.Event()
        release_reconcile = asyncio.Event()

        class BlockingGoalControl(FakeGoalControl):
            async def get(self, thread_id: str) -> GoalSnapshot | None:
                self.get_calls.append(thread_id)
                reconcile_started.set()
                await release_reconcile.wait()
                return None

        self.runtime._goal_control = BlockingGoalControl(self.codex)
        task = asyncio.create_task(
            self.submit(first, "must not run", admission=admission)
        )
        await asyncio.wait_for(reconcile_started.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)
        self.store.activate(scope_key=self.scope.key, binding_id=second.id)
        release_reconcile.set()

        with self.assertRaises(SteerRace):
            await asyncio.wait_for(task, timeout=EXPECTED_PROGRESS_TIMEOUT)
        self.assertEqual(len(self.codex.turn_inputs), 1)
        self.assertEqual(self.store.active_binding(self.scope.key).id, second.id)

    async def test_rename_is_supported_while_current_turn_is_running(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        binding = self.store.get(binding.id)

        name = await self.runtime.rename_exact(binding.id, "Running review")

        self.assertEqual(name, "Running review")
        self.assertEqual(
            self.codex.set_name_calls,
            [(binding.native_thread_id, "Running review")],
        )
        self.assertIsNotNone(self.runtime.active_turn(binding.id))
        await self.finish(self.codex.handles[0], submission)

    async def test_unarchive_activates_binding_without_archived_inventory(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        self.store.archive_binding(binding.id)
        binding = self.store.get(binding.id)
        restored = await self.runtime.restore_as_current_exact(binding.id)

        self.assertEqual(self.codex.thread_list_calls, [])
        self.assertEqual(self.codex.read_calls, [])
        self.assertEqual(self.codex.unarchive_calls, ["native-1"])
        self.assertEqual(self.codex.resume_calls, [("native-1", {"include_turns": False})])
        self.assertTrue(restored.active)
        self.assertEqual(self.store.active_binding(self.scope.key).id, binding.id)

    async def test_exact_restore_without_activation_preserves_other_pointer(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        other = self.binding()
        restored = await self.runtime.restore_exact(binding.id)

        self.assertFalse(restored.active)
        self.assertEqual(self.store.active_binding(self.scope.key).id, other.id)
        self.assertEqual(self.codex.unarchive_calls, ["native-1"])
        self.assertEqual(self.codex.resume_calls, [("native-1", {"include_turns": False})])
        self.assertEqual(self.codex.thread_list_calls, [])
        self.assertEqual(self.codex.read_calls, [])

    async def test_exact_stop_targets_running_inactive_binding(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding, "keep exact target")
        other = self.binding()

        result = await self.runtime.stop_exact(binding.id)

        self.assertEqual(result, StopDisposition.REQUESTED)
        self.assertEqual(self.store.active_binding(self.scope.key).id, other.id)
        self.assertEqual(self.codex.handles[0].interrupt_count, 1)
        await self.finish(self.codex.handles[0], submission)

    async def test_binding_runtime_snapshot_is_one_immutable_activity_view(self) -> None:
        binding = self.binding()
        idle = self.runtime.binding_runtime_snapshot(binding.id)

        submission = await self.submit(binding, "snapshot")
        running = self.runtime.binding_runtime_snapshot(binding.id)

        self.assertEqual(idle.binding_id, binding.id)
        self.assertIsNone(idle.turn)
        self.assertIsNone(idle.goal)
        self.assertFalse(idle.compacting)
        self.assertIsNone(idle.lifecycle)
        self.assertIsNone(idle.subscription)
        self.assertGreater(running.activity_revision, idle.activity_revision)
        self.assertEqual(running.turn.turn_id, submission.turn_id)
        self.assertEqual(running.subscription.thread_id, submission.thread_id)
        self.assertIsNone(running.context_window_usage)
        await self.finish(self.codex.handles[0], submission)

    async def test_unarchive_requires_exact_resume_before_activation(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        self.store.archive_binding(binding.id)
        binding = self.store.get(binding.id)
        self.codex.resume_errors.append(RuntimeError("resume failed"))

        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.restore_as_current_exact(binding.id)

        self.assertEqual(self.codex.unarchive_calls, ["native-1"])
        self.assertEqual(self.codex.resume_calls, [("native-1", {"include_turns": False})])
        self.assertFalse(self.store.get(binding.id).active)
        self.assertIsNone(self.store.active_binding(self.scope.key))
        self.assertEqual(
            self.runtime.lifecycle_state(binding.id).state,
            ThreadLifecycleState.UNKNOWN,
        )
        with self.assertRaises(ThreadLifecycleStateUnknown):
            await self.runtime.capture_submission_admission(binding.id)
        self.assertTrue(self.runtime._accepting)

    async def test_occupied_thread_after_unarchive_reports_partial_success(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        self.store.archive_binding(binding.id)
        self.codex.resume_errors.append(InvalidRequestError(
            -32600, "thread native-1 already has an active writer",
        ))

        with self.assertRaises(ThreadRestoreRejected) as raised:
            await self.runtime.restore_as_current_exact(binding.id)

        self.assertTrue(raised.exception.unarchived)
        self.assertEqual(self.codex.unarchive_calls, ["native-1"])
        self.assertEqual(self.codex.resume_calls, [
            ("native-1", {"include_turns": False}),
        ])
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertFalse(self.store.get(binding.id).active)
        self.assertIsNone(self.store.active_binding(self.scope.key))
        self.assertTrue(self.runtime._accepting)

    async def test_occupied_thread_releases_rename_reservation_for_later_retry(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        self.codex.resume_errors.append(InvalidRequestError(
            -32600, "thread native-1 already has an active writer",
        ))

        with self.assertRaises(ThreadOccupied):
            await self.runtime.rename_exact(binding.id, "new name")

        self.assertEqual(self.codex.set_name_calls, [])
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertTrue(self.runtime._accepting)
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(await self.runtime.rename_exact(binding.id, "new name"), "new name")
        self.assertEqual(self.codex.set_name_calls, [("native-1", "new name")])
        self.assertEqual(self.codex.resume_calls, [
            ("native-1", {"include_turns": False}),
        ] * 2)

    async def test_thread_metadata_rejects_repeated_pagination_cursor(self) -> None:
        self.codex.thread_list_pages = [
            SimpleNamespace(data=[], next_cursor="repeat"),
            SimpleNamespace(data=[], next_cursor="repeat"),
        ]

        with self.assertRaisesRegex(RuntimeError, "pagination cursor"):
            await self.runtime.thread_metadata(("native-missing",))

    async def submit(
        self,
        binding,
        text: object = "hello",
        admission: SubmissionAdmission | None = None,
        context_commit: ContextCursorCommit | None = None,
    ):
        return await self.runtime.submit(
            binding=binding,
            cwd=self.cwd,
            input=text,
            owner_id="ou_user",
            origin=object(),
            admission=admission,
            context_commit=context_commit,
        )

    def install_model_catalog(
        self,
        *,
        model_id: str = "catalog-model",
        model: str = "wire-model",
        effort_id: str = "dynamic-effort",
        service_tier_id: str = "priority-v2",
    ) -> object:
        effort_wire = SimpleNamespace(value=effort_id)
        self.codex.model_response = SimpleNamespace(
            data=[
                SimpleNamespace(
                    id=model_id,
                    model=model,
                    display_name="Catalog Model",
                    description="dynamic",
                    is_default=True,
                    default_reasoning_effort=effort_wire,
                    default_service_tier=None,
                    supported_reasoning_efforts=[
                        SimpleNamespace(
                            reasoning_effort=effort_wire,
                            description="dynamic effort",
                        )
                    ],
                    service_tiers=[
                        SimpleNamespace(
                            id=service_tier_id,
                            name="Fast v2",
                            description="dynamic tier",
                        )
                    ],
                )
            ],
            next_cursor=None,
        )
        return effort_wire

    async def finish(self, handle: FakeTurnHandle, submission) -> None:
        handle.complete()
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

    async def test_first_prompt_is_lazy_start_with_only_native_cwd(self) -> None:
        binding = self.binding()
        self.assertIsNone(binding.native_thread_id)
        self.assertEqual(self.codex.start_kwargs, [])

        submission = await self.submit(binding)

        self.assertEqual(submission.disposition, SubmitDisposition.STARTED)
        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd)}])
        self.assertEqual(self.codex.turn_inputs, [("native-1", "hello")])
        self.assertEqual(
            self.codex.turn_calls,
            [("native-1", "hello", {})],
        )
        self.assertEqual(
            self.store.get(binding.id).native_thread_id,
            "native-1",
        )
        await self.finish(self.codex.handles[0], submission)
        self.assertEqual(self.codex.handles[0].run_calls, 0)
        self.assertEqual(self.outcomes[0].final_response, "done:turn-1")
        self.assertIn(("native-1", False), self.codex.read_calls)
        self.assertIn(("native-1", True), self.codex.read_calls)

    async def test_global_progress_defaults_are_captured_per_new_turn(self) -> None:
        first_settings = ProgressCardSettings(organization="time", operation_limit=16)
        self.progress_card_defaults = first_settings
        binding = self.binding()
        first = await self.submit(binding)
        self.assertEqual(first.task_feedback.progress_card_settings, first_settings)
        binding = self.store.set_configuration(
            binding_id=binding.id, expected_settings_revision=binding.settings_revision,
            expected_feedback_revision=binding.feedback_revision, expected_context_revision=binding.context_revision,
            settings=binding.turn_settings, task_feedback=replace(binding.task_feedback, process_enabled=False),
            message_context_mode=binding.message_context_mode, context_anchor=None,
        )
        second_settings = ProgressCardSettings(commentary_limit=8)
        self.progress_card_defaults = second_settings
        steered = await self.submit(binding, "adjust current turn")
        self.assertEqual(steered.task_feedback.progress_card_settings, first_settings)
        self.assertEqual(self.runtime.turn_activity(binding.id).progress_card_settings, first_settings)
        await self.finish(self.codex.handles[-1], first)
        self.assertEqual(self.outcomes[-1].activity.progress_card_settings, first_settings)

        second = await self.submit(binding, "next turn")
        self.assertEqual(second.task_feedback.progress_card_settings, second_settings.without_content())
        self.assertIsNone(self.store.get(binding.id).task_feedback.progress_card_settings)
        await self.finish(self.codex.handles[-1], second)

    async def test_global_progress_defaults_freeze_before_native_turn_start_returns(self) -> None:
        first_settings = ProgressCardSettings(organization="time")
        self.progress_card_defaults = first_settings
        binding = self.binding()
        accepted, release_response = asyncio.Event(), asyncio.Event()
        native_turn = FakeThread.turn

        async def turn_with_delayed_response(thread, input, **kwargs):
            handle = await native_turn(thread, input, **kwargs)
            accepted.set()
            await release_response.wait()
            return handle

        with patch.object(FakeThread, "turn", turn_with_delayed_response):
            pending = asyncio.create_task(self.submit(binding))
            try:
                await asyncio.wait_for(accepted.wait(), timeout=1)
                self.assertEqual(len(self.codex.handles), 1)
                self.progress_card_defaults = ProgressCardSettings(operation_limit=16)
            finally:
                release_response.set()
            started = await asyncio.wait_for(pending, timeout=1)

        self.assertEqual(started.task_feedback.progress_card_settings, first_settings)
        self.assertEqual(self.runtime.turn_activity(binding.id).progress_card_settings, first_settings)
        await self.finish(self.codex.handles[-1], started)
        following = await self.submit(binding, "next turn")
        self.assertEqual(following.task_feedback.progress_card_settings, self.progress_card_defaults)
        await self.finish(self.codex.handles[-1], following)

    async def test_explicit_progress_settings_override_global_even_at_factory_defaults(self) -> None:
        self.progress_card_defaults = ProgressCardSettings(organization="time", commentary_limit=8)
        for settings in (ProgressCardSettings(), ProgressCardSettings(operation_limit=16)):
            with self.subTest(settings=settings):
                feedback = BindingTaskFeedback(progress_card_settings=settings)
                binding = self.store.create_channel_binding(
                    scope=self.scope, project_alias="test", creator_id="ou_user",
                    task_feedback=feedback,
                )
                started = await self.submit(binding)
                self.assertEqual(started.task_feedback, feedback)
                self.assertEqual(self.runtime.turn_activity(binding.id).progress_card_settings, settings)
                await self.finish(self.codex.handles[-1], started)

    async def test_global_progress_defaults_are_local_to_runtime_instance(self) -> None:
        self.progress_card_defaults = ProgressCardSettings(organization="time")
        second_settings = ProgressCardSettings(operation_limit=16)
        other_store = BindingStore()
        other_codex = FakeCodex()
        other_store.bootstrap_project(alias="test", cwd=str(self.cwd))
        other_runtime = CodexRuntime(
            codex=other_codex, bindings=other_store,
            terminal_cleanup=FakeTerminalCleanup(other_codex.events),
            progress_card_defaults=lambda: second_settings,
            poll_interval_seconds=0,
        )
        try:
            other_binding = other_store.create_channel_binding(
                scope=self.scope, project_alias="test", creator_id="ou_user",
            )
            other_started = await other_runtime.submit(
                binding=other_binding, cwd=self.cwd, input="other instance",
                owner_id="ou_user", origin=object(),
            )
            started = await self.submit(self.binding())
            self.assertEqual(started.task_feedback.progress_card_settings, self.progress_card_defaults)
            self.assertEqual(other_started.task_feedback.progress_card_settings, second_settings)
            other_codex.handles[-1].complete()
            other_started.release_receipt_attempt()
            self.assertTrue(await other_runtime.wait_idle(timeout=2))
            await self.finish(self.codex.handles[-1], started)
        finally:
            await other_runtime.cancel_tasks()
            other_store.close()

    async def test_catch_up_start_commits_boundary_after_native_acceptance(
        self,
    ) -> None:
        binding = self.catch_up_binding()
        admission = await self.runtime.capture_submission_admission(binding.id)
        upper = MessageContextAnchor("om-upper", 2_000)

        submission = await self.submit(
            binding,
            "catch up",
            admission,
            ContextCursorCommit(admission.context_revision, upper),
        )

        updated = self.store.get(binding.id)
        self.assertEqual(updated.context_anchor, upper)
        self.assertEqual(updated.context_revision, 2)
        self.assertEqual(submission.disposition, SubmitDisposition.STARTED)
        await self.finish(self.codex.handles[0], submission)

    async def test_catch_up_steer_commits_next_boundary_exactly_once(self) -> None:
        binding = self.catch_up_binding()
        first_admission = await self.runtime.capture_submission_admission(binding.id)
        first_upper = MessageContextAnchor("om-upper-1", 2_000)
        first = await self.submit(
            binding,
            "first",
            first_admission,
            ContextCursorCommit(first_admission.context_revision, first_upper),
        )
        running_admission = await self.runtime.capture_submission_admission(binding.id)
        second_upper = MessageContextAnchor("om-upper-2", 3_000)

        steered = await self.submit(
            self.store.get(binding.id),
            "adjust",
            running_admission,
            ContextCursorCommit(running_admission.context_revision, second_upper),
        )

        updated = self.store.get(binding.id)
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(updated.context_anchor, second_upper)
        self.assertEqual(updated.context_revision, 3)
        self.assertEqual(self.codex.handles[0].steers, ["adjust"])
        await self.finish(self.codex.handles[0], first)

    async def test_failed_catch_up_steer_does_not_advance_boundary(self) -> None:
        binding = self.catch_up_binding()
        first_admission = await self.runtime.capture_submission_admission(binding.id)
        first_upper = MessageContextAnchor("om-upper-1", 2_000)
        first = await self.submit(
            binding,
            "first",
            first_admission,
            ContextCursorCommit(first_admission.context_revision, first_upper),
        )
        admission = await self.runtime.capture_submission_admission(binding.id)
        self.codex.handles[0].steer_error = InvalidRequestError(
            -32600,
            "already done",
        )

        with self.assertRaises(SteerRace):
            await self.submit(
                self.store.get(binding.id),
                "must retry",
                admission,
                ContextCursorCommit(
                    admission.context_revision,
                    MessageContextAnchor("om-upper-2", 3_000),
                ),
            )

        updated = self.store.get(binding.id)
        self.assertEqual(updated.context_anchor, first_upper)
        self.assertEqual(updated.context_revision, 2)
        await self.finish(self.codex.handles[0], first)

    async def test_unconfirmed_catch_up_start_does_not_advance_boundary(self) -> None:
        binding = self.catch_up_binding()
        admission = await self.runtime.capture_submission_admission(binding.id)
        self.codex.turn_errors_after_start.append(RuntimeError("response lost"))

        with self.assertRaisesRegex(TurnStartFailed, "启动结果未确认"):
            await self.submit(
                binding,
                "unconfirmed",
                admission,
                ContextCursorCommit(
                    admission.context_revision,
                    MessageContextAnchor("om-upper", 2_000),
                ),
            )

        updated = self.store.get(binding.id)
        self.assertEqual(updated.context_anchor, binding.context_anchor)
        self.assertEqual(updated.context_revision, 1)

    async def test_cursor_commit_failure_keeps_native_tracking_and_closes_admission(
        self,
    ) -> None:
        binding = self.catch_up_binding()
        admission = await self.runtime.capture_submission_admission(binding.id)
        upper = MessageContextAnchor("om-upper", 2_000)

        with (
            patch.object(
                self.store,
                "commit_context_anchor",
                side_effect=BindingConflict("CAS failed"),
            ),
            self.assertRaisesRegex(
                ContextBoundaryCommitFailed,
                "任务已被 Codex 接受",
            ),
        ):
            await self.submit(
                binding,
                "accepted before CAS",
                admission,
                ContextCursorCommit(admission.context_revision, upper),
            )

        self.assertIsNotNone(self.runtime.active_turn(binding.id))
        self.assertEqual(self.store.get(binding.id).context_anchor, binding.context_anchor)
        with self.assertRaises(RuntimeClosed):
            await self.runtime.capture_submission_admission(binding.id)
        self.codex.handles[0].complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

    async def assert_steer_notifies_before_failed_context_commit(self, *, goal: bool) -> None:
        binding = self.catch_up_binding()
        if goal:
            binding, handle, started = await self.start_fake_goal(binding)
            handle.rollover("physical-adjustment")
            reply_turn_id = started.logical_turn_id
        else:
            initial = await self.runtime.capture_submission_admission(binding.id)
            started = await self.submit(binding, "first", initial, ContextCursorCommit(
                initial.context_revision, MessageContextAnchor("om-first", 1_500),
            ))
            started.release_receipt_attempt()
            binding = self.store.get(binding.id)
            handle = self.codex.handles[-1]
            reply_turn_id = started.turn_id
        admission = await self.runtime.capture_submission_admission(binding.id)
        observed = []
        self.input_received.side_effect = lambda *_: observed.append((
            self.runtime._lock(binding.id).locked(), self.store.get(binding.id).context_anchor,
        ))
        with (
            patch.object(self.store, "commit_context_anchor", side_effect=BindingConflict("CAS failed")),
            self.assertRaises(ContextBoundaryCommitFailed),
        ):
            await self.submit(binding, "accepted adjustment", admission, ContextCursorCommit(
                admission.context_revision, MessageContextAnchor("om-adjustment", 2_000),
            ))
        self.input_received.assert_called_once_with(started.thread_id, reply_turn_id, admission.turn_id)
        self.assertEqual(observed, [(True, binding.context_anchor)])
        self.assertFalse(self.runtime._accepting)
        if goal:
            handle.finish()
        else:
            handle.complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_ordinary_received_input_notified_before_failed_context_commit(self) -> None:
        await self.assert_steer_notifies_before_failed_context_commit(goal=False)

    async def test_goal_received_input_notified_before_failed_context_commit(self) -> None:
        await self.assert_steer_notifies_before_failed_context_commit(goal=True)

    async def test_public_turn_stream_tracks_completed_context_usage(self) -> None:
        binding = self.binding()
        self.assertIsNone(self.runtime.context_window_usage(binding.id))
        submission = await self.submit(binding)
        handle = self.codex.handles[0]

        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._active[binding.id].in_progress_observed:
                await asyncio.sleep(0)
        handle.notifications.put_nowait(token_usage_notification())
        self.assertIsNone(self.runtime.context_window_usage(binding.id))
        await self.finish(handle, submission)

        self.assertEqual(
            self.runtime.context_window_usage(binding.id),
            ContextWindowUsage(
                used_tokens=25_000,
                context_window_tokens=100_000,
            ),
        )
        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(handle.run_calls, 0)
        compact = await self.runtime.compact(
            binding=self.store.get(binding.id),
            owner_id="ou_user",
            origin=object(),
        )
        self.assertIsNone(self.runtime.context_window_usage(binding.id))
        compact.release_receipt_attempt()
        self.codex.finish_compaction()
        await self.runtime.wait_idle()

    async def test_patch_children_use_exact_completed_turn_without_progress(self) -> None:
        binding = self.binding()
        first = await self.submit(binding)
        await self.finish(self.codex.handles[-1], first)
        submission = await self.submit(self.store.get(binding.id), "second edit")
        handle = self.codex.handles[-1]
        root_patch = completed_file_change("current-root")
        children = TaskPatchChildren(
            batches=(TurnPatchBatch("child", "child-turn", self.cwd, (root_patch,)),)
        )
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._active[binding.id].in_progress_observed:
                await asyncio.sleep(0)
        with patch(
            "netizen_cli.runtime.codex.observation.collect_turn_patch_children",
            new_callable=AsyncMock,
            return_value=children,
        ) as collect:
            handle.complete(response="current result")
            handle.record.items.insert(0, root_patch)
            submission.release_receipt_attempt()
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, TurnOutcome)
        self.assertIs(outcome.patch_children, children)
        self.assertFalse(outcome.task_feedback.progress_card_enabled)
        self.assertEqual(outcome.final_response, "current result")
        collect.assert_awaited_once_with(
            self.codex,
            thread_id=submission.thread_id,
            turn_id=submission.turn_id,
            items=tuple(handle.record.items),
        )
        self.assertEqual(handle.stream_calls, 1)
        self.assertEqual(handle.run_calls, 0)
        self.assertIsNone(self.runtime.active_turn(binding.id))

    async def test_patch_collection_failure_preserves_completed_result(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        with patch(
            "netizen_cli.runtime.codex.observation.collect_turn_patch_children",
            new_callable=AsyncMock,
            side_effect=RuntimeError("child read unavailable"),
        ) as collect, self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            await self.finish(self.codex.handles[-1], submission)

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, TurnOutcome)
        self.assertIsNone(outcome.error)
        self.assertEqual(outcome.final_response, "done:turn-1")
        self.assertFalse(outcome.patch_children.complete)
        collect.assert_awaited_once()
        self.assertIsNone(self.runtime.active_turn(binding.id))
        next_turn = await self.submit(self.store.get(binding.id), "still usable")
        await self.finish(self.codex.handles[-1], next_turn)

    async def test_noncompleted_turns_do_not_collect_patch_children(self) -> None:
        binding = self.binding()
        for status in ("failed", "interrupted"):
            with self.subTest(status=status), patch(
                "netizen_cli.runtime.codex.observation.collect_turn_patch_children",
                new_callable=AsyncMock,
            ) as collect:
                submission = await self.submit(self.store.get(binding.id))
                self.codex.handles[-1].complete(status=status)
                submission.release_receipt_attempt()
                await self.runtime.wait_idle()
                collect.assert_not_awaited()
                outcome = self.outcomes[-1]
                if status == "failed":
                    self.assertIsInstance(outcome.error, RuntimeError)
                self.assertEqual(outcome.result.status.value, status)

    async def test_public_turn_stream_carries_only_latest_aggregate_diff(
        self,
    ) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        handle = self.codex.handles[0]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._active[binding.id].in_progress_observed:
                await asyncio.sleep(0)

        handle.notifications.put_nowait(
            turn_diff_notification("diff --git a/old.txt b/old.txt\n")
        )
        latest = "diff --git a/report.md b/report.md\n"
        handle.notifications.put_nowait(turn_diff_notification(latest))
        await self.finish(handle, submission)

        self.assertEqual(self.outcomes[0].turn_diff, latest)
        self.assertEqual(handle.stream_calls, 1)

    async def test_drain_timeout_retains_the_exact_turn_usage_and_timestamp(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        handle = self.codex.handles[0]
        captured = []

        async def stalled_stream():
            yield token_usage_notification(used_tokens=57)
            captured.append(self.runtime.context_window_usage(binding.id))
            await asyncio.Event().wait()

        with (patch.object(handle, "stream", stalled_stream),
              patch("netizen_cli.runtime.limits.TERMINAL_STREAM_DRAIN_TIMEOUT_SECONDS", 0.02),
              self.assertLogs("netizen_cli.codex_runtime", level="WARNING")):
            await self.finish(handle, submission)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].used_tokens, 57)
        self.assertIs(self.runtime.context_window_usage(binding.id), captured[0])
        self.assertIsNone(self.runtime.context_window_read_failed_at(binding.id, submission.thread_id))
        self.assertEqual([outcome.turn_id for outcome in self.outcomes], [submission.turn_id])

    async def test_usage_stream_failure_does_not_override_persisted_terminal(
        self,
    ) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        handle = self.codex.handles[0]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._active[binding.id].in_progress_observed:
                await asyncio.sleep(0)

        observed = "diff --git a/report.md b/report.md\n"
        handle.notifications.put_nowait(turn_diff_notification(observed))
        handle.notifications.put_nowait(RuntimeError("transport closed"))
        handle.complete()
        submission.release_receipt_attempt()
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            await self.runtime.wait_idle()

        self.assertEqual(handle.stream_calls, 1)
        self.assertIsNone(self.runtime.context_window_usage(binding.id))
        failed_at = self.runtime.context_window_read_failed_at(binding.id, submission.thread_id)
        self.assertIsNotNone(failed_at)
        self.assertEqual(self.runtime.context_window_read_failed_at(binding.id, submission.thread_id), failed_at)
        self.assertIsNone(self.runtime.context_window_read_failed_at(binding.id, "other"))
        self.assertEqual(len(self.outcomes), 1)
        self.assertIsNone(self.outcomes[0].error)
        self.assertEqual(self.outcomes[0].final_response, "done:turn-1")
        self.assertEqual(self.outcomes[0].turn_diff, observed)

    async def test_turn_diff_ignores_wrong_identity_and_invalid_shape(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        handle = self.codex.handles[0]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._active[binding.id].in_progress_observed:
                await asyncio.sleep(0)

        handle.notifications.put_nowait(
            turn_diff_notification(
                "diff --git a/wrong.txt b/wrong.txt\n",
                turn_id="turn-other",
            )
        )
        handle.notifications.put_nowait(
            Notification(
                "turn/diff/updated",
                SimpleNamespace(
                    thread_id="native-1",
                    turn_id="turn-1",
                    diff=object(),
                ),
            )
        )
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            await self.finish(handle, submission)

        self.assertIsNone(self.outcomes[0].turn_diff)

    async def test_immediate_followup_without_usage_invalidates_previous_snapshot(
        self,
    ) -> None:
        binding = self.binding()
        first = await self.submit(binding)
        first_handle = self.codex.handles[0]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._active[binding.id].in_progress_observed:
                await asyncio.sleep(0)
        first_handle.notifications.put_nowait(token_usage_notification())
        await self.finish(first_handle, first)
        self.assertIsNotNone(self.runtime.context_window_usage(binding.id))

        self.codex.complete_immediately = True
        second = await self.submit(self.store.get(binding.id), "instant")
        self.assertIsNotNone(self.runtime.context_window_usage(binding.id))
        second.release_receipt_attempt()
        await self.runtime.wait_idle()

        self.assertEqual(self.codex.handles[1].stream_calls, 1)
        self.assertIsNone(self.runtime.context_window_usage(binding.id))
        self.assertIsNone(self.outcomes[1].turn_diff)

    async def test_immediate_followup_retains_usage_and_latest_diff(self) -> None:
        binding = self.binding()
        first = await self.submit(binding)
        first_handle = self.codex.handles[0]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._active[binding.id].in_progress_observed:
                await asyncio.sleep(0)
        first_handle.notifications.put_nowait(token_usage_notification())
        await self.finish(first_handle, first)

        latest_diff = "diff --git a/report.md b/report.md\n"
        self.codex.complete_immediately = True
        self.codex.immediate_notifications = [
            token_usage_notification(turn_id="turn-2", used_tokens=40_000),
            turn_diff_notification("diff --git a/old.txt b/old.txt\n", turn_id="turn-2"),
            turn_diff_notification(latest_diff, turn_id="turn-2"),
        ]
        second = await self.submit(self.store.get(binding.id), "instant")
        self.assertEqual(
            self.runtime.context_window_usage(binding.id),
            ContextWindowUsage(25_000, 100_000),
        )
        second.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

        self.assertEqual(
            self.runtime.context_window_usage(binding.id),
            ContextWindowUsage(40_000, 100_000),
        )
        self.assertEqual(self.outcomes[1].turn_diff, latest_diff)
        self.assertEqual(self.outcomes[1].final_response, "done:turn-2")
        self.assertIsNone(self.outcomes[1].error)
        self.assertEqual(self.codex.handles[1].stream_calls, 1)
        self.assertEqual(self.codex.handles[1].run_calls, 0)

    async def test_followup_replaces_previous_usage_at_observed_terminal(
        self,
    ) -> None:
        binding = self.binding()
        first = await self.submit(binding)
        first_handle = self.codex.handles[0]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._active[binding.id].in_progress_observed:
                await asyncio.sleep(0)
        first_handle.notifications.put_nowait(token_usage_notification())
        await self.finish(first_handle, first)

        second = await self.submit(self.store.get(binding.id), "follow up")
        self.assertEqual(
            self.runtime.context_window_usage(binding.id),
            ContextWindowUsage(25_000, 100_000),
        )
        second_handle = self.codex.handles[1]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._active[binding.id].in_progress_observed:
                await asyncio.sleep(0)
        second_handle.notifications.put_nowait(
            token_usage_notification(turn_id="turn-2", used_tokens=40_000)
        )
        await self.finish(second_handle, second)

        self.assertEqual(
            self.runtime.context_window_usage(binding.id),
            ContextWindowUsage(40_000, 100_000),
        )

    async def test_turn_start_response_loss_invalidates_previous_usage(self) -> None:
        binding = self.binding()
        first = await self.submit(binding)
        first_handle = self.codex.handles[0]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while not self.runtime._active[binding.id].in_progress_observed:
                await asyncio.sleep(0)
        first_handle.notifications.put_nowait(token_usage_notification())
        await self.finish(first_handle, first)
        self.assertIsNotNone(self.runtime.context_window_usage(binding.id))

        self.codex.turn_errors_after_start.append(RuntimeError("response lost"))
        with self.assertRaises(TurnStartFailed):
            await self.submit(self.store.get(binding.id), "unknown")

        self.assertIsNone(self.runtime.context_window_usage(binding.id))

    async def test_multiple_skills_compile_one_typed_new_turn(self) -> None:
        catalog = FakeSkillCatalog(fake_skills())
        self.runtime._skill_selection = CodexSkillSelection(catalog)
        binding = self.binding()

        submission = await self.runtime.submit(
            binding=binding,
            cwd=self.cwd,
            input="$code-review $test-triage inspect",
            owner_id="ou_user",
            origin=object(),
            skill_names=("code-review", "test-triage"),
        )

        native_input = self.codex.turn_inputs[0][1]
        self.assertEqual(len(native_input), 3)
        self.assertIsInstance(native_input[0], TextInput)
        self.assertEqual(native_input[0].text, "$code-review $test-triage inspect")
        self.assertEqual(
            [(item.name, item.path) for item in native_input[1:]],
            [
                ("code-review", "/tmp/code-review/SKILL.md"),
                ("test-triage", "/tmp/test-triage/SKILL.md"),
            ],
        )
        self.assertTrue(all(isinstance(item, SkillInput) for item in native_input[1:]))
        self.assertEqual(catalog.calls, [(self.cwd, True)])
        await self.finish(self.codex.handles[0], submission)

    async def test_skill_reference_preserves_native_multimodal_input(self) -> None:
        catalog = FakeSkillCatalog(fake_skills())
        self.runtime._skill_selection = CodexSkillSelection(catalog)
        binding = self.binding()
        multimodal_input = [
            TextInput("inspect this image"),
            ImageInput("data:image/png;base64,AA=="),
        ]

        submission = await self.runtime.submit(
            binding=binding,
            cwd=self.cwd,
            input=multimodal_input,
            owner_id="ou_user",
            origin=object(),
            skill_names=("code-review",),
        )

        native_input = self.codex.turn_inputs[0][1]
        self.assertEqual(native_input[:2], multimodal_input)
        self.assertIsInstance(native_input[2], SkillInput)
        self.assertEqual(native_input[2].name, "code-review")
        self.assertEqual(catalog.calls, [(self.cwd, True)])
        await self.finish(self.codex.handles[0], submission)

    async def test_running_skill_message_steers_exact_turn_once(self) -> None:
        catalog = FakeSkillCatalog(fake_skills())
        self.runtime._skill_selection = CodexSkillSelection(catalog)
        binding = self.binding()
        first = await self.submit(binding, "first")

        steered = await self.runtime.submit(
            binding=self.store.get(binding.id),
            cwd=self.cwd,
            input="$code-review inspect current turn",
            owner_id="ou_user",
            origin=object(),
            skill_names=("code-review",),
        )

        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(len(self.codex.handles[0].steers), 1)
        native_input = self.codex.handles[0].steers[0]
        self.assertIsInstance(native_input[0], TextInput)
        self.assertIsInstance(native_input[1], SkillInput)
        await self.finish(self.codex.handles[0], first)

    async def test_skill_resolution_failures_do_not_start_or_steer(self) -> None:
        catalog = FakeSkillCatalog(fake_skills())
        self.runtime._skill_selection = CodexSkillSelection(catalog)
        binding = self.binding()
        with self.assertRaisesRegex(SkillReferenceError, "找不到"):
            await self.runtime.submit(
                binding=binding,
                cwd=self.cwd,
                input="$missing inspect",
                owner_id="ou_user",
                origin=object(),
                skill_names=("missing",),
            )
        self.assertEqual(self.codex.start_kwargs, [])

        catalog.skills = (
            fake_skills()[0],
            DiscoveredSkill(
                "code-review",
                "/tmp/other/SKILL.md",
                True,
            ),
        )
        with self.assertRaisesRegex(SkillReferenceError, "歧义"):
            await self.runtime.submit(
                binding=binding,
                cwd=self.cwd,
                input="$code-review inspect",
                owner_id="ou_user",
                origin=object(),
                skill_names=("code-review",),
            )
        self.assertEqual(self.codex.start_kwargs, [])

    async def test_skill_discovery_uses_admission_and_does_not_hold_binding_lock(
        self,
    ) -> None:
        catalog = FakeSkillCatalog(fake_skills())
        catalog.gate = asyncio.Event()
        self.runtime._skill_selection = CodexSkillSelection(catalog)
        binding = self.binding()
        first = await self.submit(binding, "first")
        delayed = asyncio.create_task(
            self.runtime.submit(
                binding=self.store.get(binding.id),
                cwd=self.cwd,
                input="$code-review delayed",
                owner_id="ou_user",
                origin=object(),
                skill_names=("code-review",),
            )
        )
        await catalog.called.wait()

        stop_result = await asyncio.wait_for(
            self.runtime.stop(binding.id),
            timeout=0.1,
        )
        self.assertEqual(stop_result, StopDisposition.REQUESTED)
        catalog.gate.set()
        with self.assertRaises((ThreadStopping, SteerRace)):
            await delayed
        first.release_receipt_attempt()
        await self.runtime.wait_idle()

    async def test_goal_is_one_slot_across_native_completion(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()

        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="ship safely",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        active = self.runtime.active_goal(binding.id)
        self.assertEqual(active.state, GoalOperationState.RUNNING)
        self.assertEqual(control.start_calls, [("native-1", "ship safely")])
        steered = await self.submit(self.store.get(binding.id), "ordinary prompt")
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(steered.turn_id, submission.logical_turn_id)
        self.assertEqual(
            control.handles[0].steers,
            [(submission.logical_turn_id, "ordinary prompt")],
        )
        self.assertEqual(self.codex.turn_calls, [])

        control.handles[0].finish(response="goal final")
        await self.runtime.wait_idle()

        self.assertIsNone(self.runtime.active_goal(binding.id))
        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.goal.status, GoalStatus.COMPLETE)
        self.assertEqual(outcome.final_response, "goal final")
        self.assertEqual(outcome.final_turn_status, "completed")
        self.assertEqual(len(outcome.final_items), 1)
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.CLEARED)
        self.assertIsNone(outcome.finalization_error)
        self.assertEqual(control.clear_calls, ["native-1"])
        self.assertIsNone(control.persisted)

    async def start_fake_goal(self, binding=None):
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = binding or self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="keep working",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()
        await asyncio.sleep(0)
        return self.store.get(binding.id), control.handles[0], submission

    async def test_goal_steer_after_rollover_reuses_typed_input_and_only_consumer(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        origin = self.runtime._goals[binding.id].origin
        handle.rollover("physical-turn-2")
        catalog = FakeSkillCatalog(fake_skills())
        self.runtime._skill_selection = CodexSkillSelection(catalog)
        inputs = [
            TextInput("$code-review inspect"),
            ImageInput("data:image/png;base64,AA=="),
        ]
        admission = await self.runtime.capture_submission_admission(binding.id)

        steered = await self.runtime.submit(
            binding=binding,
            cwd=self.cwd,
            input=inputs,
            owner_id="another_user",
            origin=object(),
            admission=admission,
            skill_names=("code-review",),
        )

        self.assertEqual(admission.turn_id, "physical-turn-2")
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(steered.turn_id, "physical-turn-2")
        self.assertIsNone(steered.release_receipt_attempt)
        self.assertEqual(handle.steers, [("physical-turn-2", [
            *inputs, SkillInput("code-review", "/tmp/code-review/SKILL.md"),
        ])])
        self.assertEqual(handle.wait_terminal_calls, 1)
        self.input_received.assert_called_once_with(handle.thread_id, handle.id, "physical-turn-2")
        self.assertEqual(self.codex.turn_calls, [])
        self.assertEqual(self.codex.model_calls, 0)
        self.assertEqual(catalog.calls, [(self.cwd, True)])
        handle.finish(response="same goal result")
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertEqual(len(self.outcomes), 1)
        self.assertIs(self.outcomes[0].origin, origin)
        self.assertEqual(self.outcomes[0].final_physical_turn_id, "physical-turn-2")

    async def test_goal_prepared_input_rejects_rollover_and_between_turn_gap(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        for new_turn in (None, "physical-turn-2"):
            with self.subTest(new_turn=new_turn):
                admission = await self.runtime.capture_submission_admission(binding.id)
                if new_turn is None:
                    handle.record.status.value = "completed"
                else:
                    handle.rollover(new_turn)
                with self.assertRaises(SteerRace):
                    await self.submit(binding, "prepared text", admission)
                if new_turn is None:
                    with self.assertRaises(SteerRace):
                        await self.runtime.capture_submission_admission(binding.id)
                    handle.rollover("intermediate-turn")
        self.assertEqual(handle.steers, [])
        self.assertEqual(self.codex.turn_calls, [])
        self.assertTrue(self.runtime._accepting)
        self.input_received.assert_not_called()

    async def test_goal_skill_preparation_does_not_retarget_next_physical_turn(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        catalog = FakeSkillCatalog(fake_skills())
        catalog.gate = asyncio.Event()
        self.runtime._skill_selection = CodexSkillSelection(catalog)
        pending = asyncio.create_task(self.runtime.submit(
            binding=binding, cwd=self.cwd, input="$code-review delayed",
            owner_id="ou_user", origin=object(), skill_names=("code-review",),
        ))
        await asyncio.wait_for(catalog.called.wait(), timeout=1)
        handle.rollover("physical-turn-2")
        catalog.gate.set()
        with self.assertRaises(SteerRace):
            await pending
        self.assertEqual(handle.steers, [])
        self.assertEqual(self.codex.turn_calls, [])
        self.assertTrue(self.runtime._accepting)

    async def test_goal_native_steer_race_never_retries_or_starts_a_turn(self) -> None:
        binding, handle, goal = await self.start_fake_goal()
        handle.steer_gate = asyncio.Event()
        pending = asyncio.create_task(self.submit(binding, "native race"))
        await asyncio.wait_for(handle.steer_started.wait(), timeout=1)
        handle.rollover("physical-turn-2")
        handle.steer_gate.set()
        with self.assertRaises(SteerRace):
            await pending
        self.assertEqual(handle.steers, [(goal.logical_turn_id, "native race")])
        self.assertEqual(self.codex.turn_calls, [])
        self.assertTrue(self.runtime._accepting)

    async def test_goal_prepared_input_cannot_become_an_ordinary_turn_after_completion(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        admission = await self.runtime.capture_submission_admission(binding.id)
        handle.finish()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        with self.assertRaises(SteerRace):
            await self.submit(binding, "prepared before completion", admission)
        self.assertEqual(handle.steers, [])
        self.assertEqual(self.codex.turn_calls, [])
        self.assertTrue(self.runtime._accepting)

    async def test_goal_steer_catch_up_commits_only_after_native_acceptance(self) -> None:
        binding, handle, _ = await self.start_fake_goal(self.catch_up_binding())
        first_anchor = binding.context_anchor
        handle.steer_error = InvalidRequestError(-32600, "already completed")
        admission = await self.runtime.capture_submission_admission(binding.id)
        upper = MessageContextAnchor("om-goal-adjustment", 2_000)
        with self.assertRaises(SteerRace):
            await self.submit(binding, "rejected", admission, ContextCursorCommit(
                admission.context_revision, upper,
            ))
        self.assertEqual(self.store.get(binding.id).context_anchor, first_anchor)
        self.input_received.assert_called_once_with(handle.thread_id, handle.id, admission.turn_id)
        self.input_received.reset_mock()
        handle.steer_error = None
        handle.steer_gate = asyncio.Event()
        handle.steer_started.clear()
        admission = await self.runtime.capture_submission_admission(binding.id)
        pending = asyncio.create_task(self.submit(
            binding, "accepted", admission,
            ContextCursorCommit(admission.context_revision, upper),
        ))
        await asyncio.wait_for(handle.steer_started.wait(), timeout=1)
        self.assertEqual(self.store.get(binding.id).context_anchor, first_anchor)
        self.input_received.assert_called_once_with(handle.thread_id, handle.id, admission.turn_id)
        handle.steer_gate.set()
        await pending
        self.input_received.assert_called_once_with(handle.thread_id, handle.id, admission.turn_id)
        self.assertEqual(self.store.get(binding.id).context_anchor, upper)
        self.assertEqual(
            self.store.get(binding.id).context_revision,
            binding.context_revision + 1,
        )

    async def test_cancelled_goal_steer_closes_admission_without_replaying(self) -> None:
        binding, handle, goal = await self.start_fake_goal()
        handle.steer_gate = asyncio.Event()
        pending = asyncio.create_task(self.submit(binding, "unknown acceptance"))
        await asyncio.wait_for(handle.steer_started.wait(), timeout=1)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.input_received.assert_called_once_with(handle.thread_id, handle.id, goal.logical_turn_id)
        with self.assertRaises(RuntimeClosed):
            await self.submit(binding, "must not retry")
        self.assertEqual(handle.steers, [(goal.logical_turn_id, "unknown acceptance")])
        self.assertEqual(self.codex.turn_calls, [])
        handle.finish(
            goal_status=GoalStatus.PAUSED, turn_status="interrupted",
            response="authoritative paused response",
        )
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertEqual(
            self.runtime.active_goal(binding.id).state, GoalOperationState.UNKNOWN,
        )
        self.assertEqual(handle.control.clear_calls, [])
        self.assertEqual(
            self.outcomes[-1].final_response, "authoritative paused response",
        )
        self.assertIsInstance(self.outcomes[-1].error, GoalStateUnknown)

    async def test_goal_steer_rpc_error_preserves_goal_and_context_boundary(self) -> None:
        binding, handle, goal = await self.start_fake_goal(self.catch_up_binding())
        for failure, expected in steer_failures():
            with self.subTest(error=expected):
                self.input_received.reset_mock()
                handle.steers.clear()
                admission = await self.runtime.capture_submission_admission(binding.id)
                handle.steer_error = failure
                with self.assertRaises(expected) as caught:
                    await self.submit(
                        binding, "adjust", admission,
                        ContextCursorCommit(admission.context_revision, MessageContextAnchor("om-later", 2_000)),
                    )
                self.assertIs(caught.exception.__cause__ or caught.exception, failure)
                self.input_received.assert_called_once_with(handle.thread_id, handle.id, admission.turn_id)
                self.assertEqual(handle.steers, [(goal.logical_turn_id, "adjust")])
                self.assertEqual(self.runtime.active_goal(binding.id).state, GoalOperationState.RUNNING)
                self.assertEqual(self.store.get(binding.id).context_anchor, binding.context_anchor)
                self.assertTrue(self.runtime._accepting)
        other = self.binding(FeishuScope("cli_test", "oc_other", ScopeKind.DIRECT))
        independent = await self.submit(other, "independent input")
        self.codex.handles[-1].complete()
        independent.release_receipt_attempt()
        handle.finish()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertIsNone(self.runtime.active_goal(binding.id))

    async def test_unconfirmed_goal_steer_retains_unknown_slot_without_retry(self) -> None:
        binding, handle, goal = await self.start_fake_goal()
        handle.steer_error = GoalMutationStateUnknown("wrong physical Turn receipt")
        handle.steer_gate = asyncio.Event()
        pending = asyncio.create_task(self.submit(binding, "unknown acceptance"))
        await asyncio.wait_for(handle.steer_started.wait(), timeout=1)
        handle.finish(response="authoritative complete response")
        # Native completion may be observed while the mutation is still awaiting
        # its receipt. It cannot clear or release the Goal past that in-flight RPC.
        await asyncio.sleep(0)
        self.assertEqual(handle.control.clear_calls, [])
        handle.steer_gate.set()
        with self.assertRaises(GoalStateUnknown):
            await pending
        self.input_received.assert_called_once_with(handle.thread_id, handle.id, goal.logical_turn_id)
        self.assertEqual(
            self.runtime.active_goal(binding.id).state, GoalOperationState.UNKNOWN,
        )
        self.assertFalse(self.runtime._accepting)
        self.assertEqual(handle.steers, [(goal.logical_turn_id, "unknown acceptance")])
        self.assertEqual(handle.pause_calls, 0)
        self.assertEqual(self.codex.turn_calls, [])
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertEqual(
            self.runtime.active_goal(binding.id).state, GoalOperationState.UNKNOWN,
        )
        self.assertEqual(handle.control.clear_calls, [])
        self.assertEqual(
            self.outcomes[-1].final_response, "authoritative complete response",
        )
        self.assertIsInstance(self.outcomes[-1].error, GoalStateUnknown)

    async def test_goal_pause_keeps_current_turn_running_until_its_real_result(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        snapshot = await self.runtime.pause_goal(binding, expected_created_at=1)

        self.assertEqual(snapshot.status, GoalStatus.PAUSED)
        self.assertEqual(handle.control.pause_calls, ["native-1"])
        self.assertEqual(handle.pause_calls, 0)
        self.assertEqual(handle.interrupt_calls, 0)
        self.assertEqual(handle.record.status.value, "inProgress")
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(self.outcomes, [])
        steered = await self.submit(binding, "finish this turn")
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)

        handle.finish(goal_status=GoalStatus.PAUSED, response="finished after pause")
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertEqual(self.outcomes[-1].final_response, "finished after pause")
        self.assertEqual(self.outcomes[-1].final_turn_status, "completed")
        self.assertIsNone(self.outcomes[-1].error)
        self.assertEqual(handle.control.clear_calls, [])

    async def test_goal_resume_running_turn_reuses_the_same_logical_observer(self) -> None:
        binding, handle, first = await self.start_fake_goal()
        await self.runtime.pause_goal(binding)
        owner = self.runtime._goals[binding.id]
        resumed = await self.runtime.resume_goal(
            binding=binding, owner_id="another-user", origin=object(),
        )

        self.assertTrue(resumed.continued)
        self.assertEqual(resumed.logical_turn_id, first.logical_turn_id)
        self.assertIs(self.runtime._goals[binding.id], owner)
        self.assertIs(owner.handle, handle)
        self.assertEqual(handle.control.resume_calls, [])
        self.assertEqual(handle.control.activate_calls, ["native-1"])
        self.assertEqual(len(handle.control.handles), 1)
        handle.rollover("goal-continued-physical")
        handle.finish(response="continued goal done")
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertEqual(len(self.outcomes), 1)
        self.assertEqual(self.outcomes[-1].final_physical_turn_id, "goal-continued-physical")
        self.assertEqual(self.outcomes[-1].finalization, GoalFinalizationStatus.CLEARED)
        self.assertEqual(handle.wait_terminal_calls, 1)

    async def test_goal_resume_terminal_race_keeps_unknown_ownership(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        await self.runtime.pause_goal(binding)
        activate = handle.control.activate

        async def activate_after_terminal(thread_id: str) -> GoalSnapshot:
            handle.finish(goal_status=GoalStatus.PAUSED)
            return await activate(thread_id)

        handle.control.activate = activate_after_terminal
        with self.assertRaises(GoalStateUnknown):
            await self.runtime.resume_goal(binding=binding, owner_id="ou_user", origin=object())
        self.assertEqual(self.runtime.active_goal(binding.id).state, GoalOperationState.UNKNOWN)
        self.assertEqual(handle.control.resume_calls, [])
        self.assertFalse(self.runtime._accepting)
        # Let teardown observe a settled native state without claiming the lost
        # activation receipt resolved the original operation ownership.
        handle.control.persisted = goal_snapshot(
            GoalStatus.PAUSED, objective=handle.control.persisted.objective,
        )
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_goal_status_preflight_rejection_preserves_running_observer(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        for operation in ("pause", "resume"):
            with self.subTest(operation=operation):
                if operation == "resume":
                    await self.runtime.pause_goal(binding)
                    method = "activate"
                else:
                    method = "pause"
                original = self.runtime._goals[binding.id]
                with patch.object(
                    handle.control, method,
                    new=AsyncMock(side_effect=GoalMutationRejected("no Goal exists")),
                ):
                    with self.assertRaises(GoalNotFound):
                        if operation == "pause":
                            await self.runtime.pause_goal(binding)
                        else:
                            await self.runtime.resume_goal(
                                binding=binding, owner_id="ou_user", origin=object(),
                            )
                self.assertIs(self.runtime._goals[binding.id], original)
                self.assertEqual(original.state, GoalOperationState.RUNNING)
                self.assertTrue(self.runtime._accepting)
                self.assertEqual(handle.record.status.value, "inProgress")
                self.assertEqual(handle.interrupt_calls, 0)
        handle.finish()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_goal_clear_keeps_current_result_observer_without_recreating_goal(self) -> None:
        binding, handle, first = await self.start_fake_goal()
        self.assertTrue(await self.runtime.clear_goal(binding, expected_created_at=1))
        self.assertIsNone(await self.runtime.goal_snapshot(binding))
        self.assertEqual(handle.record.status.value, "inProgress")
        self.assertEqual(handle.pause_calls, 0)
        self.assertEqual(handle.interrupt_calls, 0)
        self.assertEqual(self.cleanup.calls, [])
        self.assertIsNotNone(self.runtime.active_goal(binding.id))
        steered = await self.submit(binding, "still finish this turn")
        self.assertEqual(steered.turn_id, first.logical_turn_id)
        handle.finish(goal_status=None, response="result after goal clear")
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        outcome = self.outcomes[-1]
        self.assertIsNone(outcome.error)
        self.assertIsNone(outcome.goal)
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.CLEARED)
        self.assertEqual(outcome.final_response, "result after goal clear")
        self.assertEqual(handle.control.clear_calls, ["native-1"])
        self.assertTrue(self.runtime._accepting)
        self.assertIsNone(self.runtime.active_goal(binding.id))

    async def test_stop_after_goal_clear_only_interrupts_remaining_turn(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        await self.runtime.clear_goal(binding)
        stopped = await self.runtime.stop(binding.id)
        self.assertEqual(stopped, StopDisposition.GOAL_REQUESTED)
        self.assertEqual(handle.pause_calls, 0)
        self.assertEqual(handle.interrupt_calls, 1)
        self.assertEqual(self.cleanup.calls, ["native-1"])
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertIsNone(self.outcomes[-1].error)
        self.assertEqual(self.outcomes[-1].final_turn_status, "interrupted")
        self.assertIsNone(handle.control.persisted)

    async def test_goal_clear_acknowledgement_serializes_with_terminal_read(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        entered = asyncio.Event()
        release = asyncio.Event()
        clear = handle.control.clear

        async def gated_clear(thread_id: str) -> bool:
            result = await clear(thread_id)
            entered.set()
            await release.wait()
            return result

        handle.control.clear = gated_clear
        clearing = asyncio.create_task(self.runtime.clear_goal(binding))
        await asyncio.wait_for(entered.wait(), timeout=1)
        handle.finish(goal_status=None, response="completed during clear")
        release.set()
        self.assertTrue(await clearing)
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertIsNone(self.outcomes[-1].error)
        self.assertEqual(self.outcomes[-1].final_response, "completed during clear")
        self.assertEqual(self.outcomes[-1].finalization, GoalFinalizationStatus.CLEARED)

    async def test_goal_clear_response_loss_keeps_absence_unconfirmed(self) -> None:
        binding, handle, _ = await self.start_fake_goal()

        async def lost_clear(thread_id: str) -> bool:
            handle.control.persisted = None
            raise GoalMutationStateUnknown("clear response lost")

        handle.control.clear = lost_clear
        with self.assertRaises(GoalStateUnknown):
            await self.runtime.clear_goal(binding)
        self.assertFalse(self.runtime._goals[binding.id].goal_cleared)
        self.assertEqual(self.runtime.active_goal(binding.id).state, GoalOperationState.UNKNOWN)
        self.assertFalse(self.runtime._accepting)
        self.assertEqual(handle.record.status.value, "inProgress")
        self.assertEqual(handle.interrupt_calls, 0)

    async def test_paused_goal_clear_does_not_interrupt_later_ordinary_turn(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        handle.finish(goal_status=GoalStatus.PAUSED)
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        ordinary = await self.submit(self.store.get(binding.id), "ordinary work")
        self.assertTrue(await self.runtime.clear_goal(binding))
        self.assertIsNotNone(self.runtime.active_turn(binding.id))
        self.assertEqual(self.cleanup.calls, [])
        await self.finish(self.codex.handles[-1], ordinary)
        self.assertIsNone(self.outcomes[-1].error)

    async def test_goal_prepared_input_cannot_cross_pause_and_resume(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        admission = await self.runtime.capture_submission_admission(binding.id)
        self.assertEqual(
            await self.runtime.stop(binding.id), StopDisposition.GOAL_REQUESTED,
        )
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        resumed = await self.runtime.resume_goal(
            binding=binding, owner_id="ou_user", origin=object(),
        )
        resumed.release_receipt_attempt()
        with self.assertRaises(SteerRace):
            await self.submit(binding, "old prepared input", admission)
        self.assertEqual(handle.steers, [])
        self.assertEqual(handle.control.handles[-1].steers, [])
        self.assertEqual(self.codex.turn_calls, [])

    async def test_goal_accepted_steer_receipt_keeps_original_turn_after_rollover(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        expected_turn_id = handle.current_physical_turn_id()
        handle.steer_accept_before_wait = True
        handle.steer_gate = asyncio.Event()
        pending = asyncio.create_task(self.submit(binding, "accepted on original turn"))
        await asyncio.wait_for(handle.steer_started.wait(), timeout=1)
        handle.rollover("physical-turn-2")
        handle.steer_gate.set()
        steered = await pending
        self.input_received.assert_called_once_with(handle.thread_id, handle.id, expected_turn_id)
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(steered.turn_id, expected_turn_id)
        self.assertEqual(handle.steers, [(expected_turn_id, "accepted on original turn")])
        self.assertEqual(handle.current_physical_turn_id(), "physical-turn-2")
        self.assertEqual(self.codex.turn_calls, [])

    async def test_paused_goal_holds_slot_until_terminal_delivery_finishes(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        delivery_entered = asyncio.Event()
        release_delivery = asyncio.Event()

        async def gated_capture(outcome: object) -> None:
            self.outcomes.append(outcome)
            delivery_entered.set()
            await release_delivery.wait()

        self.runtime._on_completion = gated_capture
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="deliver paused result before clear",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()
        control.handles[0].finish(
            goal_status=GoalStatus.PAUSED,
            turn_status="interrupted",
            response="paused result",
        )
        async with asyncio.timeout(1):
            await delivery_entered.wait()

        self.assertIsNotNone(self.runtime.active_goal(binding.id))
        with self.assertRaises(ThreadGoalActive):
            await self.submit(self.store.get(binding.id), "during terminal handoff")
        self.assertEqual(control.handles[0].steers, [])
        with self.assertRaises(ThreadGoalActive):
            await self.runtime.clear_goal(binding, expected_created_at=1)
        self.assertEqual(control.clear_calls, [])

        release_delivery.set()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertIsNone(self.runtime.active_goal(binding.id))
        self.assertEqual(self.outcomes[-1].final_response, "paused result")
        self.assertTrue(
            await self.runtime.clear_goal(binding, expected_created_at=1)
        )

    async def test_complete_goal_holds_slot_against_same_second_restart_until_delivery(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        delivery_entered = asyncio.Event()
        release_delivery = asyncio.Event()

        async def gated_capture(outcome: object) -> None:
            self.outcomes.append(outcome)
            delivery_entered.set()
            await release_delivery.wait()

        self.runtime._on_completion = gated_capture
        first = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="same-second objective",
            owner_id="ou_user",
            origin=object(),
        )
        first.release_receipt_attempt()
        control.handles[0].finish(response="first result")
        async with asyncio.timeout(1):
            await delivery_entered.wait()

        with self.assertRaises(ThreadGoalActive):
            await self.runtime.start_goal(
                binding=binding,
                cwd=self.cwd,
                objective="same-second objective",
                owner_id="ou_user",
                origin=object(),
            )
        self.assertEqual(len(control.start_calls), 1)

        release_delivery.set()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        second = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="same-second objective",
            owner_id="ou_user",
            origin=object(),
        )
        second.release_receipt_attempt()
        self.assertEqual(len(control.start_calls), 2)
        self.assertEqual(self.outcomes[-1].final_response, "first result")
        control.handles[1].finish(response="second result")
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_goal_delivery_timeout_releases_non_unknown_slot(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        delivery_entered = asyncio.Event()

        async def never_finishes(outcome: object) -> None:
            self.outcomes.append(outcome)
            delivery_entered.set()
            await asyncio.Event().wait()

        self.runtime._on_completion = never_finishes
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="bounded terminal delivery",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        with patch(
            "netizen_cli.runtime.limits.GOAL_COMPLETION_DELIVERY_TIMEOUT_SECONDS",
            0.01,
        ), self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish(
                goal_status=GoalStatus.PAUSED,
                turn_status="interrupted",
                response="confirmed before delivery timeout",
            )
            async with asyncio.timeout(1):
                await delivery_entered.wait()
            self.assertTrue(await self.runtime.wait_idle(timeout=1))

        self.assertIsNone(self.runtime.active_goal(binding.id))
        self.assertEqual(
            self.outcomes[-1].final_response,
            "confirmed before delivery timeout",
        )
        self.assertEqual(control.clear_calls, [])

    async def test_shutdown_does_not_mutate_terminal_goal_held_for_delivery(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        delivery_entered = asyncio.Event()
        release_delivery = asyncio.Event()

        async def gated_capture(outcome: object) -> None:
            self.outcomes.append(outcome)
            delivery_entered.set()
            await release_delivery.wait()

        self.runtime._on_completion = gated_capture
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="do not pause terminal delivery",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()
        control.handles[0].finish(response="already terminal")
        async with asyncio.timeout(1):
            await delivery_entered.wait()

        await self.runtime.interrupt_all()
        self.assertEqual(control.handles[0].pause_calls, 0)
        self.assertEqual(self.cleanup.calls, [])

        release_delivery.set()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_completed_goal_waits_for_final_response_materialization(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="wait for final response",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()
        self.codex.omit_agent_items_full_reads = 1

        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING") as logs:
            control.handles[0].finish(response="materialized Goal response")
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.final_response, "materialized Goal response")
        self.assertEqual(
            self.codex.read_calls.count((submission.thread_id, True)),
            2,
        )
        self.assertIn("response not materialized", logs.output[0])
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.CLEARED)

    async def test_pause_wins_over_stale_complete_before_auto_clear(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="pause at completion boundary",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()
        handle = control.handles[0]
        handle.pause_gate = asyncio.Event()
        stop_task = asyncio.create_task(self.runtime.stop(binding.id))
        await handle.pause_started.wait()

        handle.finish(response="completed before pause persisted")

        async def wait_for_stream_terminal() -> None:
            while self.runtime._goals[binding.id].stream_terminal is None:
                await asyncio.sleep(0)

        # Terminal cross-check now shares the Binding lock with control ACKs,
        # so the physical completion can arrive first without clearing past a
        # pending pause. Release the mutation even if an assertion fails.
        try:
            await asyncio.wait_for(wait_for_stream_terminal(), timeout=1)
            self.assertFalse(self.runtime._goals[binding.id].terminal_observed)
        finally:
            handle.pause_gate.set()
        self.assertEqual(
            await stop_task,
            StopDisposition.GOAL_REQUESTED,
        )
        await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.goal.status, GoalStatus.PAUSED)
        self.assertEqual(
            outcome.finalization,
            GoalFinalizationStatus.NOT_APPLICABLE,
        )
        self.assertEqual(control.clear_calls, [])
        self.assertIsNotNone(control.persisted)

    async def test_goal_terminal_identity_mismatch_fails_closed_before_clear(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="reject wrong Goal identity",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish()
            control.persisted = goal_snapshot(
                GoalStatus.COMPLETE,
                objective="reject wrong Goal identity",
                thread_id="native-other",
            )
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertIsInstance(outcome.error, GoalStateUnknown)
        self.assertEqual(control.clear_calls, [])
        self.assertEqual(
            self.runtime.active_goal(binding.id).state,
            GoalOperationState.UNKNOWN,
        )

    async def test_goal_stream_identity_mismatch_fails_closed_before_clear(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="reject wrong logical stream",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()
        control.handles[0].terminal_logical_turn_id = "other-logical-turn"

        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish()
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertIsInstance(outcome.error, GoalStateUnknown)
        self.assertEqual(control.clear_calls, [])

    async def assert_goal_stream_final_is_stale(
        self, *, later_status: str, goal_status: GoalStatus,
    ):
        binding, handle, _ = await self.start_fake_goal()
        admission = await self.runtime.capture_submission_admission(binding.id)
        partial = PartialAnswer(handle.thread_id, handle.id, "stable-partial", "Already observed.")
        handle.emit_activity(TurnActivityNotificationProjection(
            turn_id=handle.id, partial_answer=partial,
        ))
        later = SimpleNamespace(
            id="later-physical-turn", status=FakeStatus(later_status),
            error=None, items=[], started_at=3, completed_at=None, duration_ms=None,
        )
        with (
            self.assertLogs("netizen_cli.codex_runtime", level="ERROR"),
            patch("netizen_cli.runtime.codex.observation.collect_turn_patch_children", new_callable=AsyncMock) as collect,
        ):
            handle.finish(goal_status=goal_status, response="Unverified old result.")
            handle.record.items.append(completed_file_change("old-file"))
            self.codex.goal_turns.append((handle.thread_id, later))
            self.assertTrue(await self.runtime.wait_idle(timeout=1))
            collect.assert_not_awaited()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome.error, GoalStateUnknown)
        self.assertIsNone(outcome.final_turn_status)
        self.assertIsNone(outcome.final_response)
        self.assertEqual(outcome.final_items, ())
        self.assertEqual(outcome.partial_answers, (partial,))
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.NOT_APPLICABLE)
        self.assertEqual(self.runtime.active_goal(binding.id).state, GoalOperationState.UNKNOWN)
        self.assertTrue(self.runtime._accepting)
        self.assertEqual(handle.control.clear_calls, [])
        self.assertEqual(handle.pause_calls, 0)
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(later.status.value, later_status)
        if goal_status is GoalStatus.ACTIVE:
            with self.assertRaises(GoalStateUnknown):
                await self.submit(binding, "must not start or steer")
        self.assertEqual(handle.steers, [])
        self.assertEqual(self.codex.turn_calls, [])
        return binding, handle, later, admission

    async def test_goal_stream_final_before_later_completed_turn_fails_closed(self) -> None:
        await self.assert_goal_stream_final_is_stale(
            later_status="completed", goal_status=GoalStatus.COMPLETE,
        )

    async def test_goal_stream_final_before_later_interrupted_turn_fails_closed(self) -> None:
        await self.assert_goal_stream_final_is_stale(
            later_status="interrupted", goal_status=GoalStatus.BLOCKED,
        )

    async def test_goal_stream_final_before_active_continuation_fails_closed(self) -> None:
        await self.assert_goal_stream_final_is_stale(
            later_status="inProgress", goal_status=GoalStatus.ACTIVE,
        )

    async def test_goal_observation_failure_leaves_other_binding_available(self) -> None:
        binding, handle, _, _ = await self.assert_goal_stream_final_is_stale(
            later_status="inProgress", goal_status=GoalStatus.ACTIVE,
        )
        other = self.binding(FeishuScope("cli_test", "oc_other", ScopeKind.DIRECT))
        submitted = await self.submit(other, "independent conversation")
        self.assertEqual(submitted.disposition, SubmitDisposition.STARTED)
        self.assertNotEqual(submitted.thread_id, handle.thread_id)
        await self.finish(self.codex.handles[-1], submitted)
        self.assertIsNotNone(self.runtime.active_goal(binding.id))
        self.assertTrue(self.runtime._accepting)
        self.assertEqual(handle.pause_calls, 0)

    async def test_goal_observation_failure_recovers_for_new_message_only_after_idle(self) -> None:
        binding, handle, later, _ = await self.assert_goal_stream_final_is_stale(
            later_status="inProgress", goal_status=GoalStatus.ACTIVE,
        )
        with self.assertRaises(GoalStateUnknown):
            await self.submit(binding, "still running")
        self.assertEqual(self.codex.turn_calls, [])

        later.status.value = "interrupted"
        handle.control.persisted = goal_snapshot(
            GoalStatus.BLOCKED, objective="keep working",
        )
        blocked = handle.control.persisted
        submitted = await self.submit(binding, "continue our conversation")
        self.assertEqual(submitted.disposition, SubmitDisposition.STARTED)
        self.assertEqual(submitted.thread_id, handle.thread_id)
        self.assertIsNone(self.runtime.active_goal(binding.id))
        self.assertIs(handle.control.persisted, blocked)
        self.assertEqual(handle.control.clear_calls, [])
        self.assertEqual(handle.pause_calls, 0)
        self.assertEqual(handle.wait_terminal_calls, 1)
        self.assertEqual(self.cleanup.calls, [])
        await self.finish(self.codex.handles[-1], submitted)
        self.assertIsInstance(self.outcomes[-1], TurnOutcome)
        self.assertTrue(self.runtime._accepting)

    async def test_goal_recovery_does_not_convert_old_steer_admission_to_new_turn(self) -> None:
        binding, handle, _, admission = await self.assert_goal_stream_final_is_stale(
            later_status="interrupted", goal_status=GoalStatus.BLOCKED,
        )
        with self.assertRaises(SteerRace):
            await self.submit(binding, "prepared for the old Goal", admission)
        self.assertEqual(self.codex.turn_calls, [])
        self.assertEqual(handle.steers, [])
        self.assertIsNone(self.runtime.active_goal(binding.id))
        submitted = await self.submit(binding, "fresh message")
        self.assertEqual(submitted.disposition, SubmitDisposition.STARTED)
        await self.finish(self.codex.handles[-1], submitted)
        self.assertTrue(self.runtime._accepting)

    async def test_goal_recovery_waits_for_unknown_outcome_handoff(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        delivering = asyncio.Event()
        release_delivery = asyncio.Event()

        async def capture(outcome):
            self.outcomes.append(outcome)
            if isinstance(outcome, GoalOutcome):
                delivering.set()
                await release_delivery.wait()

        self.runtime._on_completion = capture
        later = SimpleNamespace(
            id="unobserved-turn", status=FakeStatus("interrupted"), items=[],
        )
        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            handle.finish(goal_status=GoalStatus.BLOCKED)
            self.codex.goal_turns.append((handle.thread_id, later))
            await asyncio.wait_for(delivering.wait(), timeout=1)
        try:
            with self.assertRaises(GoalStateUnknown):
                await self.submit(binding, "before notice handoff")
            self.assertIsNotNone(self.runtime.active_goal(binding.id))
            self.assertEqual(self.codex.turn_calls, [])
            self.assertTrue(self.runtime._accepting)
        finally:
            release_delivery.set()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        submitted = await self.submit(binding, "after notice handoff")
        await self.finish(self.codex.handles[-1], submitted)
        self.assertEqual(len([item for item in self.outcomes if isinstance(item, GoalOutcome)]), 1)

    async def test_goal_recovery_requires_authoritative_idle_read(self) -> None:
        binding, handle, later, _ = await self.assert_goal_stream_final_is_stale(
            later_status="interrupted", goal_status=GoalStatus.BLOCKED,
        )
        original_read = FakeThread.read
        blocked = handle.control.persisted
        for condition in (
            "read-error", "read-timeout", "wrong-thread", "not-loaded",
            "in-progress", "active-goal", "wrong-goal-thread",
        ):
            with self.subTest(condition=condition):
                async def uncertain_read(thread, *, include_turns=False):
                    if condition == "read-error":
                        raise TransportClosedError("read disconnected")
                    if condition == "read-timeout":
                        await asyncio.Event().wait()
                    response = await original_read(thread, include_turns=include_turns)
                    if condition == "wrong-thread":
                        response.thread.id = "different-thread"
                    elif condition == "not-loaded":
                        response.thread.status.root.type = "notLoaded"
                    elif condition == "in-progress":
                        # An idle metadata view does not override a running Turn.
                        response.thread.status.root.type = "idle"
                        later.status.value = "inProgress"
                    return response

                if condition == "active-goal":
                    handle.control.persisted = goal_snapshot(
                        GoalStatus.ACTIVE, objective="keep working",
                    )
                elif condition == "wrong-goal-thread":
                    handle.control.persisted = goal_snapshot(
                        GoalStatus.BLOCKED, objective="keep working", thread_id="different-thread",
                    )
                with (
                    patch.object(FakeThread, "read", uncertain_read),
                    patch("netizen_cli.runtime.limits.TURN_OBSERVATION_RECOVERY_TIMEOUT_SECONDS", 0.02),
                ):
                    with self.assertRaises(GoalStateUnknown):
                        await asyncio.wait_for(self.submit(binding, "not confirmed idle"), timeout=1)
                self.assertIsNotNone(self.runtime.active_goal(binding.id))
                self.assertEqual(self.codex.turn_calls, [])
                self.assertEqual(handle.control.clear_calls, [])
                self.assertEqual(handle.pause_calls, 0)
                self.assertTrue(self.runtime._accepting)
                later.status.value = "interrupted"
                handle.control.persisted = blocked

        submitted = await self.submit(binding, "authoritative idle now")
        await self.finish(self.codex.handles[-1], submitted)
        self.assertIsNone(self.runtime.active_goal(binding.id))

    async def test_goal_recovery_releases_after_failed_continuation_without_replaying(self) -> None:
        binding, handle, _, _ = await self.assert_goal_stream_final_is_stale(
            later_status="failed", goal_status=GoalStatus.BLOCKED,
        )
        self.codex.read_statuses.append("systemError")
        submitted = await self.submit(binding, "fresh message")
        self.assertIsNone(self.runtime.active_goal(binding.id))
        self.assertEqual(submitted.thread_id, handle.thread_id)
        self.assertEqual(handle.control.clear_calls, [])
        self.assertEqual(len(self.outcomes), 1)
        await self.finish(self.codex.handles[-1], submitted)

    async def test_goal_recovery_accepts_absent_goal_without_clearing_it(self) -> None:
        binding, handle, _, _ = await self.assert_goal_stream_final_is_stale(
            later_status="interrupted", goal_status=GoalStatus.BLOCKED,
        )
        handle.control.persisted = None
        submitted = await self.submit(binding, "goal was cleared externally")
        await self.finish(self.codex.handles[-1], submitted)
        self.assertIsNone(self.runtime.active_goal(binding.id))
        self.assertEqual(handle.control.clear_calls, [])
        self.assertEqual(handle.pause_calls, 0)

    async def test_goal_recovery_does_not_reopen_shutdown_admission(self) -> None:
        binding, handle, _, _ = await self.assert_goal_stream_final_is_stale(
            later_status="interrupted", goal_status=GoalStatus.BLOCKED,
        )
        self.runtime.close_admission()
        await self.runtime.goal_snapshot(binding)
        with self.assertRaises(RuntimeClosed):
            await self.submit(binding, "shutdown remains closed")
        self.assertFalse(self.runtime._accepting)
        self.assertEqual(self.codex.turn_calls, [])
        self.assertEqual(handle.control.clear_calls, [])

    async def test_goal_mutation_unknown_is_not_released_after_observation_failure(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        handle.steer_error = GoalMutationStateUnknown("wrong physical Turn receipt")
        with self.assertRaises(GoalStateUnknown):
            await self.submit(binding, "uncertain mutation")
        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            handle.terminal_logical_turn_id = "wrong-logical-turn"
            handle.finish(goal_status=GoalStatus.BLOCKED)
            self.assertTrue(await self.runtime.wait_idle(timeout=1))
        await self.runtime.goal_snapshot(binding)
        self.assertIsNotNone(self.runtime.active_goal(binding.id))
        self.assertFalse(self.runtime._accepting)
        with self.assertRaises(RuntimeClosed):
            await self.submit(binding, "must not retry mutation")
        self.assertEqual(self.codex.turn_calls, [])
        self.assertEqual(handle.control.clear_calls, [])
        self.assertEqual(handle.pause_calls, 0)

    async def test_goal_snapshot_generation_mismatch_is_local_and_can_recover(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        handle.control.persisted = goal_snapshot(
            GoalStatus.BLOCKED, objective="external replacement", created_at=2,
        )
        with self.assertRaises(GoalStateUnknown):
            await self.runtime.goal_snapshot(binding)
        self.assertTrue(self.runtime._accepting)
        self.assertIsNotNone(self.runtime.active_goal(binding.id))
        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            handle.finish(goal_status=GoalStatus.BLOCKED)
            self.assertTrue(await self.runtime.wait_idle(timeout=1))
        snapshot = await self.runtime.goal_snapshot(binding)
        self.assertEqual(snapshot.status, GoalStatus.BLOCKED)
        self.assertIsNone(self.runtime.active_goal(binding.id))
        submitted = await self.submit(binding, "new conversation after idle")
        await self.finish(self.codex.handles[-1], submitted)
        self.assertEqual(handle.control.clear_calls, [])
        self.assertEqual(handle.pause_calls, 0)

    async def test_paused_goal_observation_failure_recovers_after_confirmed_cleanup(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        self.codex.full_read_errors.append(TransportClosedError("paused history disconnected"))
        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            self.assertEqual(await self.runtime.stop(binding.id), StopDisposition.GOAL_REQUESTED)
            self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertIsInstance(self.outcomes[-1].error, GoalStateUnknown)
        self.assertTrue(self.runtime._accepting)
        self.assertEqual(handle.pause_calls, 1)
        self.assertEqual(self.cleanup.calls, [handle.thread_id])
        submitted = await self.submit(binding, "continue after confirmed pause")
        await self.finish(self.codex.handles[-1], submitted)
        self.assertIsNone(self.runtime.active_goal(binding.id))
        self.assertEqual(handle.control.persisted.status, GoalStatus.PAUSED)
        self.assertEqual(handle.control.clear_calls, [])
        self.assertEqual(handle.pause_calls, 1)
        self.assertEqual(self.cleanup.calls, [handle.thread_id])

    async def test_goal_missing_final_history_waits_for_exact_materialization(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        first_missing = asyncio.Event()
        reveal_history = asyncio.Event()
        original_read = FakeThread.read

        async def delayed_history(thread, *, include_turns=False):
            response = await original_read(thread, include_turns=include_turns)
            if include_turns:
                if not first_missing.is_set():
                    response.thread.turns = []
                    first_missing.set()
                else:
                    await reveal_history.wait()
            return response

        with patch.object(FakeThread, "read", delayed_history):
            handle.finish(response="Materialized exact latest result.")
            await asyncio.wait_for(first_missing.wait(), timeout=1)
            self.assertEqual(self.outcomes, [])
            self.assertIsNotNone(self.runtime.active_goal(binding.id))
            self.assertTrue(self.runtime._accepting)
            reveal_history.set()
            self.assertTrue(await self.runtime.wait_idle(timeout=1))

        outcome = self.outcomes[-1]
        self.assertIsNone(outcome.error)
        self.assertEqual(outcome.final_physical_turn_id, handle.id)
        self.assertEqual(outcome.final_response, "Materialized exact latest result.")
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.CLEARED)
        self.assertIsNone(self.runtime.active_goal(binding.id))

    async def test_goal_missing_final_history_still_has_a_bounded_deadline(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        first_missing = asyncio.Event()
        never_materialized = asyncio.Event()
        original_read = FakeThread.read

        async def missing_history(thread, *, include_turns=False):
            response = await original_read(thread, include_turns=include_turns)
            if include_turns:
                if first_missing.is_set():
                    await never_materialized.wait()
                response.thread.turns = []
                first_missing.set()
            return response

        with (
            patch.object(FakeThread, "read", missing_history),
            patch("netizen_cli.runtime.limits.COMPACTION_TERMINAL_TIMEOUT_SECONDS", 0.05),
            self.assertLogs("netizen_cli.codex_runtime", level="ERROR"),
        ):
            handle.finish()
            await asyncio.wait_for(first_missing.wait(), timeout=1)
            self.assertTrue(await self.runtime.wait_idle(timeout=1))

        self.assertIsInstance(self.outcomes[-1].error, GoalStateUnknown)
        self.assertIsNone(self.outcomes[-1].final_response)
        self.assertEqual(handle.control.clear_calls, [])
        self.assertEqual(self.runtime.active_goal(binding.id).state, GoalOperationState.UNKNOWN)
        self.assertTrue(self.runtime._accepting)

    async def test_goal_not_loaded_waits_without_reading_history(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        not_loaded_seen = asyncio.Event()
        allow_loaded = asyncio.Event()
        original_read = FakeThread.read

        async def loading_thread(thread, *, include_turns=False):
            if include_turns:
                self.assertTrue(allow_loaded.is_set(), "must not read unloaded Goal history")
            elif not not_loaded_seen.is_set():
                response = await original_read(thread, include_turns=False)
                response.thread.status.root.type = "notLoaded"
                not_loaded_seen.set()
                return response
            else:
                await allow_loaded.wait()
            return await original_read(thread, include_turns=include_turns)

        with patch.object(FakeThread, "read", loading_thread):
            handle.finish(response="Loaded Goal result.")
            await asyncio.wait_for(not_loaded_seen.wait(), timeout=1)
            self.assertEqual(self.outcomes, [])
            self.assertIsNotNone(self.runtime.active_goal(binding.id))
            allow_loaded.set()
            self.assertTrue(await self.runtime.wait_idle(timeout=1))

        outcome = self.outcomes[-1]
        self.assertIsNone(outcome.error)
        self.assertEqual(outcome.final_response, "Loaded Goal result.")
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.CLEARED)
        self.assertIsNone(self.runtime.active_goal(binding.id))

    async def test_complete_goal_with_noncompleted_final_turn_is_not_cleared(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        for turn_status in ("interrupted", "failed"):
            with self.subTest(turn_status=turn_status):
                submission = await self.runtime.start_goal(
                    binding=self.store.get(binding.id),
                    cwd=self.cwd,
                    objective=f"complete with {turn_status}",
                    owner_id="ou_user",
                    origin=object(),
                )
                submission.release_receipt_attempt()
                with patch(
                    "netizen_cli.runtime.codex.observation.collect_turn_patch_children",
                    new_callable=AsyncMock,
                ) as collect:
                    control.handles[-1].finish(
                        goal_status=GoalStatus.COMPLETE,
                        turn_status=turn_status,
                    )
                    await self.runtime.wait_idle()
                    collect.assert_not_awaited()

                outcome = self.outcomes[-1]
                self.assertIsInstance(outcome, GoalOutcome)
                self.assertEqual(outcome.final_turn_status, turn_status)
                self.assertEqual(
                    outcome.finalization,
                    GoalFinalizationStatus.NOT_APPLICABLE,
                )
                self.assertEqual(control.clear_calls, [])

    async def test_goal_stop_pauses_interrupts_and_cleans_before_release(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="pause me",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        cancelled_ack = asyncio.get_running_loop().create_future()
        cancelled_ack.cancel()

        before_stop = []

        async def acknowledge():
            before_stop.append((control.handles[0].pause_calls, tuple(self.cleanup.calls)))
            await cancelled_ack

        result = await self.runtime.stop(binding.id, acknowledge=acknowledge)

        self.assertEqual(before_stop, [(0, ())])
        self.assertEqual(result, StopDisposition.GOAL_REQUESTED)
        self.assertEqual(control.persisted.status, GoalStatus.PAUSED)
        self.assertEqual(control.handles[0].pause_calls, 1)
        self.assertEqual(self.cleanup.calls, ["native-1"])
        await self.runtime.wait_idle()
        self.assertIsNone(self.runtime.active_goal(binding.id))
        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertTrue(outcome.background_cleanup_requested)
        self.assertEqual(
            outcome.finalization,
            GoalFinalizationStatus.NOT_APPLICABLE,
        )
        self.assertEqual(control.clear_calls, [])

    async def test_goal_after_failed_turn_rejects_start_and_resume_but_allows_clear(self) -> None:
        binding = self.binding()
        first = await self.submit(binding)
        self.codex.handles[-1].fail("provider refused the request")
        first.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        binding = self.store.get(binding.id)
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        for operation in ("start", "resume"):
            with self.subTest(operation=operation):
                self.codex.read_statuses.append("systemError")
                with self.assertRaises(ThreadRunningConfiguration) as rejected:
                    if operation == "start":
                        await self.runtime.start_goal(
                            binding=binding, cwd=self.cwd, objective="try", owner_id="ou_user", origin=object(),
                        )
                    else:
                        control.persisted = goal_snapshot(GoalStatus.PAUSED)
                        await self.runtime.resume_goal(binding=binding, owner_id="ou_user", origin=object())
                self.assertNotIn("systemError", str(rejected.exception))
                self.assertRegex(str(rejected.exception), "上一轮.*出错.*普通消息.*成功.*重试")
        self.assertEqual((control.start_calls, control.resume_calls), ([], []))
        self.codex.read_statuses.append("systemError")
        self.assertTrue(await self.runtime.clear_goal(binding))
        self.assertEqual(control.clear_calls, [first.thread_id])
        submitted = await self.submit(binding, "continue")
        await self.finish(self.codex.handles[-1], submitted)

    async def test_failed_goal_delivers_native_reason_and_releases_thread(self) -> None:
        from netizen_cli.runtime.codex.replies import codex_result

        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        for status in (GoalStatus.BLOCKED, GoalStatus.USAGE_LIMITED):
            with self.subTest(status=status):
                submission = await self.runtime.start_goal(
                    binding=self.store.get(binding.id), cwd=self.cwd, objective="try",
                    owner_id="ou_user", origin=object(),
                )
                submission.release_receipt_attempt()
                handle = control.handles[-1]
                handle.record.error = TurnError(message="provider refused the request")
                self.codex.read_statuses.extend(["systemError", "systemError"])
                handle.finish(goal_status=status, turn_status="failed")
                handle.record.items = []
                self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
                outcome = self.outcomes[-1]
                self.assertEqual(outcome.final_turn_status, "failed")
                self.assertIsNone(outcome.error)
                self.assertEqual(outcome.goal.status, status)
                self.assertEqual(outcome.final_physical_turn_id, handle.record.id)
                event = codex_result(outcome)
                self.assertEqual(event.content, "任务未完成：provider refused the request")
                self.assertEqual((event.process_reason, event.mention_user_id), ("error", "ou_user"))
                self.assertIsNone(self.runtime.active_goal(binding.id))
                self.assertEqual(control.clear_calls, [])
                submitted = await self.submit(self.store.get(binding.id), "next message")
                self.assertEqual(submitted.thread_id, handle.thread_id)
                await self.finish(self.codex.handles[-1], submitted)

    async def test_noncomplete_goal_terminal_never_auto_clears(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        for index, status in enumerate(
            (
                GoalStatus.BLOCKED,
                GoalStatus.USAGE_LIMITED,
                GoalStatus.BUDGET_LIMITED,
            )
        ):
            with self.subTest(status=status):
                submission = await self.runtime.start_goal(
                    binding=self.store.get(binding.id),
                    cwd=self.cwd,
                    objective=f"wait for input {index}",
                    owner_id="ou_user",
                    origin=object(),
                )
                submission.release_receipt_attempt()
                control.handles[-1].finish(goal_status=status)
                await self.runtime.wait_idle()

                outcome = self.outcomes[-1]
                self.assertIsInstance(outcome, GoalOutcome)
                self.assertEqual(outcome.goal.status, status)
                self.assertEqual(
                    outcome.finalization,
                    GoalFinalizationStatus.NOT_APPLICABLE,
                )
                self.assertEqual(control.clear_calls, [])
                self.assertIsNotNone(control.persisted)

    async def test_completed_goal_clear_unknown_retains_slot_and_delivers_result(
        self,
    ) -> None:
        class LostClearControl(FakeGoalControl):
            async def clear(self, thread_id: str) -> bool:
                self.clear_calls.append(thread_id)
                self.persisted = None
                raise RuntimeError("clear response lost")

        control = LostClearControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="finish then lose clear response",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish(response="answer survives")
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.final_response, "answer survives")
        self.assertIsNone(outcome.error)
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.UNKNOWN)
        self.assertIsInstance(outcome.finalization_error, GoalStateUnknown)
        self.assertEqual(control.clear_calls, ["native-1"])
        self.assertEqual(
            self.runtime.active_goal(binding.id).state,
            GoalOperationState.UNKNOWN,
        )
        frozen = await self.runtime.goal_snapshot(binding)
        self.assertIsNotNone(frozen)
        assert frozen is not None
        self.assertEqual(frozen.status, GoalStatus.COMPLETE)
        self.assertEqual(frozen.objective, "finish then lose clear response")
        with self.assertRaises(GoalStateUnknown):
            await self.runtime.clear_goal(binding, expected_created_at=1)
        self.assertEqual(control.clear_calls, ["native-1"])
        with self.assertRaises(GoalStateUnknown):
            await self.runtime.stop(binding.id)
        self.assertEqual(control.handles[0].pause_calls, 0)
        self.assertEqual(self.cleanup.calls, [])
        with self.assertRaises(RuntimeClosed):
            await self.submit(self.store.get(binding.id), "must remain closed")

    async def test_goal_clear_unknown_wins_over_queued_snapshot_observation_failure(self) -> None:
        runtime = self.runtime
        binding = self.binding()
        snapshot_started = asyncio.Event()
        queued_snapshots = []

        async def read_queued_snapshot():
            snapshot_started.set()
            return await runtime.goal_snapshot(self.store.get(binding.id))

        class LostClearWithQueuedSnapshot(FakeGoalControl):
            async def clear(self, thread_id: str) -> bool:
                self.clear_calls.append(thread_id)
                # The consumer owns the Binding lock. Queue the status reader
                # before its clear error handler can acquire that lock again.
                queued_snapshots.append(asyncio.create_task(read_queued_snapshot()))
                await snapshot_started.wait()
                self.persisted = goal_snapshot(
                    GoalStatus.COMPLETE, objective="replacement after lost clear", created_at=2,
                )
                raise TransportClosedError("clear response lost")

        control = LostClearWithQueuedSnapshot(self.codex)
        self.runtime._goal_control = control
        submission = await self.runtime.start_goal(
            binding=binding, cwd=self.cwd, objective="original completed Goal",
            owner_id="ou_user", origin=object(),
        )
        submission.release_receipt_attempt()
        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish(response="confirmed answer")
            self.assertTrue(await self.runtime.wait_idle(timeout=1))
        snapshot_results = await asyncio.gather(*queued_snapshots, return_exceptions=True)
        self.assertEqual(len(snapshot_results), 1)
        self.assertIsInstance(snapshot_results[0], GoalStateUnknown)
        self.assertEqual(self.outcomes[-1].final_response, "confirmed answer")
        self.assertEqual(self.outcomes[-1].finalization, GoalFinalizationStatus.UNKNOWN)

        # A later idle read may release a pure observation failure, but it must
        # never reinterpret an unconfirmed clear as that recoverable condition.
        frozen = await self.runtime.goal_snapshot(self.store.get(binding.id))
        self.assertEqual(frozen.objective, "original completed Goal")
        self.assertIsNotNone(self.runtime.active_goal(binding.id))
        self.assertFalse(self.runtime._accepting)
        self.assertEqual(control.clear_calls, [submission.thread_id])
        with self.assertRaises(RuntimeClosed):
            await self.submit(self.store.get(binding.id), "cannot retry unknown mutation")
        self.assertEqual(self.codex.turn_calls, [])

    async def test_completed_goal_unconfirmed_clear_is_unknown_and_not_retried(
        self,
    ) -> None:
        class UnconfirmedClearControl(FakeGoalControl):
            async def clear(self, thread_id: str) -> bool:
                self.clear_calls.append(thread_id)
                return False

        control = UnconfirmedClearControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="finish without confirmed clear",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish()
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.UNKNOWN)
        self.assertEqual(control.clear_calls, ["native-1"])
        self.assertIsNotNone(control.persisted)
        self.assertEqual(
            self.runtime.active_goal(binding.id).state,
            GoalOperationState.UNKNOWN,
        )

    async def test_completed_goal_cancelled_clear_is_unknown_and_delivers_result(
        self,
    ) -> None:
        class CancelledClearControl(FakeGoalControl):
            async def clear(self, thread_id: str) -> bool:
                self.clear_calls.append(thread_id)
                raise asyncio.CancelledError

        control = CancelledClearControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="cancel finalization",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish(response="result survives cancellation")
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.final_response, "result survives cancellation")
        self.assertIsNone(outcome.error)
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.UNKNOWN)
        self.assertEqual(control.clear_calls, ["native-1"])
        self.assertEqual(
            self.runtime.active_goal(binding.id).state,
            GoalOperationState.UNKNOWN,
        )

    async def test_completed_goal_clear_true_but_still_present_is_unknown(
        self,
    ) -> None:
        class StillPresentClearControl(FakeGoalControl):
            async def clear(self, thread_id: str) -> bool:
                self.clear_calls.append(thread_id)
                return True

        control = StillPresentClearControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="clear remains present",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish()
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.UNKNOWN)
        self.assertEqual(control.clear_calls, ["native-1"])
        self.assertIsNotNone(control.persisted)

    async def test_completed_goal_replacement_generation_is_never_cleared(
        self,
    ) -> None:
        class ReplacedGenerationControl(FakeGoalControl):
            async def get(self, thread_id: str) -> GoalSnapshot | None:
                current = await super().get(thread_id)
                if (
                    len(self.get_calls) == 4
                    and current is not None
                    and current.status is GoalStatus.COMPLETE
                ):
                    self.persisted = goal_snapshot(
                        GoalStatus.COMPLETE,
                        objective="replacement generation",
                        created_at=2,
                    )
                    return self.persisted
                return current

        control = ReplacedGenerationControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="original generation",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish(response="original result survives")
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.final_response, "original result survives")
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.UNKNOWN)
        self.assertEqual(control.clear_calls, [])
        self.assertEqual(control.persisted.created_at, 2)
        self.assertEqual(
            self.runtime.active_goal(binding.id).state,
            GoalOperationState.UNKNOWN,
        )
        self.assertTrue(self.runtime._accepting)
        replacement = control.persisted
        submitted = await self.submit(self.store.get(binding.id), "after replacement is idle")
        await self.finish(self.codex.handles[-1], submitted)
        self.assertIsNone(self.runtime.active_goal(binding.id))
        self.assertIs(control.persisted, replacement)
        self.assertEqual(control.clear_calls, [])

    async def test_completed_goal_preclear_read_failure_keeps_result_and_recovers_locally(self) -> None:
        class UnavailableBeforeClearControl(FakeGoalControl):
            async def get(self, thread_id: str) -> GoalSnapshot | None:
                snapshot = await super().get(thread_id)
                if len(self.get_calls) == 4:
                    raise TransportClosedError("finalization read disconnected")
                return snapshot

        control = UnavailableBeforeClearControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        goal = await self.runtime.start_goal(
            binding=binding, cwd=self.cwd, objective="finish before read outage",
            owner_id="ou_user", origin=object(),
        )
        goal.release_receipt_attempt()
        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish(response="confirmed answer survives read outage")
            self.assertTrue(await self.runtime.wait_idle(timeout=1))
        outcome = self.outcomes[-1]
        self.assertIsNone(outcome.error)
        self.assertEqual(outcome.final_response, "confirmed answer survives read outage")
        self.assertEqual(outcome.final_turn_status, "completed")
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.UNKNOWN)
        self.assertIsInstance(outcome.finalization_error, GoalStateUnknown)
        self.assertTrue(self.runtime._accepting)
        self.assertIsNotNone(self.runtime.active_goal(binding.id))
        self.assertEqual(control.clear_calls, [])
        submitted = await self.submit(self.store.get(binding.id), "conversation continues")
        await self.finish(self.codex.handles[-1], submitted)
        self.assertIsNone(self.runtime.active_goal(binding.id))
        self.assertEqual(control.persisted.status, GoalStatus.COMPLETE)
        self.assertEqual(control.clear_calls, [])

    async def test_goal_replacement_before_terminal_read_fails_closed(self) -> None:
        class ReplacedBeforeTerminalReadControl(FakeGoalControl):
            async def get(self, thread_id: str) -> GoalSnapshot | None:
                current = await super().get(thread_id)
                if (
                    len(self.get_calls) == 3
                    and current is not None
                    and current.status is GoalStatus.COMPLETE
                ):
                    self.persisted = goal_snapshot(
                        GoalStatus.COMPLETE,
                        objective="replacement before terminal read",
                        # The SDK exposes createdAt with second precision.  A
                        # changed objective in that same second must still be
                        # treated as a different native Goal fingerprint.
                        created_at=1,
                    )
                    return self.persisted
                return current

        control = ReplacedBeforeTerminalReadControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="original generation",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            control.handles[0].finish(response="stale generation result")
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertIsInstance(outcome.error, GoalStateUnknown)
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.NOT_APPLICABLE)
        self.assertEqual(control.clear_calls, [])
        self.assertEqual(control.persisted.created_at, 1)
        self.assertEqual(
            control.persisted.objective,
            "replacement before terminal read",
        )
        self.assertEqual(
            self.runtime.active_goal(binding.id).state,
            GoalOperationState.UNKNOWN,
        )

    async def test_goal_activity_is_exact_opt_in_and_carried_to_completion(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_user",
            task_feedback=BindingTaskFeedback(progress_card_enabled=True),
        )
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="show bounded progress",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()
        self.assertTrue(submission.task_feedback.progress_card_enabled)
        control.handles[0].emit_activity(
            TurnActivityNotificationProjection(
                turn_id=submission.logical_turn_id,
                plan_updated=True,
                steps=(
                    TurnPlanStepSnapshot("inspect", TurnPlanStepState.IN_PROGRESS),
                ),
            )
        )
        await asyncio.sleep(0)

        self.assertIsNone(
            self.runtime.goal_activity(
                binding.id,
                thread_id="another-thread",
                logical_turn_id=submission.logical_turn_id,
            )
        )
        self.assertEqual(observer.calls, [])
        activity = self.runtime.goal_activity(
            binding.id,
            thread_id=submission.thread_id,
            logical_turn_id=submission.logical_turn_id,
        )

        assert activity is not None
        self.assertEqual(activity.physical_turn_id, submission.logical_turn_id)
        self.assertEqual([step.step for step in activity.steps], ["inspect"])
        control.handles[0].finish(response="goal complete")
        await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertTrue(outcome.task_feedback.progress_card_enabled)
        self.assertIsNotNone(outcome.activity)
        self.assertEqual(
            [step.step for step in outcome.activity.steps],
            ["inspect"],
        )

    async def test_hidden_goal_activity_does_not_advance_revision_but_answers_and_errors_do(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        settings = ProgressCardSettings(show_commentary=False, show_operations=False, show_plan=False)
        binding = self.store.create_channel_binding(
            scope=self.scope, project_alias="test", creator_id="ou_user",
            task_feedback=BindingTaskFeedback(progress_card_enabled=True, progress_card_settings=settings),
        )
        started = await self.runtime.start_goal(
            binding=binding, cwd=self.cwd, objective="work", owner_id="ou_user", origin=object(),
        )
        started.release_receipt_attempt()
        handle = control.handles[-1]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while handle.activity_sink is None:
                await asyncio.sleep(0)
        initial = self.runtime.goal_activity(binding.id)
        handle.emit_activity(TurnActivityNotificationProjection(
            turn_id=handle.id, plan_updated=True,
            steps=(TurnPlanStepSnapshot("hidden plan", TurnPlanStepState.IN_PROGRESS),),
        ))
        for kind in (TurnActivityKind.COMMENTARY, TurnActivityKind.COMMAND):
            handle.emit_activity(TurnActivityNotificationProjection(
                turn_id=handle.id,
                event=TurnActivityEvent(kind.value, kind, TurnActivityStatus.COMPLETED, 1,
                                        text="hidden progress" if kind is TurnActivityKind.COMMENTARY else None),
            ))
        hidden = self.runtime.goal_activity(binding.id)
        self.assertEqual(hidden.revision, initial.revision)
        self.assertTrue(hidden.plan_generated)
        self.assertEqual(len(hidden.commentary), 1)
        self.assertEqual(len(hidden.operations), 1)
        answer = PartialAnswer(handle.thread_id, handle.id, "answer", "visible answer")
        handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id, partial_answer=answer))
        answered = self.runtime.goal_activity(binding.id)
        self.assertEqual(answered.revision, hidden.revision + 1)
        self.assertEqual(answered.partial_answers, (answer,))
        handle.fail_activity()
        unavailable = self.runtime.goal_activity(binding.id)
        self.assertFalse(unavailable.plan_available)
        self.assertEqual(unavailable.revision, answered.revision + 1)
        handle.finish(response="done")
        await self.runtime.wait_idle()

    async def test_goal_partial_answers_cross_rollover_but_not_manual_resume(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        started = await self.runtime.start_goal(
            binding=binding, cwd=self.cwd, objective="staged work", owner_id="ou_user", origin=object(),
        )
        started.release_receipt_attempt()
        handle = control.handles[-1]
        await asyncio.sleep(0)
        first = PartialAnswer(handle.thread_id, handle.id, "same-id", "first stage")
        handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id, partial_answer=first))
        handle.rollover("physical-two")
        handle.emit_activity(TurnActivityNotificationProjection(turn_id="physical-two", turn_started=True))
        second = PartialAnswer(handle.thread_id, "physical-two", "same-id", "second stage")
        handle.emit_activity(TurnActivityNotificationProjection(turn_id="physical-two", partial_answer=second))
        # Old duplicate events, including a repeated start, cannot rewind the current view.
        handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id, turn_started=True))
        handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id, partial_answer=first))
        snapshot = self.runtime.goal_activity(binding.id)
        self.assertEqual(snapshot.physical_turn_id, "physical-two")
        self.assertEqual(snapshot.partial_answers, (first, second))
        # Only the proven final physical Turn may contribute missing terminal items.
        self.codex.goal_turns[0][1].items = [ThreadItem.model_validate({
            "type": "agentMessage", "id": "unobserved-old", "phase": "partial_answer", "text": "old history",
        })]
        handle.finish(goal_status=GoalStatus.PAUSED, response="paused final")
        handle.record.items.insert(0, ThreadItem.model_validate({
            "type": "agentMessage", "id": "last", "phase": "partial_answer", "text": "last stage",
        }))
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        outcome = self.outcomes[-1]
        self.assertEqual(outcome.partial_answers, (
            first, second, PartialAnswer(handle.thread_id, "physical-two", "last", "last stage"),
        ))
        self.assertEqual(outcome.final_response, "paused final")
        self.assertIsNotNone(outcome.activity)
        resumed = await self.runtime.resume_goal(
            binding=self.store.get(binding.id), owner_id="ou_user", origin=object(),
        )
        resumed.release_receipt_attempt()
        await asyncio.sleep(0)
        self.assertEqual(self.runtime.goal_activity(binding.id).partial_answers, ())
        control.handles[-1].finish()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertEqual(self.outcomes[-1].partial_answers, ())

    async def test_disabled_goal_progress_keeps_unique_answer_tap(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="quiet progress",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()

        before = self.store.get(binding.id)
        with self.assertRaises(ThreadGoalActive):
            await self._configure_feedback(before)
        self.assertEqual(self.store.get(binding.id), before)

        handle = control.handles[0]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while handle.activity_sink is None:
                await asyncio.sleep(0)
        answer = PartialAnswer(handle.thread_id, handle.id, "answer", "visible partial")
        handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id, partial_answer=answer))
        handle.finish()
        await self.runtime.wait_idle()

        self.assertEqual(observer.calls, [])
        self.assertEqual(handle.wait_terminal_calls, 1)
        self.assertIsNone(handle.activity_sink)
        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.partial_answers, (answer,))

    async def test_goal_legacy_history_keeps_tapped_answers_without_backfill(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        self.codex.history_mode = "legacy"
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding, cwd=self.cwd, objective="report", owner_id="ou_user", origin=object(),
        )
        submission.release_receipt_attempt()
        handle = control.handles[-1]
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while handle.activity_sink is None:
                await asyncio.sleep(0)
        sent = PartialAnswer(handle.thread_id, handle.id, "call-sent", "blocked on access")
        handle.emit_activity(TurnActivityNotificationProjection(turn_id=handle.id, partial_answer=sent))
        handle.finish(response="goal final")
        # Legacy replay rebuilds the tapped message under a synthetic ID.
        handle.record.items.insert(0, ThreadItem.model_validate({
            "type": "agentMessage", "id": "item-2", "phase": "final_answer",
            "delivery": "async", "text": sent.text,
        }))
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.partial_answers, (sent,))
        self.assertEqual(outcome.final_response, "goal final")

    async def test_goal_questions_use_unique_tap_with_progress_off_and_exact_turn_dedup(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        handler = AsyncMock()
        self.runtime.set_question_handler(handler)
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding, cwd=self.cwd, objective="ask as needed",
            owner_id="ou_user", origin=object(),
        )
        submission.release_receipt_attempt()
        handle = control.handles[-1]
        await asyncio.sleep(0)
        first = QuestionRequest("same-item", (UserQuestion("Choose first", ("A", "B")),))
        projection = TurnActivityNotificationProjection(
            turn_id=handle.id, question=first,
        )
        handle.emit_activity(projection)
        handle.emit_activity(projection)
        handle.rollover("physical-next")
        handle.emit_activity(TurnActivityNotificationProjection(
            turn_id="physical-next", turn_started=True,
        ))
        # Late previous-Turn questions must not be attributed to the new Turn.
        handle.emit_activity(TurnActivityNotificationProjection(
            turn_id=handle.id, question=QuestionRequest("late-old", (UserQuestion("stale"),)),
        ))
        second = QuestionRequest("same-item", (UserQuestion("Choose next"),))
        handle.emit_activity(TurnActivityNotificationProjection(
            turn_id="physical-next", question=second,
        ))
        handle.finish(response="final")
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

        self.assertEqual(handle.wait_terminal_calls, 1)
        self.assertEqual([call.args[2] for call in handler.await_args_list], [first, second])
        self.assertEqual(
            [call.args[0] for call in handler.await_args_list],
            [BindingQuestionTarget(binding.id)] * 2,
        )
        self.assertEqual([call.args[3] for call in handler.await_args_list], ["ou_user"] * 2)
        self.assertEqual([call.args[4] for call in handler.await_args_list], [self.cwd] * 2)
        self.assertEqual(self.outcomes[-1].final_response, "final")
        self.assertIsNotNone(self.outcomes[-1].activity)

    async def test_goal_question_delivery_does_not_wait_for_initial_receipt(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        delivered = asyncio.Event()
        handler = AsyncMock(side_effect=lambda *_: delivered.set())
        self.runtime.set_question_handler(handler)
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding, cwd=self.cwd, objective="ask then archive",
            owner_id="ou_user", origin=object(),
        )
        handle = control.handles[-1]
        await asyncio.sleep(0)
        handle.emit_activity(TurnActivityNotificationProjection(
            turn_id=handle.id,
            question=QuestionRequest("question-one", (UserQuestion("Choose"),)),
        ))
        await asyncio.wait_for(delivered.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)
        handler.assert_awaited_once()
        await self.runtime.archive_exact(binding.id)
        submission.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

    async def test_goal_patch_children_use_only_final_physical_turn_without_progress(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="edit across physical turns",
            owner_id="ou_user",
            origin=object(),
        )
        handle = control.handles[-1]
        handle.record.items = [completed_file_change("previous-root")]
        handle.rollover("physical-final")
        root_patch = completed_file_change("final-root")
        children = TaskPatchChildren(
            batches=(TurnPatchBatch("child", "child-turn", self.cwd, (root_patch,)),)
        )
        with patch(
            "netizen_cli.runtime.codex.observation.collect_turn_patch_children",
            new_callable=AsyncMock,
            return_value=children,
        ) as collect:
            handle.finish(response="goal final")
            handle.record.items.insert(0, root_patch)
            submission.release_receipt_attempt()
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertIs(outcome.patch_children, children)
        self.assertFalse(outcome.task_feedback.progress_card_enabled)
        self.assertIsNotNone(outcome.activity)
        self.assertEqual(outcome.final_physical_turn_id, "physical-final")
        self.assertEqual(outcome.final_items, tuple(handle.record.items))
        collect.assert_awaited_once_with(
            self.codex,
            thread_id=submission.thread_id,
            turn_id="physical-final",
            items=tuple(handle.record.items),
        )
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.CLEARED)
        self.assertIsNone(self.runtime.active_goal(binding.id))

    async def test_goal_patch_collection_failure_preserves_completed_result(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="finish despite unavailable display evidence",
            owner_id="ou_user",
            origin=object(),
        )
        with patch(
            "netizen_cli.runtime.codex.observation.collect_turn_patch_children",
            new_callable=AsyncMock,
            side_effect=RuntimeError("child read unavailable"),
        ) as collect, self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            control.handles[-1].finish(response="goal final")
            submission.release_receipt_attempt()
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, GoalOutcome)
        self.assertEqual(outcome.final_response, "goal final")
        self.assertIsNone(outcome.error)
        self.assertFalse(outcome.patch_children.complete)
        collect.assert_awaited_once()
        self.assertEqual(outcome.finalization, GoalFinalizationStatus.CLEARED)
        self.assertIsNone(self.runtime.active_goal(binding.id))

    async def test_goal_activity_resets_on_physical_turn_rollover(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        settings = ProgressCardSettings(organization="time", commentary_max_chars=320)
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_user",
            task_feedback=BindingTaskFeedback(progress_card_enabled=True, progress_card_settings=settings),
        )
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="roll over safely",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()
        handle = control.handles[0]
        await asyncio.sleep(0)
        handle.emit_activity(
            TurnActivityNotificationProjection(
                turn_id=submission.logical_turn_id,
                plan_updated=True,
                steps=(
                    TurnPlanStepSnapshot("old plan", TurnPlanStepState.IN_PROGRESS),
                ),
            )
        )
        handle.emit_activity(
            TurnActivityNotificationProjection(
                turn_id=submission.logical_turn_id,
                event=TurnActivityEvent(
                    item_id="old-commentary",
                    kind=TurnActivityKind.COMMENTARY,
                    status=TurnActivityStatus.COMPLETED,
                    event_timestamp_ms=1,
                    text="old progress",
                ),
            )
        )

        current = self.store.get(binding.id)
        self.store.set_configuration(
            binding_id=current.id,
            expected_settings_revision=current.settings_revision,
            expected_context_revision=current.context_revision,
            expected_feedback_revision=current.feedback_revision,
            settings=current.turn_settings, task_feedback=BindingTaskFeedback(),
            message_context_mode=current.message_context_mode, context_anchor=None,
        )
        handle.rollover("physical-turn-2")
        handle.turn_diff = "final physical aggregate diff"
        handle.emit_activity(
            TurnActivityNotificationProjection(
                turn_id="physical-turn-2",
                turn_started=True,
            )
        )
        handle.emit_activity(
            TurnActivityNotificationProjection(
                turn_id="physical-turn-2",
                event=TurnActivityEvent(
                    item_id="new-command",
                    kind=TurnActivityKind.COMMAND,
                    status=TurnActivityStatus.IN_PROGRESS,
                    event_timestamp_ms=2,
                ),
            )
        )
        handle.emit_activity(
            TurnActivityNotificationProjection(
                turn_id=submission.logical_turn_id,
                event=TurnActivityEvent(
                    item_id="late-old-commentary",
                    kind=TurnActivityKind.COMMENTARY,
                    status=TurnActivityStatus.COMPLETED,
                    event_timestamp_ms=3,
                    text="late old progress",
                ),
            )
        )

        activity = self.runtime.goal_activity(binding.id)
        assert activity is not None
        self.assertEqual(activity.physical_turn_id, "physical-turn-2")
        self.assertFalse(activity.plan_generated)
        self.assertEqual(activity.commentary, ())
        self.assertEqual(len(activity.operations), 1)
        self.assertEqual(activity.operations[0].event_timestamp_ms, 2)
        self.assertEqual((activity.operations[0].sequence, activity.operations[0].segment), (1, 0))
        self.assertEqual(activity.progress_card_settings, settings)
        self.assertEqual(handle.progress_card_settings, settings)

        handle.finish(response="final physical result")
        await self.runtime.wait_idle()
        outcome = self.outcomes[-1]
        assert isinstance(outcome, GoalOutcome)
        self.assertEqual(outcome.final_physical_turn_id, "physical-turn-2")
        self.assertEqual(outcome.final_response, "final physical result")
        self.assertEqual(outcome.turn_diff, "final physical aggregate diff")
        self.assertEqual(outcome.activity.commentary, ())

    async def test_goal_global_defaults_survive_rollover_and_refresh_on_manual_resume(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        first_settings = ProgressCardSettings(organization="time", commentary_limit=8)
        self.progress_card_defaults = first_settings
        binding = self.binding()
        started = await self.runtime.start_goal(
            binding=binding, cwd=self.cwd, objective="work across turns",
            owner_id="ou_user", origin=object(),
        )
        started.release_receipt_attempt()
        handle = control.handles[-1]
        async with asyncio.timeout(1):
            while handle.activity_sink is None:
                await asyncio.sleep(0)
        self.assertEqual(started.task_feedback.progress_card_settings, first_settings)
        binding = self.store.set_configuration(
            binding_id=binding.id, expected_settings_revision=binding.settings_revision,
            expected_feedback_revision=binding.feedback_revision, expected_context_revision=binding.context_revision,
            settings=binding.turn_settings, task_feedback=replace(binding.task_feedback, process_enabled=False),
            message_context_mode=binding.message_context_mode, context_anchor=None,
        )
        second_settings = ProgressCardSettings(operation_limit=16)
        self.progress_card_defaults = second_settings
        handle.rollover("next-physical-turn")
        handle.emit_activity(TurnActivityNotificationProjection(
            turn_id="next-physical-turn", turn_started=True,
        ))
        self.assertEqual(self.runtime.goal_activity(binding.id).progress_card_settings, first_settings)
        self.assertEqual(handle.progress_card_settings, first_settings)
        handle.finish(goal_status=GoalStatus.PAUSED)
        self.assertTrue(await self.runtime.wait_idle(timeout=2))

        resumed = await self.runtime.resume_goal(
            binding=self.store.get(binding.id), owner_id="ou_user", origin=object(),
        )
        self.assertEqual(resumed.task_feedback.progress_card_settings, second_settings.without_content())
        self.assertIsNone(self.store.get(binding.id).task_feedback.progress_card_settings)
        resumed.release_receipt_attempt()
        control.handles[-1].finish()
        self.assertTrue(await self.runtime.wait_idle(timeout=2))

    async def test_goal_cleanup_failure_keeps_slot_and_repeat_stop_retries(self) -> None:
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        binding = self.binding()
        submission = await self.runtime.start_goal(
            binding=binding,
            cwd=self.cwd,
            objective="pause me",
            owner_id="ou_user",
            origin=object(),
        )
        submission.release_receipt_attempt()
        self.cleanup.failures.append(RuntimeError("cleanup unavailable"))

        with self.assertRaises(TerminalCleanupFailed):
            await self.runtime.stop(binding.id)
        self.assertIsNotNone(self.runtime.active_goal(binding.id))

        result = await self.runtime.stop(binding.id)
        self.assertEqual(result, StopDisposition.GOAL_REQUESTED)
        await self.runtime.wait_idle()
        self.assertIsNone(self.runtime.active_goal(binding.id))
        self.assertEqual(self.cleanup.calls, ["native-1", "native-1"])

    async def test_external_active_goal_is_detected_and_never_reattached(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "materialize")
        await self.finish(self.codex.handles[0], first)
        control = FakeGoalControl(self.codex)
        control.persisted = goal_snapshot(GoalStatus.ACTIVE)
        self.runtime._goal_control = control

        with self.assertRaises(ExternalGoalActive):
            await self.submit(self.store.get(binding.id), "must not run")

        active = self.runtime.active_goal(binding.id)
        self.assertEqual(active.state, GoalOperationState.EXTERNAL_ACTIVE)
        self.assertEqual(
            await self.runtime.stop(binding.id),
            StopDisposition.EXTERNAL_GOAL,
        )
        self.assertEqual(len(self.codex.handles), 1)

    async def test_goal_ending_before_start_or_resume_confirmation(self) -> None:
        class EarlyTerminalControl(FakeGoalControl):
            async def get(self, thread_id):
                if self.handles and not self.handles[0].is_finished():
                    handle = self.handles[0]
                    handle.finish(goal_status=status, turn_status=turn_status)
                    if turn_status == "failed":
                        handle.record.error = TurnError(message="immediate failure")
                        handle.record.items = []
                        self.codex.read_statuses.extend(["systemError", "systemError"])
                return await super().get(thread_id)

        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        for operation in ("start", "resume"):
            for status, turn_status in ((GoalStatus.BLOCKED, "failed"), (GoalStatus.COMPLETE, "completed")):
                with self.subTest(operation=operation, status=status):
                    codex = FakeCodex()
                    control = EarlyTerminalControl(codex)
                    delivered = AsyncMock()
                    runtime = CodexRuntime(
                        codex=codex, bindings=self.store, terminal_cleanup=self.cleanup,
                        goal_control=control, on_completion=delivered, poll_interval_seconds=0,
                    )
                    self.addAsyncCleanup(runtime.cancel_tasks)
                    if operation == "start":
                        submission = await runtime.start_goal(
                            binding=binding, objective="ship safely", owner_id="ou_user", origin=object(),
                        )
                    else:
                        control.persisted = goal_snapshot(GoalStatus.PAUSED)
                        submission = await runtime.resume_goal(binding=binding, owner_id="ou_user", origin=object())
                    self.assertEqual(runtime.active_goal(binding.id).persisted.status, status)
                    submission.release_receipt_attempt()
                    self.assertTrue(await runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
                    delivered.assert_awaited_once()
                    outcome = delivered.await_args.args[0]
                    self.assertIsInstance(outcome, GoalOutcome)
                    self.assertIsNone(outcome.error)
                    self.assertEqual((outcome.goal.status, outcome.final_turn_status), (status, turn_status))
                    self.assertEqual(outcome.logical_turn_id, submission.logical_turn_id)
                    self.assertEqual(outcome.final_physical_turn_id, control.handles[0].record.id)
                    self.assertEqual(control.handles[0].wait_terminal_calls, 1)
                    self.assertEqual(control.clear_calls, ["native-1"] if status is GoalStatus.COMPLETE else [])
                    self.assertIsNone(runtime.active_goal(binding.id))
                    self.assertTrue(runtime._accepting)

    async def test_goal_confirmation_requires_matching_generation(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        for operation in ("start", "resume"):
            confirmations = [
                None,
                goal_snapshot(GoalStatus.BLOCKED, thread_id="other"),
                goal_snapshot(GoalStatus.BLOCKED, objective="other"),
            ]
            if operation == "resume":
                confirmations.append(goal_snapshot(GoalStatus.BLOCKED, created_at=2))
            for snapshot in confirmations:
                with self.subTest(operation=operation, snapshot=snapshot):
                    codex = FakeCodex()
                    control = FakeGoalControl(codex)
                    if operation == "resume":
                        control.persisted = goal_snapshot(GoalStatus.PAUSED)
                    control.get = AsyncMock(side_effect=[control.persisted, snapshot])
                    delivered = AsyncMock()
                    runtime = CodexRuntime(
                        codex=codex, bindings=self.store, terminal_cleanup=self.cleanup,
                        goal_control=control, on_completion=delivered, poll_interval_seconds=0,
                    )
                    self.addAsyncCleanup(runtime.cancel_tasks)
                    with self.assertRaises(GoalStateUnknown):
                        if operation == "start":
                            await runtime.start_goal(
                                binding=binding, objective="ship safely", owner_id="ou_user", origin=object(),
                            )
                        else:
                            await runtime.resume_goal(binding=binding, owner_id="ou_user", origin=object())
                    self.assertEqual(runtime.active_goal(binding.id).state, GoalOperationState.UNKNOWN)
                    self.assertFalse(runtime._accepting)
                    delivered.assert_not_awaited()

    async def test_goal_start_response_loss_retains_unknown_slot_and_closes_admission(
        self,
    ) -> None:
        control = FakeGoalControl(self.codex)
        control.start_errors.append(RuntimeError("lost response"))
        self.runtime._goal_control = control
        binding = self.binding()

        with self.assertRaises(GoalStateUnknown):
            await self.runtime.start_goal(
                binding=binding,
                cwd=self.cwd,
                objective="unknown",
                owner_id="ou_user",
                origin=object(),
            )

        self.assertEqual(
            self.runtime.active_goal(binding.id).state,
            GoalOperationState.UNKNOWN,
        )
        with self.assertRaises(RuntimeClosed):
            await self.submit(self.store.get(binding.id), "blocked globally")

    async def test_paused_goal_can_resume_and_clear_without_start_path(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "materialize")
        await self.finish(self.codex.handles[0], first)
        control = FakeGoalControl(self.codex)
        control.persisted = goal_snapshot(GoalStatus.PAUSED)
        self.runtime._goal_control = control

        resumed = await self.runtime.resume_goal(
            binding=self.store.get(binding.id),
            owner_id="ou_user",
            origin=object(),
        )
        resumed.release_receipt_attempt()
        self.assertEqual(control.resume_calls, ["native-1"])
        control.handles[0].finish()
        await self.runtime.wait_idle()

        control.persisted = goal_snapshot(GoalStatus.PAUSED)
        cleared = await self.runtime.clear_goal(self.store.get(binding.id))
        self.assertTrue(cleared)
        self.assertEqual(control.clear_calls, ["native-1", "native-1"])
        self.assertIsNone(control.persisted)

    async def test_occupied_thread_rejects_goal_controls_before_mutation(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control

        for operation in ("start", "resume", "clear"):
            with self.subTest(operation=operation):
                control.persisted = (
                    None if operation == "start" else goal_snapshot(GoalStatus.PAUSED)
                )
                persisted = control.persisted
                self.codex.resume_errors.append(InvalidRequestError(
                    -32600, "thread native-1 already has an active writer",
                ))
                with self.assertRaises(ThreadOccupied):
                    if operation == "start":
                        await self.runtime.start_goal(
                            binding=binding, cwd=self.cwd, objective="new goal",
                            owner_id="ou_user", origin=object(),
                        )
                    elif operation == "resume":
                        await self.runtime.resume_goal(
                            binding=binding, owner_id="ou_user", origin=object(),
                        )
                    else:
                        await self.runtime.clear_goal(binding)
                self.assertIs(control.persisted, persisted)
                self.assertIsNone(self.runtime.active_goal(binding.id))
                self.assertTrue(self.runtime._accepting)

        self.assertEqual(control.start_calls, [])
        self.assertEqual(control.resume_calls, [])
        self.assertEqual(control.clear_calls, [])
        self.assertEqual(self.codex.turn_inputs, [])
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(self.codex.resume_calls, [
            ("native-1", {"include_turns": False}),
        ] * 3)

    async def test_cancelled_goal_resume_keeps_route_owned_without_second_cleanup(
        self,
    ) -> None:
        binding = self.binding()
        first = await self.submit(binding, "materialize")
        await self.finish(self.codex.handles[0], first)

        class CancelledResumeControl(FakeGoalControl):
            async def resume(self, thread_id: str) -> FakeGoalHandle:
                self.resume_calls.append(thread_id)
                handle = FakeGoalHandle(self, "goal-turn-cancelled-resume")
                self.handles.append(handle)
                error = asyncio.CancelledError()
                error.goal_handle = handle
                raise error

        control = CancelledResumeControl(self.codex)
        control.persisted = goal_snapshot(GoalStatus.PAUSED)
        self.runtime._goal_control = control

        with self.assertRaises(asyncio.CancelledError):
            await self.runtime.resume_goal(
                binding=self.store.get(binding.id),
                owner_id="ou_user",
                origin=object(),
            )

        active = self.runtime.active_goal(binding.id)
        self.assertEqual(active.state, GoalOperationState.UNKNOWN)
        self.assertIs(self.runtime._goals[binding.id].handle, control.handles[0])
        with self.assertRaises(GoalStateUnknown):
            await self.runtime.stop(binding.id)
        self.assertEqual(control.handles[0].pause_calls, 0)
        self.assertEqual(self.cleanup.calls, [])
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            await self.runtime.interrupt_all()
        self.assertEqual(control.handles[0].pause_calls, 0)
        self.assertEqual(self.cleanup.calls, [])
        await self.runtime.cancel_tasks()
        self.assertTrue(control.handles[0].closed)

    async def test_goal_resume_cannot_recreate_slot_after_final_teardown(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "materialize")
        await self.finish(self.codex.handles[0], first)

        class GatedResumeControl(FakeGoalControl):
            def __init__(self, codex: FakeCodex) -> None:
                super().__init__(codex)
                self.entered = asyncio.Event()
                self.gate = asyncio.Event()

            async def resume(self, thread_id: str) -> FakeGoalHandle:
                self.resume_calls.append(thread_id)
                self.entered.set()
                await self.gate.wait()
                assert self.persisted is not None
                self.persisted = goal_snapshot(
                    GoalStatus.ACTIVE,
                    objective=self.persisted.objective,
                )
                handle = FakeGoalHandle(self, "goal-turn-after-teardown")
                self.handles.append(handle)
                return handle

        control = GatedResumeControl(self.codex)
        control.persisted = goal_snapshot(GoalStatus.PAUSED)
        self.runtime._goal_control = control
        resume = asyncio.create_task(
            self.runtime.resume_goal(
                binding=self.store.get(binding.id),
                owner_id="ou_user",
                origin=object(),
            )
        )
        await control.entered.wait()

        await self.runtime.cancel_tasks()
        control.gate.set()
        with self.assertRaisesRegex(GoalStateUnknown, "恢复期间"):
            await resume

        self.assertIsNone(self.runtime.active_goal(binding.id))
        self.assertEqual(self.runtime._tasks, set())
        with self.assertRaises(RuntimeClosed):
            await self.submit(self.store.get(binding.id), "must remain closed")

    async def test_model_settings_without_levels_send_explicit_default_to_turn(self):
        native_default = self.install_model_catalog(effort_id="none")
        self.codex.model_response.data[0].supported_reasoning_efforts = []
        binding = self.store.create_channel_binding(
            scope=self.scope, project_alias="test", creator_id="ou_user",
            turn_settings=BindingTurnSettings("catalog-model", DEFAULT_EFFORT_ID, "default"),
        )
        submission = await self.submit(binding, "no selectable effort")
        self.assertIs(self.codex.turn_calls[-1][2]["effort"], native_default)
        await self.finish(self.codex.handles[-1], submission)

    async def test_binding_settings_apply_to_every_new_turn(
        self,
    ) -> None:
        effort_wire = self.install_model_catalog()
        settings = BindingTurnSettings(
            "catalog-model",
            "dynamic-effort",
            "priority-v2",
        )
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_user",
            turn_settings=settings,
        )
        self.assertIsNone(binding.native_thread_id)
        self.assertEqual(self.codex.start_kwargs, [])

        submission = await self.submit(binding, "configured first prompt")

        self.assertEqual(self.codex.model_calls, 1)
        self.assertEqual(
            self.codex.start_kwargs,
            [{"cwd": str(self.cwd), "model": "wire-model"}],
        )
        self.assertEqual(
            self.codex.turn_calls,
            [
                (
                    "native-1",
                    "configured first prompt",
                    {
                        "model": "wire-model",
                        "effort": effort_wire,
                        "service_tier": "priority-v2",
                    },
                )
            ],
        )
        persisted = self.store.get(binding.id)
        self.assertEqual(persisted.turn_settings, settings)
        self.assertEqual(persisted.settings_revision, 1)
        await self.finish(self.codex.handles[0], submission)

        followup = await self.submit(persisted, "ordinary followup")

        self.assertEqual(self.codex.model_calls, 2)
        self.assertEqual(self.codex.resume_calls, [("native-1", {"include_turns": False})])
        self.assertEqual(
            self.codex.turn_calls[-1],
            (
                "native-1",
                "ordinary followup",
                {
                    "model": "wire-model",
                    "effort": effort_wire,
                    "service_tier": "priority-v2",
                },
            ),
        )
        await self.finish(self.codex.handles[1], followup)

    async def test_config_saves_persistent_settings_for_resumed_turns(self) -> None:
        effort_wire = self.install_model_catalog(service_tier_id="priority-v2")
        binding = self.binding()
        first = await self.submit(binding, "first")
        await self.finish(self.codex.handles[0], first)
        settings = BindingTurnSettings(
            "catalog-model",
            "dynamic-effort",
            "default",
        )

        configured = await self.runtime.configure_context_exact(
            binding_id=binding.id,
            expected_settings_revision=1,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=settings,
            task_feedback=binding.task_feedback,
            message_context_mode=binding.message_context_mode,
            context_anchor=None,
        )

        self.assertEqual(configured.turn_settings, settings)
        self.assertEqual(configured.settings_revision, 2)
        second = await self.submit(configured, "configured next prompt")
        self.assertEqual(self.codex.resume_calls, [("native-1", {"include_turns": False})])
        self.assertEqual(
            self.codex.turn_calls[-1],
            (
                "native-1",
                "configured next prompt",
                {
                    "model": "wire-model",
                    "effort": effort_wire,
                    "service_tier": "default",
                },
            ),
        )
        self.assertEqual(self.store.get(binding.id).turn_settings, settings)
        self.assertEqual(self.store.get(binding.id).settings_revision, 2)
        await self.finish(self.codex.handles[1], second)

        third = await self.submit(self.store.get(binding.id), "configured again")
        self.assertEqual(self.codex.model_calls, 2)
        self.assertEqual(
            self.codex.turn_calls[-1],
            (
                "native-1",
                "configured again",
                {
                    "model": "wire-model",
                    "effort": effort_wire,
                    "service_tier": "default",
                },
            ),
        )
        await self.finish(self.codex.handles[2], third)

    async def test_config_rejects_running_turn_without_steering(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")

        with self.assertRaisesRegex(ThreadRunningConfiguration, "不能修改"):
            await self.runtime.configure_context_exact(
                binding_id=binding.id,
                expected_settings_revision=1,
                expected_context_revision=binding.context_revision,
                expected_feedback_revision=binding.feedback_revision,
                settings=BindingTurnSettings('catalog-model', 'dynamic-effort', 'priority-v2'),
                task_feedback=binding.task_feedback,
                message_context_mode=binding.message_context_mode,
                context_anchor=None,
            )

        self.assertEqual(self.codex.handles[0].steers, [])
        self.assertIsNone(self.store.get(binding.id).turn_settings)
        await self.finish(self.codex.handles[0], first)

    async def test_steer_never_resolves_or_applies_binding_settings(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")
        settings = BindingTurnSettings(
            "catalog-model",
            "dynamic-effort",
            "priority-v2",
        )
        # Simulate a stale/external persistence race that the Runtime's config
        # gate normally prevents while a Turn is active.
        persisted = self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=1,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=settings,
            task_feedback=binding.task_feedback,
            message_context_mode=binding.message_context_mode,
            context_anchor=None,
        )

        steered = await self.submit(persisted, "steer only")

        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(self.codex.handles[0].steers, ["steer only"])
        self.assertEqual(self.codex.model_calls, 0)
        self.assertEqual(
            self.store.get(binding.id).turn_settings,
            settings,
        )
        await self.finish(self.codex.handles[0], first)

    async def test_invalid_configured_catalog_preserves_intent_without_starting(self) -> None:
        settings = BindingTurnSettings(
            "removed-model",
            "dynamic-effort",
            "priority-v2",
        )
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_user",
            turn_settings=settings,
        )

        with self.assertRaises(ModelCatalogError):
            await self.submit(binding)

        self.assertEqual(self.codex.start_kwargs, [])
        self.assertEqual(
            self.store.get(binding.id).turn_settings,
            settings,
        )

    async def test_turn_start_unknown_preserves_settings_and_closes_admission(
        self,
    ) -> None:
        self.install_model_catalog()
        settings = BindingTurnSettings(
            "catalog-model",
            "dynamic-effort",
            "priority-v2",
        )
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_user",
            turn_settings=settings,
        )
        self.codex.turn_errors_after_start.append(RuntimeError("lost response"))

        with self.assertRaises(TurnStartFailed):
            await self.submit(binding)

        self.assertEqual(
            self.store.get(binding.id).turn_settings,
            settings,
        )
        with self.assertRaises(RuntimeClosed):
            await self.submit(self.store.get(binding.id), "must stay closed")

    async def test_successful_configured_start_does_not_mutate_settings(self) -> None:
        self.install_model_catalog()
        settings = BindingTurnSettings(
            "catalog-model",
            "dynamic-effort",
            "priority-v2",
        )
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_user",
            turn_settings=settings,
        )

        with patch.object(
            self.store,
            "set_configuration",
            wraps=self.store.set_configuration,
        ) as set_settings:
            submission = await self.submit(binding)

        self.assertIsNotNone(self.runtime.active_turn(binding.id))
        set_settings.assert_not_called()
        self.assertEqual(
            self.store.get(binding.id).turn_settings,
            settings,
        )
        await self.finish(self.codex.handles[0], submission)

    async def test_config_change_invalidates_captured_submission(self) -> None:
        self.install_model_catalog()
        binding = self.binding()
        admission = await self.runtime.capture_submission_admission(binding.id)

        configured = await self.runtime.configure_context_exact(
            binding_id=binding.id,
            expected_settings_revision=1,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=BindingTurnSettings('catalog-model', 'dynamic-effort', 'priority-v2'),
            task_feedback=binding.task_feedback,
            message_context_mode=binding.message_context_mode,
            context_anchor=None,
        )

        with self.assertRaises(SteerRace):
            await self.submit(configured, admission=admission)
        self.assertEqual(self.codex.start_kwargs, [])
        self.assertIsNotNone(
            self.store.get(binding.id).turn_settings
        )

    async def test_model_settings_are_resolved_from_each_live_catalog_read(self) -> None:
        effort_wire = self.install_model_catalog()

        settings = await self.runtime.resolve_model_settings(
            model_id="catalog-model",
            effort_id="dynamic-effort",
            service_tier_id="priority-v2",
        )

        self.assertEqual(self.codex.model_calls, 1)
        self.assertFalse(self.codex.last_include_hidden)
        self.assertEqual(settings.model, "wire-model")
        self.assertIs(settings.effort, effort_wire)
        self.assertEqual(settings.service_tier_name, "Fast v2")

    async def test_compact_reserves_binding_until_exact_native_turn_completes(
        self,
    ) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[0], first)
        origin = object()

        compact = await self.runtime.compact(
            binding=self.store.get(binding.id),
            owner_id="ou_user",
            origin=origin,
        )

        self.assertEqual(compact.thread_id, "native-1")
        self.assertEqual(self.codex.resume_calls, [("native-1", {"include_turns": False})])
        self.assertEqual(self.codex.compact_calls, ["native-1"])
        self.assertTrue(self.runtime.is_compacting(binding.id))
        before = self.store.get(binding.id)
        with self.assertRaises(ThreadCompacting):
            await self._configure_feedback(before)
        self.assertEqual(self.store.get(binding.id), before)
        with self.assertRaisesRegex(ThreadCompacting, "正在压缩"):
            await self.submit(binding, "must not race compact")
        self.assertEqual(
            await self.runtime.stop(binding.id),
            StopDisposition.COMPACTING,
        )

        self.codex.finish_compaction()
        await asyncio.sleep(0)
        self.assertFalse(self.runtime.is_compacting(binding.id))
        self.assertEqual(len(self.outcomes), 1)
        compact.release_receipt_attempt()
        await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, CompactionOutcome)
        assert isinstance(outcome, CompactionOutcome)
        self.assertIs(outcome.origin, origin)
        self.assertEqual(outcome.compact_turn_id, "compact-1")
        self.assertEqual(outcome.status, "completed")
        self.assertIsNone(outcome.error)

    async def test_compaction_interruption_recheck_keeps_candidate_and_requires_idle(self) -> None:
        def view(turn_id="compact-turn", status="interrupted", thread_status="idle"):
            return SimpleNamespace(
                id="compact-thread", status=SimpleNamespace(root=SimpleNamespace(type=thread_status)),
                turns=[] if turn_id is None else [SimpleNamespace(
                    id=turn_id, status=FakeStatus(status),
                    items=[SimpleNamespace(type="contextCompaction")],
                )],
            )

        for confirmation in ("interrupted", "inProgress", "completed", "failed", "active", "notLoaded", "missing", "other-turn"):
            with self.subTest(confirmation=confirmation):
                active = SimpleNamespace(
                    thread=SimpleNamespace(id="compact-thread"), before_turn_ids=set(),
                    compact_turn_id=None, terminal_observed=False, status=None,
                )
                second = view(status=confirmation)
                if confirmation in {"active", "notLoaded"}:
                    second = view(thread_status=confirmation)
                elif confirmation in {"missing", "other-turn"}:
                    second = view(None if confirmation == "missing" else "different-turn")
                views = iter([view(), view(), second, view(status="completed"), view(status="completed")])
                reads = 0

                async def read(_active, **_kwargs):
                    nonlocal reads
                    reads += 1
                    self.assertFalse(active.terminal_observed)
                    return next(views), 0

                with (
                    patch.object(self.runtime, "_read_compaction_thread", side_effect=read),
                    patch("netizen_cli.runtime.limits.INTERRUPTION_CONFIRMATION_SECONDS", 2),
                    patch("asyncio.sleep", new_callable=AsyncMock) as sleep_mock,
                ):
                    if confirmation in {"missing", "other-turn"}:
                        with self.assertRaisesRegex(RuntimeError, "lost the exact Turn"):
                            await self.runtime._read_compaction_terminal(active)
                        self.assertFalse(active.terminal_observed)
                    elif confirmation in {"failed", "interrupted"}:
                        with self.assertRaises(CompactionFailed):
                            await self.runtime._read_compaction_terminal(active)
                        self.assertTrue(active.terminal_observed)
                        self.assertEqual(active.status, confirmation)
                    else:
                        await self.runtime._read_compaction_terminal(active)
                        self.assertTrue(active.terminal_observed)
                        self.assertEqual(active.status, "completed")
                    self.assertEqual(sum(call.args == (2,) for call in sleep_mock.await_args_list), 1)
                self.assertEqual(active.compact_turn_id, "compact-turn")
                self.assertEqual(reads, 5 if confirmation in {"active", "notLoaded", "inProgress"} else 3)

    async def test_compact_requires_materialized_idle_binding(self) -> None:
        lazy = self.binding()
        with self.assertRaisesRegex(ThreadNotMaterialized, "尚未在 Codex 中创建"):
            await self.runtime.compact(
                binding=lazy,
                owner_id="ou_user",
                origin=object(),
            )
        self.assertEqual(self.codex.start_kwargs, [])
        self.assertEqual(self.codex.compact_calls, [])

        first = await self.submit(lazy, "running")
        with self.assertRaisesRegex(ThreadRunningConfiguration, "不能压缩"):
            await self.runtime.compact(
                binding=self.store.get(lazy.id),
                owner_id="ou_user",
                origin=object(),
            )
        self.assertEqual(self.codex.compact_calls, [])
        await self.finish(self.codex.handles[0], first)

    async def test_compact_baseline_exhaustion_preserves_lifecycle_access(self) -> None:
        for mode in ("internal", "not-loaded"):
            with self.subTest(mode=mode):
                binding = self.binding()
                first = await self.submit(binding, "before compact")
                await self.finish(self.codex.handles[-1], first)
                reads_before = len(self.codex.read_calls)
                if mode == "internal":
                    self.codex.read_errors.extend([
                        InternalRpcError(-32603, "metadata unavailable")
                        for _ in range(4)
                    ])
                else:
                    self.codex.read_statuses.extend(["notLoaded"] * 4)
                unexpected = None
                try:
                    with self.assertRaisesRegex(ThreadCompactStartFailed, "未开始压缩"):
                        unexpected = await asyncio.wait_for(self.runtime.compact(
                            binding=self.store.get(binding.id),
                            owner_id="ou_user", origin=object(),
                        ), timeout=EXPECTED_PROGRESS_TIMEOUT)
                finally:
                    # If this regresses, drain the unexpected mutation before
                    # the next case rather than hanging the test itself.
                    if unexpected is not None:
                        unexpected.release_receipt_attempt()
                        self.codex.finish_compaction()
                        await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT)
                self.assertEqual(len(self.codex.read_calls) - reads_before, 3)
                self.assertEqual(self.codex.compact_calls, [])
                self.assertFalse(self.runtime.is_compacting(binding.id))
                self.assertFalse(self.runtime._lock(binding.id).locked())
                await self.runtime.capture_submission_admission(binding.id)
                self.codex.read_errors.clear()
                self.codex.read_statuses.clear()
                await self.runtime.delete_exact(
                    binding.id, expected_native_thread_id=first.thread_id
                )
                self.assertEqual(self.delete_control.calls[-1], first.thread_id)

    async def test_hung_compact_baseline_times_out_and_unblocks_waiting_delete(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[-1], first)
        reads_before = len(self.codex.read_calls)
        self.codex.read_gate = asyncio.Event()
        with patch("netizen_cli.runtime.limits.COMPACTION_BASELINE_TIMEOUT_SECONDS", 0.02):
            compact = asyncio.create_task(self.runtime.compact(
                binding=self.store.get(binding.id), owner_id="ou_user", origin=object()
            ))
            deletion = None
            try:
                async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
                    while len(self.codex.read_calls) == reads_before:
                        await asyncio.sleep(0)
                    deletion = asyncio.create_task(self.runtime.delete_exact(
                        binding.id, expected_native_thread_id=first.thread_id
                    ))
                    with self.assertRaisesRegex(ThreadCompactStartFailed, "未开始压缩"):
                        await compact
                    await deletion
                self.assertEqual(self.codex.compact_calls, [])
                self.assertEqual(self.delete_control.calls, [first.thread_id])
                self.assertFalse(self.runtime._lock(binding.id).locked())
                self.assertTrue(self.runtime._accepting)
            finally:
                tasks = [task for task in (compact, deletion) if task is not None]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                self.codex.read_gate = None

    async def test_compact_baseline_can_recover_within_its_read_budget(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[-1], first)
        reads_before = len(self.codex.read_calls)
        self.codex.read_errors.append(InternalRpcError(-32603, "metadata unavailable"))
        self.codex.read_statuses.append("notLoaded")
        compact = await self.runtime.compact(
            binding=self.store.get(binding.id), owner_id="ou_user", origin=object()
        )
        self.assertEqual(len(self.codex.read_calls) - reads_before, 3)
        self.assertEqual(self.codex.compact_calls, [first.thread_id])
        compact.release_receipt_attempt()
        self.codex.finish_compaction()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

    async def test_failed_compaction_without_items_is_a_known_local_failure(self) -> None:
        binding = self.binding()
        first = await self.submit(binding)
        await self.finish(self.codex.handles[-1], first)
        self.codex.compact_item_visible = False
        compact = await self.runtime.compact(
            binding=self.store.get(binding.id), owner_id="ou_user", origin=object(),
        )
        compact.release_receipt_attempt()
        self.codex.read_statuses.extend(["systemError", "systemError"])
        self.codex.finish_compaction(status="failed", message="provider refused compression")
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        outcome = self.outcomes[-1]
        self.assertEqual((outcome.status, outcome.compact_turn_id), ("failed", "compact-1"))
        self.assertIsInstance(outcome.error, CompactionFailed)
        self.assertIn("provider refused compression", str(outcome.error))
        self.assertFalse(self.runtime.is_compacting(binding.id))
        following = await self.submit(self.store.get(binding.id), "after failure")
        await self.finish(self.codex.handles[-1], following)

    async def test_compact_after_failed_turn_waits_for_new_history_after_ack(self) -> None:
        binding = self.binding()
        first = await self.submit(binding)
        self.codex.handles[-1].fail("previous failure")
        first.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.codex.read_statuses.extend(["systemError"] * 3)
        compact = await self.runtime.compact(
            binding=self.store.get(binding.id), owner_id="ou_user", origin=object(),
        )
        pending = self.codex.compact_records.pop()
        compact.release_receipt_attempt()
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while self.codex.read_statuses:
                await asyncio.sleep(0)
        self.assertTrue(self.runtime.is_compacting(binding.id))
        self.assertEqual(len(self.outcomes), 1)
        self.codex.compact_records.append(pending)
        self.codex.finish_compaction()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertEqual(self.outcomes[-1].status, "completed")
        self.assertEqual(self.outcomes[-1].compact_turn_id, pending[1].id)

    async def test_unrelated_failed_turn_is_not_a_compaction_failure(self) -> None:
        binding = self.binding()
        first = await self.submit(binding)
        await self.finish(self.codex.handles[-1], first)
        self.codex.compact_item_visible = False
        compact = await self.runtime.compact(
            binding=self.store.get(binding.id), owner_id="ou_user", origin=object(),
        )
        self.codex.finish_compaction(status="failed", message="another writer")
        self.codex.compact_records[-1][1].items.append(SimpleNamespace(type="userMessage"))
        compact.release_receipt_attempt()
        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertIsInstance(self.outcomes[-1].error, CompactionStateUnknown)
        self.assertIsNone(self.outcomes[-1].compact_turn_id)
        self.assertTrue(self.runtime.is_compacting(binding.id))
        with self.assertRaises(RuntimeClosed):
            await self.submit(self.store.get(binding.id))

    async def test_compact_terminal_failure_releases_binding(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[0], first)

        compact = await self.runtime.compact(
            binding=self.store.get(binding.id),
            owner_id="ou_user",
            origin=object(),
        )
        compact.release_receipt_attempt()
        self.codex.finish_compaction(status="failed", message="cannot compact")
        await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, CompactionOutcome)
        assert isinstance(outcome, CompactionOutcome)
        self.assertIsInstance(outcome.error, CompactionFailed)
        self.assertIn("cannot compact", str(outcome.error))
        self.assertFalse(self.runtime.is_compacting(binding.id))

        next_turn = await self.submit(self.store.get(binding.id), "after failure")
        await self.finish(self.codex.handles[-1], next_turn)

    async def test_interrupted_compaction_retains_safe_reason_and_releases_binding(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[-1], first)
        for message in (None, "stopped after repeated denials", "API_KEY=private-credential"):
            with self.subTest(message=message):
                compact = await self.runtime.compact(
                    binding=self.store.get(binding.id), owner_id="ou_user", origin=object(),
                )
                compact.release_receipt_attempt()
                self.codex.finish_compaction(status="interrupted")
                if message is not None:
                    self.codex.compact_records[-1][1].error = TurnError.model_validate({
                        "message": message,
                        "codexErrorInfo": "tooManyDenials",
                        "additionalDetails": "private raw response",
                    })
                self.assertTrue(await self.runtime.wait_idle(timeout=1))

                outcome = self.outcomes[-1]
                self.assertEqual(outcome.status, "interrupted")
                self.assertIsInstance(outcome.error, CompactionFailed)
                detail = str(outcome.error)
                self.assertIn("压缩被中断", detail)
                if message is None:
                    self.assertEqual(detail, "Codex 上下文压缩被中断。")
                else:
                    self.assertIn("tooManyDenials", detail)
                    if message.startswith("API_KEY"):
                        self.assertIn("敏感内容已隐藏", detail)
                    else:
                        self.assertIn(message, detail)
                self.assertNotIn("private", detail)
                self.assertFalse(self.runtime.is_compacting(binding.id))
                next_turn = await self.submit(self.store.get(binding.id), "after interrupt")
                self.assertEqual(next_turn.thread_id, first.thread_id)
                await self.finish(self.codex.handles[-1], next_turn)

    async def test_idle_without_new_context_item_is_not_compaction_completion(
        self,
    ) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[0], first)
        self.codex.compact_item_visible = False
        self.codex.complete_compact_immediately = True

        compact = await self.runtime.compact(
            binding=self.store.get(binding.id),
            owner_id="ou_user",
            origin=object(),
        )
        compact.release_receipt_attempt()
        await asyncio.sleep(0)

        self.assertTrue(self.runtime.is_compacting(binding.id))
        self.assertEqual(len(self.outcomes), 1)
        record = self.codex.compact_records[-1][1]
        record.items.append(
            SimpleNamespace(root=SimpleNamespace(type="contextCompaction"))
        )
        await self.runtime.wait_idle()
        self.assertFalse(self.runtime.is_compacting(binding.id))
        self.assertIsInstance(self.outcomes[-1], CompactionOutcome)

    async def test_compaction_invalidates_prepared_prompt_admission(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[0], first)
        admission = await self.runtime.capture_submission_admission(binding.id)

        compact = await self.runtime.compact(
            binding=self.store.get(binding.id),
            owner_id="ou_user",
            origin=object(),
        )
        compact.release_receipt_attempt()
        self.codex.finish_compaction()
        await self.runtime.wait_idle()

        with self.assertRaisesRegex(SteerRace, "状态已变化"):
            await self.submit(
                self.store.get(binding.id),
                "prepared before compact",
                admission=admission,
            )

    async def test_unknown_compact_start_fails_global_admission_closed(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[0], first)
        self.codex.compact_errors_after_start.append(RuntimeError("lost response"))

        with self.assertRaisesRegex(ThreadCompactStartFailed, "结果未确认"):
            await self.runtime.compact(
                binding=self.store.get(binding.id),
                owner_id="ou_user",
                origin=object(),
            )

        self.assertTrue(self.runtime.is_compacting(binding.id))
        with self.assertRaises(RuntimeClosed):
            await self.submit(self.store.get(binding.id), "must fail closed")
        await self.runtime.cancel_tasks()

    async def test_occupied_thread_rejects_compaction_before_reserving_or_mutating(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        self.codex.resume_errors.append(InvalidRequestError(
            -32600, "thread native-1 already has an active writer",
        ))

        with self.assertRaises(ThreadOccupied):
            await self.runtime.compact(
                binding=self.store.get(binding.id),
                owner_id="ou_user", origin=object(),
            )

        self.assertEqual(self.codex.compact_calls, [])
        self.assertEqual(self.codex.read_calls, [])
        self.assertEqual(self.cleanup.calls, [])
        self.assertFalse(self.runtime.is_compacting(binding.id))
        self.assertTrue(self.runtime._accepting)

    async def test_unknown_compact_terminal_retains_binding_and_closes_admission(
        self,
    ) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[0], first)

        compact = await self.runtime.compact(
            binding=self.store.get(binding.id),
            owner_id="ou_user",
            origin=object(),
        )
        compact.release_receipt_attempt()
        self.codex.read_errors.append(ValueError("unclassified read failure"))
        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, CompactionOutcome)
        assert isinstance(outcome, CompactionOutcome)
        self.assertIsInstance(outcome.error, CompactionStateUnknown)
        self.assertTrue(self.runtime.is_compacting(binding.id))
        with self.assertRaises(RuntimeClosed):
            await self.submit(self.store.get(binding.id), "must fail closed")
        await self.runtime.cancel_tasks()

    async def test_multiple_new_compaction_turns_are_ambiguous_and_fail_closed(
        self,
    ) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[0], first)

        compact = await self.runtime.compact(
            binding=self.store.get(binding.id),
            owner_id="ou_user",
            origin=object(),
        )
        compact.release_receipt_attempt()
        self.codex.finish_compaction(status="failed", message="own failed")
        external = SimpleNamespace(
            id="external-compact",
            status=FakeStatus("completed"),
            error=None,
            items=[
                SimpleNamespace(root=SimpleNamespace(type="contextCompaction"))
            ],
        )
        self.codex.compact_records.append(("native-1", external))

        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, CompactionOutcome)
        assert isinstance(outcome, CompactionOutcome)
        self.assertIsInstance(outcome.error, CompactionStateUnknown)
        self.assertIsNone(outcome.compact_turn_id)
        self.assertTrue(self.runtime.is_compacting(binding.id))
        with self.assertRaises(RuntimeClosed):
            await self.submit(self.store.get(binding.id), "must fail closed")
        await self.runtime.cancel_tasks()

    async def test_missing_compaction_terminal_times_out_fail_closed(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "before compact")
        await self.finish(self.codex.handles[0], first)
        self.codex.compact_item_visible = False
        self.codex.complete_compact_immediately = True

        compact = await self.runtime.compact(
            binding=self.store.get(binding.id),
            owner_id="ou_user",
            origin=object(),
        )
        compact.release_receipt_attempt()
        with (
            patch.object(self.runtime, "_compaction_timeout_seconds", 0.001),
            self.assertLogs("netizen_cli.codex_runtime", level="ERROR"),
        ):
            await self.runtime.wait_idle()

        outcome = self.outcomes[-1]
        self.assertIsInstance(outcome, CompactionOutcome)
        assert isinstance(outcome, CompactionOutcome)
        self.assertIsInstance(outcome.error, CompactionStateUnknown)
        self.assertTrue(self.runtime.is_compacting(binding.id))
        await self.runtime.cancel_tasks()

    async def test_binding_write_failure_prevents_first_native_turn(self) -> None:
        binding = self.binding()

        with patch.object(
            self.store,
            "assign_native_thread_id",
            side_effect=RuntimeError("database unavailable"),
        ):
            with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                await self.submit(binding)

        self.assertEqual(self.codex.turn_inputs, [])
        self.assertEqual(self.codex.handles, [])
        self.assertEqual(self.cleanup.calls, [])
        self.assertIsNone(self.runtime.active_turn(binding.id))
        self.assertIsNone(self.store.get(binding.id).native_thread_id)
        with self.assertRaisesRegex(RuntimeError, "服务正在停止"):
            await self.submit(binding, "must restart")

    async def test_binding_conflict_never_cleans_another_binding_thread(self) -> None:
        owner = self.binding()
        self.store.assign_native_thread_id(owner.id, "native-1")
        failed = self.binding()

        with self.assertRaises(BindingConflict):
            await self.submit(failed)

        self.assertEqual(self.codex.turn_inputs, [])
        self.assertEqual(self.codex.handles, [])
        self.assertEqual(self.cleanup.calls, [])
        self.assertIsNone(self.store.get(failed.id).native_thread_id)
        self.assertEqual(
            self.store.get(owner.id).native_thread_id,
            "native-1",
        )

    async def test_mismatched_turn_thread_id_fails_closed_without_cleanup(self) -> None:
        binding = self.binding()
        self.codex.handle_thread_id_override = "native-other"

        with self.assertRaisesRegex(RuntimeError, "different Thread ID"):
            await self.submit(binding)

        self.assertEqual(self.codex.handles[0].interrupt_count, 0)
        self.assertEqual(self.cleanup.calls, [])
        self.assertIsNone(self.runtime.active_turn(binding.id))
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")

    async def test_turn_start_response_loss_closes_admission_without_retry(
        self,
    ) -> None:
        binding = self.binding()
        self.codex.turn_errors_after_start.append(RuntimeError("response lost"))

        with self.assertRaisesRegex(TurnStartFailed, "启动结果未确认"):
            await self.submit(binding, "first")

        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-1")
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(self.codex.handles[0].record.status.value, "inProgress")
        self.assertIsNone(self.runtime.active_turn(binding.id))

        with self.assertRaisesRegex(RuntimeError, "服务正在停止"):
            await self.submit(self.store.get(binding.id), "must not start again")
        self.assertEqual(len(self.codex.handles), 1)

    async def test_cancelled_steer_closes_admission_because_rpc_may_continue(
        self,
    ) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")
        handle = self.codex.handles[0]
        handle.steer_gate = asyncio.Event()

        steering = asyncio.create_task(self.submit(binding, "steer"))
        await handle.steer_started.wait()
        steering.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await steering
        self.input_received.assert_called_once_with(first.thread_id, first.turn_id, first.turn_id)

        with self.assertRaisesRegex(RuntimeClosed, "服务正在停止"):
            await self.submit(binding, "must not submit after unknown steer")
        self.assertEqual(handle.steers, ["steer"])

        await self.finish(handle, first)

    async def test_ordinary_steer_error_preserves_turn_and_context_boundary(self) -> None:
        binding = self.catch_up_binding()
        initial_admission = await self.runtime.capture_submission_admission(binding.id)
        first = await self.submit(
            binding, "first", initial_admission,
            ContextCursorCommit(initial_admission.context_revision, MessageContextAnchor("om-first", 1_500)),
        )
        binding = self.store.get(binding.id)
        admission = await self.runtime.capture_submission_admission(binding.id)
        handle = self.codex.handles[-1]
        failure = TransportClosedError("steer response lost")
        with patch.object(handle, "steer", side_effect=failure) as steer:
            with self.assertRaises(TransportClosedError) as caught:
                await self.submit(
                    binding, "adjust", admission,
                    ContextCursorCommit(admission.context_revision, MessageContextAnchor("om-later", 2_000)),
                )
            self.assertIs(caught.exception, failure)
            steer.assert_awaited_once_with("adjust")
        self.assertEqual(self.store.get(binding.id).context_anchor, binding.context_anchor)
        self.input_received.assert_called_once_with(first.thread_id, first.turn_id, first.turn_id)
        self.assertEqual(self.runtime._active[binding.id].steer_count, 0)
        self.assertEqual(self.runtime.active_turn(binding.id).turn_id, first.turn_id)
        self.assertTrue(self.runtime._accepting)
        await self.finish(handle, first)

    async def test_thread_start_response_loss_closes_admission_without_retry(
        self,
    ) -> None:
        binding = self.binding()
        self.codex.start_errors.append(RuntimeError("response lost"))

        with self.assertRaisesRegex(TurnStartFailed, "启动或恢复结果未确认"):
            await self.submit(binding, "first")

        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd)}])
        self.assertIsNone(self.store.get(binding.id).native_thread_id)
        self.assertEqual(self.codex.handles, [])
        with self.assertRaisesRegex(RuntimeError, "服务正在停止"):
            await self.submit(binding, "must not retry")
        self.assertEqual(len(self.codex.start_kwargs), 1)

    async def test_thread_resume_response_loss_closes_admission_without_retry(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-existing")
        self.codex.resume_errors.append(RuntimeError("response lost"))

        with self.assertRaisesRegex(TurnStartFailed, "启动或恢复结果未确认"):
            await self.submit(binding, "next")

        self.assertEqual(self.codex.resume_calls, [("native-existing", {"include_turns": False})])
        self.assertEqual(self.codex.handles, [])
        with self.assertRaisesRegex(RuntimeError, "服务正在停止"):
            await self.submit(binding, "must not retry")
        self.assertEqual(len(self.codex.resume_calls), 1)

    async def test_provider_resume_rejection_is_local_with_or_without_skills(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-existing")
        self.runtime._skill_selection = CodexSkillSelection(FakeSkillCatalog(fake_skills()))
        for skill_names in ((), ("code-review",)):
            with self.subTest(skill_names=skill_names):
                self.codex.resume_errors.append(provider_error())
                with self.assertRaisesRegex(ModelProviderRejected, "provider-a.*provider-b"):
                    await self.runtime.submit(
                        binding=binding, cwd=self.cwd, input="blocked", owner_id="ou_user",
                        origin=object(), skill_names=skill_names,
                    )
                self.assertEqual(self.store.get(binding.id).native_thread_id, "native-existing")
                self.assertIsNone(self.runtime.thread_subscription_snapshot(binding.id))
                self.assertNotIn(binding.id, self.runtime._active)
                self.assertTrue(self.runtime._accepting)
        self.assertEqual(self.codex.turn_inputs, [])
        self.assertEqual(len(self.codex.resume_calls), 2)

    async def test_native_start_rejection_releases_subscription_without_committing_context(self) -> None:
        self.runtime._thread_subscription_control = FakeThreadSubscriptionControl()
        self.runtime._background_terminal_inspector = FakeBackgroundTerminalInspector()
        self.runtime._ordinary_thread_idle_seconds = 600
        binding = self.catch_up_binding()
        seed_admission = await self.runtime.capture_submission_admission(binding.id)
        seed = await self.submit(binding, "seed", admission=seed_admission,
            context_commit=ContextCursorCommit(seed_admission.context_revision,
                MessageContextAnchor("seed", 2000)))
        await self.finish(self.codex.handles[-1], seed)
        # Materialized cwd adoption precedes input admission; capture the
        # already adopted Binding so this check isolates rejected input effects.
        with patch("netizen_cli.runtime.codex.state.AsyncThread",
                   side_effect=lambda codex, thread_id: FakeThread(thread_id, codex)):
            await self.runtime.native_thread_cwd(binding.id)
        before = self.store.get(binding.id)
        for (error, expected), external in itertools.product(input_rejections(), (False, True)):
            with self.subTest(external=external, rejection=expected):
                admission = await self.runtime.capture_submission_admission(binding.id)
                with patch.object(FakeThread, "turn", side_effect=error) as turn:
                    with self.assertRaises(expected):
                        if external:
                            await self.runtime.submit_external(
                                binding=before, message=ExternalMessage(tool_name="send_message_to_thread", content="blocked"),
                                owner_id="ou_user", origin=object(),
                            )
                        else:
                            await self.submit(before, "blocked", admission=admission,
                                context_commit=ContextCursorCommit(admission.context_revision,
                                    MessageContextAnchor("unaccepted", 3000)))
                turn.assert_awaited_once()
                self.assertEqual(self.store.get(binding.id), before)
                self.assertNotIn(binding.id, self.runtime._active)
                record = self.runtime._subscriptions[binding.id]
                self.assertEqual(record.state, ThreadSubscriptionState.RELEASE_PENDING)
                self.assertIsNotNone(record.release_deadline)
                self.assertTrue(self.runtime._accepting)
        other = self.binding(FeishuScope("cli_test", "oc_other", ScopeKind.DIRECT))
        independent = await self.submit(other, "independent")
        await self.finish(self.codex.handles[-1], independent)
        self.assertEqual(len(self.codex.handles), 2)

    async def test_native_steer_rejection_keeps_exact_turn_and_context(self) -> None:
        binding = self.catch_up_binding()
        admission = await self.runtime.capture_submission_admission(binding.id)
        first = await self.submit(binding, "seed", admission=admission,
            context_commit=ContextCursorCommit(admission.context_revision,
                MessageContextAnchor("seed", 2000)))
        active = self.runtime._active[binding.id]
        before = self.store.get(binding.id)
        for error, expected in input_rejections():
            with self.subTest(rejection=expected):
                active.handle.steer_error = error
                admission = await self.runtime.capture_submission_admission(binding.id)
                with self.assertRaises(expected):
                    await self.submit(before, "blocked", admission=admission,
                        context_commit=ContextCursorCommit(admission.context_revision,
                            MessageContextAnchor("unaccepted", 3000)))
                self.assertIs(self.runtime._active[binding.id], active)
                self.assertEqual(active.steer_count, 0)
                self.assertEqual(self.store.get(binding.id), before)
                self.assertTrue(self.runtime._accepting)
        independent = await self.submit(self.binding(), "independent")
        self.codex.handles[-1].complete()
        independent.release_receipt_attempt()
        await self.finish(active.handle, first)

    async def test_provider_compaction_rejection_releases_reservation(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "seed")
        await self.finish(self.codex.handles[-1], first)
        self.runtime._thread_subscription_control = FakeThreadSubscriptionControl()
        self.runtime._background_terminal_inspector = FakeBackgroundTerminalInspector()
        for stage in ("resume", "compact"):
            with self.subTest(stage=stage):
                if stage == "resume":
                    self.codex.resume_errors.append(provider_error())
                with patch.object(FakeThread, "compact", side_effect=provider_error()) as compact:
                    with self.assertRaises(ModelProviderRejected):
                        await self.runtime.compact(binding=self.store.get(binding.id),
                            owner_id="ou_user", origin=object())
                self.assertEqual(compact.await_count, int(stage == "compact"))
                self.assertFalse(self.runtime.is_compacting(binding.id))
                self.assertTrue(self.runtime._accepting)
                if stage == "compact":
                    self.assertEqual(self.runtime._subscriptions[binding.id].state,
                        ThreadSubscriptionState.RELEASE_PENDING)
        self.assertEqual(self.codex.compact_calls, [])

    async def test_provider_goal_open_rejection_preserves_goal(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        binding = self.store.get(binding.id)
        control = FakeGoalControl(self.codex)
        self.runtime._goal_control = control
        for operation in ("start", "resume", "clear"):
            with self.subTest(operation=operation):
                control.persisted = None if operation == "start" else goal_snapshot(GoalStatus.PAUSED)
                persisted = control.persisted
                self.codex.resume_errors.append(provider_error())
                with self.assertRaises(ModelProviderRejected):
                    if operation == "start":
                        await self.runtime.start_goal(binding=binding, cwd=self.cwd,
                            objective="new goal", owner_id="ou_user", origin=object())
                    elif operation == "resume":
                        await self.runtime.resume_goal(binding=binding, owner_id="ou_user", origin=object())
                    else:
                        await self.runtime.clear_goal(binding)
                self.assertIs(control.persisted, persisted)
                self.assertIsNone(self.runtime.active_goal(binding.id))
                self.assertTrue(self.runtime._accepting)
        self.assertEqual(control.start_calls, [])
        self.assertEqual(control.resume_calls, [])
        self.assertEqual(control.clear_calls, [])

    async def test_provider_rename_rejection_releases_lifecycle(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-1")
        before = self.store.get(binding.id)
        self.codex.resume_errors.append(provider_error())
        with self.assertRaises(ModelProviderRejected):
            await self.runtime.rename_exact(binding.id, "new name")
        self.assertEqual(self.store.get(binding.id), before)
        self.assertIsNone(self.runtime.lifecycle_state(binding.id))
        self.assertTrue(self.runtime._accepting)
        self.assertEqual(self.codex.set_name_calls, [])
        self.assertEqual(await self.runtime.rename_exact(binding.id, "new name"), "new name")

    async def test_verified_resume_rejections_are_local_with_or_without_skills(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-existing")
        self.runtime._skill_selection = CodexSkillSelection(FakeSkillCatalog(fake_skills()))
        for skill_names in ((), ("code-review",)):
            for message in (
                "session native-existing is archived. Run `codex unarchive native-existing` to unarchive it first.",
                "no rollout found for thread id native-existing",
                "thread native-existing is closing; retry thread/resume after the thread is closed",
            ):
                with self.subTest(skill_names=skill_names, message=message):
                    self.codex.resume_errors.append(InvalidRequestError(-32600, message))
                    with self.assertRaises(ThreadLifecycleError):
                        await self.runtime.submit(
                            binding=binding, cwd=self.cwd, input="adjust",
                            owner_id="ou_user", origin=object(), skill_names=skill_names,
                        )
                    self.assertEqual(self.store.get(binding.id).native_thread_id, "native-existing")
                    self.assertEqual(self.store.active_binding(self.scope.key).id, binding.id)
                    self.assertIsNone(self.runtime.thread_subscription_snapshot(binding.id))
                    self.assertTrue(self.runtime._accepting)
                    self.assertEqual(self.codex.turn_inputs, [])
        self.assertEqual(len(self.codex.resume_calls), 6)
        self.assertEqual(self.cleanup.calls, [])
        other = self.binding(FeishuScope("cli_test", "oc_other", ScopeKind.DIRECT))
        independent = await self.submit(other, "independent input")
        await self.finish(self.codex.handles[-1], independent)

    async def test_resume_wrong_identity_closes_admission_before_input(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-existing")
        self.codex.resume_thread_id_override = "different-thread"
        with self.assertRaises(TurnStartFailed):
            await self.submit(binding, "must not send")
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-existing")
        self.assertEqual(self.codex.turn_inputs, [])
        self.assertFalse(self.runtime._accepting)

    async def test_occupied_thread_preserves_binding_and_other_work_then_resumes_same_id(
        self,
    ) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-existing")
        self.codex.thread_cwds["native-existing"] = str(self.cwd)
        self.codex.resume_errors.append(InvalidRequestError(
            -32600, "thread native-existing already has an active writer",
        ))

        with self.assertRaises(ThreadOccupied):
            await self.submit(binding, "blocked input")

        self.assertEqual(self.codex.resume_calls, [
            ("native-existing", {"include_turns": False}),
        ])
        self.assertEqual(self.codex.start_kwargs, [])
        self.assertEqual(self.codex.turn_inputs, [])
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(self.store.get(binding.id).native_thread_id, "native-existing")
        self.assertEqual(self.store.active_binding(self.scope.key).id, binding.id)
        self.assertTrue(self.runtime._accepting)

        self.install_model_catalog()
        await self.runtime.model_catalog()
        self.assertEqual(self.codex.model_calls, 1)
        other = self.binding(FeishuScope("cli_test", "oc_other", ScopeKind.DIRECT))
        other_submission = await self.submit(other, "independent input")
        await self.finish(self.codex.handles[0], other_submission)

        resumed = await self.submit(self.store.get(binding.id), "retry explicitly")
        self.assertEqual(resumed.thread_id, "native-existing")
        self.assertEqual(self.codex.resume_calls, [
            ("native-existing", {"include_turns": False}),
            ("native-existing", {"include_turns": False}),
        ])
        self.assertEqual(self.codex.turn_inputs, [
            (other_submission.thread_id, "independent input"),
            ("native-existing", "retry explicitly"),
        ])
        await self.finish(self.codex.handles[-1], resumed)

    async def test_unverified_resume_errors_still_close_service_admission(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "native-existing")
        message = "thread native-existing already has an active writer"
        errors = (
            InvalidRequestError(-32600, "thread different already has an active writer"),
            InvalidRequestError(-32603, message),
            InternalRpcError(-32603, message),
            RuntimeError(message),
            InvalidRequestError(-32600, f"{message}; additional failure"),
            oversized_error(),
        )
        for error in errors:
            with self.subTest(error_type=type(error).__name__, error=str(error)):
                codex = FakeCodex()
                codex.resume_errors.append(error)
                runtime = CodexRuntime(
                    codex=codex,
                    bindings=self.store,
                    terminal_cleanup=self.cleanup,
                    on_completion=AsyncMock(),
                    poll_interval_seconds=0,
                )
                with self.assertRaises(TurnStartFailed):
                    await runtime.submit(
                        binding=binding, cwd=self.cwd, input="must fail closed",
                        owner_id="ou_user", origin=object(),
                    )
                self.assertFalse(runtime._accepting)
                self.assertEqual(codex.resume_calls, [
                    ("native-existing", {"include_turns": False}),
                ])
                self.assertEqual(codex.turn_inputs, [])

    async def test_writer_error_from_start_or_turn_is_not_a_safe_resume_rejection(
        self,
    ) -> None:
        binding = self.binding()
        for stage in ("thread_start", "turn_start"):
            with self.subTest(stage=stage):
                codex = FakeCodex()
                error = InvalidRequestError(
                    -32600, "thread native-existing already has an active writer",
                )
                if stage == "thread_start":
                    codex.start_errors.append(error)
                else:
                    self.store.assign_native_thread_id(binding.id, "native-existing")
                    codex.thread_cwds["native-existing"] = str(self.cwd)
                    codex.turn_errors_after_start.append(error)
                runtime = CodexRuntime(
                    codex=codex,
                    bindings=self.store,
                    terminal_cleanup=self.cleanup,
                    on_completion=AsyncMock(),
                    poll_interval_seconds=0,
                )
                with self.assertRaises(TurnStartFailed):
                    await runtime.submit(
                        binding=binding, cwd=self.cwd, input="uncertain operation",
                        owner_id="ou_user", origin=object(),
                    )
                self.assertFalse(runtime._accepting)
                with self.assertRaises(RuntimeClosed):
                    await runtime.submit(
                        binding=binding, cwd=self.cwd, input="must not repeat",
                        owner_id="ou_user", origin=object(),
                    )
                self.assertEqual(len(codex.start_kwargs), stage == "thread_start")
                self.assertEqual(len(codex.turn_inputs), stage == "turn_start")
                self.assertEqual(self.cleanup.calls, [])

    async def test_later_turn_resumes_exact_id_without_overrides(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")
        await self.finish(self.codex.handles[0], first)

        persisted = self.store.get(binding.id)
        second = await self.submit(persisted, "second")

        self.assertEqual(self.codex.resume_calls, [("native-1", {"include_turns": False})])
        self.assertEqual(self.codex.turn_inputs[-1], ("native-1", "second"))
        await self.finish(self.codex.handles[1], second)
        self.assertEqual(self.outcomes[-1].turn_id, second.turn_id)
        self.assertEqual(self.outcomes[-1].final_response, "done:turn-2")

    async def test_stale_lazy_binding_snapshot_resumes_persisted_native_id(
        self,
    ) -> None:
        stale_binding = self.binding()
        first = await self.submit(stale_binding, "first")
        await self.finish(self.codex.handles[0], first)

        second = await self.submit(stale_binding, "second")

        self.assertEqual(self.codex.start_kwargs, [{"cwd": str(self.cwd)}])
        self.assertEqual(self.codex.resume_calls, [("native-1", {"include_turns": False})])
        self.assertEqual(second.thread_id, "native-1")
        await self.finish(self.codex.handles[1], second)

    async def test_busy_binding_uses_the_same_native_handle_for_steer(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")

        second = await self.submit(binding, "change direction")

        self.assertEqual(second.disposition, SubmitDisposition.STEERED)
        self.assertEqual(second.turn_id, first.turn_id)
        self.input_received.assert_called_once_with(first.thread_id, first.turn_id, first.turn_id)
        self.assertEqual(self.codex.handles[0].steers, ["change direction"])
        self.assertEqual(len(self.codex.handles), 1)
        await self.finish(self.codex.handles[0], first)

    async def assert_received_input_clears_suppression_before_receipt(self, *, goal: bool) -> None:
        if goal:
            binding, handle, _ = await self.start_fake_goal()
        else:
            binding = self.binding()
            first = await self.submit(binding, "first")
            first.release_receipt_attempt()
            handle = self.codex.handles[-1]
        app = reply_suppression_app(self.runtime, self.store, self.scope.app_id)
        await suppress_current_reply(app, handle.thread_id, handle.id)
        handle.steer_gate = asyncio.Event()
        pending = asyncio.create_task(self.submit(binding, "adjustment"))
        try:
            await asyncio.wait_for(handle.steer_started.wait(), timeout=1)
            self.assertFalse(app._reply_suppression.is_suppressed(handle.thread_id, handle.id, handle.id))
            result = await suppress_current_reply(app, handle.thread_id, handle.id)
            self.assertTrue(result["suppressed"])
        finally:
            handle.steer_gate.set()
        await pending
        self.assertTrue(app._reply_suppression.is_suppressed(handle.thread_id, handle.id, handle.id))
        if goal:
            handle.finish()
        else:
            handle.complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_received_ordinary_input_clears_suppression_before_native_receipt(self) -> None:
        await self.assert_received_input_clears_suppression_before_receipt(goal=False)

    async def test_received_goal_input_clears_suppression_before_native_receipt(self) -> None:
        await self.assert_received_input_clears_suppression_before_receipt(goal=True)

    async def test_received_ordinary_input_failure_and_cancellation_do_not_restore_suppression(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")
        first.release_receipt_attempt()
        handle = self.codex.handles[-1]
        app = reply_suppression_app(self.runtime, self.store, self.scope.app_id)
        for failure, expected in (
            (InvalidRequestError(-32600, "rejected"), SteerRace),
            (TransportClosedError("response lost"), TransportClosedError),
            (asyncio.CancelledError(), asyncio.CancelledError),
        ):
            with self.subTest(failure=type(failure).__name__):
                await suppress_current_reply(app, handle.thread_id, handle.id)
                entered, release = asyncio.Event(), asyncio.Event()

                async def steer(_input):
                    entered.set()
                    await release.wait()
                    raise failure

                with patch.object(handle, "steer", side_effect=steer):
                    pending = asyncio.create_task(self.submit(binding, "adjust"))
                    try:
                        await asyncio.wait_for(entered.wait(), timeout=1)
                        self.assertFalse(app._reply_suppression.is_suppressed(handle.thread_id, handle.id, handle.id))
                    finally:
                        if isinstance(failure, asyncio.CancelledError):
                            pending.cancel()
                        else:
                            release.set()
                    with self.assertRaises(expected):
                        await pending
                self.assertFalse(app._reply_suppression.is_suppressed(handle.thread_id, handle.id, handle.id))
        handle.complete()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_received_goal_input_unknown_does_not_restore_suppression(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        app = reply_suppression_app(self.runtime, self.store, self.scope.app_id)
        await suppress_current_reply(app, handle.thread_id, handle.id)
        handle.steer_gate = asyncio.Event()
        handle.steer_error = GoalMutationStateUnknown("wrong physical Turn receipt")
        pending = asyncio.create_task(self.submit(binding, "unknown acceptance"))
        try:
            await asyncio.wait_for(handle.steer_started.wait(), timeout=1)
            self.assertFalse(app._reply_suppression.is_suppressed(handle.thread_id, handle.id, handle.id))
        finally:
            handle.steer_gate.set()
        with self.assertRaises(GoalStateUnknown):
            await pending
        self.assertFalse(app._reply_suppression.is_suppressed(handle.thread_id, handle.id, handle.id))
        self.assertEqual(self.runtime.active_goal(binding.id).state, GoalOperationState.UNKNOWN)
        handle.finish()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_received_goal_input_clears_only_original_physical_turn_on_rollover(self) -> None:
        binding, handle, _ = await self.start_fake_goal()
        app = reply_suppression_app(self.runtime, self.store, self.scope.app_id)
        first_physical_id = handle.current_physical_turn_id()
        await suppress_current_reply(app, handle.thread_id, first_physical_id)
        handle.steer_accept_before_wait = True
        handle.steer_gate = asyncio.Event()
        pending = asyncio.create_task(self.submit(binding, "input for first physical Turn"))
        try:
            await asyncio.wait_for(handle.steer_started.wait(), timeout=1)
            self.assertFalse(app._reply_suppression.is_suppressed(handle.thread_id, handle.id, first_physical_id))
            handle.rollover("physical-next")
            handle.emit_activity(TurnActivityNotificationProjection(
                turn_id="physical-next", turn_started=True,
            ))
            result = await suppress_current_reply(app, handle.thread_id, "physical-next")
            self.assertTrue(result["suppressed"])
        finally:
            handle.steer_gate.set()
        await pending
        self.assertFalse(app._reply_suppression.is_suppressed(handle.thread_id, handle.id, first_physical_id))
        self.assertTrue(app._reply_suppression.is_suppressed(handle.thread_id, handle.id, "physical-next"))
        handle.finish()
        self.assertTrue(await self.runtime.wait_idle(timeout=1))

    async def test_received_input_notification_precedes_concurrent_completion(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")
        first.release_receipt_attempt()
        handle = self.codex.handles[-1]
        handle.steer_gate = asyncio.Event()
        stream_drained = asyncio.Event()
        original_stream = handle.stream
        events = []

        async def observe_drain():
            async for notification in original_stream():
                yield notification
            stream_drained.set()

        async def complete(outcome):
            events.append("completion")
            self.outcomes.append(outcome)

        handle.stream = observe_drain
        self.runtime.set_completion_handler(complete)
        self.input_received.side_effect = lambda *_: events.append((
            "received", self.runtime._lock(binding.id).locked(),
        ))
        pending = asyncio.create_task(self.submit(binding, "adjustment"))
        await asyncio.wait_for(handle.steer_started.wait(), timeout=1)
        handle.complete()
        await asyncio.wait_for(stream_drained.wait(), timeout=1)
        self.assertEqual(events, [("received", True)])
        handle.steer_gate.set()
        steered = await pending
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertTrue(await self.runtime.wait_idle(timeout=1))
        self.assertEqual(events, [("received", True), "completion"])
        self.input_received.assert_called_once_with(first.thread_id, first.turn_id, first.turn_id)

    async def test_received_input_notification_failure_does_not_change_receipt(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")
        self.input_received.side_effect = RuntimeError("presentation unavailable")
        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR"):
            second = await self.submit(binding, "accepted adjustment")
        self.assertEqual(second.disposition, SubmitDisposition.STEERED)
        self.assertEqual(second.turn_id, first.turn_id)
        self.assertTrue(self.runtime._accepting)
        self.assertEqual(self.codex.handles[0].steers, ["accepted adjustment"])
        self.assertEqual(len(self.codex.handles), 1)
        await self.finish(self.codex.handles[0], first)

    async def test_native_plan_replaces_in_memory_checklist_and_tracks_steer_freshness(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        first = await self.submit(binding, "first")
        observer.append(
            thread_id=first.thread_id,
            turn_id=first.turn_id,
            steps=(
                TurnPlanStepSnapshot(
                    "inspect",
                    TurnPlanStepState.IN_PROGRESS,
                ),
                TurnPlanStepSnapshot("verify", TurnPlanStepState.PENDING),
            ),
        )

        before_steer = self.runtime.turn_progress(binding.id)
        self.assertIsNotNone(before_steer)
        assert before_steer is not None
        self.assertTrue(before_steer.plan_generated)
        self.assertFalse(before_steer.plan_may_be_stale)
        self.assertEqual(before_steer.steer_count, 0)

        steered = await self.submit(binding, "change direction")

        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        stale = self.runtime.turn_progress(binding.id)
        assert stale is not None
        self.assertEqual(stale.steer_count, 1)
        self.assertTrue(stale.plan_may_be_stale)
        self.assertEqual([item.step for item in stale.steps], ["inspect", "verify"])

        observer.append(
            thread_id=first.thread_id,
            turn_id=first.turn_id,
            steps=(
                TurnPlanStepSnapshot("ship", TurnPlanStepState.COMPLETED),
            ),
        )
        refreshed = self.runtime.turn_progress(binding.id)
        assert refreshed is not None
        self.assertFalse(refreshed.plan_may_be_stale)
        self.assertEqual(refreshed.steer_count, 1)
        self.assertEqual([item.step for item in refreshed.steps], ["ship"])
        await self.finish(self.codex.handles[0], first)

    async def test_failed_native_steer_does_not_change_progress_confirmation(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        first = await self.submit(binding, "first")
        observer.append(
            thread_id=first.thread_id,
            turn_id=first.turn_id,
            steps=(TurnPlanStepSnapshot("work", TurnPlanStepState.IN_PROGRESS),),
        )
        self.assertIsNotNone(self.runtime.turn_progress(binding.id))
        self.codex.handles[0].steer_error = InvalidRequestError(-32600, "done")

        with self.assertRaises(SteerRace):
            await self.submit(binding, "too late")
        self.input_received.assert_called_once_with(first.thread_id, first.turn_id, first.turn_id)

        progress = self.runtime.turn_progress(binding.id)
        assert progress is not None
        self.assertEqual(progress.steer_count, 0)
        self.assertFalse(progress.plan_may_be_stale)
        await self.finish(self.codex.handles[0], first)

    async def test_plan_observed_while_steer_rpc_is_pending_is_fresh_on_success(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        first = await self.submit(binding, "first")
        observer.append(
            thread_id=first.thread_id,
            turn_id=first.turn_id,
            steps=(TurnPlanStepSnapshot("old", TurnPlanStepState.IN_PROGRESS),),
        )
        self.assertIsNotNone(self.runtime.turn_progress(binding.id))
        handle = self.codex.handles[0]
        handle.steer_gate = asyncio.Event()
        steering = asyncio.create_task(self.submit(binding, "new direction"))
        await handle.steer_started.wait()
        observer.append(
            thread_id=first.thread_id,
            turn_id=first.turn_id,
            steps=(TurnPlanStepSnapshot("new", TurnPlanStepState.PENDING),),
        )

        during_rpc = self.runtime.turn_progress(binding.id)
        assert during_rpc is not None
        self.assertEqual([item.step for item in during_rpc.steps], ["new"])
        handle.steer_gate.set()
        await steering

        confirmed = self.runtime.turn_progress(binding.id)
        assert confirmed is not None
        self.assertEqual(confirmed.steer_count, 1)
        self.assertFalse(confirmed.plan_may_be_stale)
        self.assertEqual([item.step for item in confirmed.steps], ["new"])
        await self.finish(handle, first)

    async def test_plan_observation_failure_is_display_only(self) -> None:
        observer = FakeTurnPlanObserver()
        observer.error = RuntimeError("observer unavailable")
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        first = await self.submit(binding, "first")

        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            progress = self.runtime.turn_progress(binding.id)

        assert progress is not None
        self.assertFalse(progress.plan_available)
        self.assertIsNotNone(self.runtime.active_turn(binding.id))
        await self.finish(self.codex.handles[0], first)
        self.assertEqual(self.outcomes[-1].status, "completed")

    async def test_plan_projection_is_isolated_between_concurrent_bindings(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        first_binding = self.binding(
            FeishuScope("cli_test", "oc_first", ScopeKind.DIRECT)
        )
        second_binding = self.binding(
            FeishuScope("cli_test", "oc_second", ScopeKind.DIRECT)
        )
        first = await self.submit(first_binding, "first")
        second = await self.submit(second_binding, "second")
        observer.append(
            thread_id=first.thread_id,
            turn_id=first.turn_id,
            steps=(TurnPlanStepSnapshot("alpha", TurnPlanStepState.PENDING),),
        )
        observer.append(
            thread_id=second.thread_id,
            turn_id=second.turn_id,
            steps=(TurnPlanStepSnapshot("beta", TurnPlanStepState.COMPLETED),),
        )

        first_progress = self.runtime.turn_progress(first_binding.id)
        second_progress = self.runtime.turn_progress(second_binding.id)

        assert first_progress is not None and second_progress is not None
        self.assertEqual([item.step for item in first_progress.steps], ["alpha"])
        self.assertEqual([item.step for item in second_progress.steps], ["beta"])
        self.codex.handles[0].complete()
        self.codex.handles[1].complete()
        first.release_receipt_attempt()
        second.release_receipt_attempt()
        await self.runtime.wait_idle()

    async def test_turn_activity_is_exact_opt_in_and_revisioned_by_visible_change(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        first = await self.submit(binding, "first")

        initial = self.runtime.turn_activity(
            binding.id,
            thread_id=first.thread_id,
            turn_id=first.turn_id,
        )

        assert initial is not None
        self.assertEqual(initial.revision, 1)
        self.assertEqual(initial.state, ActiveState.RUNNING)
        self.assertEqual(observer.calls, [])
        self.assertIsNone(
            self.runtime.turn_activity(
                binding.id,
                thread_id="another-thread",
                turn_id=first.turn_id,
                refresh_plan=True,
            )
        )
        self.assertIsNone(
            self.runtime.turn_activity(
                binding.id,
                thread_id=first.thread_id,
                turn_id="another-turn",
                refresh_plan=True,
            )
        )
        self.assertEqual(observer.calls, [])

        observer.append(
            thread_id=first.thread_id,
            turn_id=first.turn_id,
            steps=(TurnPlanStepSnapshot("inspect", TurnPlanStepState.IN_PROGRESS),),
        )
        for index in range(5):
            observer.append_activity(
                thread_id=first.thread_id,
                turn_id=first.turn_id,
                event=TurnActivityEvent(
                    item_id=f"commentary-{index}",
                    kind=TurnActivityKind.COMMENTARY,
                    status=TurnActivityStatus.COMPLETED,
                    event_timestamp_ms=100 + index,
                    text=f"progress {index}",
                ),
            )
        for index in range(10):
            observer.append_activity(
                thread_id=first.thread_id,
                turn_id=first.turn_id,
                event=TurnActivityEvent(
                    item_id=f"operation-{index}",
                    kind=TurnActivityKind.COMMAND,
                    status=TurnActivityStatus.COMPLETED,
                    event_timestamp_ms=200 + index,
                ),
            )
        with_plan = self.runtime.turn_activity(
            binding.id,
            thread_id=first.thread_id,
            turn_id=first.turn_id,
            refresh_plan=True,
        )

        assert with_plan is not None
        self.assertEqual(with_plan.revision, 2)
        self.assertEqual([step.step for step in with_plan.steps], ["inspect"])
        self.assertEqual(
            [(item.text, item.event_timestamp_ms) for item in with_plan.commentary],
            [
                ("progress 1", 101),
                ("progress 2", 102),
                ("progress 3", 103),
                ("progress 4", 104),
            ],
        )
        self.assertEqual(len(with_plan.operations), 8)
        unchanged = self.runtime.turn_activity(
            binding.id,
            thread_id=first.thread_id,
            turn_id=first.turn_id,
            refresh_plan=True,
        )
        assert unchanged is not None
        self.assertEqual(unchanged.revision, with_plan.revision)

        steered = await self.submit(binding, "change direction")
        self.assertEqual(steered.task_feedback, BindingTaskFeedback(
            progress_card_settings=ProgressCardSettings(),
        ))
        after_steer = self.runtime.turn_activity(
            binding.id,
            thread_id=first.thread_id,
            turn_id=first.turn_id,
        )
        assert after_steer is not None
        self.assertEqual(after_steer.revision, 3)
        self.assertEqual(after_steer.steer_count, 1)
        self.assertTrue(after_steer.plan_may_be_stale)

        self.codex.handles[0].complete_on_interrupt = False
        self.assertEqual(
            await self.runtime.stop(binding.id),
            StopDisposition.REQUESTED,
        )
        stopping = self.runtime.turn_activity(
            binding.id,
            thread_id=first.thread_id,
            turn_id=first.turn_id,
        )
        assert stopping is not None
        self.assertEqual(stopping.revision, 4)
        self.assertEqual(stopping.state, ActiveState.STOPPING)
        await self.finish(self.codex.handles[0], first)

    async def test_questions_deliver_while_running_with_progress_off_and_dedup_items(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        received = asyncio.Event()
        requests = []

        async def capture(target, origin, request, owner_id, cwd):
            requests.append((target, origin, request, owner_id, cwd))
            received.set()

        self.runtime.set_question_handler(capture)
        binding = self.binding()
        submission = await self.submit(binding)
        await self.runtime.submit(
            binding=binding, cwd=self.cwd, input="another person's update",
            owner_id="ou_steerer", origin=object(),
        )
        request = QuestionRequest("question-one", (UserQuestion("Choose", ("A", "B")),))
        for _ in range(2):
            observer.append_question(
                thread_id=submission.thread_id, turn_id=submission.turn_id, request=request,
            )
        observer.append_question(
            thread_id="other-thread", turn_id=submission.turn_id,
            request=QuestionRequest("foreign", (UserQuestion("Wrong Thread"),)),
        )
        submission.release_receipt_attempt()
        # Assert delivery while running, not subsecond CI scheduling latency.
        await asyncio.wait_for(received.wait(), timeout=2)

        self.assertIsNotNone(self.runtime.active_turn(binding.id))
        self.assertEqual(self.outcomes, [])
        self.assertEqual(requests, [
            (BindingQuestionTarget(binding.id), self.runtime._active[binding.id].origin, request, "ou_user", self.cwd),
        ])
        await self.finish(self.codex.handles[0], submission)
        self.assertEqual(len(requests), 1)

    async def test_terminal_questions_are_observed_before_unique_drain_without_progress(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        handler = AsyncMock()
        self.runtime.set_question_handler(handler)
        binding = self.binding()
        submission = await self.submit(binding)
        request = QuestionRequest("terminal-question", (UserQuestion("Follow up?"),))
        original_read = self.runtime._read_terminal_result

        async def terminal_read(active):
            # Simulate an event retained while the terminal read is in flight.
            result = await original_read(active)
            observer.append_question(
                thread_id=submission.thread_id, turn_id=submission.turn_id, request=request,
            )
            return result

        with patch.object(self.runtime, "_read_terminal_result", side_effect=terminal_read):
            await self.finish(self.codex.handles[0], submission)
        handler.assert_awaited_once()
        self.assertEqual(handler.await_args.args[2], request)
        self.assertEqual(len(self.outcomes), 1)

    async def test_question_send_uses_service_cleanup_after_turn_completion_and_archive(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        sending, cancelled = asyncio.Event(), asyncio.Event()

        async def handler(*_):
            sending.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.runtime.set_question_handler(handler)
        binding = self.binding()
        submission = await self.submit(binding)
        observer.append_question(
            thread_id=submission.thread_id, turn_id=submission.turn_id,
            request=QuestionRequest("question-one", (UserQuestion("Choose"),)),
        )
        self.runtime.turn_activity(binding.id, refresh_plan=True)
        await asyncio.wait_for(sending.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)
        consumer = self.runtime._active[binding.id].task
        self.codex.handles[0].complete()
        submission.release_receipt_attempt()
        await asyncio.wait_for(asyncio.shield(consumer), timeout=0.2)
        self.assertIsNone(self.runtime.active_turn(binding.id))
        self.assertEqual(len(self.outcomes), 1)
        self.assertIsNone(self.outcomes[0].error)
        # A send already in flight may finish after archive. Its ownership is
        # the service task set, independent of the released execution slot.
        await self.runtime.archive_exact(binding.id)
        self.assertFalse(cancelled.is_set())
        await self.runtime.cancel_tasks()
        self.assertTrue(cancelled.is_set())
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))

    async def test_question_send_timeout_does_not_change_native_completion(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        sending = asyncio.Event()

        async def handler(*_):
            sending.set()
            await asyncio.Event().wait()

        self.runtime.set_question_handler(handler)
        binding = self.binding()
        submission = await self.submit(binding)
        observer.append_question(
            thread_id=submission.thread_id, turn_id=submission.turn_id,
            request=QuestionRequest("question-one", (UserQuestion("Choose"),)),
        )
        with patch("netizen_cli.runtime.limits.QUESTION_DELIVERY_TIMEOUT_SECONDS", 0.01):
            with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
                self.runtime.turn_activity(binding.id, refresh_plan=True)
                await asyncio.wait_for(sending.wait(), timeout=EXPECTED_PROGRESS_TIMEOUT)
                await self.finish(self.codex.handles[0], submission)
        self.assertEqual(len(self.outcomes), 1)
        self.assertIsNone(self.outcomes[0].error)

    async def test_question_delivery_failure_does_not_change_native_completion(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        self.runtime.set_question_handler(AsyncMock(side_effect=RuntimeError("card unavailable")))
        binding = self.binding()
        submission = await self.submit(binding)
        observer.append_question(
            thread_id=submission.thread_id, turn_id=submission.turn_id,
            request=QuestionRequest("question-one", (UserQuestion("Choose"),)),
        )
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            await self.finish(self.codex.handles[0], submission)
        self.assertEqual(len(self.outcomes), 1)
        self.assertIsNone(self.outcomes[0].error)
        self.assertIsNone(self.runtime.active_turn(binding.id))

    async def test_partial_answers_arrive_without_progress_and_merge_terminal_items(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        started = await self.submit(binding)
        initial = self.runtime.turn_activity(binding.id)
        first = PartialAnswer(started.thread_id, started.turn_id, "p1", "full answer" * 200)
        observer.append_partial(first)
        observer.append_partial(first)
        observer.append_partial(PartialAnswer("wrong-thread", started.turn_id, "wrong", "ignore"))
        started.release_receipt_attempt()
        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while self.runtime.turn_activity(binding.id).partial_answers != (first,):
                await asyncio.sleep(0)
        snapshot = self.runtime.turn_activity(binding.id)
        self.assertGreater(snapshot.revision, initial.revision)
        self.assertEqual(self.outcomes, [])
        before = snapshot.revision
        observer.append_partial(first)
        self.assertEqual(self.runtime.turn_activity(binding.id, refresh_plan=True).revision, before)
        handle = self.codex.handles[-1]
        handle.complete(response="final only")
        handle.record.items[:0] = [ThreadItem.model_validate({
            "type": "agentMessage", "id": item_id, "phase": "partial_answer", "text": text,
        }) for item_id, text in (("p1", first.text), ("p2", "terminal supplement"))]
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        outcome = self.outcomes[-1]
        self.assertEqual(outcome.partial_answers, (
            first, PartialAnswer(started.thread_id, started.turn_id, "p2", "terminal supplement"),
        ))
        self.assertEqual(outcome.activity.partial_answers, outcome.partial_answers)
        self.assertEqual(outcome.final_response, "final only")
        self.assertEqual(handle.run_calls, 0)
        self.assertEqual(handle.stream_calls, 1)

    async def test_terminal_backfill_uses_only_native_item_ids(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        for mode, replay_id in (("paginated", "call-sent"), ("legacy", "item-2")):
            self.codex.history_mode = mode
            binding = self.binding(FeishuScope("cli_test", f"oc_{mode}", ScopeKind.DIRECT))
            started = await self.submit(binding)
            sent = PartialAnswer(started.thread_id, started.turn_id, "call-sent", "blocked on access")
            observer.append_partial(sent)
            started.release_receipt_attempt()
            async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
                while self.runtime.turn_activity(binding.id).partial_answers != (sent,):
                    await asyncio.sleep(0)
            handle = self.codex.handles[-1]
            handle.complete(response="final")
            # Legacy replay rebuilds the observed message under a synthetic ID.
            handle.record.items[:0] = [ThreadItem.model_validate({
                "type": "agentMessage", "id": item_id, "phase": "final_answer",
                "delivery": "async", "text": text,
            }) for item_id, text in ((replay_id, sent.text), (f"{mode}-missed", "not observed"))]
            self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
            with self.subTest(mode=mode):
                outcome = self.outcomes[-1]
                self.assertEqual(outcome.final_response, "final")
                self.assertEqual(
                    [answer.item_id for answer in outcome.partial_answers],
                    ["call-sent", "paginated-missed"] if mode == "paginated" else ["call-sent"],
                )

    async def test_partial_observation_failure_stops_retries_and_terminal_backfills(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        started = await self.submit(binding)
        first = PartialAnswer(started.thread_id, started.turn_id, "p1", "already seen")
        observer.append_partial(first)
        self.runtime.turn_activity(binding.id, refresh_plan=True)
        observer.error = RuntimeError("cursor gap")
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            snapshot = self.runtime.turn_activity(binding.id, refresh_plan=True)
        self.assertEqual(snapshot.partial_answers, (first,))
        self.assertFalse(snapshot.plan_available)
        calls = len(observer.calls)
        self.runtime.turn_activity(binding.id, refresh_plan=True)
        self.assertEqual(len(observer.calls), calls)
        handle = self.codex.handles[-1]
        handle.complete(response="final")
        handle.record.items.insert(0, ThreadItem.model_validate({
            "type": "agentMessage", "id": "p2", "phase": "partial_answer", "text": "backfilled",
        }))
        started.release_receipt_attempt()
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertEqual(len(observer.calls), calls)
        self.assertEqual([a.text for a in self.outcomes[-1].partial_answers], ["already seen", "backfilled"])

    async def test_partial_only_terminal_preserves_native_status_without_final(self) -> None:
        for status in ("completed", "failed", "interrupted"):
            binding = self.binding(FeishuScope("cli_test", f"oc_{status}", ScopeKind.DIRECT))
            started = await self.submit(binding)
            handle = self.codex.handles[-1]
            handle.complete(status=status)
            handle.record.items = [ThreadItem.model_validate({
                "type": "agentMessage", "id": "partial", "phase": "partial_answer",
                "text": "stable but not a terminal signal",
            })]
            started.release_receipt_attempt()
            # Drain before the subtest so a timeout cannot leak this Turn into
            # the next case. This checks terminal semantics, not 200ms latency.
            self.assertTrue(await self.runtime.wait_idle(timeout=2), status)
            with self.subTest(status=status):
                outcome = self.outcomes[-1]
                self.assertEqual(outcome.binding_id, binding.id)
                self.assertEqual(outcome.thread_id, started.thread_id)
                self.assertEqual(outcome.turn_id, started.turn_id)
                self.assertEqual(outcome.status, status)
                self.assertIsNone(outcome.final_response)
                self.assertEqual(len(outcome.partial_answers), 1)

    async def test_disabled_progress_keeps_answer_observation_at_terminal(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        submission = await self.submit(binding, "quiet progress")
        observer.append(
            thread_id=submission.thread_id,
            turn_id=submission.turn_id,
            steps=(TurnPlanStepSnapshot("hidden", TurnPlanStepState.COMPLETED),),
        )

        await self.finish(self.codex.handles[0], submission)

        self.assertTrue(observer.calls)
        outcome = self.outcomes[-1]
        assert isinstance(outcome, TurnOutcome)
        self.assertEqual(outcome.task_feedback, BindingTaskFeedback(
            progress_card_settings=ProgressCardSettings(),
        ))
        self.assertEqual(outcome.feedback_revision, 1)
        assert outcome.activity is not None
        self.assertTrue(outcome.activity.plan_generated)

    async def test_activity_aggregates_subtasks_by_status(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        submission = await self.submit(binding, "aggregate subtasks")
        for item_id, status, count, event_timestamp_ms in (
            ("running-one", TurnActivityStatus.IN_PROGRESS, 2, 10),
            ("running-two", TurnActivityStatus.IN_PROGRESS, 3, 20),
            ("completed-one", TurnActivityStatus.COMPLETED, 4, 30),
        ):
            observer.append_activity(
                thread_id=submission.thread_id,
                turn_id=submission.turn_id,
                event=TurnActivityEvent(
                    item_id=item_id,
                    kind=TurnActivityKind.SUBAGENT,
                    status=status,
                    event_timestamp_ms=event_timestamp_ms,
                    count=count,
                ),
            )

        activity = self.runtime.turn_activity(binding.id, refresh_plan=True)

        assert activity is not None
        self.assertEqual(
            [
                (item.status, item.count, item.event_timestamp_ms)
                for item in activity.operations
            ],
            [
                (TurnActivityStatus.IN_PROGRESS, 5, 20),
                (TurnActivityStatus.COMPLETED, 4, 30),
            ],
        )
        await self.finish(self.codex.handles[0], submission)

    async def test_activity_time_segments_survive_windows_and_hidden_commentary(self) -> None:
        for organization, show_commentary in (("content", True), ("time", True), ("time", False)):
            with self.subTest(organization=organization, show_commentary=show_commentary):
                observer = FakeTurnPlanObserver()
                self.runtime._turn_plan_observer = observer
                settings = ProgressCardSettings(
                    organization=organization, show_commentary=show_commentary,
                    commentary_limit=1, operation_limit=4,
                )
                binding = self.store.create_channel_binding(
                    scope=self.scope, project_alias="test", creator_id="ou_user",
                    task_feedback=BindingTaskFeedback(progress_card_enabled=True, progress_card_settings=settings),
                )
                submission = await self.submit(binding)

                def append(item_id, kind, *, count=1, status=TurnActivityStatus.COMPLETED):
                    observer.append_activity(
                        thread_id=submission.thread_id, turn_id=submission.turn_id,
                        event=TurnActivityEvent(
                            item_id, kind, status, 42,
                            text=item_id if kind is TurnActivityKind.COMMENTARY else None,
                            count=count,
                        ),
                    )

                append("before-first-progress", TurnActivityKind.SUBAGENT, count=10)
                append("progress-a", TurnActivityKind.COMMENTARY)
                append("subtask-a", TurnActivityKind.SUBAGENT, count=2)
                append("file", TurnActivityKind.FILE_CHANGE)
                first = self.runtime.turn_activity(binding.id, refresh_plan=True)
                self.assertEqual([e.sequence for e in first.commentary], [2])
                self.assertEqual(
                    [e.segment for e in first.operations],
                    [0, 1, 1] if organization == "time" else [1, 1],
                )
                # The next observer batch continues the same segment until commentary B.
                append("subtask-b", TurnActivityKind.SUBAGENT, count=3)
                append("progress-b", TurnActivityKind.COMMENTARY)
                append("subtask-c", TurnActivityKind.SUBAGENT)
                current = self.runtime.turn_activity(binding.id, refresh_plan=True)
                self.assertEqual(current.progress_card_settings, settings)
                self.assertEqual([e.text for e in current.commentary], ["progress-b"])
                self.assertEqual([e.sequence for e in current.commentary], [6])
                rows = [(e.kind, e.count, e.sequence, e.segment) for e in current.operations]
                expected = [(TurnActivityKind.FILE_CHANGE, 1, 4, 1)]
                if organization == "time":
                    expected += [
                        (TurnActivityKind.SUBAGENT, 5, 5, 1),
                        (TurnActivityKind.SUBAGENT, 1, 7, 2),
                    ]
                else:
                    expected += [(TurnActivityKind.SUBAGENT, 6, 7, 2)]
                self.assertEqual(rows, expected)
                # Updating A removes its earlier slot and joins B's segment, with
                # the same operation quota and last-member aggregation semantics.
                append("subtask-a", TurnActivityKind.SUBAGENT, count=2)
                updated = self.runtime.turn_activity(binding.id, refresh_plan=True)
                if organization == "time":
                    self.assertGreater(updated.revision, current.revision)
                    self.assertEqual(
                        [(e.count, e.sequence, e.segment) for e in updated.operations],
                        [(1, 4, 1), (3, 5, 1), (3, 8, 2)],
                    )
                else:
                    self.assertEqual(
                        [(e.count, e.sequence) for e in updated.operations], [(1, 4), (6, 8)],
                    )
                self.assertEqual(sum(e.count for e in updated.operations), 7)
                self.assertEqual(observer.settings_calls[-1], settings)
                await self.finish(self.codex.handles[-1], submission)

    async def test_hidden_activity_does_not_advance_revision_but_answers_and_errors_do(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        settings = ProgressCardSettings(show_commentary=False, show_operations=False, show_plan=False)
        binding = self.store.create_channel_binding(
            scope=self.scope, project_alias="test", creator_id="ou_user",
            task_feedback=BindingTaskFeedback(progress_card_enabled=True, progress_card_settings=settings),
        )
        started = await self.submit(binding)
        initial = self.runtime.turn_activity(binding.id, refresh_plan=True)
        observer.append(
            thread_id=started.thread_id, turn_id=started.turn_id,
            steps=(TurnPlanStepSnapshot("hidden plan", TurnPlanStepState.IN_PROGRESS),),
        )
        for kind in (TurnActivityKind.COMMENTARY, TurnActivityKind.COMMAND):
            observer.append_activity(
                thread_id=started.thread_id, turn_id=started.turn_id,
                event=TurnActivityEvent(kind.value, kind, TurnActivityStatus.COMPLETED, 1,
                                        text="hidden progress" if kind is TurnActivityKind.COMMENTARY else None),
            )
        hidden = self.runtime.turn_activity(binding.id, refresh_plan=True)
        self.assertEqual(hidden.revision, initial.revision)
        self.assertTrue(hidden.plan_generated)
        self.assertEqual(len(hidden.commentary), 1)
        self.assertEqual(len(hidden.operations), 1)
        answer = PartialAnswer(started.thread_id, started.turn_id, "answer", "visible answer")
        observer.append_partial(answer)
        answered = self.runtime.turn_activity(binding.id, refresh_plan=True)
        self.assertEqual(answered.revision, hidden.revision + 1)
        self.assertEqual(answered.partial_answers, (answer,))
        observer.error = RuntimeError("activity unavailable")
        unavailable = self.runtime.turn_activity(binding.id, refresh_plan=True)
        self.assertFalse(unavailable.plan_available)
        self.assertEqual(unavailable.revision, answered.revision + 1)
        await self.finish(self.codex.handles[-1], started)

    async def test_activity_maximum_config_keeps_independent_bounded_windows(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        settings = ProgressCardSettings(commentary_limit=8, operation_limit=16)
        binding = self.store.create_channel_binding(
            scope=self.scope, project_alias="test", creator_id="ou_user",
            task_feedback=BindingTaskFeedback(progress_card_enabled=True, progress_card_settings=settings),
        )
        submission = await self.submit(binding)
        for kind, size in ((TurnActivityKind.COMMENTARY, 9), (TurnActivityKind.COMMAND, 17)):
            for index in range(size):
                observer.append_activity(
                    thread_id=submission.thread_id, turn_id=submission.turn_id,
                    event=TurnActivityEvent(
                        f"{kind.value}-{index}", kind, TurnActivityStatus.COMPLETED, index,
                        text=f"progress {index}" if kind is TurnActivityKind.COMMENTARY else None,
                    ),
                )
        activity = self.runtime.turn_activity(binding.id, refresh_plan=True)
        self.assertEqual(len(activity.commentary), 8)
        self.assertEqual(len(activity.operations), 16)
        self.assertEqual([e.event_timestamp_ms for e in activity.commentary], list(range(1, 9)))
        self.assertEqual([e.event_timestamp_ms for e in activity.operations], list(range(1, 17)))
        await self.finish(self.codex.handles[-1], submission)

    async def test_activity_operation_completion_replaces_status_and_event_time(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        submission = await self.submit(binding, "track operation lifecycle")
        for status, event_timestamp_ms in (
            (TurnActivityStatus.IN_PROGRESS, 10),
            (TurnActivityStatus.COMPLETED, 20),
        ):
            observer.append_activity(
                thread_id=submission.thread_id,
                turn_id=submission.turn_id,
                event=TurnActivityEvent(
                    item_id="same-command",
                    kind=TurnActivityKind.COMMAND,
                    status=status,
                    event_timestamp_ms=event_timestamp_ms,
                    text="搜索内容",
                ),
            )

        activity = self.runtime.turn_activity(binding.id, refresh_plan=True)

        assert activity is not None
        self.assertEqual(len(activity.operations), 1)
        self.assertIs(activity.operations[0].status, TurnActivityStatus.COMPLETED)
        self.assertEqual(activity.operations[0].event_timestamp_ms, 20)
        self.assertEqual(activity.operations[0].text, "搜索内容")
        await self.finish(self.codex.handles[0], submission)

    async def test_progress_feedback_and_final_activity_are_exact_turn_snapshots(
        self,
    ) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        settings = ProgressCardSettings(organization="time", commentary_limit=8)
        feedback = BindingTaskFeedback(progress_card_enabled=True, progress_card_settings=settings)
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_user",
            task_feedback=feedback,
        )
        submission = await self.submit(binding, "visible progress")
        current = self.store.get(binding.id)
        self.store.set_configuration(
            binding_id=current.id,
            expected_settings_revision=current.settings_revision,
            expected_context_revision=current.context_revision,
            expected_feedback_revision=current.feedback_revision,
            settings=current.turn_settings, task_feedback=BindingTaskFeedback(),
            message_context_mode=current.message_context_mode, context_anchor=None,
        )
        observer.append(
            thread_id=submission.thread_id,
            turn_id=submission.turn_id,
            steps=(TurnPlanStepSnapshot("verify", TurnPlanStepState.COMPLETED),),
        )

        self.assertEqual(submission.task_feedback, feedback)
        self.assertEqual(submission.feedback_revision, 1)
        await self.finish(self.codex.handles[0], submission)

        self.assertEqual(
            observer.calls,
            [
                (submission.thread_id, submission.turn_id, 0),
                (submission.thread_id, submission.turn_id, 1),
            ],
        )
        outcome = self.outcomes[-1]
        assert isinstance(outcome, TurnOutcome)
        self.assertEqual(outcome.task_feedback, feedback)
        self.assertEqual(outcome.feedback_revision, 1)
        assert outcome.activity is not None
        self.assertEqual(outcome.activity.progress_card_settings, settings)
        self.assertTrue(all(call == settings for call in observer.settings_calls))
        self.assertEqual(outcome.activity.binding_id, binding.id)
        self.assertEqual(outcome.activity.thread_id, submission.thread_id)
        self.assertEqual(outcome.activity.turn_id, submission.turn_id)
        self.assertEqual([step.step for step in outcome.activity.steps], ["verify"])

    async def test_feedback_configuration_invalidates_prepared_submission(self):
        binding = self.binding()
        admission = await self.runtime.capture_submission_admission(binding.id)
        configured = await self._configure_feedback(binding)
        self.assertEqual(configured.settings_revision, binding.settings_revision)
        self.assertEqual(configured.context_revision, binding.context_revision)
        self.assertEqual(configured.feedback_revision, binding.feedback_revision + 1)
        with self.assertRaises(SteerRace):
            await self.submit(configured, "stale feedback configuration", admission=admission)
        self.assertEqual(self.codex.start_kwargs, [])

    async def test_context_configuration_invalidates_prepared_submission(self):
        binding = self.catch_up_binding()
        admission = await self.runtime.capture_submission_admission(binding.id)
        configured = await self.runtime.configure_context_exact(
            binding_id=binding.id,
            expected_settings_revision=binding.settings_revision,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=binding.turn_settings,
            task_feedback=binding.task_feedback,
            message_context_mode=MentionContextMode.CURRENT_ONLY,
            context_anchor=None,
        )
        self.assertIsNone(configured.context_anchor)
        self.assertEqual(configured.settings_revision, binding.settings_revision)
        self.assertEqual(configured.feedback_revision, binding.feedback_revision)
        with self.assertRaises(SteerRace):
            await self.submit(configured, "stale context configuration", admission=admission)
        self.assertEqual(self.codex.start_kwargs, [])

    async def test_feedback_revision_invalidates_prepared_submission(self) -> None:
        binding = self.binding()
        admission = await self.runtime.capture_submission_admission(binding.id)
        self.store.set_configuration(
            binding_id=binding.id,
            expected_settings_revision=binding.settings_revision,
            expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=binding.turn_settings,
            task_feedback=BindingTaskFeedback(reaction_pulse_enabled=True),
            message_context_mode=binding.message_context_mode,
            context_anchor=None,
        )

        with self.assertRaisesRegex(SteerRace, "任务反馈配置已变化"):
            await self.submit(binding, "stale feedback", admission=admission)
        self.assertEqual(self.codex.start_kwargs, [])

    async def test_native_multimodal_lists_pass_through_start_and_steer(self) -> None:
        binding = self.binding()
        first_input = [
            TextInput("inspect"),
            ImageInput("data:image/png;base64,AA=="),
        ]
        steer_input = [
            TextInput("compare"),
            ImageInput("data:image/jpeg;base64,AA=="),
        ]

        first = await self.submit(binding, first_input)
        second = await self.submit(binding, steer_input)

        self.assertEqual(self.codex.turn_inputs, [("native-1", first_input)])
        self.assertEqual(second.disposition, SubmitDisposition.STEERED)
        self.assertEqual(self.codex.handles[0].steers, [steer_input])
        await self.finish(self.codex.handles[0], first)

    async def test_unchanged_idle_admission_starts_one_exact_turn(self) -> None:
        binding = self.binding()
        admission = await self.runtime.capture_submission_admission(binding.id)

        submission = await self.submit(binding, "quoted", admission)

        self.assertEqual(submission.disposition, SubmitDisposition.STARTED)
        self.assertEqual(self.codex.turn_inputs, [("native-1", "quoted")])
        await self.finish(self.codex.handles[0], submission)

    async def test_unchanged_running_admission_steers_the_exact_turn(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")
        admission = await self.runtime.capture_submission_admission(binding.id)

        steered = await self.submit(binding, "quoted steer", admission)

        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(steered.turn_id, first.turn_id)
        self.assertEqual(self.codex.handles[0].steers, ["quoted steer"])
        await self.finish(self.codex.handles[0], first)

    async def test_only_one_same_revision_admission_can_be_redeemed(self) -> None:
        binding = self.binding()
        first_admission = await self.runtime.capture_submission_admission(binding.id)
        second_admission = await self.runtime.capture_submission_admission(binding.id)

        submission = await self.submit(binding, "first quote", first_admission)
        with self.assertRaisesRegex(SteerRace, "状态已变化"):
            await self.submit(binding, "second quote", second_admission)

        self.assertEqual(self.codex.handles[0].steers, [])
        await self.finish(self.codex.handles[0], submission)

    async def test_normal_steer_invalidates_preparation_admission(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")
        admission = await self.runtime.capture_submission_admission(binding.id)

        steered = await self.submit(binding, "new direction")
        with self.assertRaisesRegex(SteerRace, "状态已变化"):
            await self.submit(binding, "stale quote", admission)

        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.assertEqual(self.codex.handles[0].steers, ["new direction"])
        await self.finish(self.codex.handles[0], first)

    async def test_idle_running_idle_aba_invalidates_admission(self) -> None:
        binding = self.binding()
        stale_idle = await self.runtime.capture_submission_admission(binding.id)
        first = await self.submit(binding, "intervening")
        await self.finish(self.codex.handles[0], first)

        with self.assertRaisesRegex(SteerRace, "状态已变化"):
            await self.submit(
                self.store.get(binding.id),
                "stale quote",
                stale_idle,
            )

        self.assertEqual(len(self.codex.handles), 1)

    async def test_running_completion_invalidates_admission_without_new_turn(
        self,
    ) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")
        stale_running = await self.runtime.capture_submission_admission(binding.id)
        await self.finish(self.codex.handles[0], first)

        with self.assertRaisesRegex(SteerRace, "状态已变化"):
            await self.submit(
                self.store.get(binding.id),
                "stale quote",
                stale_running,
            )

        self.assertEqual(len(self.codex.handles), 1)

    async def test_admission_for_turn_a_never_steers_later_turn_b(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "turn A")
        stale_a = await self.runtime.capture_submission_admission(binding.id)
        await self.finish(self.codex.handles[0], first)
        second = await self.submit(self.store.get(binding.id), "turn B")

        with self.assertRaisesRegex(SteerRace, "状态已变化"):
            await self.submit(
                self.store.get(binding.id),
                "stale A quote",
                stale_a,
            )

        self.assertEqual(self.codex.handles[1].steers, [])
        await self.finish(self.codex.handles[1], second)
        self.input_received.assert_not_called()

    async def test_stop_invalidates_admission_and_rejects_prepared_input(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding, "first")
        handle = self.codex.handles[0]
        handle.complete_on_interrupt = False
        stale_running = await self.runtime.capture_submission_admission(binding.id)

        self.assertEqual(
            await self.runtime.stop(binding.id),
            StopDisposition.REQUESTED,
        )
        with self.assertRaises(ThreadStopping):
            await self.submit(binding, "stale quote", stale_running)

        self.assertEqual(handle.steers, [])
        handle.complete("interrupted")
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

    async def test_idle_stop_invalidates_prepared_start(self) -> None:
        binding = self.binding()
        stale_idle = await self.runtime.capture_submission_admission(binding.id)

        self.assertEqual(
            await self.runtime.stop(binding.id),
            StopDisposition.NOT_RUNNING,
        )
        with self.assertRaisesRegex(SteerRace, "状态已变化"):
            await self.submit(binding, "stale quote", stale_idle)

        self.assertEqual(self.codex.start_kwargs, [])
        self.assertEqual(self.codex.turn_inputs, [])

    async def test_admission_cannot_cross_bindings(self) -> None:
        first_binding = self.binding()
        second_binding = self.binding()
        first_binding = self.store.activate(
            scope_key=self.scope.key,
            binding_id=first_binding.id,
        )
        admission = await self.runtime.capture_submission_admission(first_binding.id)

        with self.assertRaisesRegex(ValueError, "another Binding"):
            await self.submit(second_binding, "wrong Binding", admission)

        self.assertEqual(self.codex.start_kwargs, [])
        self.assertEqual(self.codex.turn_inputs, [])
        self.input_received.assert_not_called()

    async def test_closed_runtime_rejects_captured_admission(self) -> None:
        binding = self.binding()
        admission = await self.runtime.capture_submission_admission(binding.id)
        self.runtime.close_admission()

        with self.assertRaises(RuntimeClosed):
            await self.submit(binding, "too late", admission)

        self.assertEqual(self.codex.start_kwargs, [])

    async def test_completion_race_never_turns_failed_steer_into_new_turn(self) -> None:
        binding = self.binding()
        first = await self.submit(binding, "first")
        self.codex.handles[0].steer_error = InvalidRequestError(-32600, "already done")

        with self.assertRaises(SteerRace):
            await self.submit(binding, "must resend")

        self.assertEqual(len(self.codex.handles), 1)
        await self.finish(self.codex.handles[0], first)

    async def test_stopping_rejects_prompt_and_stop_uses_interrupt(self) -> None:
        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.store.create_channel_binding(
            scope=self.scope,
            project_alias="test",
            creator_id="ou_user",
            task_feedback=BindingTaskFeedback(progress_card_enabled=True),
        )
        submission = await self.submit(binding)
        handle = self.codex.handles[0]
        handle.complete_on_interrupt = False
        await asyncio.sleep(0)
        self.assertTrue(observer.calls)

        self.assertEqual(
            await self.runtime.stop(binding.id),
            StopDisposition.REQUESTED,
        )
        self.assertEqual(
            self.runtime.active_turn(binding.id).state,
            ActiveState.STOPPING,
        )
        with self.assertRaises(ThreadStopping):
            await self.submit(binding, "too soon")

        handle.complete("interrupted")
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()
        self.assertEqual(handle.interrupt_count, 1)
        self.assertEqual(
            self.codex.events[-2:],
            [("interrupt", "native-1"), ("cleanup", "native-1")],
        )
        self.assertEqual(self.outcomes[0].status, "interrupted")
        self.assertTrue(self.outcomes[0].background_cleanup_requested)

    async def test_cleanup_failure_keeps_stopping_and_repeat_stop_retries(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        self.cleanup.failures.append(RuntimeError("cleanup unavailable"))

        with self.assertRaises(TerminalCleanupFailed):
            await self.runtime.stop(binding.id)

        await asyncio.sleep(0)
        active = self.runtime.active_turn(binding.id)
        self.assertIsNotNone(active)
        self.assertEqual(active.state, ActiveState.STOPPING)
        self.assertFalse(await self.runtime.wait_idle(timeout=0.01))
        with self.assertRaises(ThreadStopping):
            await self.submit(binding, "must not start or steer")
        self.assertEqual(self.codex.handles[0].interrupt_count, 1)
        self.assertEqual(self.cleanup.calls, ["native-1"])

        self.assertEqual(
            await self.runtime.stop(binding.id),
            StopDisposition.REQUESTED,
        )
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

        self.assertEqual(self.codex.handles[0].interrupt_count, 1)
        self.assertEqual(self.cleanup.calls, ["native-1", "native-1"])
        self.assertIsNone(self.runtime.active_turn(binding.id))
        self.assertTrue(self.outcomes[0].background_cleanup_requested)

    async def test_interrupt_failure_stays_stopping_and_repeat_stop_retries(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        handle = self.codex.handles[0]
        handle.interrupt_errors.append(RuntimeError("response lost"))

        with self.assertRaises(TurnInterruptFailed):
            await self.runtime.stop(binding.id)

        active = self.runtime.active_turn(binding.id)
        self.assertIsNotNone(active)
        self.assertEqual(active.state, ActiveState.STOPPING)
        self.assertEqual(self.cleanup.calls, [])
        with self.assertRaises(ThreadStopping):
            await self.submit(binding, "must not steer")

        self.assertEqual(
            await self.runtime.stop(binding.id),
            StopDisposition.REQUESTED,
        )
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

        self.assertEqual(handle.interrupt_count, 2)
        self.assertEqual(self.cleanup.calls, ["native-1"])
        self.assertTrue(self.outcomes[0].background_cleanup_requested)

    async def test_interrupt_unknown_retries_even_after_terminal_is_observed(
        self,
    ) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        handle = self.codex.handles[0]
        handle.interrupt_errors.extend(
            [RuntimeError("response lost"), RuntimeError("already terminal")]
        )

        with self.assertRaises(TurnInterruptFailed):
            await self.runtime.stop(binding.id)

        handle.complete("interrupted")

        async def wait_for_terminal() -> None:
            while not self.runtime._active[binding.id].terminal_observed:
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_for_terminal(), timeout=5)
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING") as logs:
            self.assertEqual(
                await self.runtime.stop(binding.id),
                StopDisposition.REQUESTED,
            )
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

        self.assertEqual(handle.interrupt_count, 2)
        self.assertEqual(self.cleanup.calls, ["native-1"])
        self.assertTrue(self.outcomes[0].background_cleanup_requested)
        self.assertTrue(
            any("repeat interrupt failed" in entry for entry in logs.output)
        )

    async def test_acknowledgement_failure_does_not_cancel_native_stop(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)

        async def fail_acknowledgement() -> None:
            raise RuntimeError("Feishu unavailable")

        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING") as logs:
            result = await self.runtime.stop(
                binding.id,
                acknowledge=fail_acknowledgement,
            )

        self.assertEqual(result, StopDisposition.REQUESTED)
        self.assertTrue(
            any("acknowledgement failed" in message for message in logs.output)
        )
        self.assertEqual(self.codex.handles[0].interrupt_count, 1)
        self.assertEqual(self.cleanup.calls, ["native-1"])
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

    async def test_acknowledgement_timeout_does_not_cancel_native_stop(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        acknowledgement_entered = asyncio.Event()

        async def blocked_acknowledgement() -> None:
            acknowledgement_entered.set()
            await asyncio.Event().wait()

        with patch(
            "netizen_cli.runtime.limits.STOP_ACK_ATTEMPT_TIMEOUT_SECONDS",
            0.001,
        ):
            with self.assertLogs("netizen_cli.codex_runtime", level="WARNING") as logs:
                result = await self.runtime.stop(
                    binding.id,
                    acknowledge=blocked_acknowledgement,
                )

        self.assertTrue(acknowledgement_entered.is_set())
        self.assertEqual(result, StopDisposition.REQUESTED)
        self.assertTrue(
            any("acknowledgement timed out" in message for message in logs.output)
        )
        self.assertEqual(self.codex.handles[0].interrupt_count, 1)
        self.assertEqual(self.cleanup.calls, ["native-1"])
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

    async def test_shutdown_interrupts_and_cleans_every_active_thread(self) -> None:
        first_binding = self.binding()
        second_scope = FeishuScope("cli_test", "oc_other", ScopeKind.DIRECT)
        second_binding = self.binding(second_scope)
        await self.submit(first_binding, "one")
        await self.submit(second_binding, "two")

        await self.runtime.interrupt_all()
        await self.runtime.wait_idle()

        self.assertEqual(
            self.codex.events,
            [
                ("interrupt", "native-1"),
                ("cleanup", "native-1"),
                ("interrupt", "native-2"),
                ("cleanup", "native-2"),
            ],
        )
        self.assertIsNone(self.runtime.active_turn(first_binding.id))
        self.assertIsNone(self.runtime.active_turn(second_binding.id))

    async def test_shutdown_cleanup_failure_is_logged_and_cancellable(self) -> None:
        binding = self.binding()
        await self.submit(binding)
        self.cleanup.failures.append(RuntimeError("cleanup unavailable"))

        with self.assertLogs("netizen_cli.codex_runtime", level="ERROR") as logs:
            with self.assertRaisesRegex(
                ExceptionGroup,
                "native Turn cleanups failed",
            ):
                await self.runtime.interrupt_all()

        self.assertTrue(
            any("shutdown cleanup failed" in message for message in logs.output)
        )
        active = self.runtime.active_turn(binding.id)
        self.assertIsNotNone(active)
        self.assertEqual(active.state, ActiveState.STOPPING)
        self.assertFalse(await self.runtime.wait_idle(timeout=0.01))

        await self.runtime.cancel_tasks()

        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertIsNone(self.runtime.active_turn(binding.id))

    async def test_cancel_tasks_breaks_cleanup_barrier_during_native_read(self) -> None:
        self.codex.read_gate = asyncio.Event()
        binding = self.binding()
        await self.submit(binding)
        while not self.codex.read_calls:
            await asyncio.sleep(0)
        self.cleanup.failures.append(RuntimeError("cleanup unavailable"))

        with self.assertRaises(TerminalCleanupFailed):
            await self.runtime.stop(binding.id)

        await asyncio.wait_for(self.runtime.cancel_tasks(), timeout=0.1)
        self.assertTrue(await self.runtime.wait_idle(timeout=EXPECTED_PROGRESS_TIMEOUT))
        self.assertIsNone(self.runtime.active_turn(binding.id))

    async def test_cancel_tasks_does_not_wait_for_stop_acknowledgement_lock(
        self,
    ) -> None:
        binding = self.binding()
        await self.submit(binding)
        acknowledgement_entered = asyncio.Event()
        release_acknowledgement = asyncio.Event()

        async def blocked_acknowledgement() -> None:
            acknowledgement_entered.set()
            await release_acknowledgement.wait()

        stop_task = asyncio.create_task(
            self.runtime.stop(
                binding.id,
                acknowledge=blocked_acknowledgement,
            )
        )
        await acknowledgement_entered.wait()

        await asyncio.wait_for(self.runtime.cancel_tasks(), timeout=0.1)
        self.assertIsNone(self.runtime.active_turn(binding.id))

        release_acknowledgement.set()
        self.assertEqual(await stop_task, StopDisposition.REQUESTED)
        self.assertEqual(self.codex.handles[0].interrupt_count, 1)
        self.assertEqual(self.cleanup.calls, ["native-1"])

    async def test_prompt_during_stop_acknowledgement_fails_fast(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        acknowledgement_entered = asyncio.Event()
        release_acknowledgement = asyncio.Event()

        async def blocked_acknowledgement() -> None:
            acknowledgement_entered.set()
            await release_acknowledgement.wait()

        stop_task = asyncio.create_task(
            self.runtime.stop(binding.id, acknowledge=blocked_acknowledgement)
        )
        await acknowledgement_entered.wait()

        with self.assertRaises(ThreadStopping):
            await asyncio.wait_for(
                self.submit(binding, "must reject immediately"),
                timeout=0.05,
            )

        release_acknowledgement.set()
        self.assertEqual(await stop_task, StopDisposition.REQUESTED)
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

    async def test_terminal_observation_wins_stop_race_without_cleanup(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        active = self.runtime._active[binding.id]
        active.terminal_observed = True

        self.assertEqual(
            await self.runtime.stop(binding.id),
            StopDisposition.NOT_RUNNING,
        )
        self.assertEqual(self.codex.handles[0].interrupt_count, 0)
        self.assertEqual(self.cleanup.calls, [])

        self.codex.handles[0].complete()
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

    async def test_stop_acknowledgement_precedes_racing_natural_completion(
        self,
    ) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        handle = self.codex.handles[0]
        acknowledgement_entered = asyncio.Event()
        release_acknowledgement = asyncio.Event()

        async def acknowledge() -> None:
            acknowledgement_entered.set()
            await release_acknowledgement.wait()

        stop_task = asyncio.create_task(
            self.runtime.stop(binding.id, acknowledge=acknowledge)
        )
        await acknowledgement_entered.wait()
        handle.complete()
        submission.release_receipt_attempt()

        async def wait_until_terminal_is_observed() -> None:
            while not self.runtime._active[binding.id].terminal_observed:
                await asyncio.sleep(0)

        try:
            await asyncio.wait_for(wait_until_terminal_is_observed(), timeout=EXPECTED_PROGRESS_TIMEOUT)
        except TimeoutError:
            active = self.runtime._active[binding.id]
            self.fail(
                "native completion was not observed while acknowledgement was "
                f"blocked; reads={self.codex.read_calls!r}, "
                f"consumer_done={active.task.done() if active.task else None}"
            )
        self.assertEqual(self.outcomes, [])
        self.assertFalse(stop_task.done())

        release_acknowledgement.set()
        stop_result = await stop_task
        self.assertEqual(stop_result, StopDisposition.NOT_RUNNING)
        await self.runtime.wait_idle()

        self.assertEqual(handle.interrupt_count, 0)
        self.assertEqual(self.cleanup.calls, [])
        self.assertEqual(len(self.outcomes), 1)
        self.assertEqual(self.outcomes[0].status, "completed")

    async def test_terminal_releases_binding_before_receipt_or_final_delivery(self) -> None:
        delivery_entered = asyncio.Event()
        release_delivery = asyncio.Event()

        async def blocked_delivery(outcome: TurnOutcome) -> None:
            self.outcomes.append(outcome)
            delivery_entered.set()
            await release_delivery.wait()

        self.runtime.set_completion_handler(blocked_delivery)
        binding = self.binding()
        submission = await self.submit(binding)
        self.codex.handles[0].complete()
        await asyncio.sleep(0)

        self.assertIsNone(self.runtime.active_turn(binding.id))
        self.assertFalse(delivery_entered.is_set())
        submission.release_receipt_attempt()
        await delivery_entered.wait()
        self.assertIsNone(self.runtime.active_turn(binding.id))
        release_delivery.set()
        await self.runtime.wait_idle()

    async def test_immediate_completion_is_held_behind_receipt_barrier(self) -> None:
        self.codex.complete_immediately = True
        binding = self.binding()

        submission = await self.submit(binding)
        await asyncio.sleep(0)

        self.assertEqual(self.outcomes, [])
        self.assertIsNone(self.runtime.active_turn(binding.id))
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()
        self.assertEqual(len(self.outcomes), 1)
        self.assertEqual(self.codex.handles[0].stream_calls, 1)
        self.assertIsNone(self.runtime.context_window_usage(binding.id))

    async def test_idle_metadata_then_exact_running_turn_continues_lightweight_polling(self) -> None:
        self.codex.read_statuses.extend(["idle", "active"])
        binding = self.binding()
        submission = await self.submit(binding)
        submission.release_receipt_attempt()

        async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
            while len(self.codex.read_calls) < 3:
                await asyncio.sleep(0)
        self.codex.handles[0].complete(response="done")
        await self.runtime.wait_idle()

        self.assertEqual(
            self.codex.read_calls[:3],
            [(submission.thread_id, include_turns) for include_turns in (False, True, False)],
        )
        self.assertEqual(self.outcomes[0].final_response, "done")

    async def test_transient_empty_rollout_read_is_retried(self) -> None:
        self.codex.complete_immediately = True
        self.codex.read_errors.append(InternalRpcError(-32603, "rollout is empty"))
        binding = self.binding()

        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING") as logs:
            submission = await self.submit(binding)
            submission.release_receipt_attempt()
            await self.runtime.wait_idle()

        self.assertEqual(
            self.codex.read_calls,
            [(submission.thread_id, False), (submission.thread_id, True)],
        )
        self.assertEqual(self.codex.resume_calls, [])
        self.assertIn("native Thread read unavailable", logs.output[0])
        self.assertIsNone(self.outcomes[0].error)
        self.assertEqual(self.outcomes[0].final_response, "done:turn-1")

    async def test_internal_read_errors_exhaust_three_reads_without_resume_or_background_io(
        self,
    ) -> None:
        self.codex.read_errors.extend(
            InternalRpcError(-32603, f"metadata unavailable {index}")
            for index in range(4)
        )
        binding = self.binding()
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            submission = await self.submit(binding)
            submission.release_receipt_attempt()
            await self.runtime.wait_idle()

        self.assertEqual(
            self.codex.read_calls,
            [(submission.thread_id, False)] + [(submission.thread_id, True)] * 3,
        )
        self.assertEqual(self.codex.resume_calls, [])
        self.assertEqual(
            self.runtime.active_turn(binding.id).state,
            ActiveState.OBSERVATION_UNAVAILABLE,
        )
        self.assertEqual(len(self.outcomes), 1)
        self.assertIsInstance(self.outcomes[0], TurnObservationUnavailableOutcome)
        reads = list(self.codex.read_calls)
        await asyncio.sleep(0.01)
        self.assertEqual(self.codex.read_calls, reads)
        self.assertEqual(self.codex.resume_calls, [])

    async def test_internal_read_then_not_loaded_uses_one_resume_within_three_recovery_io(
        self,
    ) -> None:
        self.codex.read_errors.append(InternalRpcError(-32603, "metadata unavailable"))
        self.codex.read_statuses.append("notLoaded")
        binding = self.binding()
        operations = []
        native_read = FakeThread.read
        native_resume = self.codex.thread_resume

        async def read(thread, *, include_turns=False):
            operations.append("read_full" if include_turns else "read_metadata")
            return await native_read(thread, include_turns=include_turns)

        async def resume(thread_id, **kwargs):
            operations.append("resume")
            thread = await native_resume(thread_id, **kwargs)
            self.codex.handles[0].complete()
            return thread

        with (
            patch.object(FakeThread, "read", read),
            patch.object(self.codex, "thread_resume", resume),
            self.assertLogs("netizen_cli.codex_runtime", level="WARNING"),
        ):
            submission = await self.submit(binding)
            submission.release_receipt_attempt()
            await self.runtime.wait_idle()

        self.assertEqual(
            operations, ["read_metadata", "read_full", "resume", "read_full"]
        )
        self.assertEqual(
            self.codex.resume_calls,
            [(submission.thread_id, {"include_turns": False})],
        )
        self.assertIsNone(self.runtime.active_turn(binding.id))
        self.assertEqual(len(self.outcomes), 1)
        self.assertIsNone(self.outcomes[0].error)
        self.assertEqual(self.outcomes[0].turn_id, submission.turn_id)
        self.assertEqual(self.outcomes[0].final_response, "done:turn-1")

    async def test_occupied_thread_during_turn_recovery_preserves_active_identity(
        self,
    ) -> None:
        binding = self.binding()
        self.codex.read_errors.append(InternalRpcError(-32603, "metadata unavailable"))
        self.codex.read_statuses.append("notLoaded")
        self.codex.resume_errors.append(InvalidRequestError(
            -32600, "thread native-1 already has an active writer",
        ))

        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            submission = await self.submit(binding)
            submission.release_receipt_attempt()
            await self.runtime.wait_idle()

        active = self.runtime.active_turn(binding.id)
        self.assertEqual(active.state, ActiveState.OBSERVATION_UNAVAILABLE)
        self.assertEqual(active.turn_id, submission.turn_id)
        self.assertEqual(active.thread_id, submission.thread_id)
        self.assertEqual(self.codex.resume_calls, [
            (submission.thread_id, {"include_turns": False}),
        ])
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(len(self.outcomes), 1)
        self.assertIsInstance(self.outcomes[0], TurnObservationUnavailableOutcome)
        self.assertEqual(self.outcomes[0].turn_id, submission.turn_id)
        self.assertTrue(self.runtime._accepting)
        self.assertEqual(self.cleanup.calls, [])
        self.codex.full_read_errors.extend(
            InternalRpcError(-32603, "history remains unavailable") for _ in range(3)
        )
        with self.assertRaises(TurnObservationUnavailable):
            await self.runtime.capture_submission_admission(binding.id)

    async def test_paginated_full_read_retries_known_materialization_errors_without_resume(
        self,
    ) -> None:
        self.codex.complete_immediately = True
        for operation in ("list_turns", "list_items"):
            with self.subTest(operation=operation):
                self.codex.read_calls.clear()
                self.codex.full_read_errors.clear()
                self.codex.full_read_errors.append(
                    MethodNotFoundError(-32601, f"{operation} is not supported yet")
                )
                binding = self.binding()
                with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
                    submission = await self.submit(binding)
                    submission.release_receipt_attempt()
                    await self.runtime.wait_idle()

                self.assertEqual(
                    self.codex.read_calls,
                    [(submission.thread_id, False)] + [(submission.thread_id, True)] * 2,
                )
                self.assertEqual(self.codex.resume_calls, [])
                self.assertIsNone(self.runtime.active_turn(binding.id))
                self.assertIsInstance(self.outcomes[-1], TurnOutcome)
                self.assertIsNone(self.outcomes[-1].error)
                self.assertEqual(self.outcomes[-1].turn_id, submission.turn_id)

    async def test_paginated_full_read_errors_exhaust_bounded_recovery_and_stop_io(
        self,
    ) -> None:
        for operation in ("list_turns", "list_items"):
            with self.subTest(operation=operation):
                self.codex.read_calls.clear()
                self.codex.full_read_errors.clear()
                self.codex.full_read_errors.extend(
                    MethodNotFoundError(-32601, f"{operation} is not supported yet")
                    for _ in range(4)
                )
                binding = self.binding()
                with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
                    submission = await self.submit(binding)
                    submission.release_receipt_attempt()
                    await self.runtime.wait_idle()

                self.assertEqual(
                    self.codex.read_calls,
                    [(submission.thread_id, False)] + [(submission.thread_id, True)] * 4,
                )
                self.assertEqual(self.codex.resume_calls, [])
                self.assertEqual(
                    self.runtime.active_turn(binding.id).state,
                    ActiveState.OBSERVATION_UNAVAILABLE,
                )
                self.assertIsInstance(self.outcomes[-1], TurnObservationUnavailableOutcome)
                reads = list(self.codex.read_calls)
                await asyncio.sleep(0.01)
                self.assertEqual(self.codex.read_calls, reads)
                self.assertEqual(self.codex.resume_calls, [])

    async def test_unclassified_method_missing_read_errors_fail_without_retry_or_resume(
        self,
    ) -> None:
        cases = (
            (False, -32601, "list_turns is not supported yet"),
            (True, -32601, "thread/items/list is not supported yet"),
            (True, -32602, "list_items is not supported yet"),
        )
        for include_turns, code, message in cases:
            with self.subTest(include_turns=include_turns, code=code, message=message):
                self.codex.read_calls.clear()
                errors = self.codex.full_read_errors if include_turns else self.codex.read_errors
                errors.append(MethodNotFoundError(code, message))
                binding = self.binding()
                with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
                    submission = await self.submit(binding)
                    submission.release_receipt_attempt()
                    await self.runtime.wait_idle()

                expected = [(submission.thread_id, False)]
                if include_turns:
                    expected.append((submission.thread_id, True))
                self.assertEqual(self.codex.read_calls, expected)
                self.assertEqual(self.codex.resume_calls, [])
                self.assertEqual(
                    self.runtime.active_turn(binding.id).state,
                    ActiveState.OBSERVATION_UNAVAILABLE,
                )
                self.assertIsInstance(self.outcomes[-1], TurnObservationUnavailableOutcome)

    async def test_single_read_failure_recovers_without_public_state_change(
        self,
    ) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        submission.release_receipt_attempt()

        async def initial_exact_view_ready() -> bool:
            active = self.runtime._active.get(binding.id)
            return active is not None and active.in_progress_observed

        while not await initial_exact_view_ready():
            await asyncio.sleep(0)
        before = self.runtime.binding_runtime_snapshot(binding.id)
        self.codex.read_errors.append(TransportClosedError("one read failure"))

        while not self.codex.resume_calls:
            await asyncio.sleep(0)
        await asyncio.sleep(0)

        after = self.runtime.binding_runtime_snapshot(binding.id)
        self.assertEqual(after.turn.state, ActiveState.RUNNING)
        self.assertEqual(after.activity_revision, before.activity_revision)
        self.assertFalse(
            any(
                isinstance(outcome, TurnObservationUnavailableOutcome)
                for outcome in self.outcomes
            )
        )
        admission = await self.runtime.capture_submission_admission(binding.id)
        steered = await self.submit(
            self.store.get(binding.id),
            "continue after retry",
            admission,
        )
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.codex.handles[0].complete(response="recovered")
        await self.runtime.wait_idle()
        self.assertEqual(self.outcomes[-1].final_response, "recovered")

    async def test_terminal_materialization_failure_never_enters_recovery(
        self,
    ) -> None:
        self.codex.complete_immediately = True
        self.codex.omit_agent_items_full_reads = 1
        self.codex.read_errors_by_call[3] = InternalRpcError(
            -32603,
            "terminal response projection unavailable",
        )
        binding = self.binding()

        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            submission = await self.submit(binding)
            submission.release_receipt_attempt()
            await self.runtime.wait_idle()

        self.assertEqual(len(self.outcomes), 1)
        self.assertIsInstance(self.outcomes[0], TurnOutcome)
        self.assertIsNone(self.outcomes[0].error)
        self.assertIsNone(self.outcomes[0].final_response)
        self.assertIsNone(self.runtime.active_turn(binding.id))

    async def test_bounded_failure_becomes_unavailable_and_stops_io(self) -> None:
        self.codex.read_errors.extend(
            TransportClosedError(f"read failure {index}")
            for index in range(3)
        )
        binding = self.binding()
        submission = await self.submit(binding)
        submission.release_receipt_attempt()

        while True:
            active = self.runtime.active_turn(binding.id)
            if (
                active is not None
                and active.state is ActiveState.OBSERVATION_UNAVAILABLE
            ):
                break
            await asyncio.sleep(0)
        await self.runtime.wait_idle()
        reads = len(self.codex.read_calls)
        resumes = len(self.codex.resume_calls)
        await asyncio.sleep(0.01)

        self.assertEqual(len(self.codex.read_calls), reads)
        self.assertEqual(len(self.codex.resume_calls), resumes)
        self.assertIsNotNone(self.runtime.active_turn(binding.id))
        notices = [
            outcome
            for outcome in self.outcomes
            if isinstance(outcome, TurnObservationUnavailableOutcome)
        ]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].turn_id, submission.turn_id)

    async def test_unavailable_manual_recheck_restores_inprogress_turn(self) -> None:
        self.codex.read_errors.extend(
            TransportClosedError(f"read failure {index}")
            for index in range(3)
        )
        binding = self.binding()
        submission = await self.submit(binding)
        submission.release_receipt_attempt()

        while True:
            snapshot = self.runtime.binding_runtime_snapshot(binding.id)
            if (
                snapshot.turn is not None
                and snapshot.turn.state is ActiveState.OBSERVATION_UNAVAILABLE
            ):
                break
            await asyncio.sleep(0)
        await self.runtime.recheck_turn_exact(
            binding.id,
            expected_activity_revision=snapshot.activity_revision,
            expected_turn_id=submission.turn_id,
        )
        while self.runtime.active_turn(binding.id).state is not ActiveState.RUNNING:
            await asyncio.sleep(0)

        admission = await self.runtime.capture_submission_admission(binding.id)
        steered = await self.submit(
            self.store.get(binding.id),
            "continue after manual recheck",
            admission,
        )
        self.assertEqual(steered.disposition, SubmitDisposition.STEERED)
        self.codex.handles[0].complete(response="manual recovery done")
        await self.runtime.wait_idle()
        self.assertEqual(self.outcomes[-1].final_response, "manual recovery done")

    async def test_unavailable_manual_recheck_confirms_terminal(self) -> None:
        self.codex.read_errors.extend(
            TransportClosedError(f"read failure {index}")
            for index in range(3)
        )
        binding = self.binding()
        submission = await self.submit(binding)
        submission.release_receipt_attempt()

        while True:
            snapshot = self.runtime.binding_runtime_snapshot(binding.id)
            if (
                snapshot.turn is not None
                and snapshot.turn.state is ActiveState.OBSERVATION_UNAVAILABLE
            ):
                break
            await asyncio.sleep(0)
        self.codex.handles[0].complete(response="finished while unobserved")
        await self.runtime.recheck_turn_exact(
            binding.id,
            expected_activity_revision=snapshot.activity_revision,
            expected_turn_id=submission.turn_id,
        )
        await self.runtime.wait_idle()

        self.assertIsNone(self.runtime.active_turn(binding.id))
        self.assertEqual(self.outcomes[-1].final_response, "finished while unobserved")

    async def test_retryable_overload_keeps_active_slot_until_exact_terminal(self) -> None:
        self.codex.complete_immediately = True
        self.codex.read_errors.append(ServerBusyError(-32001, "server overloaded"))
        self.codex.read_gate = asyncio.Event()
        binding = self.binding()

        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING"):
            submission = await self.submit(binding)
            try:
                while len(self.codex.read_calls) < 2:
                    await asyncio.sleep(0)
                self.assertIsNotNone(self.runtime.active_turn(binding.id))
                self.assertEqual(len(self.codex.handles), 1)
            finally:
                self.codex.read_gate.set()
            submission.release_receipt_attempt()
            await self.runtime.wait_idle()

        self.assertIsNone(self.outcomes[0].error)
        self.assertEqual(self.outcomes[0].turn_id, submission.turn_id)

    async def test_failed_native_turn_is_delivered_as_an_error(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)

        self.codex.handles[0].fail("native failure")
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

        self.assertIsInstance(self.outcomes[0].error, RuntimeError)
        self.assertIn("native failure", str(self.outcomes[0].error))
        self.assertIsNone(self.runtime.active_turn(binding.id))

        follow_up = await self.submit(self.store.get(binding.id), "continue")
        self.assertEqual(follow_up.thread_id, submission.thread_id)
        self.codex.handles[-1].complete(response="continued")
        follow_up.release_receipt_attempt()
        await self.runtime.wait_idle()
        self.assertEqual(self.outcomes[-1].final_response, "continued")

    async def test_interruption_recheck_uses_latest_exact_status_without_releasing_early(self) -> None:
        binding = self.binding()
        real_sleep = asyncio.sleep
        for recovered_status, recovery in (
            ("interrupted", False), ("inProgress", False), ("completed", False), ("failed", False),
            ("interrupted", True),
        ):
            with self.subTest(recovered_status=recovered_status, recovery=recovery):
                recovery_entered = asyncio.Event()
                release_recovery = asyncio.Event()
                native_read = FakeThread.read
                full_reads = 0

                async def read(thread, *, include_turns=False):
                    nonlocal full_reads
                    response = await native_read(thread, include_turns=include_turns)
                    if include_turns:
                        full_reads += 1
                    if include_turns and full_reads == 1:
                        record = self.codex.handles[-1].record
                        response.thread.status.root.type = "idle"
                        response.thread.turns = [SimpleNamespace(
                            **{**vars(record), "status": FakeStatus("interrupted"), "completed_at": 2, "items": []},
                        )]
                    elif not include_turns and full_reads == 0:
                        response.thread.status.root.type = "idle"
                    return response

                async def sleep(delay):
                    if delay == 2:
                        recovery_entered.set()
                        await release_recovery.wait()
                    else:
                        await real_sleep(delay)

                outcomes_before = len(self.outcomes)
                with (
                    patch.object(FakeThread, "read", read),
                    patch("netizen_cli.runtime.limits.INTERRUPTION_CONFIRMATION_SECONDS", 2),
                    patch("asyncio.sleep", side_effect=sleep) as sleep_mock,
                    patch.object(self.store, "release_scheduled_initial_turn", wraps=self.store.release_scheduled_initial_turn) as release_initial,
                ):
                    submission = await self.submit(binding)
                    handle = self.codex.handles[-1]
                    if recovery:
                        self.codex.read_errors.append(InternalRpcError(-32603, "temporary history outage"))
                    submission.release_receipt_attempt()
                    try:
                        await asyncio.wait_for(recovery_entered.wait(), 1)
                        active = self.runtime.active_turn(binding.id)
                        self.assertEqual(active.turn_id, submission.turn_id)
                        self.assertFalse(self.runtime._active[binding.id].terminal_observed)
                        self.assertEqual(len(self.outcomes), outcomes_before)
                        release_initial.assert_not_called()
                        self.assertEqual(handle.stream_calls, 0)
                        self.assertEqual(full_reads, 1)
                        async with asyncio.timeout(1):
                            async with self.runtime._lock(binding.id):
                                pass
                        if recovered_status == "failed":
                            handle.fail("confirmed native failure")
                        elif recovered_status != "inProgress":
                            handle.complete(status=recovered_status, response="same exact Turn completed")
                        release_recovery.set()
                        if recovered_status == "inProgress":
                            async with asyncio.timeout(1):
                                while not self.runtime._active[binding.id].in_progress_observed:
                                    await real_sleep(0)
                            self.assertEqual(self.runtime.active_turn(binding.id).turn_id, submission.turn_id)
                            self.assertEqual(len(self.outcomes), outcomes_before)
                            release_initial.assert_not_called()
                            handle.complete(response="same exact Turn completed")
                        self.assertTrue(await self.runtime.wait_idle(timeout=1))
                    finally:
                        release_recovery.set()
                    self.assertEqual(sum(call.args == (2,) for call in sleep_mock.await_args_list), 1)
                    release_initial.assert_called_once_with(binding.id, submission.turn_id, opening_run_id=None)
                self.assertEqual(len(self.outcomes), outcomes_before + 1)
                self.assertEqual(self.outcomes[-1].turn_id, submission.turn_id)
                self.assertEqual(self.outcomes[-1].status, "completed" if recovered_status == "inProgress" else recovered_status)
                self.assertIsNone(self.runtime.active_turn(binding.id))
                self.assertEqual(handle.interrupt_count, 0)
                self.assertEqual(self.cleanup.calls, [])

    async def test_failed_interruption_recheck_keeps_bounded_recovery_without_fallback(self) -> None:
        native_read = FakeThread.read
        real_sleep = asyncio.sleep
        for failure in ("missing", "read-error", "wrong-thread"):
            with self.subTest(failure=failure):
                binding = self.binding()
                full_reads = 0

                async def read(thread, *, include_turns=False):
                    nonlocal full_reads
                    response = await native_read(thread, include_turns=include_turns)
                    response.thread.status.root.type = "idle"
                    if include_turns:
                        full_reads += 1
                        if full_reads == 1:
                            response.thread.turns = [SimpleNamespace(
                                id=self.codex.handles[-1].id, status=FakeStatus("interrupted"), items=[],
                            )]
                        elif failure == "read-error":
                            raise InternalRpcError(-32603, "history unavailable")
                        elif failure == "wrong-thread":
                            response.thread.id = "other-thread"
                        else:
                            response.thread.turns = []
                    return response

                async def sleep(delay):
                    await real_sleep(0 if delay == 2 else delay)

                with (
                    patch.object(FakeThread, "read", read),
                    patch("netizen_cli.runtime.limits.INTERRUPTION_CONFIRMATION_SECONDS", 2),
                    patch("asyncio.sleep", side_effect=sleep) as sleep_mock,
                    patch.object(self.store, "release_scheduled_initial_turn", wraps=self.store.release_scheduled_initial_turn) as release_initial,
                ):
                    submission = await self.submit(binding)
                    submission.release_receipt_attempt()
                    self.assertTrue(await self.runtime.wait_idle(timeout=1))
                    self.assertEqual(full_reads, 2 if failure == "wrong-thread" else 5)
                    self.assertEqual(sum(call.args == (2,) for call in sleep_mock.await_args_list), 1)
                    active = self.runtime.active_turn(binding.id)
                    self.assertEqual(active.state, ActiveState.OBSERVATION_UNAVAILABLE)
                    self.assertEqual(active.turn_id, submission.turn_id)
                    self.assertFalse(self.runtime._active[binding.id].terminal_observed)
                    self.assertIsInstance(self.outcomes[-1], TurnObservationUnavailableOutcome)
                    release_initial.assert_not_called()
                self.assertEqual(self.codex.handles[-1].stream_calls, 0)
                self.assertEqual(self.codex.handles[-1].interrupt_count, 0)
                self.assertEqual(self.cleanup.calls, [])
                await self.runtime.cancel_tasks()

    async def test_recovery_interruption_confirmation_keeps_read_and_time_budgets(self) -> None:
        real_sleep = asyncio.sleep
        # The last-read budget is bounded by the native IO count alone, so its
        # recovery window keeps the production default and scheduling jitter
        # cannot truncate the bounded reads. The timeout budget must end
        # through the real confirmation sleep instead, so only that subTest
        # shrinks the window below the patched confirmation delay.
        budgets = (("last-read", 5.0), ("timeout", 0.5))
        for budget, recovery_window in budgets:
            with self.subTest(budget=budget):
                binding = self.binding()
                before = len(self.codex.read_calls)
                self.codex.read_errors.extend(
                    InternalRpcError(-32603, "history unavailable")
                    for _ in range(3 if budget == "last-read" else 1)
                )
                with (
                    patch("netizen_cli.runtime.limits.INTERRUPTION_CONFIRMATION_SECONDS", 2),
                    patch("netizen_cli.runtime.limits.TURN_OBSERVATION_RECOVERY_TIMEOUT_SECONDS", recovery_window),
                    patch("asyncio.sleep", wraps=real_sleep) as sleep_mock,
                    patch.object(self.store, "release_scheduled_initial_turn", wraps=self.store.release_scheduled_initial_turn) as release_initial,
                ):
                    submission = await self.submit(binding)
                    self.codex.handles[-1].complete(status="interrupted")
                    submission.release_receipt_attempt()
                    self.assertTrue(await self.runtime.wait_idle(timeout=1))
                    self.assertEqual(len(self.codex.read_calls) - before, 4 if budget == "last-read" else 2)
                    self.assertEqual(sum(call.args == (2,) for call in sleep_mock.await_args_list), 0 if budget == "last-read" else 1)
                    self.assertEqual(self.runtime.active_turn(binding.id).state, ActiveState.OBSERVATION_UNAVAILABLE)
                    self.assertFalse(self.runtime._active[binding.id].terminal_observed)
                    release_initial.assert_not_called()
                await self.runtime.cancel_tasks()

    async def test_scheduled_interruption_recheck_preserves_exact_identity(self) -> None:
        binding = self.binding()
        self.store.assign_native_thread_id(binding.id, "scheduled-thread")
        real_sleep = asyncio.sleep

        def view(status):
            return SimpleNamespace(thread=SimpleNamespace(
                id="scheduled-thread",
                status=SimpleNamespace(root=SimpleNamespace(type="active" if status == "inProgress" else "idle")),
                turns=[SimpleNamespace(id="initial-turn", status=FakeStatus(status))],
            ))

        for confirmed, error_code in (
            ("interrupted", None), ("inProgress", None), ("completed", None), ("failed", None),
            ("missing", "turn_unavailable"), ("wrong-thread", "identity_mismatch"),
            ("read-error", "read_unavailable"),
        ):
            with self.subTest(confirmed=confirmed):
                second = view(confirmed)
                if confirmed == "missing":
                    second.thread.turns = []
                elif confirmed == "wrong-thread":
                    second.thread.id = "other-thread"
                elif confirmed == "read-error":
                    second = InternalRpcError(-32603, "history unavailable")
                read = AsyncMock(side_effect=[view("interrupted"), second])

                async def sleep(delay):
                    self.assertEqual(delay, 2)
                    self.assertFalse(self.runtime._lock(binding.id).locked())
                    await real_sleep(0)

                with (
                    patch("netizen_cli.runtime.codex.state.AsyncThread", return_value=SimpleNamespace(read=read)),
                    patch("netizen_cli.runtime.limits.INTERRUPTION_CONFIRMATION_SECONDS", 2),
                    patch("asyncio.sleep", side_effect=sleep) as sleep_mock,
                ):
                    if error_code:
                        with self.assertRaises(ScheduledTurnReadError) as caught:
                            await self.runtime.read_scheduled_turn(binding.id, "initial-turn")
                        self.assertEqual(caught.exception.code, error_code)
                    else:
                        self.assertEqual(await self.runtime.read_scheduled_turn(binding.id, "initial-turn"), confirmed)
                    sleep_mock.assert_awaited_once_with(2)
                self.assertEqual(read.await_count, 2)
                self.assertTrue(all(call.kwargs == {"include_turns": True} for call in read.await_args_list))
        self.assertEqual(self.codex.resume_calls, [])
        self.assertEqual(self.codex.handles, [])

    async def test_exact_terminals_are_authoritative_under_all_known_thread_states(self) -> None:
        binding = self.binding()
        for thread_status in ("systemError", "notLoaded", "idle", "active"):
            for turn_status in ("failed", "completed", "interrupted"):
                with self.subTest(thread=thread_status, turn=turn_status):
                    submission = await self.submit(binding)
                    handle = self.codex.handles[-1]
                    if turn_status == "failed":
                        handle.fail("backend unavailable", "serverOverloaded")
                    else:
                        if turn_status == "interrupted":
                            handle.record.error = TurnError.model_validate({
                                "message": "stopped after repeated denials",
                                "codexErrorInfo": "tooManyDenials",
                            })
                        handle.complete(status=turn_status)
                    self.codex.read_statuses.extend([thread_status] * 2)
                    submission.release_receipt_attempt()
                    await self.runtime.wait_idle()

                    outcome = self.outcomes[-1]
                    self.assertIsInstance(outcome, TurnOutcome)
                    self.assertEqual(outcome.status, turn_status)
                    self.assertEqual(outcome.turn_id, submission.turn_id)
                    self.assertIsNone(self.runtime.active_turn(binding.id))
                    if turn_status == "failed":
                        self.assertIn("backend unavailable", str(outcome.error))
                        self.assertIn("serverOverloaded", str(outcome.error))
                    else:
                        self.assertIsNone(outcome.error)
                        if turn_status == "interrupted":
                            self.assertIs(outcome.result.error, handle.record.error)
                    self.assertEqual(len(self.codex.start_kwargs), 1)

    async def test_system_error_without_exact_terminal_stays_unavailable_with_reason(self) -> None:
        self.codex.read_statuses.extend(["systemError"] * 5)
        binding = self.binding()
        submission = await self.submit(binding)
        submission.release_receipt_attempt()
        with self.assertLogs("netizen_cli.codex_runtime", level="WARNING") as logs:
            await self.runtime.wait_idle()
        self.assertEqual(self.runtime.active_turn(binding.id).state, ActiveState.OBSERVATION_UNAVAILABLE)
        self.assertIsInstance(self.outcomes[-1], TurnObservationUnavailableOutcome)
        self.assertIn("systemError", str(self.outcomes[-1].error))
        self.assertIn("inProgress", str(self.outcomes[-1].error))
        self.assertIn(submission.turn_id, " ".join(logs.output))
        self.assertEqual(self.codex.resume_calls, [])
        self.assertEqual(len(self.codex.handles), 1)

    async def test_parked_command_stays_running_until_the_typed_unknown_notice(self):
        from netizen_cli.runtime.codex.reply_events import CodexReplyEvents
        from netizen_cli.channel.reply_events import PresentationKey
        from tests.support.channel_fixtures import channel_fixture
        from tests.support.channel_messages import FakeMessage
        from tests.support.process_transport import ProcessTransport

        observer = FakeTurnPlanObserver()
        self.runtime._turn_plan_observer = observer
        binding = self.binding()
        submission = await self.submit(binding)
        observer.append_activity(thread_id=submission.thread_id, turn_id=submission.turn_id,
            event=TurnActivityEvent("read", TurnActivityKind.COMMAND, TurnActivityStatus.IN_PROGRESS, 1, text="Read"))
        self.codex.read_errors.extend(InternalRpcError(-32603, "history unavailable") for _ in range(4))
        try:
            async with asyncio.timeout(EXPECTED_PROGRESS_TIMEOUT):
                while self.runtime.active_turn(binding.id).state is not ActiveState.OBSERVATION_UNAVAILABLE:
                    await asyncio.sleep(0)
            key = PresentationKey(binding.id, submission.thread_id, submission.turn_id)
            origin = FakeMessage("work", message_id="in")
            events = CodexReplyEvents(codex_channel_modules(self.runtime), CodexOrdinarySessions(self.runtime))
            opened = events.opened(key, origin, BindingTaskFeedback(), reply=AsyncMock(), reply_partial=AsyncMock())
            snapshot = opened.observe().snapshot
            self.assertEqual(snapshot.state, ActiveState.OBSERVATION_UNAVAILABLE)
            self.assertEqual(len(snapshot.process_items), 1)
            self.assertFalse(self.outcomes)
            async with channel_fixture() as fx:
                wire = ProcessTransport([])
                presenter = fx.app._progress_cards
                presenter._process_port = wire.port
                await presenter.open(opened)
                writer = presenter._process[key]
                await asyncio.wait_for(writer.ready.wait(), EXPECTED_PROGRESS_TIMEOUT)
                self.assertFalse(wire.completed)
                submission.release_receipt_attempt()
                await self.runtime.wait_idle()
                # The runtime delivers from its own observer task.
                await asyncio.create_task(fx.app.handle_ordinary_completion(replace(self.outcomes[-1], origin=origin)))
                await asyncio.wait_for(writer.task, EXPECTED_PROGRESS_TIMEOUT)
                wire.assert_retained_completion(self, "timeout")
        finally:
            submission.release_receipt_attempt()
            await self.runtime.wait_idle()
        self.assertIsInstance(self.outcomes[-1], TurnObservationUnavailableOutcome)

    async def _park_turn_for_recovery(self, binding):
        submission = await self.submit(binding)
        self.codex.read_errors.extend(
            InternalRpcError(-32603, "temporary history outage") for _ in range(4)
        )
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()
        self.assertEqual(self.runtime.active_turn(binding.id).state, ActiveState.OBSERVATION_UNAVAILABLE)
        return submission

    async def test_recheck_reports_original_failure_once_and_releases_same_thread(self) -> None:
        binding = self.binding()
        submission = await self._park_turn_for_recovery(binding)
        self.codex.handles[0].fail("authentication expired", "unauthorized")
        self.codex.read_statuses.append("systemError")
        snapshot = self.runtime.binding_runtime_snapshot(binding.id)
        await self.runtime.recheck_turn_exact(
            binding.id, expected_activity_revision=snapshot.activity_revision,
            expected_turn_id=submission.turn_id,
        )
        await self.runtime.wait_idle()
        self.assertIsNone(self.runtime.active_turn(binding.id))
        self.assertEqual(len(self.outcomes), 2)
        self.assertEqual(self.outcomes[-1].status, "failed")
        self.assertIn("authentication expired", str(self.outcomes[-1].error))
        self.assertIn("unauthorized", str(self.outcomes[-1].error))
        with self.assertRaises(ThreadActivityChanged):
            await self.runtime.recheck_turn_exact(
                binding.id, expected_activity_revision=snapshot.activity_revision,
                expected_turn_id=submission.turn_id,
            )
        follow_up = await self.submit(binding, "continue")
        self.assertEqual(follow_up.thread_id, submission.thread_id)
        await self.finish(self.codex.handles[-1], follow_up)

    async def test_new_message_recovers_failed_turn_and_starts_once_in_same_thread(self) -> None:
        binding = self.binding()
        original = await self._park_turn_for_recovery(binding)
        self.codex.handles[0].fail("context limit exceeded")
        self.codex.read_statuses.append("systemError")

        follow_up = await self.submit(binding, "continue with a smaller task")
        self.assertEqual(follow_up.disposition, SubmitDisposition.STARTED)
        self.assertEqual(follow_up.thread_id, original.thread_id)
        self.assertEqual(len(self.codex.handles), 2)
        await self.finish(self.codex.handles[-1], follow_up)
        failed = [o for o in self.outcomes if isinstance(o, TurnOutcome) and o.status == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertIn("context limit exceeded", str(failed[0].error))
        self.assertEqual(failed[0].turn_id, original.turn_id)

    async def test_new_message_recovers_running_turn_and_steers_exact_original(self) -> None:
        binding = self.binding()
        original = await self._park_turn_for_recovery(binding)
        admission = await self.runtime.capture_submission_admission(binding.id)
        follow_up = await self.submit(binding, "continue", admission)
        self.assertEqual(follow_up.disposition, SubmitDisposition.STEERED)
        self.assertEqual(follow_up.turn_id, original.turn_id)
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(self.codex.handles[0].steers, ["continue"])
        await self.finish(self.codex.handles[0], original)

    async def test_new_message_still_unknown_reports_cause_without_replay_or_duplicate_notice(self) -> None:
        binding = self.binding()
        await self._park_turn_for_recovery(binding)
        self.codex.full_read_errors.extend(
            InternalRpcError(-32603, "history store offline") for _ in range(3)
        )
        with self.assertRaisesRegex(TurnObservationUnavailable, "history store offline"):
            await self.submit(binding, "continue")
        await self.runtime.wait_idle()
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(self.codex.handles[0].steers, [])
        self.assertEqual(len(self.outcomes), 1)
        reads = len(self.codex.read_calls)
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.codex.read_calls), reads)

    async def test_concurrent_message_checks_share_one_observer_and_cancellation_is_local(self) -> None:
        binding = self.binding()
        original = await self._park_turn_for_recovery(binding)
        self.codex.read_gate = asyncio.Event()
        reads = len(self.codex.read_calls)
        first = asyncio.create_task(self.runtime.capture_submission_admission(binding.id))
        while len(self.codex.read_calls) == reads:
            await asyncio.sleep(0)
        second = asyncio.create_task(self.runtime.capture_submission_admission(binding.id))
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.codex.read_gate.set()
        admission = await second
        self.assertEqual(admission.turn_id, original.turn_id)
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(self.runtime.active_turn(binding.id).state, ActiveState.RUNNING)
        await self.finish(self.codex.handles[0], original)

    async def test_recovery_without_completion_notification_still_delivers_failure_and_continues(self) -> None:
        binding = self.binding()
        original = await self._park_turn_for_recovery(binding)
        self.codex.handles[0].fail("backend disconnected", "serverOverloaded")
        self.codex.handles[0].notifications.get_nowait()
        self.codex.read_statuses.append("systemError")
        with patch("netizen_cli.runtime.limits.TERMINAL_STREAM_DRAIN_TIMEOUT_SECONDS", 0.01):
            follow_up = await self.submit(binding, "continue")
        self.assertEqual(follow_up.thread_id, original.thread_id)
        self.assertEqual(len(self.outcomes), 2)
        self.assertEqual(self.outcomes[-1].status, "failed")
        self.assertIn("backend disconnected", str(self.outcomes[-1].error))
        self.assertEqual(self.codex.handles[0].stream_calls, 1)
        await self.finish(self.codex.handles[-1], follow_up)

    async def test_recovered_running_turn_ending_before_admission_is_not_reinterpreted_as_start(self) -> None:
        binding = self.binding()
        original = await self._park_turn_for_recovery(binding)
        recheck = self.runtime._recheck_before_submission

        async def check_then_finish(binding_id):
            revision = await recheck(binding_id)
            self.codex.handles[0].complete()
            await self.runtime.wait_idle()
            return revision

        with patch.object(self.runtime, "_recheck_before_submission", check_then_finish):
            with self.assertRaises(SteerRace):
                await self.runtime.capture_submission_admission(binding.id)
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(self.outcomes[-1].turn_id, original.turn_id)

    async def test_delayed_message_cannot_adopt_a_later_recheck_of_the_same_turn(self) -> None:
        binding = self.binding()
        original = await self._park_turn_for_recovery(binding)
        recovered = asyncio.Event()
        release_waiter = asyncio.Event()
        start_consumer = self.runtime._start_turn_consumer

        def start_with_delayed_waiter(active, **kwargs):
            start_consumer(active, **kwargs)
            ready = active.recheck_ready
            wait = ready.wait

            async def delayed_wait():
                await wait()
                recovered.set()
                await release_waiter.wait()

            ready.wait = delayed_wait

        with patch.object(self.runtime, "_start_turn_consumer", start_with_delayed_waiter):
            pending = asyncio.create_task(self.runtime.capture_submission_admission(binding.id))
            await asyncio.wait_for(recovered.wait(), 1)

        try:
            self.assertEqual(self.runtime.active_turn(binding.id).state, ActiveState.RUNNING)
            self.codex.read_errors.extend(
                InternalRpcError(-32603, "history unavailable again") for _ in range(4)
            )
            self.assertTrue(await self.runtime.wait_idle(timeout=1))
            self.assertEqual(
                self.runtime.active_turn(binding.id).state,
                ActiveState.OBSERVATION_UNAVAILABLE,
            )
            self.codex.handles[0].fail("failed during the second observation outage")
            snapshot = self.runtime.binding_runtime_snapshot(binding.id)
            await self.runtime.recheck_turn_exact(
                binding.id, expected_activity_revision=snapshot.activity_revision,
                expected_turn_id=original.turn_id,
            )
            self.assertTrue(await self.runtime.wait_idle(timeout=1))
            self.assertIsNone(self.runtime.active_turn(binding.id))
            release_waiter.set()
            with self.assertRaises(SteerRace):
                await pending
        finally:
            release_waiter.set()
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(self.codex.handles[0].steers, [])
        self.assertEqual(self.outcomes[-1].turn_id, original.turn_id)
        self.assertEqual(self.outcomes[-1].status, "failed")

    async def test_archive_while_message_waits_for_recheck_never_starts_or_steers(self) -> None:
        binding = self.binding()
        original = await self._park_turn_for_recovery(binding)
        self.codex.read_gate = asyncio.Event()
        reads = len(self.codex.read_calls)
        waiting = asyncio.create_task(self.runtime.capture_submission_admission(binding.id))
        while len(self.codex.read_calls) == reads:
            await asyncio.sleep(0)
        await self.runtime.archive_exact(binding.id)
        self.codex.read_gate.set()
        with self.assertRaises((SteerRace, TurnObservationUnavailable)):
            await waiting
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(self.codex.handles[0].steers, [])
        self.assertEqual(self.codex.archive_calls, [original.thread_id])

    async def test_stop_during_recheck_rejects_old_message_but_allows_later_input(self) -> None:
        binding = self.binding()
        original = await self._park_turn_for_recovery(binding)
        self.codex.read_gate = asyncio.Event()
        reads = len(self.codex.read_calls)
        pending = asyncio.create_task(self.submit(binding, "sent before stop"))
        try:
            async with asyncio.timeout(1):
                while len(self.codex.read_calls) == reads:
                    await asyncio.sleep(0)
            self.assertEqual(await self.runtime.stop(binding.id), StopDisposition.REQUESTED)
            self.codex.read_gate.set()
            with self.assertRaises(SteerRace):
                await pending
            self.assertTrue(await self.runtime.wait_idle(timeout=1))
            self.assertEqual(len(self.codex.handles), 1)
            self.assertEqual(self.codex.handles[0].steers, [])
            self.assertEqual(self.outcomes[-1].status, "interrupted")

            following = await self.submit(binding, "sent after stop completed")
            self.assertEqual(following.disposition, SubmitDisposition.STARTED)
            self.assertEqual(following.thread_id, original.thread_id)
            await self.finish(self.codex.handles[-1], following)
        finally:
            self.codex.read_gate.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_switch_away_and_back_during_recheck_invalidates_waiting_message(self) -> None:
        binding = self.binding()
        for terminal in (False, True):
            with self.subTest(terminal=terminal):
                original = await self._park_turn_for_recovery(binding)
                self.codex.read_gate = asyncio.Event()
                reads = len(self.codex.read_calls)
                handles = len(self.codex.handles)
                pending = asyncio.create_task(self.submit(binding, "stale input"))
                try:
                    async with asyncio.timeout(1):
                        while len(self.codex.read_calls) == reads:
                            await asyncio.sleep(0)
                    self.binding()  # Select another Binding in the same Scope.
                    with patch.object(
                        self.runtime, "thread_catalog_state", return_value=NativeThreadCatalogState.ACTIVE,
                    ):
                        await self.runtime.activate_exact(binding.id)
                    if terminal:
                        self.codex.handles[-1].fail("failed during recheck")
                    self.codex.read_gate.set()
                    with self.assertRaises(SteerRace):
                        await pending
                    self.assertEqual(len(self.codex.handles), handles)
                    self.assertEqual(self.codex.handles[-1].steers, [])
                    if not terminal:
                        await self.finish(self.codex.handles[-1], original)
                    self.assertTrue(await self.runtime.wait_idle(timeout=1))
                finally:
                    self.codex.read_gate.set()
                    if not pending.done():
                        pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

    async def test_recheck_restores_observation_without_undoing_stop_intent(self) -> None:
        binding = self.binding()
        for stop_result in ("interrupt_unknown", "cleanup_unknown", "acknowledged"):
            for recovery in ("message", "manual"):
                with self.subTest(stop_result=stop_result, recovery=recovery):
                    original = await self.submit(binding)
                    original.release_receipt_attempt()
                    handle = self.codex.handles[-1]
                    handle.complete_on_interrupt = False
                    if stop_result == "interrupt_unknown":
                        handle.interrupt_errors.append(RuntimeError("interrupt response lost"))
                        with self.assertRaises(TurnInterruptFailed):
                            await self.runtime.stop(binding.id)
                    elif stop_result == "cleanup_unknown":
                        self.cleanup.failures.append(RuntimeError("cleanup response lost"))
                        with self.assertRaises(TerminalCleanupFailed):
                            await self.runtime.stop(binding.id)
                    else:
                        await self.runtime.stop(binding.id)
                    self.codex.read_errors.extend(
                        InternalRpcError(-32603, "observation outage") for _ in range(4)
                    )
                    self.assertTrue(await self.runtime.wait_idle(timeout=1))
                    snapshot = self.runtime.binding_runtime_snapshot(binding.id)
                    self.assertEqual(snapshot.turn.state, ActiveState.OBSERVATION_UNAVAILABLE)
                    cleanup_calls = list(self.cleanup.calls)

                    if recovery == "manual":
                        await self.runtime.recheck_turn_exact(
                            binding.id, expected_activity_revision=snapshot.activity_revision,
                            expected_turn_id=original.turn_id,
                        )
                        async with asyncio.timeout(1):
                            while self.runtime.active_turn(binding.id).state is ActiveState.OBSERVATION_UNAVAILABLE:
                                await asyncio.sleep(0)
                    with self.assertRaises(ThreadStopping):
                        await self.submit(binding, "must not steer until stopped")
                    self.assertEqual(self.runtime.active_turn(binding.id).state, ActiveState.STOPPING)
                    self.assertEqual(handle.steers, [])
                    self.assertEqual(self.cleanup.calls, cleanup_calls)

                    await self.runtime.stop(binding.id)
                    handle.complete("interrupted")
                    self.assertTrue(await self.runtime.wait_idle(timeout=1))
                    self.assertIsNone(self.runtime.active_turn(binding.id))
                    following = await self.submit(binding, "new input after confirmed stop")
                    self.assertEqual(following.thread_id, original.thread_id)
                    self.assertEqual(following.disposition, SubmitDisposition.STARTED)
                    await self.finish(self.codex.handles[-1], following)

    async def test_hung_message_recheck_is_bounded_and_does_not_accept_prompt(self) -> None:
        binding = self.binding()
        await self._park_turn_for_recovery(binding)
        self.codex.read_gate = asyncio.Event()
        with patch("netizen_cli.runtime.limits.TURN_OBSERVATION_RECOVERY_TIMEOUT_SECONDS", 0.01):
            with self.assertRaises(TurnObservationUnavailable):
                await self.submit(binding, "continue")
            await self.runtime.wait_idle()
        self.assertEqual(len(self.codex.handles), 1)
        self.assertEqual(self.codex.handles[0].steers, [])
        self.assertEqual(len(self.outcomes), 1)
        self.assertEqual(self.runtime.active_turn(binding.id).state, ActiveState.OBSERVATION_UNAVAILABLE)
        self.assertIn("超时", self.runtime._active[binding.id].observation_error)
        self.codex.read_gate.set()

    async def test_unknown_thread_shape_or_wrong_exact_identity_never_releases_turn(self) -> None:
        binding = self.binding()
        read = FakeThread.read
        for invalid in ("unknown_status", "wrong_thread", "missing_turn", "duplicate_turn"):
            with self.subTest(invalid=invalid):
                async def invalid_read(thread, *, include_turns=False):
                    response = await read(thread, include_turns=include_turns)
                    if invalid == "unknown_status":
                        response.thread.status.root.type = "unexpected"
                    elif invalid == "wrong_thread":
                        response.thread.id = "another-thread"
                    elif include_turns:
                        if invalid == "missing_turn":
                            response.thread.turns = []
                        else:
                            response.thread.turns += response.thread.turns[-1:]
                    return response

                submission = await self.submit(binding)
                with patch.object(FakeThread, "read", invalid_read):
                    self.codex.handles[-1].fail("backend failure")
                    submission.release_receipt_attempt()
                    await self.runtime.wait_idle()
                self.assertEqual(self.runtime.active_turn(binding.id).state, ActiveState.OBSERVATION_UNAVAILABLE)
                self.assertIsInstance(self.outcomes[-1], TurnObservationUnavailableOutcome)
                admission = await self.runtime.capture_submission_admission(binding.id)
                self.assertIsNone(admission.turn_id)

    async def test_final_answer_wins_over_commentary_items(self) -> None:
        binding = self.binding()
        submission = await self.submit(binding)
        handle = self.codex.handles[0]

        handle.complete(response="FINAL")
        handle.record.items.append(
            SimpleNamespace(
                root=SimpleNamespace(
                    type="agentMessage",
                    text="later commentary",
                    phase=FakeStatus("commentary"),
                )
            )
        )
        submission.release_receipt_attempt()
        await self.runtime.wait_idle()

        self.assertEqual(self.outcomes[0].final_response, "FINAL")

    async def test_distinct_bindings_share_cwd_and_run_without_global_limit(self) -> None:
        first_binding = self.binding()
        second_scope = FeishuScope("cli_test", "oc_other", ScopeKind.DIRECT)
        second_binding = self.binding(second_scope)

        first, second = await asyncio.gather(
            self.submit(first_binding, "one"),
            self.submit(second_binding, "two"),
        )

        self.assertNotEqual(first.thread_id, second.thread_id)
        self.assertEqual(
            self.codex.start_kwargs,
            [{"cwd": str(self.cwd)}, {"cwd": str(self.cwd)}],
        )
        self.assertIsNotNone(self.runtime.active_turn(first_binding.id))
        self.assertIsNotNone(self.runtime.active_turn(second_binding.id))
        self.codex.handles[0].complete()
        self.codex.handles[1].complete()
        first.release_receipt_attempt()
        second.release_receipt_attempt()
        await self.runtime.wait_idle()

    async def test_stop_is_scoped_to_selected_binding(self) -> None:
        first_binding = self.binding()
        second_scope = FeishuScope("cli_test", "oc_other", ScopeKind.DIRECT)
        second_binding = self.binding(second_scope)
        first = await self.submit(first_binding, "one")
        second = await self.submit(second_binding, "two")

        await self.runtime.stop(first_binding.id)

        self.assertEqual(self.codex.handles[0].interrupt_count, 1)
        self.assertEqual(self.codex.handles[1].interrupt_count, 0)
        self.assertEqual(self.cleanup.calls, [first.thread_id])
        first.release_receipt_attempt()
        await self.finish(self.codex.handles[1], second)
