"""Typed application boundary shared by Feishu and the Admin control plane."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, Literal, NoReturn, Protocol, TypeVar

from ..work_items.errors import WorkItemError
from ..work_items.service import WorkItemService
from ..backends import CapabilityItem, BackendPolicy, BackendUnsupported as BackendUnsupported, OperationId, Provider
from ..session_providers import (
    CodexPersistentForks, ConversationRecords, ExactThreadRecords, ManualTitleWriter, PersistentForkProvider,
    SessionDirectory, SessionListReads, SessionNames, StatusSource,
)
from ..session_handoffs import SessionHandoffs, SessionRelease, WorkspaceUsage, subscription_releasable
from ..runtime.codex_status import codex_status_source
from ..session_views import (
    NativeThreadView as NativeThreadView, ScopeSessionPage as ScopeSessionPage,
    SessionInventoryItem as SessionInventoryItem, SessionInventoryPage as SessionInventoryPage,
    SessionInventoryState as SessionInventoryState, SessionQuery as SessionQuery,
)
from ..session_settings import SessionFormView
from ..management_errors import ConversationReadError as ConversationReadError, ManagementError
from .blocking_io import BoundedBlockingIOExecutor, BlockingIOExecutorSaturated
from .project_files import ProjectFileService
from .path_files import PathFileService
from .attachment_files import AttachmentFileService
from ..attachments import AttachmentStore
from .chat_labels import ChatLabel, ChatLabelProvider, ChatLabelResolver
from .chat_directory import AvailableChat, AvailableChatPage, ChatDirectory, ChatDirectoryError
from ..chat_targets import ValidatedChatTarget
from .coordination import ScopeCoordinator
from .updates import UpdateService
from ..bindings import (
    BindingContextRevisionConflict,
    BindingCursor,
    BindingFeedbackRevisionConflict,
    BindingInventoryRecord,
    BindingNotFound,
    BindingQuery,
    BindingSettingsRevisionConflict,
    BindingStore,
    BindingTaskFeedback,
    BindingTurnSettings,
    ProjectAggregate,
    ProjectAggregatePage,
    ProjectDeleteSnapshot,
    ProjectDisabled as StoredProjectDisabled,
    ProjectNotFound as StoredProjectNotFound,
    ProjectRevisionConflict as StoredProjectRevisionConflict,
    SideTopicCursor,
    SideTopicConflict,
    SideTopicInventoryRecord,
    SideTopicQuery,
    SideTopicRecord,
    SideTopicState,
    ThreadBinding,
)
from ..codex_runtime import CodexRuntime
from ..session_settings import SessionSettingsError
from ..ordinary_sessions import OrdinarySessionPort, StopPreview
from ..runtime.turn_start import StartedTurn, TurnStartAttempt
from ..runtime.codex_contracts import BindingRuntimeSnapshot
from ..runtime.contracts import (
    ActiveTurnSnapshot,
    NativeConversationPage,
    RuntimeClosed,
    NativeThreadCatalogPage,
    NativeThreadCatalogState,
    NativeThreadMetadata,
    ReleaseDisposition,
    SideLifecycleOutcome,
    SideCloseFailed,
    SideSessionSnapshot,
    SideSessionState,
    SideSessionNotFound,
    StopAcknowledger,
    StopDisposition,
    ThreadSubscriptionState,
    ThreadResumeNotFound,
    ThreadDeleteTargetChanged,
    ThreadDeleteUnavailable,
    ThreadLifecycleError,
    ThreadLifecycleStateUnknown,
)
from ..domain import (
    ActiveState,
    FeishuScope,
    GoalStatus,
    MessageContextAnchor,
    MentionContextMode,
    NativeCapability,
    SESSION_IDLE_STATE,
    session_stop_available,
)
from ..projects import (
    Project,
    ProjectDisabled,
    ProjectRegistry,
    StaleProject,
    UnknownProject,
)
from ..sdk_gap_adapter import GoalControlError, GoalSnapshot
from ..schedules.port import SchedulingPort
from ..schedules.service import ScheduleService
from ..defaults.service import SessionDefaultsService
from ..model_settings import StoredModelSettings
from ..session_deletion import BindingDeletion
from ..session_models import MaterializedModelSettings, ModelWriteReceipt, SessionModelChanged, SessionModelView, apply_model_fields
from ..session_inventory import NativeSessionCursor as SessionNativeCursor
from ..worktrees.errors import WorktreeError
from ..worktrees.models import WorktreeConflict, WorktreeNotFound
from ..worktrees.service import WorktreeService
from ..worktrees.settings import WorktreeSettingsService
from ..progress_card_config import ProgressCardConfigService
from ..progress_card_settings import ProgressCardSettings
from ..group_access import GroupAccessRule, GroupAccessService
from ..question_notifications import QuestionNotificationConfigService, QuestionNotificationSettings
from ..sessions.policy import SessionAccessPolicy, SessionPolicyService


_BINDING_STATUS_RESOLUTION_CONCURRENCY = 8
_SESSION_SUMMARY_READ_CONCURRENCY = 4
_ConfigResult = TypeVar("_ConfigResult")
_CONFIG_WRITE_SECONDS = 10.0
_PROJECT_DELETE_SECONDS = 120.0
_PROJECT_DELETE_STEP_SECONDS = 30.0
logger = logging.getLogger(__name__)


class NoCurrentBinding(ManagementError):
    pass


class CurrentBindingChanged(ManagementError):
    pass


class BindingScopeMismatch(ManagementError):
    pass


class ActivePointerChanged(ManagementError):
    pass


class SideIdentityMismatch(ManagementError):
    pass


class NativeThreadMissing(ManagementError):
    pass


class RuntimeStateChanged(ManagementError):
    pass


class SidePublicationInProgress(ManagementError):
    pass


class SchedulePublicationInProgress(ManagementError):
    pass


class ForkPublicationInProgress(ManagementError):
    pass


def classify_native_thread_view(
    thread_id: str | None,
    *,
    active: Mapping[str, NativeThreadMetadata],
    archived: Mapping[str, NativeThreadMetadata],
) -> NativeThreadView | None:
    """Classify raw catalog membership, preferring archived on overlap.

    Inventory readers resolve overlap to Unknown before calling this helper;
    raw catalog absence alone does not establish inventory Missing.
    """

    if thread_id is None:
        return None
    archived_metadata = archived.get(thread_id)
    if archived_metadata is not None:
        return NativeThreadView(
            NativeThreadCatalogState.ARCHIVED,
            archived_metadata,
        )
    active_metadata = active.get(thread_id)
    if active_metadata is not None:
        return NativeThreadView(NativeThreadCatalogState.ACTIVE, active_metadata)
    return NativeThreadView(NativeThreadCatalogState.MISSING, None)


class BindingPrimaryStatusResolution(str, Enum):
    LOCAL = "local"
    ARCHIVED = "archived"
    RESOLVED = "resolved"
    DEFERRED = "deferred"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class BindingStatusProjection:
    snapshot: BindingRuntimeSnapshot
    primary_status: str | None
    primary_status_resolution: BindingPrimaryStatusResolution
    persisted_goal_status: GoalStatus | None
    subscription_state: ThreadSubscriptionState | None
    pointer_state: str
    catalog_state: NativeThreadCatalogState | None
    can_stop: bool
    can_release: bool

    @property
    def binding_id(self) -> str:
        return self.snapshot.binding_id


def _project_binding_status(
    *,
    releasable: Callable[[BindingRuntimeSnapshot], bool] = subscription_releasable,
    binding: ThreadBinding,
    snapshot: BindingRuntimeSnapshot,
    persisted_goal: GoalSnapshot | None = None,
    persisted_goal_resolved: bool = False,
    primary_status_unavailable: bool = False,
    catalog_state: NativeThreadCatalogState | None = None,
) -> BindingStatusProjection:
    """Project one ordinary Binding without letting deferred Goal reads mean idle."""

    if snapshot.binding_id != binding.id:
        raise ValueError("Binding status projection identity mismatch")
    persisted_status = (
        persisted_goal.status if persisted_goal is not None else None
    )
    if snapshot.lifecycle is not None:
        primary_status = snapshot.lifecycle.state.value
        resolution = BindingPrimaryStatusResolution.LOCAL
    elif snapshot.turn is not None:
        primary_status = snapshot.turn.state.value
        resolution = BindingPrimaryStatusResolution.LOCAL
    elif snapshot.compacting:
        primary_status = "compacting"
        resolution = BindingPrimaryStatusResolution.LOCAL
    elif snapshot.goal is not None:
        primary_status = snapshot.goal.state.value
        resolution = BindingPrimaryStatusResolution.LOCAL
    elif catalog_state is NativeThreadCatalogState.ARCHIVED:
        primary_status = None
        resolution = BindingPrimaryStatusResolution.ARCHIVED
    elif primary_status_unavailable:
        primary_status = None
        resolution = BindingPrimaryStatusResolution.UNAVAILABLE
    elif persisted_goal_resolved:
        primary_status = (
            SESSION_IDLE_STATE
            if persisted_status is None
            else f"goal-{persisted_status.value}"
        )
        resolution = BindingPrimaryStatusResolution.RESOLVED
    else:
        primary_status = None
        resolution = BindingPrimaryStatusResolution.DEFERRED
    subscription_state = (
        snapshot.subscription.state
        if snapshot.subscription is not None
        else None
    )
    can_release = (
        binding.native_thread_id is not None
        and resolution is BindingPrimaryStatusResolution.RESOLVED
        and releasable(snapshot)
        and snapshot.lifecycle is None
        and snapshot.turn is None
        and not snapshot.compacting
        and snapshot.goal is None
        and persisted_status is not GoalStatus.ACTIVE
    )
    return BindingStatusProjection(
        snapshot=snapshot,
        primary_status=primary_status,
        primary_status_resolution=resolution,
        persisted_goal_status=persisted_status,
        subscription_state=subscription_state,
        pointer_state="current" if binding.active else "inactive",
        catalog_state=catalog_state,
        can_stop=session_stop_available(primary_status),
        can_release=can_release,
    )


@dataclass(frozen=True, slots=True)
class SideTopicInventoryItem:
    record: SideTopicInventoryRecord
    chat: ChatLabel
    runtime: SideSessionSnapshot | None
    parent_binding: ThreadBinding | None = None
    parent_metadata: NativeThreadMetadata | None = None

    @property
    def session_state(self) -> str:
        if self.runtime is not None and self.runtime.state is SideSessionState.CLOSING:
            return "closing"
        if self.record.side_topic.state is SideTopicState.CREATING:
            return "creating"
        if self.record.side_topic.state.terminal:
            return self.record.side_topic.state.value
        if self.runtime is not None:
            return self.runtime.state.value
        return "unavailable"

    @property
    def can_stop(self) -> bool:
        return (
            self.record.side_topic.state is SideTopicState.OPEN
            and self.runtime is not None
            and self.runtime.state is SideSessionState.OPEN
            and self.runtime.turn_id is not None
        )

    @property
    def can_close(self) -> bool:
        return self.record.side_topic.state is not SideTopicState.CREATING and self.runtime is not None


@dataclass(frozen=True, slots=True)
class SideTopicInventoryPage:
    items: tuple[SideTopicInventoryItem, ...]
    next_cursor: SideTopicCursor | None


@dataclass(frozen=True, slots=True)
class ProjectInventoryItem:
    aggregate: ProjectAggregate
    deleting: bool = False


@dataclass(frozen=True, slots=True)
class ProjectInventoryPage:
    items: tuple[ProjectInventoryItem, ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class ProjectDeletionResult:
    project_alias: str
    deleted: bool
    deleted_session_count: int
    remaining_sessions: tuple[ThreadBinding, ...]
    remaining_side_count: int
    failed_binding_id: str | None = None
    failed_side_id: str | None = None
    code: str = "deleted"
    deleted_plan_count: int = 0
    remaining_scheduled_run_count: int = 0
    deleted_worktree_count: int = 0
    remaining_worktree_count: int = 0


@dataclass(frozen=True, slots=True)
class RuntimeSnapshots:
    bindings: tuple[BindingStatusProjection, ...]
    sides: tuple[SideSessionSnapshot, ...]
    missing_side_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RuntimePrecondition:
    activity_revision: int
    physical_turn_id: str | None

    def __post_init__(self) -> None:
        if self.activity_revision < 0:
            raise ValueError("runtime activity revision must be non-negative")


@dataclass(frozen=True, slots=True)
class CurrentBindingTarget:
    scope_key: str
    binding_id: str

    def __post_init__(self) -> None:
        if not self.scope_key or not self.binding_id:
            raise ValueError("current Binding target identity must not be empty")


@dataclass(frozen=True, slots=True)
class ExactBindingTarget:
    scope_key: str
    binding_id: str
    expected_active_binding_id: str | None

    def __post_init__(self) -> None:
        if not self.scope_key or not self.binding_id:
            raise ValueError("exact Binding target identity must not be empty")


@dataclass(frozen=True, slots=True)
class CurrentSideTarget:
    side_id: str
    app_id: str
    chat_id: str
    topic_id: str | None
    root_message_id: str | None

    def __post_init__(self) -> None:
        if not self.side_id or not self.app_id or not self.chat_id:
            raise ValueError("Side target identity must not be empty")


@dataclass(frozen=True, slots=True)
class CreatedBinding:
    # Reusing an existing Binding leaves Project resolution to ordinary input.
    project: Project | None
    binding: ThreadBinding
    created: bool = True
    retained_worktree_cwd: str | None = None


@dataclass(frozen=True, slots=True)
class GeneratedBindingName:
    binding: ThreadBinding
    name: str


@dataclass(frozen=True, slots=True)
class RenamedBinding:
    binding: ThreadBinding
    name: str


@dataclass(frozen=True, slots=True)
class ReleasedBinding:
    binding: ThreadBinding
    disposition: ReleaseDisposition


@dataclass(frozen=True, slots=True)
class StoppedBinding:
    binding: ThreadBinding
    disposition: StopDisposition


@dataclass(frozen=True, slots=True)
class ClosedSide:
    record: SideTopicRecord
    outcome: SideLifecycleOutcome | None
    missing_runtime_session: bool = False


class BindingControls(Protocol):
    async def activate_exact(self, binding_id: str, *, context_anchor: MessageContextAnchor | None = None) -> ThreadBinding: ...

    async def configure_context_exact(
        self, *, binding_id: str, expected_settings_revision: int, expected_context_revision: int,
        expected_feedback_revision: int, settings: BindingTurnSettings | None, task_feedback: BindingTaskFeedback,
        message_context_mode: MentionContextMode, context_anchor: MessageContextAnchor | None,
    ) -> ThreadBinding: ...


class ManagementRuntimePort:
    """Concrete capability wrapper exposing only approved management seams.

    Keeping this as a real object, rather than merely a structural Protocol,
    prevents a future HTTP handler from accidentally receiving the complete
    Runtime and reaching Prompt, Turn, Goal, Compact, or Side-create
    capabilities.  Native delete is exposed only as one exact Binding
    lifecycle operation; adapters still decide which product surfaces may use
    it.
    """

    __slots__ = ("__codex", "__controls", "__ordinary", "names")

    def __init__(self, runtime: CodexRuntime | None, *, ordinary: OrdinarySessionPort, controls: BindingControls | None = None) -> None:
        if controls is None:
            if runtime is None:
                raise TypeError("Binding controls are required")
            controls = runtime
        self.__controls = controls
        self.names = SessionNames.from_runtime(runtime)
        self.__codex = runtime
        self.__ordinary = ordinary

    @property
    def __runtime(self) -> CodexRuntime:
        if self.__codex is None:
            raise BackendUnsupported("原生会话操作")
        return self.__codex

    def status_source(self, policy: BackendPolicy) -> StatusSource:
        return codex_status_source(self.__runtime, policy)

    def fork_provider(self) -> PersistentForkProvider:
        return CodexPersistentForks(self.__runtime)

    async def read_scheduled_turn(
        self, binding_id: str, turn_id: str, *, deadline: float | None = None,
    ) -> str:
        return await self.__runtime.read_scheduled_turn(binding_id, turn_id, deadline=deadline)

    @property
    def native_delete_available(self) -> bool:
        return NativeCapability.DELETE in self.__runtime.available_capabilities

    async def configure_context_exact(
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
        return await self.__controls.configure_context_exact(
            binding_id=binding_id,
            expected_settings_revision=expected_settings_revision,
            expected_context_revision=expected_context_revision,
            expected_feedback_revision=expected_feedback_revision,
            settings=settings,
            task_feedback=task_feedback,
            message_context_mode=message_context_mode,
            context_anchor=context_anchor,
        )

    async def activate_exact(
        self,
        binding_id: str,
        *,
        context_anchor: MessageContextAnchor | None = None,
    ) -> ThreadBinding:
        return await self.__controls.activate_exact(
            binding_id,
            context_anchor=context_anchor,
        )

    def stored_model_settings(self) -> StoredModelSettings:
        return self.__runtime

    async def archive_exact(self, binding_id: str) -> ThreadBinding:
        return await self.__runtime.archive_exact(binding_id)

    async def restore_exact(self, binding_id: str) -> ThreadBinding:
        return await self.__runtime.restore_exact(binding_id)

    async def restore_as_current_exact(
        self,
        binding_id: str,
        *,
        context_anchor: MessageContextAnchor | None = None,
    ) -> ThreadBinding:
        return await self.__runtime.restore_as_current_exact(
            binding_id,
            context_anchor=context_anchor,
        )

    async def delete_lazy_exact(self, binding_id: str) -> ThreadBinding:
        return await self.__runtime.delete_lazy_exact(binding_id)

    async def delete_exact(
        self,
        binding_id: str,
        *,
        expected_native_thread_id: str | None,
    ) -> ThreadBinding:
        return await self.__runtime.delete_exact(
            binding_id,
            expected_native_thread_id=expected_native_thread_id,
        )

    async def delete_archived_exact(
        self,
        binding_id: str,
        *,
        expected_native_thread_id: str,
    ) -> ThreadBinding:
        return await self.__runtime.delete_archived_exact(
            binding_id,
            expected_native_thread_id=expected_native_thread_id,
        )

    def capture_turn_start(self, binding_id: str) -> TurnStartAttempt | None:
        return self.__ordinary.capture_turn_start(binding_id)

    async def stop_exact(
        self,
        binding_id: str,
        *,
        acknowledge: StopAcknowledger | None = None,
        expected_activity_revision: int | None = None,
        expected_turn_id: str | None = None,
        start: StartedTurn | None = None,
    ) -> StopDisposition:
        return await self.__ordinary.stop_exact(
            binding_id,
            acknowledge=acknowledge,
            expected_activity_revision=expected_activity_revision,
            expected_turn_id=expected_turn_id,
            start=start,
        )

    async def recheck_turn_exact(
        self,
        binding_id: str,
        *,
        expected_activity_revision: int,
        expected_turn_id: str,
    ) -> ActiveTurnSnapshot:
        return await self.__ordinary.recheck_turn_exact(
            binding_id,
            expected_activity_revision=expected_activity_revision,
            expected_turn_id=expected_turn_id,
        )

    async def release_exact(self, binding_id: str) -> ReleaseDisposition:
        return await self.__runtime.release_exact(binding_id)

    async def close_side_exact(
        self,
        side_id: str,
        *,
        state: SideTopicState,
    ) -> SideLifecycleOutcome:
        return await self.__runtime.close_side_exact(side_id, state=state)

    async def stop_side(
        self, side_id: str, *, acknowledge: StopAcknowledger | None = None,
        expected_revision: int | None = None, expected_turn_id: str | None = None,
    ) -> StopDisposition:
        if expected_revision is None:
            return await self.__runtime.stop_side(side_id, acknowledge=acknowledge)
        return await self.__runtime.stop_side(
            side_id, acknowledge=acknowledge, expected_revision=expected_revision,
            expected_turn_id=expected_turn_id,
        )

    async def drain_project_side_creation(self, binding_id: str) -> None:
        await self.__runtime.drain_project_side_creation(binding_id)

    async def binding_pointer_changed(
        self,
        previous_binding_id: str | None,
        current_binding_id: str | None,
    ) -> None:
        await self.__runtime.binding_pointer_changed(
            previous_binding_id,
            current_binding_id,
        )

    def runtime_snapshot_exact(self, binding_id: str) -> BindingRuntimeSnapshot:
        return self.__runtime.binding_runtime_snapshot(binding_id)

    async def goal_snapshot_exact(
        self,
        binding: ThreadBinding,
    ) -> GoalSnapshot | None:
        return await self.__runtime.goal_snapshot(binding)

    def side_snapshot_exact(self, side_id: str) -> SideSessionSnapshot | None:
        try:
            return self.__runtime.side_snapshot(side_id)
        except SideSessionNotFound:
            return None

    def side_ids_for_projects(self, project_aliases: tuple[str, ...]) -> tuple[str, ...]:
        return self.__runtime.side_ids_for_projects(project_aliases)

    def project_side_snapshots(self, alias: str) -> tuple[SideSessionSnapshot, ...]:
        return self.__runtime.project_side_snapshots(alias)

    def worktree_side_snapshots(self, root: Path) -> tuple[SideSessionSnapshot, ...]:
        return self.__runtime.worktree_side_snapshots(root)

    def project_has_fork_creation(self, alias: str) -> bool:
        return self.__runtime.project_has_fork_creation(alias)

    async def worktree_usage(self, binding_id: str) -> WorkspaceUsage:
        return await self.__runtime.worktree_usage(binding_id)

    async def resolve_binding_cwd(self, binding_id: str, *, default_cwd: Path) -> Path:
        return await self.__runtime.resolve_binding_cwd(binding_id, default_cwd=default_cwd)

    async def thread_conversation_exact(
        self, thread_id: str, *, cursor: str | None = None, limit: int = 10,
        previous_page: NativeConversationPage | None = None, deadline: float | None = None,
    ) -> NativeConversationPage:
        return await self.__runtime.thread_conversation_exact(
            thread_id, cursor=cursor, limit=limit, previous_page=previous_page, deadline=deadline,
        )

    async def thread_summary_exact(
        self, thread_id: str,
    ) -> NativeThreadMetadata:
        return await self.__runtime.thread_summary(thread_id)

    async def thread_catalog_page_exact(
        self,
        *,
        archived: bool,
        cursor: str | None = None,
        limit: int = 20,
        sort_key: Literal["created_at", "updated_at"] = "updated_at",
        sort_direction: Literal["asc", "desc"] = "desc",
        deadline: float,
        search_term: str | None = None,
    ) -> NativeThreadCatalogPage:
        return await self.__runtime.thread_catalog_page(
            archived=archived, cursor=cursor, limit=limit,
            sort_key=sort_key, sort_direction=sort_direction, deadline=deadline,
            **({"search_term": search_term} if search_term is not None else {}),
        )


def codex_session_handoffs(runtime: ManagementRuntimePort) -> SessionHandoffs:
    forks = runtime.fork_provider() if isinstance(runtime, ManagementRuntimePort) else None
    return SessionHandoffs(
        workspace=runtime, live_sides=runtime,
        release=SessionRelease(lambda binding_id: runtime.release_exact(binding_id), subscription_releasable),
        forks=forks,
        pointer_changed=lambda previous, current: runtime.binding_pointer_changed(previous, current),
        publication_in_progress=(lambda alias: runtime.project_has_fork_creation(alias)) if forks is None else None,
    )


class InstanceManagementService:
    """Coordinate management mutations over the one Store and Runtime."""

    def __init__(
        self,
        *,
        bindings: BindingStore,
        projects: ProjectRegistry,
        runtime: ManagementRuntimePort,
        scope_coordinator: ScopeCoordinator,
        blocking_io: BoundedBlockingIOExecutor | None = None,
        chat_labels: ChatLabelProvider | None = None,
        chat_directory: ChatDirectory | None = None,
        updates: UpdateService | None = None,
        root: Path | None = None,
        progress_card_config: ProgressCardConfigService | None = None,
        attachment_store: AttachmentStore | None = None,
        question_notification_config: QuestionNotificationConfigService | None = None,
        policy: BackendPolicy = BackendPolicy("codex"),
        directory: SessionDirectory | None = None,
        conversation_records: ConversationRecords | None = None,
        status_source: StatusSource | None = None,
        stored_models: StoredModelSettings | None = None,
        session_models: MaterializedModelSettings | None = None,
        deletions: BindingDeletion | None = None,
        handoffs: SessionHandoffs | None = None,
    ) -> None:
        self._bindings = bindings
        self._projects = projects
        self._runtime = runtime
        self.deletions: BindingDeletion = runtime if deletions is None else deletions
        self.handoffs = handoffs or codex_session_handoffs(runtime)
        self.forks = self.handoffs.forks
        self.removal_sides = self.handoffs.live_sides if policy.supports(CapabilityItem.SIDE) else None
        self.names = runtime.names if isinstance(runtime, ManagementRuntimePort) else SessionNames.from_runtime(runtime)
        self.policy = policy.bind(self.has_provider)
        self.session_models = session_models
        self.stored_models = stored_models
        if self.stored_models is None and isinstance(runtime, ManagementRuntimePort) and policy.supports(CapabilityItem.MODEL_INTENT):
            self.stored_models = runtime.stored_model_settings()
        self.status_source: StatusSource
        self.status_source = status_source or (
            runtime.status_source(policy) if isinstance(runtime, ManagementRuntimePort)
            else StatusSource(lambda binding_id: runtime.runtime_snapshot_exact(binding_id))
        )
        self.directory = directory or SessionDirectory.ordered_catalog(
            lambda **kw: runtime.thread_catalog_page_exact(**kw), lambda thread: runtime.thread_summary_exact(thread),
        )
        self.conversation_records = conversation_records
        if self.conversation_records is None and self.policy.supports(CapabilityItem.CONVERSATION_RECORDS):
            self.conversation_records = ExactThreadRecords(lambda thread, **kw: runtime.thread_conversation_exact(thread, **kw))
        self.session_reads = SessionListReads(self._native_session_page, self._native_binding_metadata)
        self._scope_coordinator = scope_coordinator
        self._updates = updates or UpdateService(root=root)
        self._progress_card_config = progress_card_config or ProgressCardConfigService()
        self._question_notification_config = (
            question_notification_config or QuestionNotificationConfigService()
        )
        self._chat_labels = (
            ChatLabelResolver(chat_labels) if chat_labels is not None else None
        )
        self._chat_directory = chat_directory
        self._blocking_io = blocking_io or BoundedBlockingIOExecutor(
            max_workers=1,
            capacity=2,
        )
        self._goal_status_read_limiter = asyncio.Semaphore(
            _BINDING_STATUS_RESOLUTION_CONCURRENCY
        )
        self._summary_read_limiter = asyncio.Semaphore(
            _SESSION_SUMMARY_READ_CONCURRENCY
        )
        self._summary_reads: set[asyncio.Task[NativeThreadMetadata | NativeConversationPage]] = set()
        self._summary_reads_closed = False
        self.schedules: ScheduleService | None = None
        self.defaults: SessionDefaultsService | None = None
        self.work_items: WorkItemService | None = None
        self.worktrees: WorktreeService | None = None
        self.file_reads = BoundedBlockingIOExecutor(
            max_workers=2, capacity=4, thread_name_prefix="netizen-file-preview",
        )
        self.files = ProjectFileService(self, io=self.file_reads)
        self.attachments = AttachmentFileService(attachment_store, self.file_reads)
        self.path_reads = BoundedBlockingIOExecutor(
            max_workers=2, capacity=4, thread_name_prefix="netizen-path-preview",
        )
        self.path_files = PathFileService(self.path_reads)
        self._default_creations: dict[str, asyncio.Future[CreatedBinding]] = {}
        self._schedule_creation_drain: Callable[[str, float], Awaitable[bool]] | None = None

    def enable_worktrees(self, *, settings: WorktreeSettingsService) -> WorktreeService:
        if self.worktrees is None:
            self.worktrees = WorktreeService(self, settings=settings)
        return self.worktrees

    async def submit_config_write(self, operation: Callable[..., _ConfigResult],
                                  *args: object, **kwargs: object) -> _ConfigResult:
        return await self._blocking_io.submit(
            operation, *args, **kwargs,
            deadline=asyncio.get_running_loop().time() + _CONFIG_WRITE_SECONDS,
        )

    def work_item_service(self) -> WorkItemService:
        if self.work_items is None:
            raise WorkItemError("unavailable", "事项服务不可用。")
        return self.work_items

    async def work_item_detail(
        self, item_id: str, *, relation_cursor: str | None, session_cursor: str | None,
        deadline: float, section: str | None = None,
    ) -> dict[str, Any]:
        result = await self.work_item_service().view_item(
            item_id, relation_cursor=relation_cursor, session_cursor=session_cursor, limit=20, section=section,
        )
        if section == "relations":
            return result

        bindings = {}
        for session in result["sessions"]:
            binding_id = session["netizen"]["bindingId"]
            session.update(summaryAvailable=False, displayName=None, lastActivity=None, runtimeStatus=None)
            try:
                bindings[binding_id] = self._bindings.get(binding_id)
            except BindingNotFound:
                continue

        async def resolve_status(binding_id: str) -> str | None:
            try:
                status, = await self.binding_statuses_exact(binding_ids=(binding_id,), deadline=deadline)
            except BindingNotFound:
                return None
            except Exception as error:
                logger.warning("work item session status unavailable",
                               extra={"binding_id": binding_id, "error_type": type(error).__name__[:80]})
                return None
            return status.primary_status

        views, primary = await asyncio.gather(
            self._session_native_views(tuple(bindings.values()), native=None, deadline=deadline),
            asyncio.gather(*(resolve_status(key) for key in bindings)),
        )
        statuses = dict(zip(bindings, primary, strict=True))
        for session in result["sessions"]:
            binding_id = session["netizen"]["bindingId"]
            try:
                self._bindings.get(binding_id)
            except BindingNotFound:
                continue
            view = views.get(session["id"])
            if view and view.metadata:
                session.update(summaryAvailable=True, displayName=view.metadata.name, lastActivity=view.metadata.updated_at)
            session["runtimeStatus"] = statuses.get(binding_id)
        return result

    def progress_card_settings(self) -> dict[str, Any]:
        self.policy.require(OperationId.PROGRESS)
        return self._progress_card_config.view()

    async def update_progress_card_settings(
        self, settings: ProgressCardSettings, *, expected_revision: str,
    ) -> dict[str, Any]:
        self.policy.require(OperationId.PROGRESS)
        await self.submit_config_write(
            self._progress_card_config.update, settings, expected_revision=expected_revision,
        )
        return self.progress_card_settings()

    def question_notification_settings(self) -> dict[str, Any]:
        self.policy.require(OperationId.QUESTIONS)
        return self._question_notification_config.view()

    @property
    def question_mention_enabled(self) -> bool:
        return self._question_notification_config.current.mention_initiator

    async def update_question_notification_settings(
        self, settings: QuestionNotificationSettings, *, expected_revision: str,
    ) -> dict[str, Any]:
        self.policy.require(OperationId.QUESTIONS)
        await self.submit_config_write(
            self._question_notification_config.update, settings, expected_revision=expected_revision,
        )
        return self.question_notification_settings()

    async def completion_thread_name(self, thread_id: str) -> str | None:
        """One bounded exact read; a timed-out SDK worker still occupies its slot."""
        if not self.policy.supports(CapabilityItem.SESSION_SUMMARY):
            return None
        try:
            metadata = await self._read_thread_summary(
                thread_id, deadline=asyncio.get_running_loop().time() + 1,
            )
            return metadata.name if metadata is not None else None
        except Exception:
            return None

    async def update_session_tool_access(
        self, service: SessionPolicyService, policy: SessionAccessPolicy, *, expected_revision: str,
    ) -> None:
        self.policy.require(OperationId.COLLABORATION)
        await self.submit_config_write(
            service.update, policy, expected_revision=expected_revision,
        )

    async def update_group_access(
        self, service: GroupAccessService, rule: GroupAccessRule, *, expected_revision: str,
    ) -> None:
        await self.submit_config_write(
            service.update, rule, expected_revision=expected_revision,
        )

    async def enable_group_access(
        self, service: GroupAccessService, chat_id: str,
    ) -> tuple[GroupAccessRule, bool]:
        return await self.submit_config_write(
            service.enable_chat, chat_id,
        )

    async def group_access_chats(self, chat_ids: Sequence[str]) -> dict[str, Any]:
        labels = self.cached_chat_labels(chat_ids)
        pending = [chat_id for chat_id in chat_ids if not labels[chat_id].resolved]
        labels.update(await self.resolve_chat_labels(
            pending[:20], deadline=asyncio.get_running_loop().time() + 3,
        ))
        return {
            "chats": [{"chatId": chat_id, "name": labels[chat_id].display_name} for chat_id in chat_ids],
        }

    def has_provider(self, provider: Provider) -> bool:
        match provider:
            case Provider.HOST | Provider.ORDINARY | Provider.REPLY_PROGRESS:
                return True
            case Provider.SESSION_RELEASE:
                return self.handoffs.release is not None
            case Provider.SESSION_DELETE | Provider.CODEX_RUNTIME:
                return True
            case Provider.SCHEDULER:
                return self.schedules is not None
            case Provider.MODEL_SETTINGS:
                return self.session_models is not None or (self.policy.supports(CapabilityItem.MODEL_INTENT) and self.stored_models is not None)
            case Provider.STORED_MODELS:
                return self.stored_models is not None
            case Provider.ARCHIVED_DIRECTORY:
                return self.directory.archived_page is not None
            case Provider.CONVERSATION_RECORDS:
                return self.conversation_records is not None
            case Provider.TITLE_WRITER:
                return self.names.writer is not None
            case Provider.PERSISTENT_FORK:
                return self.forks is not None
            case Provider.NAME_GENERATOR:
                return self.names.generate is not None

    @property
    def session_form(self) -> SessionFormView:
        return SessionFormView.from_operations(
            self.policy.allows,
            inherited_source=self.policy.inherited_model_label,
            backend_name=self.policy.display_name,
            catch_up=self.policy.supports(CapabilityItem.CATCH_UP),
        )

    def session_model_options(self, binding_id: str, thread_id: str) -> SessionModelView:
        self.policy.require(OperationId.MODEL)
        port = self.session_models
        if port is None:
            raise BackendUnsupported("原生会话模型设置")
        binding = self._bindings.get(binding_id)
        if not thread_id or binding.native_thread_id != thread_id:
            raise SessionModelChanged("目标原生会话已变化，请重新打开配置。")
        return SessionModelView.capture(binding, port.options(binding), speed=self.policy.allows(OperationId.SPEED))

    async def apply_session_models(
        self, target: CurrentBindingTarget | ExactBindingTarget, *, thread_id: str,
        revisions: tuple[int, int, int], stamp: str, values: dict[str, str],
    ) -> ModelWriteReceipt:
        self.policy.require(OperationId.MODEL)
        if self.session_models is None:
            raise BackendUnsupported("原生会话模型设置")
        if "speed" in values:
            self.policy.require(OperationId.SPEED)
        async with self._scope_coordinator.hold(target.scope_key):
            binding = self._require_current(target) if isinstance(target, CurrentBindingTarget) else self._require_exact(target)[0]
            if not thread_id or binding.native_thread_id != thread_id:
                raise SessionModelChanged("目标原生会话已变化，请重新打开配置。")
            async with self.session_models.edit(binding) as writer:
                binding = self._bindings.get(binding.id)
                if revisions != (binding.settings_revision, binding.context_revision, binding.feedback_revision):
                    raise SessionModelChanged("会话配置已变化，请重新打开配置。")
                snapshot = self.status_source.snapshot(binding.id)
                if snapshot.lifecycle is not None or (snapshot.turn is not None and snapshot.turn.state
                        in {ActiveState.STOPPING, ActiveState.OBSERVATION_UNAVAILABLE}):
                    raise SessionModelChanged("会话正在停止、变更或状态未确认，暂不能修改模型配置。")
                current = self.session_model_options(binding.id, thread_id)
                return await apply_model_fields(writer, current, stamp, values)

    def title_writer_for(self) -> ManualTitleWriter:
        self.policy.require(OperationId.MANUAL_RENAME)
        writer = self.names.writer
        assert writer is not None
        # Native Codex validates materialization and lifecycle in rename_exact.
        return writer

    def _name_generator(self) -> Callable[[str], Awaitable[str]]:
        self.policy.require(OperationId.GENERATE_NAME)
        generate = self.names.generate
        assert generate is not None
        return generate

    def enable_schedules(self, *, app_id: str, scheduling: SchedulingPort, chat_info: Any = None) -> ScheduleService:
        if not self.policy.declares(OperationId.SCHEDULE):
            raise BackendUnsupported("定时任务")
        if self.schedules is None:
            self.schedules = ScheduleService(
                bindings=self._bindings, reader=scheduling,
                app_id=app_id, chat_info=chat_info,
                chat_target_validator=self.validate_chat_target,
                worktrees=lambda: self.worktrees, policy=self.policy, stored_models=self.stored_models,
            )
        elif self.schedules.app_id != app_id:
            raise ValueError("schedule management App identity cannot change")
        return self.schedules

    def set_schedule_creation_drain(
        self, callback: Callable[[str, float], Awaitable[bool]],
    ) -> None:
        self._schedule_creation_drain = callback

    def enable_defaults(self, *, app_id: str, chat_info: Any = None) -> SessionDefaultsService:
        if self.defaults is None:
            self.defaults = SessionDefaultsService(
                form_view=self.session_form,
                bindings=self._bindings, projects=self._projects,
                runtime=self.stored_models, app_id=app_id, chat_info=chat_info,
                chat_target_validator=self.validate_chat_target,
                blocking_io=self._blocking_io,
                worktrees=lambda: self.worktrees,
            )
        elif self.defaults.app_id != app_id:
            raise ValueError("default configuration App identity cannot change")
        return self.defaults

    @property
    def scope_coordinator(self) -> ScopeCoordinator:
        return self._scope_coordinator

    @property
    def native_delete_available(self) -> bool:
        return self.policy.supports(CapabilityItem.DELETE) and self.deletions.native_delete_available

    async def close(self, *, deadline: float | None = None) -> None:
        self.path_reads.close_admission()
        self._summary_reads_closed = True
        if self.schedules is not None:
            self.schedules.close_admission()
        await self.files.close(deadline=deadline)
        if self.worktrees is not None:
            await self.worktrees.close(deadline=deadline)
        await self._updates.close(deadline=deadline)
        if self._chat_labels is not None:
            await self._chat_labels.aclose()
        await self._blocking_io.aclose(deadline=deadline)
        if self._summary_reads:
            remaining = (
                1.0 if deadline is None
                else min(1.0, max(0.0, deadline - asyncio.get_running_loop().time()))
            )
            # Do not cancel SDK wrappers and lose accounting for their workers.
            # Any remaining reads finish when the shared Codex transport closes.
            await asyncio.wait(tuple(self._summary_reads), timeout=remaining)
        await self.path_reads.aclose(deadline=deadline)

    def set_service_ready(self, ready: bool) -> None:
        self._updates.set_service_ready(ready)

    async def update_status(self) -> dict[str, Any]:
        return await self._updates.status()

    async def instance_diagnostics(self) -> dict[str, Any]:
        return await self._updates.diagnostics()

    async def restart_service(self, *, installation_id: str) -> dict[str, Any]:
        return await self._updates.restart(installation_id=installation_id)

    async def register_project(
        self,
        *,
        alias: str,
        path: str | None,
        create_directory: bool,
        deadline: float | None = None,
    ) -> Project:
        return await self._blocking_io.submit(
            self._projects.register,
            alias=alias,
            path=path,
            create_directory=create_directory,
            deadline=deadline,
        )

    async def resolve_new_project(
        self, alias: str, *, deadline: float,
    ) -> Project:
        """Validate a creation cwd without blocking the shared event loop."""

        async with asyncio.timeout_at(deadline):
            while True:
                try:
                    return await self._blocking_io.submit(
                        self._projects.resolve_for_new,
                        alias,
                        deadline=deadline,
                    )
                except BlockingIOExecutorSaturated:
                    # Several plans commonly share a due minute. Wait within
                    # this short creation budget for existing filesystem I/O;
                    # no native execution is queued or concurrency-limited.
                    await self._blocking_io.drain(deadline=deadline)

    async def set_project_enabled(
        self,
        *,
        alias: str,
        enabled: bool,
        expected_revision: int,
    ) -> Project:
        return self._projects.set_enabled(
            alias=alias,
            enabled=enabled,
            expected_revision=expected_revision,
        )

    async def query_project_options(
        self,
        *,
        cursor: str | None = None,
        limit: int = 25,
        deadline: float,
    ) -> ProjectAggregatePage:
        """Read registered Projects without native catalog hydration."""

        return await self._bindings.query_project_aggregates(
            cursor=cursor,
            limit=limit,
            deadline_seconds=self._query_seconds(deadline),
        )

    async def query_projects(
        self,
        *,
        cursor: str | None = None,
        limit: int = 25,
        deadline: float,
    ) -> ProjectInventoryPage:
        page = await self._bindings.query_project_aggregates(
            cursor=cursor,
            limit=limit,
            deadline_seconds=self._query_seconds(deadline),
        )
        return ProjectInventoryPage(
            items=tuple(
                ProjectInventoryItem(
                    aggregate=item,
                    deleting=self._bindings.project_delete_in_progress(item.project.alias),
                )
                for item in page.items
            ),
            next_cursor=page.next_cursor,
        )

    async def preview_project_delete(
        self,
        *,
        alias: str,
        expected_revision: int,
        deadline: float,
        delete_worktrees: bool = False,
    ) -> ProjectDeleteSnapshot:
        self.policy.require(OperationId.PROJECT_DELETE)
        if delete_worktrees:
            self.policy.require(OperationId.WORKTREES)
        snapshot = await self._projects.preview_delete(
            alias, extra_side_ids=self._project_side_ids(alias),
            deadline_seconds=deadline - asyncio.get_running_loop().time(),
        )
        if snapshot.project.revision != expected_revision:
            raise StaleProject("Project 已改变，请刷新后重新确认。")
        self._require_project_delete_capability(snapshot)
        if delete_worktrees and snapshot.worktrees:
            if self.worktrees is None:
                raise WorktreeError("unavailable", "worktree 管理不可用，未开始删除。")
            for record in snapshot.worktrees:
                async with asyncio.timeout_at(deadline):
                    preview = await self.worktrees.preview_delete(record.id, delete_sessions=True,
                        _project_deletion_bindings=frozenset(item.binding.id for item in snapshot.bindings))
                if not preview["safe"]:
                    raise WorktreeError("unsafe_delete", "worktree 尚不可删除：" + "；".join(preview["reasons"]))
        return snapshot

    def _require_project_delete_capability(self, snapshot: ProjectDeleteSnapshot) -> None:
        if not self.native_delete_available and any(
            item.binding.native_thread_id is not None for item in snapshot.bindings
        ):
            raise ThreadDeleteUnavailable(f"{self.policy.display_name} 会话删除能力不可用，Project 未删除。")

    def _project_side_ids(self, alias: str) -> tuple[str, ...]:
        if self.removal_sides is None:
            return ()
        return tuple(side.side_id for side in self.removal_sides.project_side_snapshots(alias))

    async def delete_project(
        self,
        *,
        alias: str,
        expected_revision: int,
        expected_inventory_fingerprint: str,
        deadline: float | None = None,
        delete_worktrees: bool = False,
    ) -> ProjectDeletionResult:
        """Delete one confirmed inventory through the existing exact operations.

        Only short Registry transactions reserve admission.  Native operations
        hold their own Binding/Side lifecycle slots; neither a Project execution
        lock nor a durable batch job is introduced.  Partial work is never rolled
        back or automatically retried.
        """
        self.policy.require(OperationId.PROJECT_DELETE)
        if delete_worktrees:
            self.policy.require(OperationId.WORKTREES)
        loop = asyncio.get_running_loop()
        deadline = min(
            deadline if deadline is not None else float("inf"),
            loop.time() + _PROJECT_DELETE_SECONDS,
        )
        if deadline <= loop.time():
            raise TimeoutError("Project deletion deadline elapsed")
        extra_side_ids = self._project_side_ids(alias)
        self._require_project_delete_capability(await self._projects.preview_delete(
            alias, extra_side_ids=extra_side_ids, deadline_seconds=deadline - loop.time(),
        ))
        # The advisory reader can yield; capture current orphan Side ownership
        # again before the synchronous inventory validation and reservation.
        extra_side_ids = self._project_side_ids(alias)
        snapshot = self._projects.begin_delete(
            alias=alias,
            expected_revision=expected_revision,
            expected_inventory_fingerprint=expected_inventory_fingerprint,
            extra_side_ids=extra_side_ids,
        )
        failed_binding_id: str | None = None
        failed_side_id: str | None = None
        deleted_worktree_count = 0
        code = "deleted"
        worktree_reservations = ExitStack()
        deleted = False
        try:
            if self.handoffs.has_publication(alias):
                raise ForkPublicationInProgress(alias)
            if self._schedule_creation_drain is not None:
                drained = await self._schedule_creation_drain(
                    alias, min(deadline, loop.time() + _PROJECT_DELETE_STEP_SECONDS),
                )
                if not drained:
                    raise SchedulePublicationInProgress(alias)
            # Frozen plans cannot issue another claim. A publication with no
            # complete native identity remains in the exact remaining inventory;
            # do not pretend deleting its definition undid an external call.
            if any(
                run.phase in {"claimed", "publishing_topic", "binding_ready", "starting_turn"}
                or run.error_code == "publishing_unknown"
                for run in self._bindings.schedules.project_pending_runs(alias)
            ):
                raise SchedulePublicationInProgress(alias)
            if delete_worktrees and snapshot.worktrees and self.handoffs.require_idle_for_removal:
                if self.worktrees is None:
                    raise WorktreeError("unavailable", "worktree 管理不可用，剩余目录保留。")
                async with asyncio.timeout_at(deadline):
                    await self.worktrees.reserve_idle_cascade(snapshot.worktrees, worktree_reservations)
            bindings_by_id = {item.binding.id: item.binding for item in snapshot.bindings}
            parent_ids = tuple(dict.fromkeys([
                *bindings_by_id,
                *(side.parent_binding_id for side in snapshot.sides),
            ]))
            for index, parent_id in enumerate(parent_ids):
                binding = bindings_by_id.get(parent_id)
                failed_binding_id = binding.id if binding is not None else None
                failed_side_id = None
                sides = tuple(
                    side for side in snapshot.sides if side.parent_binding_id == parent_id
                )
                if sides:
                    if loop.time() >= deadline:
                        raise TimeoutError("Project deletion deadline elapsed")
                    async with asyncio.timeout_at(min(deadline, loop.time() + _PROJECT_DELETE_STEP_SECONDS)):
                        if self.removal_sides is not None:
                            await self.removal_sides.drain_project_side_creation(parent_id)
                    for side in sides:
                        failed_side_id = side.id
                        if self.removal_sides is not None and self._bindings.get_side_topic(side.id).state is SideTopicState.CREATING:
                            # Native setup may be done while Feishu is still
                            # publishing the root/topic.  Closing now could
                            # strand a late message without its route tombstone.
                            raise SidePublicationInProgress(side.id)
                        if loop.time() >= deadline:
                            raise TimeoutError("Project deletion deadline elapsed")
                        async with asyncio.timeout_at(min(deadline, loop.time() + _PROJECT_DELETE_STEP_SECONDS)):
                            closed = await self.close_side_for_removal(side)
                            if (
                                not closed.record.state.terminal
                                or (closed.outcome is not None and closed.outcome.error is not None)
                                or self.live_removal_side(side.id) is not None
                            ):
                                raise SideCloseFailed("关联 Side 的关闭尚未确认。")
                failed_side_id = None
                if binding is None:
                    continue
                if loop.time() >= deadline:
                    raise TimeoutError("Project deletion deadline elapsed")
                try:
                    async with asyncio.timeout_at(min(deadline, loop.time() + _PROJECT_DELETE_STEP_SECONDS)):
                        await self.delete_exact_binding(
                            target=ExactBindingTarget(binding.scope_key, binding.id, None),
                            expected_native_thread_id=binding.native_thread_id,
                        )
                except BindingNotFound:
                    # Another exact deletion may have completed since preview.
                    # Only absence of this same local identity can be skipped.
                    try:
                        self._bindings.get(binding.id)
                    except BindingNotFound:
                        pass
                    else:
                        raise
                # Exact deletion has released Store/Binding/Scope locks. Keep
                # the Project intent and frozen inventory across this yield.
                if index + 1 < len(parent_ids):
                    await asyncio.sleep(0)
            failed_binding_id = None
            worktree_reservations.close()
            if self._project_side_ids(alias):
                raise SideCloseFailed("Project 仍有未完成关闭的 Side。")
            if delete_worktrees and snapshot.worktrees:
                if self.worktrees is None:
                    raise WorktreeError("unavailable", "worktree 管理不可用，剩余目录保留。")
                for record in snapshot.worktrees:
                    current = self._bindings.worktrees.get(record.id)
                    if current != record:
                        raise WorktreeError("inventory_changed", "worktree 身份已经改变，剩余目录保留。")
                    preview = await self.worktrees.preview_delete(record.id, delete_sessions=False)
                    if not preview["safe"]:
                        raise WorktreeError("unsafe_delete", "剩余 worktree 未通过安全检查。")
                    result = await self.worktrees.delete(record.id, delete_sessions=False,
                        expected_fingerprint=preview["fingerprint"], deadline=deadline)
                    if not result["deleted"]:
                        raise WorktreeError(result["code"], "部分 worktree 删除未确认完成。")
                    deleted_worktree_count += 1
            self._projects.finish_delete(
                alias=alias,
                expected_revision=snapshot.project.revision,
                expected_inventory_fingerprint=snapshot.fingerprint,
            )
            deleted = True
        except Exception as error:
            logger.warning(
                "project_delete_incomplete project_alias=%s binding_id=%s side_id=%s error_type=%s",
                alias, failed_binding_id, failed_side_id, type(error).__name__,
            )
            if isinstance(error, ThreadLifecycleStateUnknown):
                code = "outcome_unknown"
            elif isinstance(error, TimeoutError):
                code = "deadline_exceeded"
            elif isinstance(error, (ThreadDeleteTargetChanged, SideIdentityMismatch)):
                code = "inventory_changed"
            elif isinstance(error, SideCloseFailed):
                code = "side_close_failed"
            elif isinstance(error, SidePublicationInProgress):
                code = "side_creation_in_progress"
            elif isinstance(error, SchedulePublicationInProgress):
                code = "schedule_creation_in_progress"
            elif isinstance(error, ForkPublicationInProgress):
                code = "fork_creation_in_progress"
            elif isinstance(error, WorktreeError):
                code = error.code
            else:
                code = "delete_failed"
        finally:
            # Cancellation or process shutdown leaves a disabled Project.  A
            # new explicit confirmation reads fresh identities; no loop resumes.
            worktree_reservations.close()
            self._projects.release_delete(
                alias=alias, expected_revision=snapshot.project.revision,
            )
        remaining = self._project_delete_remaining(snapshot, alias)
        remaining_side_count = sum(
            not self._bindings.get_side_topic(side.id).state.terminal
            or self.live_removal_side(side.id) is not None
            for side in snapshot.sides
        )
        return ProjectDeletionResult(
            alias, deleted, len(snapshot.bindings) - len(remaining), remaining,
            remaining_side_count, failed_binding_id, failed_side_id, code,
            len(snapshot.scheduled_plans),
            len(self._bindings.schedules.project_pending_runs(alias)),
            deleted_worktree_count,
            len(self._bindings.worktrees.list_for_project(alias, generation=snapshot.project.generation)),
        )

    def _project_delete_remaining(
        self, snapshot: ProjectDeleteSnapshot, alias: str,
    ) -> tuple[ThreadBinding, ...]:
        remaining = []
        for item in snapshot.bindings:
            try:
                binding = self._bindings.get(item.binding.id)
            except BindingNotFound:
                continue
            if binding.project_alias == alias:
                remaining.append(binding)
        return tuple(remaining)

    async def query_sessions(
        self,
        *,
        query: SessionQuery | None = None,
        cursor: BindingCursor | SessionNativeCursor | None = None,
        limit: int = 20,
        deadline: float,
    ) -> SessionInventoryPage:
        if query is None:
            query = SessionQuery()
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("page size must be between 1 and 100")
        if not isinstance(query.inventory_state, SessionInventoryState) or query.inventory_state not in {
            SessionInventoryState.ACTIVE, SessionInventoryState.ARCHIVED, SessionInventoryState.LAZY,
        }:
            raise ValueError("Session inventory state filter is invalid")
        if query.sort_by not in {"created_at", "updated_at"} or query.sort_direction not in {"asc", "desc"}:
            raise ValueError("Session ordering is invalid")
        for lower, upper in (
            (query.created_from, query.created_before),
            (query.updated_from, query.updated_before),
        ):
            if any(value is not None and (type(value) not in (int, float) or not math.isfinite(value)) for value in (lower, upper)):
                raise ValueError("Session time range is invalid")
            if lower is not None and upper is not None and lower >= upper:
                raise ValueError("Session time range is invalid")

        if query.search_term is not None:
            if not isinstance(query.search_term, str) or not query.search_term.strip():
                raise ValueError("Session search term is invalid")
            if query.inventory_state is SessionInventoryState.LAZY:
                raise ValueError("Lazy sessions do not support native search")

        if query.inventory_state is not SessionInventoryState.LAZY:
            item = CapabilityItem.ARCHIVED_DIRECTORY if query.inventory_state is SessionInventoryState.ARCHIVED else CapabilityItem.ACTIVE_DIRECTORY
            self.policy.require_item(item, "原生会话目录")
            if query.search_term:
                self.policy.require_item(CapabilityItem.DIRECTORY_SEARCH, "会话检索")
            if (query.sort_by, query.sort_direction) != ("updated_at", "desc"):
                self.policy.require_item(CapabilityItem.DIRECTORY_SORT, "会话排序")
        return await self.session_reads.page(query, cursor, limit, deadline)


    async def _native_session_page(
        self, query: SessionQuery, cursor: BindingCursor | SessionNativeCursor | None,
        limit: int, deadline: float,
    ) -> SessionInventoryPage:
        # Native timestamps belong to Codex, not the local Binding index. Lazy
        # has no native times and uses its separate registration-time order.
        local = replace(
            query.local, created_from=None, created_before=None,
            sort_direction=query.sort_direction,
            materialized=query.inventory_state is not SessionInventoryState.LAZY,
        )
        if query.inventory_state is SessionInventoryState.LAZY:
            if cursor is not None and not isinstance(cursor, BindingCursor):
                raise ValueError("Session cursor does not match its inventory state")
            page = await self._bindings.query_bindings(
                query=local, cursor=cursor, limit=limit,
                deadline_seconds=self._query_seconds(deadline),
            )
            return self._session_page(
                page.items, native={}, next_cursor=page.next_cursor,
            )

        if cursor is not None and not isinstance(cursor, SessionNativeCursor):
            raise ValueError("Session cursor does not match its inventory state")
        read = (self.directory.archived_page if query.inventory_state is SessionInventoryState.ARCHIVED
                else self.directory.active_page)
        if read is None:
            raise BackendUnsupported("原生会话目录")
        if read.native_page_size and cursor is not None and cursor.offset:
            raise ValueError("Native-sized directory pages require an exact page cursor")
        page = await read.query(self._bindings, replace(query, local=local), cursor, limit, deadline)
        native_state = NativeThreadCatalogState(query.inventory_state.value)
        return self._session_page(
            tuple(item.record for item in page.items),
            native={item.metadata.thread_id: NativeThreadView(native_state, item.metadata) for item in page.items},
            next_cursor=page.next_cursor,
        )

    async def query_scope_sessions(
        self,
        *,
        scope: FeishuScope,
        archived: bool = False,
        lazy: bool = False,
        cursor: BindingCursor | SessionNativeCursor | None = None,
        limit: int = 10,
        deadline: float,
    ) -> ScopeSessionPage:
        """Read one Scope page, with an independent exact current-session entry."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("page size must be between 1 and 100")
        if archived and lazy:
            raise ValueError("a Scope session page cannot be both archived and Lazy")
        if cursor is not None and not isinstance(cursor, BindingCursor if lazy else SessionNativeCursor):
            raise ValueError("Session cursor does not match its inventory state")
        self._query_seconds(deadline)
        current_binding = self._bindings.active_binding(scope.key)
        local = BindingQuery(app_id=scope.app_id, chat_id=scope.chat_id, scope_kind=scope.kind, topic_id=scope.topic_id)
        has_lazy = self._bindings.has_bindings(scope.key, materialized=False)
        if archived:
            self.policy.require(OperationId.ARCHIVED)
        directory = CapabilityItem.ARCHIVED_DIRECTORY if archived else CapabilityItem.ACTIVE_DIRECTORY
        if lazy or (self.policy.supports(directory) and self._bindings.has_bindings(scope.key, materialized=True)):
            inventory = SessionInventoryState.ARCHIVED if archived else SessionInventoryState.ACTIVE
            query = SessionQuery(local=local, inventory_state=SessionInventoryState.LAZY if lazy else inventory,
                                 sort_by="updated_at")
            page = await self.session_reads.page(query, cursor, limit, deadline)
            items, next_cursor = page.items, page.next_cursor
        else:
            items, next_cursor = (), None
        current = None
        if current_binding is not None and not archived:
            current = next((item for item in items if item.record.binding.id == current_binding.id), None)
            if current is None:
                # A current session omitted by the native list stays reachable
                # by its exact local identity, without hydrating all old rows.
                views = (await self._session_native_views((current_binding,), native=None, deadline=deadline))
                current = SessionInventoryItem(
                    BindingInventoryRecord(current_binding, self._bindings.get_scope(scope.key)),
                    views.get(current_binding.native_thread_id), ChatLabelResolver.fallback(scope.chat_id),
                )
        return ScopeSessionPage(
            items=items, next_cursor=next_cursor, current=current,
            active_binding_id=current_binding.id if current_binding is not None else None,
            has_lazy=has_lazy,
        )

    async def binding_conversation(
        self, binding_id: str, *, thread_id: str, deadline: float,
        cursor: str | None = None, limit: int = 10,
        previous_page: NativeConversationPage | None = None,
    ) -> NativeConversationPage:
        self.policy.require(OperationId.HISTORY)
        records = self.conversation_records
        assert records is not None
        binding = self._bindings.get(binding_id)
        if binding.native_thread_id is None or binding.native_thread_id != thread_id:
            raise NativeThreadMissing("Exact native Thread identity is no longer available")
        # The SDK request uses a synchronous worker. Count it after the caller
        # times out, sharing the existing bounded exact-read budget.
        async with asyncio.timeout_at(deadline):
            await self._summary_read_limiter.acquire()
            if self._summary_reads_closed or asyncio.get_running_loop().time() >= deadline:
                self._summary_read_limiter.release()
                raise RuntimeClosed("Native history reads are closed or expired")
            task = asyncio.create_task(records.read_page(
                binding, thread_id=thread_id, cursor=cursor, limit=limit, previous_page=previous_page, deadline=deadline,
            ))
            self._summary_reads.add(task)
            task.add_done_callback(self._summary_read_finished)
            answer = await asyncio.shield(task)
        # A lifecycle operation may remove/change the exact target during a read.
        current = self._bindings.get(binding_id)
        if current.native_thread_id != thread_id or answer.thread_id != thread_id:
            raise NativeThreadMissing("Exact native Thread identity changed during read")
        return answer

    async def binding_metadata_exact(
        self, binding_id: str, *, deadline: float,
    ) -> NativeThreadMetadata | None:
        if not self.policy.supports(CapabilityItem.SESSION_SUMMARY):
            return None
        return await self.session_reads.metadata(binding_id, deadline)


    async def _native_binding_metadata(self, binding_id: str, deadline: float) -> NativeThreadMetadata | None:
        """Read an exact Binding's display summary with the shared worker budget.

        A missing summary says nothing about native archive/existence state.
        Timed-out SDK workers remain counted until their requests finish.
        """
        self.policy.require_item(CapabilityItem.SESSION_SUMMARY, "会话摘要")
        binding = self._bindings.get(binding_id)
        views = await self._session_native_views((binding,), native=None, deadline=deadline)
        view = views.get(binding.native_thread_id)
        return view.metadata if view is not None else None

    async def query_side_topics(
        self,
        *,
        query: SideTopicQuery = SideTopicQuery(),
        cursor: SideTopicCursor | None = None,
        limit: int = 25,
        deadline: float,
    ) -> SideTopicInventoryPage:
        self.policy.require(OperationId.SIDE)
        projects = (query.project_alias,) if query.project_alias is not None else query.project_aliases
        page = await self._bindings.query_side_topics(
            query=query,
            cursor=cursor,
            limit=limit,
            deadline_seconds=self._query_seconds(deadline),
            extra_side_ids=self._runtime.side_ids_for_projects(projects) if projects else (),
        )
        parents = {}
        for item in page.items:
            parent_id = item.side_topic.parent_binding_id
            if parent_id in parents:
                continue
            try:
                parents[parent_id] = self._bindings.get(parent_id)
            except BindingNotFound:
                pass
        views = await self._session_native_views(
            tuple(parents.values()), native=None, deadline=deadline,
        )
        labels = self.cached_chat_labels(
            item.side_topic.chat_id for item in page.items
        )
        items = []
        for item in page.items:
            runtime = self._runtime.side_snapshot_exact(item.side_topic.id)
            parent = parents.get(item.side_topic.parent_binding_id)
            items.append(SideTopicInventoryItem(
                record=replace(item, project_alias=runtime.project_alias) if runtime is not None else item,
                chat=labels[item.side_topic.chat_id],
                runtime=runtime,
                parent_binding=parent,
                parent_metadata=(
                    views[parent.native_thread_id].metadata
                    if parent is not None and parent.native_thread_id in views else None
                ),
            ))
        return SideTopicInventoryPage(items=tuple(items), next_cursor=page.next_cursor)


    def _release_eligible(self, snapshot: BindingRuntimeSnapshot) -> bool:
        release = self.handoffs.release
        return release is not None and release.releasable(snapshot)

    async def binding_status_exact(
        self,
        binding_id: str,
        *,
        snapshot: BindingRuntimeSnapshot | None = None,
        catalog_state: NativeThreadCatalogState | None = None,
        deadline: float | None = None,
    ) -> BindingStatusProjection:
        binding = self._bindings.get(binding_id)
        before = self.status_source.capture(binding, snapshot)
        local = _project_binding_status(
            releasable=self._release_eligible, binding=binding,
            snapshot=before,
            catalog_state=catalog_state,
        )
        if local.primary_status_resolution in {
            BindingPrimaryStatusResolution.LOCAL,
            BindingPrimaryStatusResolution.ARCHIVED,
        }:
            return local
        if (
            not self.policy.supports(CapabilityItem.GOAL)
            or binding.native_thread_id is None
            or catalog_state is NativeThreadCatalogState.MISSING
        ):
            return _project_binding_status(
                releasable=self._release_eligible, binding=binding,
                snapshot=before,
                persisted_goal_resolved=True,
                catalog_state=catalog_state,
            )
        try:
            async with self._goal_status_read_limiter:
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("management query deadline elapsed")
                persisted_goal = await self._runtime.goal_snapshot_exact(binding)
        except asyncio.CancelledError:
            raise
        except (GoalControlError, ThreadLifecycleError):
            after = self.status_source.capture(binding)
            local_after = _project_binding_status(
                releasable=self._release_eligible, binding=binding,
                snapshot=after,
                catalog_state=catalog_state,
            )
            if (
                local_after.primary_status_resolution
                is BindingPrimaryStatusResolution.LOCAL
            ):
                return local_after
            raise
        after = self.status_source.capture(binding)
        return _project_binding_status(
            releasable=self._release_eligible, binding=binding,
            snapshot=after,
            persisted_goal=persisted_goal,
            persisted_goal_resolved=True,
            catalog_state=catalog_state,
        )

    async def binding_statuses_exact(
        self,
        *,
        binding_ids: Sequence[str],
        catalog_states: Mapping[
            str, NativeThreadCatalogState | None
        ] | None = None,
        deadline: float | None = None,
    ) -> tuple[BindingStatusProjection, ...]:
        binding_ids = self._validated_snapshot_ids(binding_ids, "Binding")
        if len(binding_ids) > 50:
            raise ValueError("Binding status request accepts at most 50 IDs")
        resolved_catalog_states = catalog_states or {}
        if not resolved_catalog_states.keys() <= set(binding_ids):
            raise ValueError("catalog states must target requested Bindings")
        async def resolve(binding_id: str) -> BindingStatusProjection:
            catalog_state = resolved_catalog_states.get(binding_id)
            try:
                if deadline is None:
                    return await self.binding_status_exact(
                        binding_id,
                        catalog_state=catalog_state,
                    )
                async with asyncio.timeout_at(deadline):
                    return await self.binding_status_exact(
                        binding_id,
                        catalog_state=catalog_state,
                        deadline=deadline,
                    )
            except asyncio.CancelledError:
                raise
            except (GoalControlError, ThreadLifecycleError, TimeoutError):
                binding = self._bindings.get(binding_id)
                return _project_binding_status(
                    releasable=self._release_eligible, binding=binding,
                    snapshot=self.status_source.capture(binding),
                    primary_status_unavailable=True,
                    catalog_state=catalog_state,
                )

        return tuple(await asyncio.gather(*(resolve(item) for item in binding_ids)))

    def runtime_snapshots(
        self,
        *,
        binding_ids: Sequence[str] = (),
        side_ids: Sequence[str] = (),
    ) -> RuntimeSnapshots:
        binding_ids = self._validated_snapshot_ids(binding_ids, "Binding")
        side_ids = self._validated_snapshot_ids(side_ids, "Side")
        if len(binding_ids) + len(side_ids) > 50:
            raise ValueError("runtime snapshot request accepts at most 50 IDs")
        if side_ids:
            self.policy.require(OperationId.SIDE)
        binding_snapshots = []
        for binding_id in binding_ids:
            binding = self._bindings.get(binding_id)
            binding_snapshots.append(
                _project_binding_status(
                    releasable=self._release_eligible, binding=binding,
                    snapshot=self.status_source.capture(binding),
                )
            )
        sides: list[SideSessionSnapshot] = []
        missing: list[str] = []
        for side_id in side_ids:
            snapshot = self._runtime.side_snapshot_exact(side_id)
            if snapshot is None:
                missing.append(side_id)
            else:
                sides.append(snapshot)
        return RuntimeSnapshots(
            bindings=tuple(binding_snapshots),
            sides=tuple(sides),
            missing_side_ids=tuple(missing),
        )

    async def create_current_binding(
        self,
        *,
        scope: FeishuScope,
        creator_id: str,
        project_alias: str,
        expected_project_revision: int | None = None,
        turn_settings: BindingTurnSettings | None = None,
        task_feedback: BindingTaskFeedback = BindingTaskFeedback(),
        message_context_mode: MentionContextMode = MentionContextMode.CURRENT_ONLY,
        context_anchor: MessageContextAnchor | None = None,
        deadline: float | None = None,
        only_if_empty: bool = False,
        worktree_id: str | None = None,
        worktree_create: dict[str, Any] | None = None,
    ) -> CreatedBinding:
        self.session_form.validate(turn_settings is not None, task_feedback, message_context_mode)
        if worktree_id is not None or worktree_create is not None:
            self.policy.require(OperationId.WORKTREES)
        parameters = dict(
            scope=scope, creator_id=creator_id, project_alias=project_alias,
            expected_project_revision=expected_project_revision,
            turn_settings=turn_settings, task_feedback=task_feedback,
            message_context_mode=message_context_mode, context_anchor=context_anchor,
            deadline=deadline, only_if_empty=only_if_empty,
            worktree_id=worktree_id, worktree_create=worktree_create,
        )
        if not only_if_empty:
            return await self._create_current_binding_once(**parameters)

        # Reserve only creation, not input execution. All callers subsequently
        # capture their own exact admission. Git and waiting never hold Scope.
        async with self._scope_coordinator.hold(scope.key):
            current = self._bindings.active_binding(scope.key)
            if current is not None:
                return CreatedBinding(project=None, binding=current, created=False)
            pending = self._default_creations.get(scope.key)
            owner = pending is None
            if pending is None:
                pending = asyncio.get_running_loop().create_future()
                pending.add_done_callback(
                    lambda result: result.exception() if not result.cancelled() else None
                )
                self._default_creations[scope.key] = pending
        if not owner:
            result = await asyncio.shield(pending)
            return replace(result, created=False, retained_worktree_cwd=None)
        try:
            result = await self._create_current_binding_once(**parameters)
        except BaseException as error:
            pending.set_exception(
                WorktreeError("creation_interrupted",
                    "自动创建已中断；请检查当前会话和受管 worktree 的实际结果，勿自动重试。")
                if isinstance(error, asyncio.CancelledError) else error
            )
            raise
        else:
            pending.set_result(result)
            return result
        finally:
            if self._default_creations.get(scope.key) is pending:
                del self._default_creations[scope.key]

    async def _create_current_binding_once(
        self,
        *,
        scope: FeishuScope,
        creator_id: str,
        project_alias: str,
        expected_project_revision: int | None,
        turn_settings: BindingTurnSettings | None,
        task_feedback: BindingTaskFeedback,
        message_context_mode: MentionContextMode,
        context_anchor: MessageContextAnchor | None,
        deadline: float | None,
        only_if_empty: bool,
        worktree_id: str | None,
        worktree_create: dict[str, Any] | None,
    ) -> CreatedBinding:
        project = await self._blocking_io.submit(
            self._projects.resolve_for_new,
            project_alias,
            expected_revision=expected_project_revision,
            deadline=deadline,
        )
        workspace = None
        resource = None
        if worktree_id is not None or worktree_create is not None:
            if self.worktrees is None or (worktree_id is not None and worktree_create is not None):
                raise WorktreeError("invalid_arguments", "无效的 worktree 创建选择。")
            if worktree_create is not None:
                if not isinstance(worktree_create, dict) or worktree_create.keys() - {"mode", "ref", "branch"}:
                    raise WorktreeError("invalid_arguments", "worktree 创建参数无效。")
                resource = await self.worktrees.create(project_alias=project.alias,
                    expected_project_revision=project.revision, **worktree_create)
                worktree_id = resource["id"]
            try:
                workspace = await self.worktrees.select(project_alias=project.alias, worktree_id=worktree_id,
                                                       expected_project_revision=project.revision)
            except Exception as error:
                if resource is not None:
                    raise WorktreeError("session_creation_failed",
                        f"worktree 已创建并保留：{resource['cwd']}；会话未创建，可在 Admin 检查后通过 /new 复用。",
                        details={"worktree": resource}) from error
                raise
        async with self._scope_coordinator.hold(scope.key):
            previous_id = self._active_id(scope.key)
            if only_if_empty and previous_id is not None:
                return CreatedBinding(
                    project=None, binding=self._bindings.get(previous_id), created=False,
                    retained_worktree_cwd=resource["cwd"] if resource is not None else None,
                )
            try:
                binding = self._bindings.create_channel_binding(
                    scope=scope,
                    project_alias=project.alias,
                    creator_id=creator_id,
                    expected_project_revision=(
                        project.revision if only_if_empty else expected_project_revision
                    ),
                    turn_settings=turn_settings,
                    task_feedback=task_feedback,
                    message_context_mode=message_context_mode,
                    context_anchor=context_anchor,
                    working_cwd=workspace.cwd if workspace is not None else None,
                    worktree_id=workspace.id if workspace is not None else None,
                )
            except (
                StoredProjectNotFound,
                StoredProjectDisabled,
                StoredProjectRevisionConflict,
            ) as error:
                if resource is not None:
                    raise WorktreeError("session_creation_failed",
                        f"worktree 已创建并保留：{resource['cwd']}；会话创建失败，可在 Admin 管理或通过 /new 复用。",
                        details={"worktree": resource}) from error
                self._raise_project_create_error(project_alias, error)
            except Exception as error:
                if resource is not None:
                    raise WorktreeError("session_creation_failed",
                        f"worktree 已创建并保留：{resource['cwd']}；会话创建未完成，请在 Admin 检查后通过 /new 复用。",
                        details={"worktree": resource}) from error
                if isinstance(error, (WorktreeConflict, WorktreeNotFound)):
                    raise WorktreeError("unavailable", f"所选 worktree 已不可用：{error}") from error
                raise
            try:
                await self.binding_pointer_changed(previous_id, binding.id)
            except Exception as error:
                if resource is not None:
                    raise WorktreeError("session_handoff_failed",
                        f"worktree 和会话已建立，但运行时交接失败；worktree {resource['cwd']} 已保留，请检查会话状态，勿重复创建。",
                        details={"worktree": resource, "bindingId": binding.id}) from error
                raise
        return CreatedBinding(project=project, binding=binding)

    async def resolve_turn_settings(
        self,
        *,
        model_id: str,
        effort_id: str,
        service_tier_id: str,
    ) -> BindingTurnSettings:
        self.policy.require(OperationId.STORED_MODEL)
        assert self.stored_models is not None
        resolved = await self.stored_models.resolve_model_settings(
            model_id=model_id, effort_id=effort_id, service_tier_id=service_tier_id,
        )
        return BindingTurnSettings(resolved.model_id, resolved.effort_id, resolved.service_tier_id)

    async def resume_current_binding(
        self,
        *,
        scope_key: str,
        reference: str,
        context_anchor: MessageContextAnchor | None = None,
    ) -> ThreadBinding:
        async with self._scope_coordinator.hold(scope_key):
            previous_id = self._active_id(scope_key)
            binding = self._bindings.resolve_reference(
                scope_key=scope_key,
                reference=reference,
            )
            try:
                activated = await self._runtime.activate_exact(
                    binding.id,
                    context_anchor=context_anchor,
                )
            except ThreadResumeNotFound as error:
                raise NativeThreadMissing(
                    "Codex 未找到该会话的可恢复记录；已保留会话，本次未切换。"
                ) from error
            await self.binding_pointer_changed(previous_id, activated.id)
            return activated

    async def restore_current_binding(
        self,
        *,
        scope_key: str,
        reference: str,
        context_anchor: MessageContextAnchor | None = None,
    ) -> ThreadBinding:
        self.policy.require(OperationId.UNARCHIVE)
        async with self._scope_coordinator.hold(scope_key):
            previous_id = self._active_id(scope_key)
            binding = self._bindings.resolve_reference(
                scope_key=scope_key,
                reference=reference,
            )
            restored = await self._runtime.restore_as_current_exact(
                binding.id,
                context_anchor=context_anchor,
            )
            await self.binding_pointer_changed(previous_id, restored.id)
            return restored

    async def configure_current_binding(
        self,
        *,
        target: CurrentBindingTarget,
        expected_settings_revision: int,
        expected_context_revision: int,
        expected_feedback_revision: int,
        settings: BindingTurnSettings | None,
        task_feedback: BindingTaskFeedback,
        message_context_mode: MentionContextMode,
        context_anchor: MessageContextAnchor | None,
    ) -> ThreadBinding:
        self.session_form.validate(settings is not None, task_feedback, message_context_mode)
        async with self._scope_coordinator.hold(target.scope_key):
            binding = self._require_current(target)
            return await self._runtime.configure_context_exact(
                binding_id=binding.id,
                expected_settings_revision=expected_settings_revision,
                expected_context_revision=expected_context_revision,
                expected_feedback_revision=expected_feedback_revision,
                settings=settings,
                task_feedback=task_feedback,
                message_context_mode=message_context_mode,
                context_anchor=context_anchor,
            )

    async def generate_current_binding_name(
        self, *, target: CurrentBindingTarget,
    ) -> GeneratedBindingName:
        async with self._scope_coordinator.hold(target.scope_key):
            generate = self._name_generator()
            binding = self._require_current(target)
        name = await generate(binding.id)
        async with self._scope_coordinator.hold(target.scope_key):
            current = self._require_current(target)
            if current.native_thread_id != binding.native_thread_id:
                raise CurrentBindingChanged(target.binding_id)
        return GeneratedBindingName(binding=current, name=name)

    async def rename_current_binding(
        self,
        *,
        target: CurrentBindingTarget,
        name: str,
    ) -> RenamedBinding:
        self.policy.require(OperationId.MANUAL_RENAME)
        async with self._scope_coordinator.hold(target.scope_key):
            binding = self._require_current(target)
            writer = self.title_writer_for()
        # Capture the exact target under Scope coordination, but never hold
        # that lock while waiting for a previous name writer to finish.
        normalized = await writer.rename_exact(binding.id, name)
        return RenamedBinding(binding=binding, name=normalized)

    async def archive_current_binding(
        self,
        *,
        target: CurrentBindingTarget,
    ) -> ThreadBinding:
        self.policy.require(OperationId.ARCHIVE)
        async with self._scope_coordinator.hold(target.scope_key):
            binding = self._require_current(target)
            previous_id = binding.id
        archived = await self._runtime.archive_exact(binding.id)
        async with self._scope_coordinator.hold(target.scope_key):
            current_id = self._active_id(target.scope_key)
            if previous_id == binding.id and current_id is None:
                await self.binding_pointer_changed(binding.id, None)
        return archived

    async def delete_current_binding(
        self,
        *,
        target: CurrentBindingTarget,
        expected_native_thread_id: str | None,
    ) -> ThreadBinding:
        self.policy.require(OperationId.DELETE if expected_native_thread_id is not None else OperationId.DELETE_BINDING)
        async with self._scope_coordinator.hold(target.scope_key):
            binding = self._require_current(target)
            if binding.native_thread_id != expected_native_thread_id:
                raise CurrentBindingChanged(
                    "the current Binding native Thread changed"
                )
        try:
            deleted = await self.deletions.delete_exact(
                binding.id,
                expected_native_thread_id=expected_native_thread_id,
            )
        except ThreadDeleteTargetChanged as error:
            raise CurrentBindingChanged(
                "the current Binding native Thread changed"
            ) from error
        async with self._scope_coordinator.hold(target.scope_key):
            current_id = self._active_id(target.scope_key)
            await self.binding_pointer_changed(binding.id, current_id)
        return deleted

    async def binding_pointer_changed(self, previous: str | None, current: str | None) -> None:
        if self.handoffs.pointer_changed is not None:
            await self.handoffs.pointer_changed(previous, current)

    async def fork_workspace(self, source: ThreadBinding) -> ThreadBinding:
        project = self._bindings.get_project(source.project_alias)
        cwd = await self.handoffs.workspace.resolve_binding_cwd(source.id, default_cwd=Path(project.cwd))
        if not cwd.is_absolute():
            raise ThreadLifecycleError("无法核实来源会话的工作目录。")
        worktree = self._bindings.worktrees.find_by_cwd(str(cwd), project_alias=project.alias,
                                                       project_generation=project.generation)
        return replace(source, working_cwd=str(cwd), worktree_id=worktree.id if worktree else None)

    async def release_current_binding(
        self,
        *,
        target: CurrentBindingTarget,
    ) -> ReleasedBinding:
        self.policy.require(OperationId.RELEASE)
        async with self._scope_coordinator.hold(target.scope_key):
            binding = self._require_current(target)
            release = self.handoffs.release
            assert release is not None
            disposition = await release.release_exact(binding.id)
            return ReleasedBinding(binding=binding, disposition=disposition)


    async def stop_current_binding(
        self,
        *,
        target: CurrentBindingTarget,
        acknowledge: StopAcknowledger | None = None,
        preview: StopPreview | None = None,
    ) -> StoppedBinding:
        attempt = preview.start if preview is not None else self._runtime.capture_turn_start(target.binding_id)
        start = await attempt.confirmed_target() if attempt is not None else None
        async with self._scope_coordinator.hold(target.scope_key):
            binding = self._require_current(target)
            if preview is not None and preview.precondition is not None:
                revision, turn = preview.precondition
                disposition = await self._runtime.stop_exact(binding.id, acknowledge=acknowledge,
                    expected_activity_revision=revision, expected_turn_id=turn)
            else:
                disposition = await self._runtime.stop_exact(binding.id, acknowledge=acknowledge, start=start)
            return StoppedBinding(binding=binding, disposition=disposition)

    async def activate_exact_binding(
        self,
        *,
        target: ExactBindingTarget,
    ) -> ThreadBinding:
        async with self._scope_coordinator.hold(target.scope_key):
            binding, previous_id = self._require_exact(target)
            try:
                activated = await self._runtime.activate_exact(binding.id)
            except ThreadResumeNotFound as error:
                raise NativeThreadMissing(
                    "Codex 未找到该会话的可恢复记录；已保留会话，本次未切换。"
                ) from error
            await self.binding_pointer_changed(previous_id, activated.id)
            return activated

    async def configure_exact_binding(
        self,
        *,
        target: ExactBindingTarget,
        expected_settings_revision: int,
        expected_context_revision: int,
        expected_feedback_revision: int,
        settings: BindingTurnSettings | None,
        task_feedback: BindingTaskFeedback,
        message_context_mode: MentionContextMode,
    ) -> ThreadBinding:
        self.session_form.validate(settings is not None, task_feedback, message_context_mode)
        async with self._scope_coordinator.hold(target.scope_key):
            binding, _ = self._require_exact(target)
            if binding.settings_revision != expected_settings_revision:
                raise BindingSettingsRevisionConflict(binding.id)
            if binding.context_revision != expected_context_revision:
                raise BindingContextRevisionConflict(binding.id)
            if binding.feedback_revision != expected_feedback_revision:
                raise BindingFeedbackRevisionConflict(binding.id)
            if (
                binding.message_context_mode is MentionContextMode.CURRENT_ONLY
                and message_context_mode is MentionContextMode.CATCH_UP
            ):
                raise SessionSettingsError(
                    "开启补齐未读上下文需要飞书消息边界，请在目标会话发送 /config。"
                )
            if settings is not None and settings != binding.turn_settings:
                settings = await self.resolve_turn_settings(
                    model_id=settings.model_id,
                    effort_id=settings.effort_id,
                    service_tier_id=settings.service_tier_id,
                )
            return await self._runtime.configure_context_exact(
                binding_id=binding.id,
                expected_settings_revision=expected_settings_revision,
                expected_context_revision=expected_context_revision,
                expected_feedback_revision=expected_feedback_revision,
                settings=settings,
                task_feedback=task_feedback,
                message_context_mode=message_context_mode,
                context_anchor=None,
            )

    async def generate_exact_binding_name(
        self, *, target: ExactBindingTarget,
    ) -> GeneratedBindingName:
        async with self._scope_coordinator.hold(target.scope_key):
            generate = self._name_generator()
            binding, _ = self._require_exact(target)
        name = await generate(binding.id)
        async with self._scope_coordinator.hold(target.scope_key):
            current, _ = self._require_exact(target)
            if current.native_thread_id != binding.native_thread_id:
                raise CurrentBindingChanged(target.binding_id)
        return GeneratedBindingName(binding=current, name=name)

    async def rename_exact_binding(
        self,
        *,
        target: ExactBindingTarget,
        name: str,
    ) -> RenamedBinding:
        self.policy.require(OperationId.MANUAL_RENAME)
        async with self._scope_coordinator.hold(target.scope_key):
            binding, _ = self._require_exact(target)
            writer = self.title_writer_for()
        normalized = await writer.rename_exact(binding.id, name)
        return RenamedBinding(binding=binding, name=normalized)

    async def archive_exact_binding(
        self,
        *,
        target: ExactBindingTarget,
    ) -> ThreadBinding:
        self.policy.require(OperationId.ARCHIVE)
        async with self._scope_coordinator.hold(target.scope_key):
            binding, previous_id = self._require_exact_lifecycle_target(target)
        archived = await self._runtime.archive_exact(binding.id)
        async with self._scope_coordinator.hold(target.scope_key):
            current_id = self._active_id(target.scope_key)
            if previous_id == binding.id and current_id is None:
                await self.binding_pointer_changed(binding.id, None)
        return archived

    async def restore_exact_binding(
        self,
        *,
        target: ExactBindingTarget,
    ) -> ThreadBinding:
        self.policy.require(OperationId.UNARCHIVE)
        async with self._scope_coordinator.hold(target.scope_key):
            binding, _ = self._require_exact(target)
            return await self._runtime.restore_exact(binding.id)

    async def restore_exact_binding_as_current(
        self,
        *,
        target: ExactBindingTarget,
    ) -> ThreadBinding:
        self.policy.require(OperationId.UNARCHIVE)
        async with self._scope_coordinator.hold(target.scope_key):
            binding, previous_id = self._require_exact(target)
            restored = await self._runtime.restore_as_current_exact(binding.id)
            await self.binding_pointer_changed(previous_id, restored.id)
            return restored

    async def delete_exact_lazy_binding(
        self,
        *,
        target: ExactBindingTarget,
    ) -> ThreadBinding:
        self.policy.require(OperationId.DELETE_BINDING)
        async with self._scope_coordinator.hold(target.scope_key):
            binding, previous_id = self._require_exact(target)
            deleted = await self.deletions.delete_lazy_exact(binding.id)
            current_id = self._active_id(target.scope_key)
            await self.binding_pointer_changed(previous_id, current_id)
            return deleted

    async def delete_exact_binding(
        self,
        *,
        target: ExactBindingTarget,
        expected_native_thread_id: str | None,
    ) -> ThreadBinding:
        self.policy.require(OperationId.DELETE if expected_native_thread_id is not None else OperationId.DELETE_BINDING)
        async with self._scope_coordinator.hold(target.scope_key):
            binding, previous_id = self._require_exact_lifecycle_target(target)
            if binding.native_thread_id != expected_native_thread_id:
                raise ThreadDeleteTargetChanged(
                    f"会话对应的 {self.policy.display_name} 会话已变化，本删除确认未执行。"
                )
        deleted = await self.deletions.delete_exact(
            binding.id,
            expected_native_thread_id=expected_native_thread_id,
        )
        async with self._scope_coordinator.hold(target.scope_key):
            current_id = self._active_id(target.scope_key)
            if previous_id == binding.id and current_id is None:
                await self.binding_pointer_changed(binding.id, None)
        return deleted

    async def delete_archived_exact_binding(
        self,
        *,
        target: ExactBindingTarget,
        expected_native_thread_id: str,
    ) -> ThreadBinding:
        self.policy.require(OperationId.DELETE_ARCHIVED)
        self.policy.require(OperationId.DELETE)
        async with self._scope_coordinator.hold(target.scope_key):
            binding, previous_id = self._require_exact_lifecycle_target(target)
            if binding.native_thread_id != expected_native_thread_id:
                raise ThreadDeleteTargetChanged(
                    f"归档会话对应的 {self.policy.display_name} 会话已变化，本删除确认未执行。"
                )
        deleted = await self.deletions.delete_archived_exact(
            binding.id,
            expected_native_thread_id=expected_native_thread_id,
        )
        async with self._scope_coordinator.hold(target.scope_key):
            current_id = self._active_id(target.scope_key)
            if previous_id == binding.id and current_id is None:
                await self.binding_pointer_changed(binding.id, None)
        return deleted

    async def release_exact_binding(
        self,
        *,
        target: ExactBindingTarget,
        runtime_precondition: RuntimePrecondition | None = None,
    ) -> ReleasedBinding:
        self.policy.require(OperationId.RELEASE, "api")
        async with self._scope_coordinator.hold(target.scope_key):
            binding, _ = self._require_exact(target)
            self._require_runtime_precondition(binding.id, runtime_precondition)
            release = self.handoffs.release
            assert release is not None
            disposition = await release.release_exact(binding.id)
            return ReleasedBinding(binding, disposition)

    async def stop_exact_binding(
        self,
        *,
        target: ExactBindingTarget,
        acknowledge: StopAcknowledger | None = None,
        runtime_precondition: RuntimePrecondition | None = None,
    ) -> StoppedBinding:
        attempt = self._runtime.capture_turn_start(target.binding_id) if runtime_precondition is None else None
        start = await attempt.confirmed_target() if attempt is not None else None
        async with self._scope_coordinator.hold(target.scope_key):
            binding, _ = self._require_exact(target)
            stop_kwargs: dict[str, object] = {"acknowledge": acknowledge}
            if start is not None:
                stop_kwargs["start"] = start
            if runtime_precondition is not None:
                stop_kwargs.update(
                    expected_activity_revision=(
                        runtime_precondition.activity_revision
                    ),
                    expected_turn_id=runtime_precondition.physical_turn_id,
                )
            disposition = await self._runtime.stop_exact(
                binding.id,
                **stop_kwargs,
            )
            return StoppedBinding(binding, disposition)

    async def recheck_exact_turn(
        self,
        *,
        target: ExactBindingTarget,
        runtime_precondition: RuntimePrecondition,
    ) -> ActiveTurnSnapshot:
        async with self._scope_coordinator.hold(target.scope_key):
            binding, _ = self._require_exact(target)
            turn_id = runtime_precondition.physical_turn_id
            if turn_id is None:
                raise RuntimeStateChanged("recheck requires an exact physical Turn")
            return await self._runtime.recheck_turn_exact(
                binding.id,
                expected_activity_revision=runtime_precondition.activity_revision,
                expected_turn_id=turn_id,
            )

    async def stop_side(
        self, *, target: CurrentSideTarget,
        acknowledge: StopAcknowledger | None = None,
        runtime_precondition: RuntimePrecondition | None = None,
    ) -> StopDisposition:
        self.policy.require(OperationId.SIDE)
        record = self._bindings.get_side_topic(target.side_id)
        self._require_side_identity(record, target)
        if record.state is not SideTopicState.OPEN:
            raise RuntimeStateChanged("Side 已不再处于可操作状态。")
        if runtime_precondition is None:
            return await self._runtime.stop_side(record.id, acknowledge=acknowledge)
        return await self._runtime.stop_side(
            record.id, acknowledge=acknowledge,
            expected_revision=runtime_precondition.activity_revision,
            expected_turn_id=runtime_precondition.physical_turn_id,
        )

    def live_removal_side(self, side_id: str) -> SideSessionSnapshot | None:
        if self.removal_sides is not None:
            return self.removal_sides.side_snapshot_exact(side_id)
        return None

    async def close_side_for_removal(self, side: SideTopicRecord) -> ClosedSide:
        target = CurrentSideTarget(side.id, side.app_id, side.chat_id, side.topic_id, side.root_message_id)
        if self.removal_sides is not None:
            return await self.close_side(target=target)
        return self._retire_missing_side(target)

    async def close_side(
        self,
        *,
        target: CurrentSideTarget,
    ) -> ClosedSide:
        self.policy.require(OperationId.SIDE)
        record = self._bindings.get_side_topic(target.side_id)
        self._require_side_identity(record, target)
        native = self.removal_sides
        if native is None:
            return self._retire_missing_side(target)
        if record.state.terminal and native.side_snapshot_exact(record.id) is None:
            return ClosedSide(record=record, outcome=None)
        if record.state.terminal:
            state = record.state
        elif record.state is SideTopicState.CREATING:
            state = SideTopicState.FAILED
        else:
            state = SideTopicState.CLOSED
        try:
            outcome = await native.close_side_exact(record.id, state=state)
        except SideSessionNotFound:
            return self._retire_missing_side(target)
        return ClosedSide(
            record=self._bindings.get_side_topic(record.id),
            outcome=outcome,
        )

    def _retire_missing_side(self, target: CurrentSideTarget) -> ClosedSide:
        current = self._bindings.get_side_topic(target.side_id)
        self._require_side_identity(current, target)
        if current.state is SideTopicState.OPEN:
            terminal = SideTopicState.EXPIRED
        elif current.state is SideTopicState.CREATING:
            terminal = SideTopicState.FAILED
        else:
            return ClosedSide(
                record=current,
                outcome=None,
                missing_runtime_session=True,
            )
        try:
            current = self._bindings.transition_side_topic(current.id, terminal)
        except SideTopicConflict:
            current = self._bindings.get_side_topic(current.id)
        return ClosedSide(
            record=current,
            outcome=None,
            missing_runtime_session=True,
        )

    def _session_page(
        self,
        records: Sequence[BindingInventoryRecord],
        *,
        native: dict[str, NativeThreadView],
        next_cursor: BindingCursor | SessionNativeCursor | None,
    ) -> SessionInventoryPage:
        labels = self.cached_chat_labels(
            record.scope.chat_id for record in records
        )
        return SessionInventoryPage(
            items=tuple(
                SessionInventoryItem(
                    record=record,
                    native=native.get(record.binding.native_thread_id),
                    chat=labels[record.scope.chat_id],
                )
                for record in records
            ),
            next_cursor=next_cursor,
        )

    async def _session_native_views(
        self,
        bindings: Sequence[ThreadBinding],
        *,
        native: dict[str, NativeThreadView] | None,
        deadline: float,
    ) -> dict[str, NativeThreadView]:
        views = {
            binding.native_thread_id: (native or {}).get(
                binding.native_thread_id, NativeThreadView(None, None),
            )
            for binding in bindings if binding.native_thread_id is not None
        }
        if not self.policy.supports(CapabilityItem.SESSION_SUMMARY):
            return views
        # Enrich known IDs for Scope cards, status and Side source displays.
        # An exact read alone cannot establish archive state.
        # The caller's deadline covers both queuing and the actual reads.

        async def hydrate(thread_id: str) -> None:
            try:
                metadata = await self._read_thread_summary(thread_id, deadline=deadline)
                if metadata is not None:
                    views[thread_id] = NativeThreadView(None, metadata)
            except Exception as diagnostic_error:
                logger.warning(
                    "session display metadata unavailable",
                    extra={"thread_id": thread_id, "error_type": type(diagnostic_error).__name__},
                )

        unresolved = tuple(
            thread_id for thread_id, view in views.items()
            if view.state is None and view.metadata is None
        )
        pending = iter(unresolved)

        async def hydrate_pending() -> None:
            for thread_id in pending:
                if self._summary_reads_closed or asyncio.get_running_loop().time() >= deadline:
                    break
                await hydrate(thread_id)

        # A large candidate set must not create one waiting Task per Thread.
        # The shared limiter still counts SDK requests after caller timeouts.
        await asyncio.gather(*(
            hydrate_pending()
            for _ in range(min(len(unresolved), _SESSION_SUMMARY_READ_CONCURRENCY))
        ))
        return views

    async def _read_thread_summary(
        self, thread_id: str, *, deadline: float,
    ) -> NativeThreadMetadata | None:
        read = self.directory.summary_exact
        if read is None:
            return None
        async with asyncio.timeout_at(deadline):
            await self._summary_read_limiter.acquire()
            if self._summary_reads_closed or asyncio.get_running_loop().time() >= deadline:
                self._summary_read_limiter.release()
                return None
            task = asyncio.create_task(read(thread_id))
            self._summary_reads.add(task)
            task.add_done_callback(self._summary_read_finished)
            return await asyncio.shield(task)

    def _summary_read_finished(self, task: asyncio.Task[NativeThreadMetadata | NativeConversationPage]) -> None:
        self._summary_reads.discard(task)
        self._summary_read_limiter.release()
        if not task.cancelled():
            task.exception()  # Consume failures even after the page wait expired.

    async def query_available_chats(
        self, *, query: str = "", page_token: str | None = None, page_size: int = 20,
    ) -> AvailableChatPage:
        if self._chat_directory is None:
            raise ChatDirectoryError("chat_query_unavailable", "群聊查询暂不可用。")
        return await self._chat_directory.query(query=query, page_token=page_token, page_size=page_size)

    async def validate_available_chat(self, chat_id: str) -> AvailableChat:
        if self._chat_directory is None:
            raise ChatDirectoryError("chat_query_unavailable", "群聊查询暂不可用。")
        return await self._chat_directory.validate(chat_id)

    async def validate_chat_target(self, chat_id: str) -> ValidatedChatTarget:
        if self._chat_directory is None:
            raise ChatDirectoryError("chat_query_unavailable", "飞书聊天校验暂不可用，请稍后重试。")
        return await self._chat_directory.validate_target(chat_id)

    def cached_chat_labels(self, chat_ids: Iterable[str]) -> dict[str, ChatLabel]:
        """Project a list immediately without starting Feishu name lookups."""
        if self._chat_labels is None:
            return {chat_id: ChatLabelResolver.fallback(chat_id) for chat_id in chat_ids}
        return self._chat_labels.cached_many(chat_ids)

    async def resolve_chat_labels(
        self,
        chat_ids: Iterable[str],
        *,
        deadline: float,
        lookup_budget_seconds: float | None = None,
    ) -> dict[str, ChatLabel]:
        """Enrich a bounded management result page using the shared label cache."""
        unique = tuple(dict.fromkeys(chat_ids))
        resolver = self._chat_labels
        if resolver is None:
            return {
                chat_id: ChatLabelResolver.fallback(chat_id)
                for chat_id in unique
            }
        return await resolver.resolve_many(
            unique, deadline=deadline, lookup_budget_seconds=lookup_budget_seconds,
        )

    @staticmethod
    def _query_seconds(deadline: float, *, maximum: float = 0.5) -> float:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError("management query deadline elapsed")
        return min(maximum, remaining)

    @staticmethod
    def _validated_snapshot_ids(
        values: Sequence[str],
        label: str,
    ) -> tuple[str, ...]:
        result = tuple(values)
        if len(set(result)) != len(result):
            raise ValueError(f"duplicate {label} snapshot ID")
        if any(
            not isinstance(value, str) or not value or value.strip() != value
            for value in result
        ):
            raise ValueError(f"{label} snapshot IDs must be non-empty exact strings")
        return result

    @staticmethod
    def _raise_project_create_error(alias: str, error: Exception) -> NoReturn:
        if isinstance(error, StoredProjectNotFound):
            raise UnknownProject(alias) from error
        if isinstance(error, StoredProjectDisabled):
            raise ProjectDisabled(f"Project {alias} 已停用，不能创建新会话。") from error
        if isinstance(error, StoredProjectRevisionConflict):
            raise StaleProject(
                f"Project {alias} 已被其他操作修改，请刷新后重试。"
            ) from error
        raise AssertionError("unexpected Project create error") from error

    def _require_current(self, target: CurrentBindingTarget) -> ThreadBinding:
        binding = self._bindings.active_binding(target.scope_key)
        if binding is None:
            raise NoCurrentBinding(target.scope_key)
        if binding.id != target.binding_id:
            raise CurrentBindingChanged(target.binding_id)
        return binding

    def _require_runtime_precondition(
        self,
        binding_id: str,
        expected: RuntimePrecondition | None,
    ) -> None:
        if expected is None:
            return
        snapshot = self.status_source.snapshot(binding_id)
        physical_turn_id = snapshot.turn.turn_id if snapshot.turn is not None else None
        if (
            snapshot.activity_revision != expected.activity_revision
            or physical_turn_id != expected.physical_turn_id
        ):
            raise RuntimeStateChanged(binding_id)

    def _require_exact(
        self,
        target: ExactBindingTarget,
    ) -> tuple[ThreadBinding, str | None]:
        current_id = self._active_id(target.scope_key)
        if current_id != target.expected_active_binding_id:
            raise ActivePointerChanged(target.scope_key)
        binding = self._bindings.get(target.binding_id)
        if binding.scope_key != target.scope_key:
            raise BindingScopeMismatch(target.binding_id)
        return binding, current_id

    def _require_exact_lifecycle_target(
        self,
        target: ExactBindingTarget,
    ) -> tuple[ThreadBinding, str | None]:
        """Resolve an exact Thread without coupling it to the Scope pointer."""

        current_id = self._active_id(target.scope_key)
        binding = self._bindings.get(target.binding_id)
        if binding.scope_key != target.scope_key:
            raise BindingScopeMismatch(target.binding_id)
        return binding, current_id

    def _active_id(self, scope_key: str) -> str | None:
        active = self._bindings.active_binding(scope_key)
        return active.id if active is not None else None

    @staticmethod
    def _require_side_identity(
        record: SideTopicRecord,
        target: CurrentSideTarget,
    ) -> None:
        if (
            record.app_id != target.app_id
            or record.chat_id != target.chat_id
            or record.topic_id != target.topic_id
            or record.root_message_id != target.root_message_id
        ):
            raise SideIdentityMismatch(target.side_id)
