"""Optional native operations consumed by the Channel layers."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar

from openai_codex import ExternalMessage

from ..account_rate_limits import AccountRateLimitsSnapshot
from ..bindings import SideTopicState, ThreadBinding
from ..domain import NativeCapability
from ..model_settings import ModelCatalog, TurnModelSettings
from ..prompt_inputs import PreparedPrompt
from ..runtime.codex_contracts import ActiveGoalSnapshot
from ..runtime.admission import InputWrite
from ..runtime.contracts import (
    CompactSubmission,
    ContextWindowUsage,
    GoalActivitySnapshot,
    GoalSubmission,
    NativeThreadMetadata,
    SideLifecycleOutcome,
    SideSessionSnapshot,
    SideSubmission,
    SideSubmissionAdmission,
    SideTurnActivitySnapshot,
    Submission,
    ThreadSubscriptionSnapshot,
    TurnActivitySnapshot,
    TurnProgressSnapshot,
)
from ..sdk_gap_adapter import GoalSnapshot
from ..sessions.sources import SideLookup


class GoalPort(Protocol):
    async def goal_snapshot(self, binding: ThreadBinding) -> GoalSnapshot | None: ...
    def active_goal(self, binding_id: str) -> ActiveGoalSnapshot | None: ...
    def goal_activity(
        self, binding_id: str, *, thread_id: str, logical_turn_id: str | None = None
    ) -> GoalActivitySnapshot | None: ...
    def goal_reply_activity(
        self, binding_id: str, *, thread_id: str, logical_turn_id: str
    ) -> TurnActivitySnapshot | None: ...
    async def start_goal(
        self, *, binding: ThreadBinding, cwd: Path | None, objective: str, owner_id: str, origin: object
    ) -> GoalSubmission: ...
    async def resume_goal(
        self, *, binding: ThreadBinding, owner_id: str, origin: object, expected_created_at: int
    ) -> GoalSubmission: ...
    async def pause_goal(self, binding: ThreadBinding, *, expected_created_at: int) -> GoalSnapshot: ...
    async def clear_goal(self, binding: ThreadBinding, *, expected_created_at: int) -> bool: ...


class SidePort(SideLookup, Protocol):
    def side_snapshot(self, side_id: str) -> SideSessionSnapshot: ...
    def side_turn_activity(
        self, side_id: str, *, thread_id: str, turn_id: str, refresh_plan: bool = False
    ) -> SideTurnActivitySnapshot | None: ...
    async def capture_side_submission_admission(self, side_id: str) -> SideSubmissionAdmission: ...
    async def submit_side(
        self,
        *,
        side_id: str,
        input: PreparedPrompt,
        owner_id: str,
        origin: object,
        admission: SideSubmissionAdmission,
        skill_names: tuple[str, ...] = (),
    ) -> SideSubmission: ...
    async def create_side(
        self, *, side_id: str, binding: ThreadBinding, cwd: Path, creator_id: str
    ) -> SideSessionSnapshot: ...
    async def attach_side_topic(
        self, *, side_id: str, topic_id: str, root_message_id: str
    ) -> SideSessionSnapshot: ...
    async def close_side(
        self, side_id: str, *, state: SideTopicState = SideTopicState.CLOSED
    ) -> SideLifecycleOutcome: ...


class ModelPort(Protocol):
    async def model_catalog(self) -> ModelCatalog: ...
    async def native_thread_model(self, binding_id: str) -> str: ...
    async def resolve_model_settings(
        self, *, model_id: str, effort_id: str, service_tier_id: str
    ) -> TurnModelSettings: ...


class CompactionPort(Protocol):
    def is_compacting(self, binding_id: str) -> bool: ...
    async def compact(self, *, binding: ThreadBinding, owner_id: str, origin: object) -> CompactSubmission: ...


class ContextUsagePort(Protocol):
    def context_window_usage(self, binding_id: str) -> ContextWindowUsage | None: ...
    def context_window_read_failed_at(self, binding_id: str, thread_id: str) -> float | None: ...


class CollaborationPort(Protocol):
    def track_topic_creation(self, project_alias: str) -> AbstractAsyncContextManager[None]: ...
    def require_topic_creation_open(self, project_alias: str) -> None: ...
    async def submit_external(
        self,
        *,
        binding: ThreadBinding,
        cwd: Path | None,
        message: ExternalMessage,
        owner_id: str,
        origin: object,
        model: str | None = None,
        title: str | None = None,
    ) -> Submission: ...


class ScheduledTopicPort(Protocol):
    async def submit_initial(
        self,
        *,
        run_id: str,
        binding: ThreadBinding,
        cwd: Path,
        input: str,
        owner_id: str,
        origin: object,
        skill_names: tuple[str, ...] = (),
    ) -> InputWrite: ...


class QuotaPort(Protocol):
    async def account_rate_limits(self) -> AccountRateLimitsSnapshot: ...


class SummaryPort(Protocol):
    async def thread_summary(self, thread_id: str) -> NativeThreadMetadata: ...


class SubscriptionPort(Protocol):
    def thread_subscription_snapshot(self, binding_id: str) -> ThreadSubscriptionSnapshot | None: ...
    async def binding_pointer_changed(
        self, previous_binding_id: str | None, current_binding_id: str | None
    ) -> None: ...


class ActivityPort(Protocol):
    def turn_progress(self, binding_id: str) -> TurnProgressSnapshot | None: ...


@dataclass(frozen=True, slots=True)
class ChannelModules:
    probes: Callable[[], frozenset[NativeCapability]] = frozenset
    goals: GoalPort | None = None
    sides: SidePort | None = None
    models: ModelPort | None = None
    compaction: CompactionPort | None = None
    context: ContextUsagePort | None = None
    collaboration: CollaborationPort | None = None
    scheduled_topic: ScheduledTopicPort | None = None
    quota: QuotaPort | None = None
    summaries: SummaryPort | None = None
    subscriptions: SubscriptionPort | None = None
    activity: ActivityPort | None = None


_Module = TypeVar("_Module")


def required(port: _Module | None) -> _Module:
    """A declared operation must have its implementation at assembly."""
    if port is None:
        raise RuntimeError("Declared Channel operation has no module port")
    return port
