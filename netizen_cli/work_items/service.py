"""Application boundary for work items and authenticated, read-only Side access."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Protocol

from ..backends import BackendPolicy, OperationId
from ..bindings import BindingStore, ThreadBinding
from ..mcp_transport import native_subagent_kind, native_thread_id
from ..runtime.contracts import SideSessionSnapshot
from ..sessions.errors import SessionToolError
from ..sessions.policy import SessionPolicyService
from ..sessions.sources import resolve_session_source
from .errors import WorkItemError
from .models import DependencyFilter, Status
from .schema import CreateItem, LinkSession, ListItems, ListLabels, RelateItems, UpdateItem, ViewItem, parse
from .settings import WorkItemConfigService


class SideLookup(Protocol):
    def side_snapshot_for_thread(self, thread_id: str) -> SideSessionSnapshot | None: ...


class WorkItemService:
    def __init__(self, bindings: BindingStore, app_id: str, config: WorkItemConfigService,
                 access: SessionPolicyService, backend: BackendPolicy, sides: SideLookup):
        self._bindings, self._app_id = bindings, app_id
        self._items, self.config = bindings.work_items, config
        self._access, self._backend, self._sides = access, backend, sides

    def _require_enabled(self) -> None:
        if not self.config.current.enabled:
            raise WorkItemError("work_items_disabled", "Work items are disabled. Do not retry.")

    async def list_items(self, *, statuses: Iterable[Status] | None = None, keyword: str | None = None,
                         part_of: str | None = None, binding_id: str | None = None,
                         dependencies: DependencyFilter | None = None,
                         labels: Sequence[str] = (),
                         cursor: str | None = None, limit: int = 20) -> dict[str, Any]:
        self._require_enabled()
        return await self._items.list_items(self._app_id, statuses=statuses, keyword=keyword,
                                            part_of=part_of, binding_id=binding_id, dependencies=dependencies,
                                            cursor=cursor, limit=limit, labels=labels)

    async def list_labels(self, *, keyword: str | None = None, cursor: str | None = None, limit: int = 20) -> dict[str, Any]:
        self._require_enabled()
        return await self._items.list_labels(self._app_id, keyword=keyword, cursor=cursor, limit=limit)

    async def view_item(self, item_id: str, *, relation_cursor: str | None = None,
                        session_cursor: str | None = None, limit: int = 20, section: str | None = None) -> dict[str, Any]:
        self._require_enabled()
        return await self._items.view_item(self._app_id, item_id, relation_cursor=relation_cursor,
                                           session_cursor=session_cursor, limit=limit, section=section)

    async def call(self, name: str, arguments: object, meta: dict[str, Any] | None) -> dict[str, Any]:
        self._require_enabled()
        if not self.config.tools_loaded:
            raise WorkItemError("unavailable", "Work-item tools were not loaded for this process.")
        if not self._backend.allows(OperationId.WORK_ITEM_TOOLS):
            raise WorkItemError("backend_unsupported", "The backend does not provide work-item tools.")
        try:
            thread_id = native_thread_id(meta)
            subagent = native_subagent_kind(meta)
        except (TypeError, ValueError):
            raise WorkItemError("invalid_call_context", "Native caller metadata is malformed or conflicting.") from None
        if not thread_id or subagent is not None:
            raise WorkItemError("invalid_call_context", "A main-agent Thread ID is required. Subagents report back.")
        try:
            source = resolve_session_source(self._bindings, self._sides, self._app_id, thread_id)
        except SessionToolError as error:
            raise WorkItemError(error.code, str(error)) from None
        args = parse(name, arguments)
        caller = source.id if isinstance(source, ThreadBinding) else None
        access, _ = self._access.snapshot()
        if isinstance(args, ListLabels):
            return await self._items.list_labels(self._app_id, keyword=args.keyword, cursor=args.cursor,
                                                 limit=args.limit, tool=True)
        if isinstance(args, ListItems):
            if args.currentSession and caller is None:
                raise WorkItemError("invalid_call_context", "A Side cannot select currentSession.")
            statuses = [s for s in Status if not s.ended] if args.statuses is None else args.statuses
            result = await self._items.list_items(self._app_id, statuses=statuses, keyword=args.keyword,
                                                  part_of=args.partOf, binding_id=caller if args.currentSession else None,
                                                  dependencies=args.dependencies, labels=args.labels,
                                                  cursor=args.cursor, limit=args.limit, tool=True)
            if args.currentSession and result["total"] == 0:
                result["hint"] = ("No items linked to this session match. To search all items, "
                                  "omit currentSession and use an item ID or key words.")
            return result
        if isinstance(args, ViewItem):
            return await self._items.view_item(self._app_id, args.itemId, caller=caller, discovery=access.discovery,
                                               relation_cursor=args.relationCursor, session_cursor=args.sessionCursor)
        if caller is None:
            raise WorkItemError("invalid_call_context", "An open Side can only list and view items.")
        if isinstance(args, CreateItem):
            return self._items.create(self._app_id, caller, thread_id, args)
        if isinstance(args, UpdateItem):
            return self._items.update(self._app_id, caller, args)
        if isinstance(args, RelateItems):
            return self._items.relate_items(self._app_id, args)
        if isinstance(args, LinkSession):
            target = caller
            if args.threadId is not None and args.threadId != thread_id:
                binding = self._bindings.find_by_native_thread_id(args.threadId)
                if binding is None:
                    raise WorkItemError("target_not_registered", "Session was not found in this app.")
                target = binding.id
            return self._items.link_session(self._app_id, caller, args.itemId, target,
                                            link=args.action == "link", read_send=access.read_send)
        raise WorkItemError("invalid_arguments", "Unknown work-item operation.")

