"""Native usage checks for the frozen worktree removal inventory."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from ..bindings import BindingNotFound, BindingStore, ThreadBinding
from .errors import WorktreeError
from .models import WorktreeDeleteSnapshot, WorktreeRecord

if TYPE_CHECKING:
    from ..binding_records import ProjectDeleteSnapshot
    from ..session_handoffs import SessionWorkspace


class WorktreeRemoval:
    def __init__(self, bindings: BindingStore, workspace: SessionWorkspace) -> None:
        self._bindings = bindings
        self._workspace = workspace

    @asynccontextmanager
    async def cascade_bindings(
        self, snapshot: ProjectDeleteSnapshot, *, delete_worktrees: bool, available: bool, deadline: float,
    ) -> AsyncIterator[dict[str, ThreadBinding]]:
        """Hand the workflow the exact Binding inventory frozen by the Project reservation."""
        yield {item.binding.id: item.binding for item in snapshot.bindings}

    async def reasons(
        self, snapshot: WorktreeDeleteSnapshot, usage_bindings: tuple[ThreadBinding, ...], *,
        delete_sessions: bool = False, project_deletion_bindings: frozenset[str] = frozenset(),
    ) -> list[str]:
        record, reasons = snapshot.record, []
        associated = {binding.id for binding in snapshot.bindings}
        for binding in snapshot.bindings:
            usage = await self._workspace.worktree_usage(binding.id)
            current = self._bindings.get(binding.id)
            if current.native_thread_id != binding.native_thread_id:
                reasons.append("关联会话已物化或身份发生改变，请重新预览。")
            if usage.get("cwd") != record.cwd:
                reasons.append("关联会话的实际目录已改变或无法确认，请先处理该会话。")
            if not delete_sessions and usage.get("status") != "idle":
                reasons.append("保留的关联会话正在使用目录或状态未知。")
        for binding in usage_bindings:
            if binding.id in project_deletion_bindings:
                continue
            usage = await self._workspace.worktree_usage(binding.id)
            if usage.get("status") != "idle":
                reasons.append("本实例另有已知会话使用此目录且仍活动或状态未知；它不属于级联删除清单。")
        if (record.origin_binding_id is not None and record.origin_binding_id not in associated
                and record.origin_binding_id not in project_deletion_bindings):
            try:
                self._bindings.get(record.origin_binding_id)
            except BindingNotFound:
                pass
            else:
                usage = await self._workspace.worktree_usage(record.origin_binding_id)
                if usage.get("status") != "idle":
                    reasons.append("创建来源会话仍活动或状态未知；它不会被级联删除。")
        return reasons


class IdleWorktreeRemoval(WorktreeRemoval):
    """Prove even selected sessions idle before the first destructive handoff."""

    def __init__(self, bindings: BindingStore, workspace: SessionWorkspace, *, unbound_usage: Callable[[Path], bool]) -> None:
        super().__init__(bindings, workspace)
        self._unbound_usage = unbound_usage

    async def reasons(
        self, snapshot: WorktreeDeleteSnapshot, usage_bindings: tuple[ThreadBinding, ...], *,
        delete_sessions: bool = False, project_deletion_bindings: frozenset[str] = frozenset(),
    ) -> list[str]:
        reasons = await super().reasons(snapshot, usage_bindings)
        if self._unbound_usage(Path(snapshot.record.root)):
            reasons.append("目录可能仍由未绑定的分支会话使用。")
        return reasons

    @asynccontextmanager
    async def cascade_bindings(
        self, snapshot: ProjectDeleteSnapshot, *, delete_worktrees: bool, available: bool, deadline: float,
    ) -> AsyncIterator[dict[str, ThreadBinding]]:
        with ExitStack() as reservations:
            if delete_worktrees and snapshot.worktrees:
                if not available:
                    raise WorktreeError("unavailable", "worktree 管理不可用，剩余目录保留。")
                async with asyncio.timeout_at(deadline):
                    await self._reserve_idle(snapshot.worktrees, reservations)
            async with super().cascade_bindings(snapshot, delete_worktrees=delete_worktrees,
                    available=available, deadline=deadline) as bindings:
                yield bindings

    async def _reserve_idle(self, records: tuple[WorktreeRecord, ...], reservations: ExitStack) -> None:
        store = self._bindings.worktrees
        # Reserve every directory before waiting on any Binding. Cross-Project users
        # and creators pass these same reservations on their next admission.
        snapshots = []
        for record in records:
            snapshot = store.preview_delete(record.id)
            if snapshot.record != record:
                raise WorktreeError("inventory_changed", "worktree 身份已经改变，未开始删除。")
            snapshots.append(store.reserve_delete(record.id, expected_fingerprint=snapshot.fingerprint))
            reservations.callback(store.release_delete, record.id)
        for snapshot in snapshots:
            usage = store.usage_bindings(snapshot.record.id)
            reasons = await self.reasons(snapshot, usage)
            if reasons:
                raise WorktreeError("unsafe_delete", "；".join(dict.fromkeys(reasons)))
