"""Narrow providers for ordinary session operations."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from .bindings import BindingCursor, BindingInventoryRecord, BindingStore, ProjectDisabled, ThreadBinding
from .runtime.admission import revisions
from .runtime.contracts import RuntimeClosed, SteerRace, ThreadNotMaterialized
from .runtime.codex_contracts import BindingRuntimeSnapshot
from .session_views import BackgroundWork, ContextUsageField, ModelStatusFields, SessionInventoryPage, SessionQuery
from .session_inventory import NATIVE_SESSION_PAGE_SIZE, NativeSessionCursor, NativeSessionPage, query_native_sessions
from .runtime.contracts import NativeConversationPage, NativeThreadCatalogPage, NativeThreadCatalogState, NativeThreadMetadata, ThreadSubscriptionSnapshot

if TYPE_CHECKING:
    from .codex_runtime import CodexRuntime


class ForkPublications:
    """Keep a Project's creation in flight through the last Binding write."""

    def __init__(self, bindings: BindingStore, accepting: Callable[[], bool]) -> None:
        self.bindings = bindings
        self.accepting = accepting
        self.owners: dict[asyncio.Task[object], str] = {}

    def project_has_fork_creation(self, project_alias: str) -> bool:
        return project_alias in self.owners.values()

    @asynccontextmanager
    async def track_fork_creation(self, project_alias: str) -> AsyncIterator[None]:
        task = asyncio.current_task()
        if task is None or task in self.owners:
            raise RuntimeError("topic creation must have one non-nested owning task")
        self.owners[task] = project_alias
        try:
            self.require_fork_creation_open(project_alias)
            yield
        finally:
            del self.owners[task]

    def require_fork_creation_open(self, project_alias: str) -> None:
        if not self.accepting():
            raise RuntimeClosed("服务正在停止，本次会话创建未完成。")
        task = asyncio.current_task()
        if task is None or self.owners.get(task) != project_alias:
            raise RuntimeError("topic creation handoff is not owned by this task")
        self.bindings.require_project_not_deleting(project_alias)

    def check_source(self, source: ThreadBinding, project_revision: int, backend: str) -> ThreadBinding:
        current = self.bindings.get(source.id)
        if (not current.active or current.scope_key != source.scope_key or current.project_alias != source.project_alias
                or current.native_thread_id != source.native_thread_id or revisions(current) != revisions(source)):
            raise SteerRace("来源会话或配置已变化，请重新发送 /fork。")
        if current.native_thread_id is None:
            raise ThreadNotMaterialized(f"当前会话尚无 {backend} 上下文；请先发送一条任务，再使用 /fork。")
        project = self.bindings.get_project(current.project_alias)
        if not project.enabled:
            raise ProjectDisabled("Project 已停用，不能创建分支。")
        if project.revision != project_revision:
            raise SteerRace("Project 已变化，请重新发送 /fork。")
        return current


@dataclass(frozen=True, slots=True)
class PersistentFork:
    child_id: str
    cwd: Path
    adopt: Callable[[ThreadBinding], Awaitable[bool]]
    release_unbound: Callable[[], Awaitable[bool]]
    native_title: str | None = None


class PersistentForkProvider(Protocol):
    def project_has_fork_creation(self, project_alias: str) -> bool: ...
    def track_fork_creation(self, project_alias: str) -> AbstractAsyncContextManager[None]: ...
    def require_fork_creation_open(self, project_alias: str) -> None: ...
    async def copy_fork(self, source: ThreadBinding, *, expected_project_revision: int,
                        title: str | None) -> PersistentFork: ...


@dataclass(frozen=True, slots=True)
class CodexPersistentForks:
    runtime: CodexRuntime

    def project_has_fork_creation(self, project_alias: str) -> bool:
        return self.runtime.project_has_fork_creation(project_alias)

    def track_fork_creation(self, project_alias: str) -> AbstractAsyncContextManager[None]:
        return self.runtime.track_fork_creation(project_alias)

    def require_fork_creation_open(self, project_alias: str) -> None:
        self.runtime.require_fork_creation_open(project_alias)

    async def copy_fork(self, source: ThreadBinding, *, expected_project_revision: int,
                        title: str | None) -> PersistentFork:
        assert source.working_cwd is not None
        thread = await self.runtime.fork_exact(source, expected_project_revision=expected_project_revision)
        return PersistentFork(thread.id, Path(source.working_cwd), adopt=lambda binding: self.runtime.adopt_fork(binding, thread, name=title),
                              release_unbound=lambda: self.runtime.release_unbound_fork(thread))


@runtime_checkable
class _NativeTitleWrite(Protocol):
    """Validate materialization and lifecycle at the exact Binding's native write boundary."""

    async def rename_exact(self, binding_id: str, name: str) -> str: ...


class ManualTitleWriter(_NativeTitleWrite, Protocol):
    @property
    def sync_hint(self) -> str | None: ...

    def eligible(self, binding: ThreadBinding, catalog_state: NativeThreadCatalogState | None) -> bool: ...


@dataclass(frozen=True, slots=True)
class _ExactTitleWriter:
    sync_hint = "保存后名称同步显示在 Codex App/CLI。"
    write: Callable[[str, str], Awaitable[str]]

    def eligible(self, binding: ThreadBinding, catalog_state: NativeThreadCatalogState | None) -> bool:
        return binding.native_thread_id is not None and catalog_state is NativeThreadCatalogState.ACTIVE

    async def rename_exact(self, binding_id: str, name: str) -> str:
        return await self.write(binding_id, name)


@runtime_checkable
class _CandidateSource(Protocol):
    @property
    def name_generator(self) -> Callable[[str], Awaitable[str]] | None: ...


