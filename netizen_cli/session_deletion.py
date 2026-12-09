"""Delete one reserved Binding using the exact native outcome."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from .bindings import BindingStore, ThreadBinding
from .runtime.contracts import (
    ThreadDeleteRejected, ThreadDeleteTargetChanged, ThreadDeleteUnavailable, ThreadLifecycleError, ThreadLifecycleStateUnknown,
)


class NativeDeletion(Protocol):
    """Return on confirmed deletion, raise ThreadDeleteRejected on a definite refusal.

    A lost response or cancellation leaves the effect unknown.
    """

    async def delete(self, thread_id: str) -> None: ...


class BindingDeletion(Protocol):
    @property
    def native_delete_available(self) -> bool: ...
    async def delete_lazy_exact(self, binding_id: str) -> ThreadBinding: ...
    async def delete_archived_exact(self, binding_id: str, *, expected_native_thread_id: str) -> ThreadBinding: ...
    async def delete_exact(self, binding_id: str, *, expected_native_thread_id: str | None) -> ThreadBinding: ...


@dataclass(frozen=True, slots=True)
class DeleteReservation:
    """Runtime ownership callbacks, all invoked under the Binding lock.

    discard() detaches the exact execution and returns its existing delivery callback.
    """
    owns_target: Callable[[], bool]
    finish: Callable[[], None]
    rejected: Callable[[], None]
    unknown: Callable[[], None]
    discard: Callable[[], Callable[[], Awaitable[None]]]


@dataclass(frozen=True, slots=True)
class SessionDeletion:
    """Coordinate Binding deletion with the runtime's own lifecycle reservation.

    require_native returns the writer admitted by the current local compatibility gate.
    Only its exact confirmed response authorizes local cleanup of a materialized session.
    """

    bindings: BindingStore
    lock: Callable[[str], asyncio.Lock]
    require_open: Callable[[], None]
    guard_lifecycle: Callable[[str], None]
    reserve: Callable[[ThreadBinding], DeleteReservation]
    require_native: Callable[[], NativeDeletion]
    backend_name: str

    @property
    def native_delete_available(self) -> bool:
        try:
            self.require_native()
        except ThreadDeleteUnavailable:
            return False
        return True

    async def delete_lazy_exact(self, binding_id: str) -> ThreadBinding:
        return await self._delete(binding_id, expected_native_thread_id=None, lazy_only=True)

    async def delete_exact(self, binding_id: str, *, expected_native_thread_id: str | None) -> ThreadBinding:
        return await self._delete(binding_id, expected_native_thread_id=expected_native_thread_id)

    async def delete_archived_exact(self, binding_id: str, *, expected_native_thread_id: str) -> ThreadBinding:
        return await self.delete_exact(binding_id, expected_native_thread_id=expected_native_thread_id)

    async def _delete(self, binding_id: str, *, expected_native_thread_id: str | None, lazy_only: bool = False) -> ThreadBinding:
        self.require_open()
        async with self.lock(binding_id):
            self.require_open()
            self.guard_lifecycle(binding_id)
            binding = self.bindings.get(binding_id)
            thread_id = binding.native_thread_id
            if lazy_only and thread_id is not None:
                raise ThreadDeleteUnavailable(
                    f"已有 {self.backend_name} 历史的会话不支持 Lazy 删除；本次未调用 {self.backend_name}。")
            if thread_id != expected_native_thread_id:
                raise ThreadDeleteTargetChanged(
                    f"会话对应的 {self.backend_name} 会话已变化，本删除确认未执行；请重新发送 /delete。")
            if thread_id is None:
                reservation = self.reserve(binding)
                try:
                    deleted = self.bindings.delete_binding(binding_id)
                except Exception as error:
                    reservation.unknown()
                    raise ThreadLifecycleStateUnknown("Lazy 会话删除结果未确认。") from error
                reservation.finish()
                return deleted
            native = self.require_native()
            reservation = self.reserve(binding)

        try:
            await native.delete(thread_id)
        except ThreadDeleteRejected as error:
            async with self.lock(binding_id):
                reservation.rejected()
            raise ThreadLifecycleError(f"{self.backend_name} 未完成本次删除，会话已保留。") from error
        except (Exception, asyncio.CancelledError) as error:
            async with self.lock(binding_id):
                reservation.unknown()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise ThreadLifecycleStateUnknown(
                f"{self.backend_name} 会话删除结果未确认；会话已保留，当前会话生命周期状态未知，不能自动重试。"
            ) from error

        commit_error: Exception | None = None
        async with self.lock(binding_id):
            if not reservation.owns_target():
                raise RuntimeError("native Thread lifecycle reservation changed")
            binding = self.bindings.get(binding_id)
            if binding.native_thread_id != thread_id:
                raise RuntimeError("native Thread lifecycle identity changed")
            deliver = reservation.discard()
            try:
                deleted = self.bindings.delete_binding(binding.id)
            except Exception as error:
                reservation.unknown()
                commit_error = error
        try:
            await deliver()
        finally:
            if commit_error is None:
                async with self.lock(binding_id):
                    reservation.finish()
        if commit_error is not None:
            raise ThreadLifecycleStateUnknown(
                f"{self.backend_name} 会话已删除，但 Netizen 中的会话记录删除结果未确认。"
            ) from commit_error
        return deleted
