"""Exact session close, persistent copy, and CLI deletion for the ACP adapter."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from acp import RequestError

from ...backends import AGY_STOP
from ...bindings import ThreadBinding
from ...builtin_skills import BuiltinSkillError
from ...session_deletion import DeleteReservation, SessionDeletion
from ...session_handoffs import SessionHandoffs, SessionRelease, WorkspaceUsage, require_release_idle, subscription_releasable
from ...session_providers import ForkPublications, PersistentFork
from ...worktrees.models import WorktreeConflict
from ...worktrees.removal import IdleWorktreeRemoval
from .. import limits
from ..contracts import (
    BindingRuntimeSnapshot,
    ThreadCompacting,
    InputRejected, ReleaseDisposition, RuntimeClosed, SteerRace, ThreadDeleteRejected, ThreadLifecycleError,
    ThreadLifecycleSnapshot, ThreadLifecycleState, ThreadLifecycleStateUnknown, ThreadReleaseError,
    ThreadReleaseStateUnknown, ThreadRunningConfiguration, ThreadSubscriptionSnapshot, ThreadSubscriptionState,
)
from .catalog import exact_workspace_row, find_session_row
from .execution import SessionMetadata, SessionStream
from .models import model_options
from .process import (
    LOGIN_REQUIRED, AgyConnection, AgyUnavailable, CleanerNonzeroExit, login_required, valid_session_id,
)

if TYPE_CHECKING:
    from .ordinary import AgyOrdinarySessions


async def _nothing_to_deliver() -> None:
    pass


class AgyLifecycle(ForkPublications):
    def __init__(self, sessions: AgyOrdinarySessions) -> None:
        super().__init__(sessions._bindings, lambda: sessions._accepting)
        self.sessions = sessions
        # A counted set lets concurrent forks from one cwd release only their own claim.
        self._fork_claims: Counter[tuple[int, Path]] = Counter()
        self._deleting: dict[str, ThreadLifecycleSnapshot] = {}
        self._releases: dict[str, tuple[int, ThreadSubscriptionSnapshot]] = {}
        self.deletions = SessionDeletion(self.bindings, sessions.lock, self.require_open, self.guard,
                                        self._reserve_delete, lambda: self, "agy")
        self.handoffs = SessionHandoffs(self, SessionRelease(self.release_exact, subscription_releasable), self,
                                        removal=partial(IdleWorktreeRemoval, unbound_usage=self.unbound_usage))

    def has_pending_operations(self) -> bool:
        return (bool(self._fork_claims)
                or any(op.state is ThreadLifecycleState.DELETING for op in self._deleting.values())
                or any(op.state is ThreadSubscriptionState.RELEASING for _, op in self._releases.values()))

    def process_exited(self, generation: int) -> None:
        for claim in tuple(self._fork_claims):
            if claim[0] == generation:
                del self._fork_claims[claim]

    def _release_claim(self, claim: tuple[int, Path]) -> None:
        if self._fork_claims[claim] > 1:
            self._fork_claims[claim] -= 1
        else:
            self._fork_claims.pop(claim, None)

    def unbound_usage(self, root: Path) -> bool:
        return (any(cwd.is_relative_to(root) for _, cwd in self._fork_claims)
                or any(cwd.is_relative_to(root) for cwd, _ in self.sessions.unadopted.values()))

    def require_open(self) -> None:
        if not self.accepting():
            raise RuntimeClosed("服务正在停止，暂不能更改会话。")

    def _release_snapshot(self, binding_id: str) -> ThreadSubscriptionSnapshot | None:
        record = self._releases.get(binding_id)
        if record is not None and (record[0] == self.sessions.number or record[1].state is ThreadSubscriptionState.RELEASING):
            return record[1]
        return None

    def blocked(self, binding_id: str) -> bool:
        release = self._release_snapshot(binding_id)
        return binding_id in self._deleting or release is not None and release.state in {
            ThreadSubscriptionState.RELEASING, ThreadSubscriptionState.RELEASE_UNKNOWN}

    def guard(self, binding_id: str) -> None:
        operation = self._deleting.get(binding_id)
        release = self._release_snapshot(binding_id)
        if (operation and operation.state is ThreadLifecycleState.UNKNOWN
                or release and release.state is ThreadSubscriptionState.RELEASE_UNKNOWN
                or self.sessions.uncertain_attachment(binding_id)):
            raise ThreadLifecycleStateUnknown("无法确认上次会话操作的结果，请先核查会话。")
        if self.sessions.reply_blocked_by_lifecycle(binding_id):
            raise ThreadLifecycleError("会话状态正在变更，请稍后重试。")

    def snapshot(self, binding_id: str) -> BindingRuntimeSnapshot:
        release = self._release_snapshot(binding_id)
        stream = self.sessions._stream(binding_id)
        session_id = stream.session_id if stream else self.bindings.get(binding_id).native_thread_id
        if session_id is not None and (stream or session_id in self.sessions.unadopted) and (
                release is None or release.state is ThreadSubscriptionState.RELEASED):
            release = ThreadSubscriptionSnapshot(binding_id, session_id, ThreadSubscriptionState.SUBSCRIBED, None)
        idle_stop_label = None
        compacting = self.sessions.is_compacting(binding_id)
        if stream is not None and stream.segment is None and not compacting:
            try:
                self.sessions._require_available(binding_id)
            except (InputRejected, WorktreeConflict):
                pass
            else:
                idle_stop_label = AGY_STOP.idle_label
        return BindingRuntimeSnapshot(binding_id, self.sessions._admission.revision(binding_id),
            self.sessions.active_turn(binding_id), None, compacting, self._deleting.get(binding_id), release,
            stream.metadata.context_usage if stream else None,
            idle_stop_label=idle_stop_label)

    async def resolve_binding_cwd(self, binding_id: str, *, default_cwd: Path) -> Path:
        return await self.sessions.resolve_binding_cwd(binding_id, default_cwd=default_cwd)

    async def worktree_usage(self, binding_id: str) -> WorkspaceUsage:
        async with self.sessions.lock(binding_id):
            binding = self.bindings.get(binding_id)
            if stream := self.sessions._stream(binding_id):
                return {"cwd": str(stream.cwd), "status": "unknown"}
            if binding.native_thread_id and (child := self.sessions.unadopted.get(binding.native_thread_id)):
                return {"cwd": str(child[0]), "status": "unknown"}
            try:
                project = self.bindings.get_project(binding.project_alias)
                cwd = await self.resolve_binding_cwd(binding_id, default_cwd=Path(project.cwd))
                self.guard(binding_id)
            except Exception:
                return {"cwd": None, "status": "unknown"}
            number = self.sessions.number
            if ((number is not None and (number, cwd) in self._fork_claims)
                    or any(child_cwd == cwd for child_cwd, _ in self.sessions.unadopted.values())):
                return {"cwd": str(cwd), "status": "unknown"}
            return {"cwd": str(cwd), "status": "active" if self.project_has_fork_creation(project.alias) else "idle"}

    async def _close(self, handle: AgyConnection, session_id: str, stream: SessionStream | None) -> asyncio.Task[None] | None:
        async with asyncio.timeout(30):
            if stream is not None:
                await stream.cancel_native_work()
            else:
                await handle.client.cancel(session_id=session_id)
            await handle.client.close_session(session_id=session_id)
        if self.sessions.number == handle.generation:
            self.sessions.unadopted.pop(session_id, None)
            self.sessions.pending_metadata.pop(session_id, None)
        if stream is None or self.sessions.attached.get(session_id) is not stream:
            return None
        del self.sessions.attached[session_id]
        if segment := stream.segment:
            execution = segment.execution
            self.sessions._host.discard(execution, "会话已关闭，无法确认这条消息的处理结果。")
            stream.segment = None
            return self.sessions._delivery.discarded(execution.target)
        return None

    async def release_exact(self, binding_id: str) -> ReleaseDisposition:
        async with self.sessions.lock(binding_id):
            self.require_open()
            self.guard(binding_id)
            binding = self.bindings.get(binding_id)
            if binding.native_thread_id is None:
                return ReleaseDisposition.NOT_MATERIALIZED
            active = self.sessions.active_turn(binding_id)
            if self.sessions.is_compacting(binding_id):
                raise ThreadCompacting("当前会话正在压缩上下文，不能释放订阅。")
            require_release_idle(active.state if active else None)
            stream = self.sessions._stream(binding_id)
            session_id = binding.native_thread_id
            if stream is not None:
                handle = stream.connection
            elif child := self.sessions.unadopted.get(session_id):
                _, handle = child
            else:
                return ReleaseDisposition.NOT_SUBSCRIBED
            number = handle.generation
            reserved = ThreadSubscriptionSnapshot(binding_id, session_id, ThreadSubscriptionState.RELEASING, None)
            self._releases[binding_id] = number, reserved
            self.sessions._admission.advance(binding_id)
        state = ThreadSubscriptionState.RELEASE_UNKNOWN
        try:
            retired = await self._close(handle, session_id, stream)
            if retired is not None:
                await asyncio.gather(retired, return_exceptions=True)
        except RequestError:
            state = ThreadSubscriptionState.SUBSCRIBED
            raise ThreadReleaseError("agy 未接受关闭会话的请求。") from None
        except (Exception, asyncio.CancelledError) as error:
            if isinstance(error, asyncio.CancelledError):
                raise
            raise ThreadReleaseStateUnknown("无法确认会话是否已经关闭。") from None
        else:
            state = ThreadSubscriptionState.RELEASED
            return ReleaseDisposition.RELEASED
        finally:
            if self._releases.get(binding_id) == (number, reserved):
                self._releases[binding_id] = number, replace(reserved, state=state)

    def _reserve_delete(self, binding: ThreadBinding) -> DeleteReservation:
        if binding.native_thread_id is not None and not valid_session_id(binding.native_thread_id):
            raise ThreadLifecycleError("会话标识无效，无法删除。")
        record = ThreadLifecycleSnapshot(binding.id, binding.native_thread_id, ThreadLifecycleState.DELETING)
        self._deleting[binding.id] = record
        self.sessions._admission.advance(binding.id)

        def finish() -> None:
            del self._deleting[binding.id]

        def unknown() -> None:
            self._deleting[binding.id] = replace(record, state=ThreadLifecycleState.UNKNOWN)

        return DeleteReservation(lambda: self._deleting.get(binding.id) is record, finish, finish, unknown,
                                 lambda: _nothing_to_deliver)

    async def delete(self, thread_id: str) -> None:
        binding = self.bindings.find_by_native_thread_id(thread_id)
        if binding is None or self._deleting.get(binding.id) != ThreadLifecycleSnapshot(
                binding.id, thread_id, ThreadLifecycleState.DELETING):
            raise ThreadDeleteRejected()
        stream = self.sessions._stream(binding.id)
        try:
            handle = stream.connection if stream else await self.sessions.acquire_generation()
        except AgyUnavailable:
            raise ThreadDeleteRejected() from None
        try:
            retired = await self._close(handle, thread_id, stream)
        except RequestError:
            raise ThreadDeleteRejected() from None
        self._releases.pop(binding.id, None)
        try:
            await self.sessions.process.clean(thread_id)
        except CleanerNonzeroExit:
            if await find_session_row(handle.client, thread_id) is not None:
                raise ThreadDeleteRejected() from None
        finally:
            if retired is not None:
                await asyncio.gather(retired, return_exceptions=True)

    async def copy_fork(self, source: ThreadBinding, *, expected_project_revision: int,
                        title: str | None) -> PersistentFork:
        if title is not None:
            raise ThreadLifecycleError("分支名称由 agy 自动生成。")

        def require_source() -> None:
            self.require_fork_creation_open(source.project_alias)
            self.bindings.worktrees.require_binding_not_deleting(source.id)
            self.guard(source.id)
            self.check_source(source, expected_project_revision, "agy")
            if self.sessions.is_compacting(source.id):
                raise ThreadCompacting("来源会话正在压缩上下文，完成前不能创建分支。")
            if self.sessions.active_turn(source.id) is not None:
                raise ThreadRunningConfiguration("来源会话正在执行，空闲后才能创建分支。")

        async with self.sessions.lock(source.id):
            require_source()
            session_id = source.native_thread_id
            assert session_id is not None
            handle = await self.sessions.acquire_generation()
            stream = self.sessions._stream(source.id)
            cwd = stream.cwd if stream else Path((await exact_workspace_row(handle.client, session_id)).cwd)
            require_source()
            if self.sessions.number != handle.generation or str(cwd) != source.working_cwd:
                raise SteerRace("来源会话或工作目录已变化，请重新发送 /fork。")
            self.bindings.worktrees.require_cwd_not_deleting(cwd)
            claim_key = handle.generation, cwd
            self._fork_claims[claim_key] += 1
            try:
                response = await self.sessions.resources.fork(handle.client, session_id, cwd)
            except BuiltinSkillError:
                self._release_claim(claim_key)  # Session resource preparation precedes the native request.
                raise
            except RequestError as error:
                self._release_claim(claim_key)
                if login_required(error):
                    self.sessions.process.reject_login(handle.generation)
                    raise ThreadLifecycleError(LOGIN_REQUIRED) from None
                raise ThreadLifecycleError("agy 未接受创建分支的请求。") from None
            except Exception:
                raise ThreadLifecycleError("无法确认分支是否已经创建，请先核查会话。") from None
        child = response.session_id
        if (not child.strip() or child == session_id or child in self.sessions.unadopted
                or self.bindings.find_by_native_thread_id(child) is not None):
            raise ThreadLifecycleError("无法确认分支是新的会话。")

        if self.sessions.number != handle.generation:
            raise ThreadLifecycleError("分支已创建，但执行进程已退出，无法接管会话。")
        claim = (cwd, handle)
        self.sessions.unadopted[child] = claim
        self.sessions.pending_metadata[child] = SessionMetadata()
        self._release_claim(claim_key)
        closing_child = False

        async def release_unbound() -> bool:
            nonlocal closing_child
            if (closing_child or self.sessions.unadopted.get(child) is not claim
                    or self.bindings.find_by_native_thread_id(child) is not None):
                return False
            closing_child = True
            try:
                async with asyncio.timeout(limits.FORK_RELEASE_TIMEOUT_SECONDS):
                    await self._close(handle, child, None)
                return True
            except Exception:
                return False

        try:
            row = await exact_workspace_row(handle.client, child)
            if Path(row.cwd) != cwd:
                if self.sessions.number == handle.generation:
                    claim = (Path(row.cwd), handle)
                    self.sessions.unadopted[child] = claim
                raise ThreadLifecycleError("无法确认分支继承了来源工作目录。")
        except (Exception, asyncio.CancelledError):
            await release_unbound()
            raise

        async def adopt(binding: ThreadBinding) -> bool:
            async with self.sessions.lock(binding.id):
                self.require_fork_creation_open(source.project_alias)
                current = self.bindings.get(binding.id)
                if (closing_child or current.native_thread_id != child or binding.native_thread_id != child
                        or current.scope_key != binding.scope_key or current.project_alias != source.project_alias):
                    raise SteerRace("分支绑定已变化，无法接管会话。")
                self.guard(binding.id)
                if existing := self.sessions.attached.get(child):
                    if existing.binding_id == current.id and existing.connection is handle:
                        return True
                    raise SteerRace("分支会话的连接已变化。")
                if self.sessions.unadopted.get(child) is not claim:
                    raise SteerRace("分支会话已关闭或连接已变化。")
                stream = self.sessions.new_stream(current, child, cwd, handle, model_options(response.config_options))
                stream.metadata = self.sessions.pending_metadata.pop(child)
                self.sessions.attached[child] = stream
                del self.sessions.unadopted[child]
                return True

        return PersistentFork(child, cwd, adopt, release_unbound, native_title=row.title)