@dataclass(frozen=True, slots=True)
class SessionNames:
    writer: ManualTitleWriter | None = None
    generate: Callable[[str], Awaitable[str]] | None = None

    @property
    def sync_hint(self) -> str:
        hint = self.writer.sync_hint if self.writer is not None else None
        return hint or "保存后才会改名，新名称将同步到原生会话。"

    @classmethod
    def from_runtime(cls, runtime: object) -> "SessionNames":
        # Keep the native methods responsible for their exact identity and locking.
        writer = None
        if isinstance(runtime, _NativeTitleWrite):
            native_writer = runtime
            writer = _ExactTitleWriter(
                lambda binding_id, name: native_writer.rename_exact(binding_id, name)
            )
        return cls(writer, runtime.name_generator if isinstance(runtime, _CandidateSource) else None)


@dataclass(frozen=True, slots=True)
class StatusSource:
    snapshot: Callable[[str], BindingRuntimeSnapshot]
    model: Callable[[ThreadBinding], Awaitable[ModelStatusFields]] | None = None
    context: Callable[[ThreadBinding, bool], ContextUsageField] | None = None
    subscription: Callable[[str], ThreadSubscriptionSnapshot | None] | None = None
    background_work: Callable[[ThreadBinding], Awaitable[BackgroundWork]] | None = None

    def capture(self, binding: ThreadBinding, snapshot: BindingRuntimeSnapshot | None = None) -> BindingRuntimeSnapshot:
        return snapshot or self.snapshot(binding.id)


@dataclass(frozen=True, slots=True)
class SessionListReads:
    page: Callable[[SessionQuery, BindingCursor | NativeSessionCursor | None, int, float], Awaitable[SessionInventoryPage]]
    metadata: Callable[[str, float], Awaitable[NativeThreadMetadata | None]]


class CatalogRead(Protocol):
    async def __call__(self, query: SessionQuery, *, cursor: str | None, deadline: float) -> NativeThreadCatalogPage: ...


@dataclass(frozen=True, slots=True)
class DirectoryPage:
    """A native catalogue read, joined to local Bindings by the shared pager."""
    read: CatalogRead
    max_page_size: int
    ordered_fields: frozenset[str]
    timestamp_fields: frozenset[str] = frozenset({"created_at", "updated_at"})

    async def query(
        self, bindings: BindingStore, query: SessionQuery, cursor: NativeSessionCursor | None, limit: int, deadline: float, *,
        match: Callable[[BindingInventoryRecord, NativeThreadMetadata], bool] | None = None,
    ) -> NativeSessionPage:
        return await query_native_sessions(
            bindings=bindings, read_page=partial(self.read, query), query=query.local,
            max_page_size=self.max_page_size, ordered_fields=self.ordered_fields,
            cursor=cursor, limit=limit, deadline=deadline, sort_key=query.sort_by, sort_direction=query.sort_direction,
            created_from=query.created_from, created_before=query.created_before,
            updated_from=query.updated_from, updated_before=query.updated_before, match=match,
        )


class SummaryRead(Protocol):
    async def __call__(self, thread_id: str, /) -> NativeThreadMetadata: ...


@dataclass(frozen=True, slots=True)
class SessionDirectory:
    """Independently supplied active, archived and exact-summary reads."""
    active_page: DirectoryPage | None = None
    archived_page: DirectoryPage | None = None
    summary_exact: SummaryRead | None = None

    def missing_creation_time(self) -> tuple[str, ...]:
        return tuple(state for state, page in (("active", self.active_page), ("archived", self.archived_page))
                     if page is not None and "created_at" not in page.timestamp_fields)

    def page_size_bound(self, state: str) -> int:
        page = self.archived_page if state == "archived" else self.active_page
        return page.max_page_size if page is not None else NATIVE_SESSION_PAGE_SIZE

    @classmethod
    def ordered_catalog(cls, read: Callable[..., Awaitable[NativeThreadCatalogPage]], summary: SummaryRead | None) -> SessionDirectory:
        """The native catalog accepts a requested size, search and ordering."""
        async def fetch(archived: bool, query: SessionQuery, *, cursor: str | None, deadline: float) -> NativeThreadCatalogPage:
            return await read(
                archived=archived, cursor=cursor, limit=NATIVE_SESSION_PAGE_SIZE,
                sort_key=query.sort_by, sort_direction=query.sort_direction, deadline=deadline,
                **({"search_term": query.search_term} if query.search_term is not None else {}),
            )
        ordered = frozenset({"updated_at", "created_at"})
        return cls(DirectoryPage(partial(fetch, False), NATIVE_SESSION_PAGE_SIZE, ordered, timestamp_fields=ordered),
                   DirectoryPage(partial(fetch, True), NATIVE_SESSION_PAGE_SIZE, ordered, timestamp_fields=ordered), summary)


class ConversationRecords(Protocol):
    async def read_page(
        self, binding: ThreadBinding, *, thread_id: str, cursor: str | None, limit: int,
        previous_page: NativeConversationPage | None, deadline: float,
    ) -> NativeConversationPage: ...


@dataclass(frozen=True, slots=True)
class ExactThreadRecords:
    """Adapt a reader whose native identity is the captured Thread ID."""
    read: Callable[..., Awaitable[NativeConversationPage]]

    async def read_page(
        self, binding: ThreadBinding, *, thread_id: str, cursor: str | None, limit: int,
        previous_page: NativeConversationPage | None, deadline: float,
    ) -> NativeConversationPage:
        return await self.read(thread_id, cursor=cursor, limit=limit, previous_page=previous_page, deadline=deadline)
