"""Native ports for exact subscription, workspace and ordinary topic handoffs."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypedDict, Literal

from .bindings import BindingStore
from .domain import ActiveState
from .worktrees.removal import WorktreeRemoval
from .runtime.contracts import (
    ReleaseDisposition, ThreadRunningConfiguration, ThreadStopping, ThreadSubscriptionState,
    TurnObservationUnavailable,
)

if TYPE_CHECKING:
    from .runtime.codex_contracts import BindingRuntimeSnapshot
    from .runtime.contracts import SideLifecycleOutcome, SideSessionSnapshot
    from .bindings import SideTopicState
    from .session_providers import PersistentForkProvider


class WorkspaceUsage(TypedDict):
    cwd: str | None
    status: Literal["idle", "active", "unknown"]


class SessionWorkspace(Protocol):
    async def resolve_binding_cwd(self, binding_id: str, *, default_cwd: Path) -> Path: ...
    async def worktree_usage(self, binding_id: str) -> WorkspaceUsage: ...


def require_release_idle(state: ActiveState | None) -> None:
    if state is ActiveState.STOPPING:
        raise ThreadStopping("当前 Turn 正在停止，不能释放订阅。")
    if state is ActiveState.OBSERVATION_UNAVAILABLE:
        raise TurnObservationUnavailable("当前 Turn 观测不可用，不能释放订阅；请重新检查或停止。")
    if state is not None:
        raise ThreadRunningConfiguration("当前 Turn 正在执行，不能释放订阅。")


def subscription_releasable(snapshot: BindingRuntimeSnapshot) -> bool:
    return snapshot.subscription is not None and snapshot.subscription.state in {
        ThreadSubscriptionState.SUBSCRIBED, ThreadSubscriptionState.RELEASE_PENDING,
    }


@dataclass(frozen=True, slots=True)
class SessionRelease:
    release_exact: Callable[[str], Awaitable[ReleaseDisposition]]
    releasable: Callable[[BindingRuntimeSnapshot], bool]


class RemovalSides(Protocol):
    def project_side_snapshots(self, alias: str) -> tuple[SideSessionSnapshot, ...]: ...
    def worktree_side_snapshots(self, root: Path) -> tuple[SideSessionSnapshot, ...]: ...
    def side_snapshot_exact(self, side_id: str) -> SideSessionSnapshot | None: ...
    async def drain_project_side_creation(self, binding_id: str) -> None: ...
    async def close_side_exact(self, side_id: str, *, state: SideTopicState) -> SideLifecycleOutcome: ...


@dataclass(frozen=True, slots=True)
class SessionHandoffs:
    workspace: SessionWorkspace
    release: SessionRelease | None = None
    forks: PersistentForkProvider | None = None
    pointer_changed: Callable[[str | None, str | None], Awaitable[None]] | None = None
    publication_in_progress: Callable[[str], bool] | None = None
    removal: Callable[[BindingStore, SessionWorkspace], WorktreeRemoval] = WorktreeRemoval
    live_sides: RemovalSides | None = None

    def has_publication(self, alias: str) -> bool:
        return ((self.forks is not None and self.forks.project_has_fork_creation(alias))
                or (self.publication_in_progress is not None and self.publication_in_progress(alias)))
