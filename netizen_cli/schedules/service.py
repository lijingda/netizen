"""One management boundary for the MCP tool, Feishu cards and Admin."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..bindings import BindingNotFound, BindingQuery, BindingQueryBusy, BindingQueryClosed, BindingQueryTimeout, BindingStore, ProjectConflict, ProjectDeleting, ProjectDisabled, ProjectNotFound, ScopeNotFound
from ..channel.messages import public_chat_kind
from ..chat_targets import ChatTargetError, ChatTargetValidator
from ..model_settings import ModelCatalog, ModelCatalogError, STANDARD_SERVICE_TIER_ID, StoredModelSettings, catalog_failure_text
from ..backends import BackendPolicy, BackendUnsupported, CapabilityItem, OperationId
from ..skill_references import InvalidSkillReference, parse_skill_references
from ..session_settings import SessionSettings, SessionSettingsError
from ..worktrees.errors import WorktreeError
from ..worktrees.models import WorktreeNotFound
from ..worktrees.policy import WorkspacePolicy, WorkspacePolicyError
from .port import ScheduledTurnReader, SchedulingPort
from .models import MutationResult, Plan, Run, ScheduleError, ScheduleNotFound, ScheduleRule, plan_lifecycle

if TYPE_CHECKING:
    from ..worktrees.service import WorktreeService


logger = logging.getLogger(__name__)
_NATIVE_STATUSES = frozenset({"inProgress", "completed", "interrupted", "failed"})
_READ_CONCURRENCY = 4
_READ_TIMEOUT_SECONDS = 5.0
_FIELDS = {
    "options": {"chat_id", "binding_query", "project", "expected_project_revision"},
    "list": {"chat_id", "project", "enabled", "ended", "all", "cursor", "limit", "name", "target_kind", "target_binding_id"},
    "view": {"plan_id"},
    "create": {"name", "instructions", "project", "chat_id", "schedule", "timezone", "enabled", "request_id", "session_settings", "workspace", "expected_project_revision", "target_kind", "target_binding_id", "auto_archive"},
    "update": {"plan_id", "expected_revision", "request_id", "name", "instructions", "project", "chat_id", "schedule", "timezone", "enabled", "session_settings", "workspace", "expected_project_revision", "target_kind", "target_binding_id", "auto_archive"},
    "delete": {"plan_id", "expected_revision", "request_id"},
    "run_now": {"plan_id", "expected_revision", "request_id"},
    "runs": {"plan_id", "cursor", "limit"},
}


class _InputError(ScheduleError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def local_timezone() -> str | None:
    """Resolve an IANA name once; never guess from an ambiguous abbreviation."""
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    try:
        target = str(Path("/etc/localtime").resolve(strict=True))
        if "/zoneinfo/" in target:
            candidates.append(target.split("/zoneinfo/", 1)[1])
    except OSError:
        pass
    try:
        candidates.append(Path("/etc/timezone").read_text().strip())
    except OSError:
        pass
    for candidate in candidates:
        try:
            if candidate:
                ZoneInfo(candidate)
                return candidate
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return None


def require_schedule_inputs(policy: BackendPolicy, kind: str, *, instructions: str = "", auto_archive: bool = False,
                            settings: Mapping[str, Any] | None = None, workspace_mode: str = "project") -> None:
    item = CapabilityItem.SCHEDULE_BINDING if kind == "binding" else CapabilityItem.SCHEDULE_TOPIC
    policy.require_item(item, "定时原会话输入" if kind == "binding" else "定时新话题")
    if auto_archive:
        policy.require(OperationId.ARCHIVE)
    if workspace_mode != "project":
        policy.require(OperationId.WORKTREES)
    if not policy.supports(CapabilityItem.EXPLICIT_SKILL):
        try:
            explicit_skills = bool(parse_skill_references(instructions))
        except InvalidSkillReference:
            explicit_skills = True
        if explicit_skills:
            policy.require(OperationId.SKILLS)
    if settings:
        if settings.get("turn_settings") is not None:
            policy.require(OperationId.STORED_MODEL)
        if settings.get("message_context_mode") == "catch-up":
            policy.require_item(CapabilityItem.CATCH_UP, "群聊消息补齐")


def require_plan(policy: BackendPolicy, plan: Plan) -> None:
    require_schedule_inputs(policy, plan.target_kind, instructions=plan.instructions, auto_archive=plan.auto_archive,
                            settings=plan.session_settings.to_dict() if plan.session_settings else None,
                            workspace_mode=plan.workspace.mode if plan.workspace else "project")


class ScheduleService:
    def __init__(
        self, *, bindings: BindingStore, app_id: str, runtime: Any = None, reader: ScheduledTurnReader | None = None,
        chat_info: Any = None, wall_clock: Callable[[], float] = time.time,
        default_timezone: str | None = None,
        chat_target_validator: ChatTargetValidator | None = None,
        worktrees: Callable[[], WorktreeService | None] | None = None,
        policy: BackendPolicy, stored_models: StoredModelSettings | None = None,
    ) -> None:
        self._policy = policy
        self.app_id = app_id
        self._bindings = bindings
        self._store = bindings.schedules
        self._runtime: ScheduledTurnReader = reader if reader is not None else runtime or SchedulingPort()
        self._stored_models: StoredModelSettings | None = stored_models or (runtime if policy.allows(OperationId.STORED_MODEL) else None)
        self._chat_info = chat_info
        self._chat_target_validator = chat_target_validator
        self._worktrees = worktrees
        self._clock = wall_clock
        self.default_timezone = default_timezone or local_timezone()
        self._wake: Callable[[], None] = lambda: None
        self._refresh: Callable[[str], Awaitable[str | None]] | None = None
        self._run_now: Callable[[str, int, str, object], MutationResult] | None = None
        self._accepting = True

    def set_wake_handler(self, callback: Callable[[], None]) -> None:
        self._wake = callback

    def set_refresh_handler(self, callback: Callable[[str], Awaitable[str | None]]) -> None:
        self._refresh = callback

    def set_run_now_handler(self, callback: Callable[[str, int, str, object], MutationResult]) -> None:
        self._run_now = callback

    def close_admission(self) -> None:
        self._accepting = False

    def _source(self, native_thread_id: str | None, scope_key: str | None) -> tuple[Any, Any]:
        binding = None
        scope = None
        if native_thread_id:
            binding = self._bindings.find_by_native_thread_id(native_thread_id)
            if binding is not None:
                scope = self._bindings.get_scope(binding.scope_key)
        elif scope_key:
            try:
                scope = self._bindings.get_scope(scope_key)
                binding = self._bindings.active_binding(scope_key)
            except ScopeNotFound:
                pass
        if scope is None or scope.app_id != self.app_id:
            return None, None
        return scope, binding

    async def manage(
        self, request: Mapping[str, Any], *, native_thread_id: str | None = None,
        scope_key: str | None = None, source: str = "mcp",
    ) -> dict[str, Any]:
        try:
            if not self._policy.declares(OperationId.SCHEDULE):
                raise BackendUnsupported("定时任务")
            if not self._accepting:
                raise _InputError("unavailable", "服务正在停止，暂不接受定时任务管理。")
            if not isinstance(request, Mapping):
                raise ScheduleError("管理请求必须是对象。")
            mode = request.get("mode")
            if not isinstance(mode, str) or mode not in _FIELDS:
                raise ScheduleError("请选择 options/list/view/create/update/delete/run_now/runs 操作。")
            # Optional arguments treat null as omission, except settings,
            # workspace and the strict completion policy. False is a value.
            data = {key: value for key, value in request.items()
                    if mode == "run_now" or value is not None or key in {"session_settings", "workspace", "auto_archive"}}
            if set(data) - (_FIELDS[mode] | {"mode"}):
                raise ScheduleError("该操作包含不支持的字段。")
            if "expected_project_revision" in data:
                self._project_revision(data["expected_project_revision"])
            now = self._clock()
            # Hash the original structured intent, before clock-dependent
            # anchors or context defaults are materialized. Replays must also
            # work after the plan was edited/deleted or its once time passed.
            request_payload = {
                "app_id": self.app_id, "source": source,
                "context": [native_thread_id, scope_key],
                "request": {key: value for key, value in data.items() if key != "request_id"},
            }
            if mode in {"create", "update", "delete", "run_now"}:
                request_id = _text(data.get("request_id"), "request_id")
                replay = self._store.lookup_request(request_id, mode, request_payload, now=now)
                if replay is not None:
                    if mode == "run_now":
                        return await self._run_receipt(replay)
                    return await self._mutation(replay, now)
            scope, binding = self._source(native_thread_id, scope_key)
            chat_default = scope.chat_id if scope else None
            project_default = binding.project_alias if binding else None
            if mode == "options":
                return await self.options(native_thread_id=native_thread_id, scope_key=scope_key, **{
                    key: data[key] for key in ("chat_id", "binding_query", "project", "expected_project_revision") if key in data
                })
            if mode == "list":
                all_plans = data.get("all", False)
                _boolean(all_plans, "all")
                chat = data["chat_id"] if "chat_id" in data else (None if all_plans else chat_default)
                if not all_plans and not chat:
                    raise _InputError("context_required", "无法确定当前飞书聊天；请提供 chat_id 或 all=true。")
                filters = {"app_id": self.app_id, "chat_id": chat,
                           "project_alias": data.get("project"), "enabled": data.get("enabled"),
                           "ended": data.get("ended"), "target_kind": data.get("target_kind"),
                           "target_binding_id": data.get("target_binding_id")}
                if filters["target_kind"] is not None:
                    filters["target_kind"] = _target_kind(filters["target_kind"])
                for field in ("chat_id", "project_alias", "target_binding_id"):
                    if filters[field] is not None:
                        filters[field] = _text(filters[field], field)
                for field in ("enabled", "ended"):
                    if filters[field] is not None:
                        _boolean(filters[field], field)
                name = data.get("name")
                if name is not None:
                    _text(name, "name")
                size = _page_size(data)
                identity = {**filters, "name": name}
                after = _decode_cursor(data.get("cursor"), identity)
                plans = await self._store.list(**filters, now=now, name=name, after=after, limit=size + 1)
                return {"ok": True, "plans": await self._plans(plans[:size], now), "snapshot_at": now,
                        "next_cursor": _encode_cursor(plans[size - 1].id, identity) if len(plans) > size else None,
                        "default_timezone": self.default_timezone}
            if mode == "create":
                target_kind = _target_kind(data.get("target_kind", "new_topic"))
                self._require_request(target_kind, data)
                target_binding_id = None
                if target_kind == "binding":
                    self._reject_binding_overrides(data)
                    target_scope, target = self._binding_target(data, binding=binding)
                    target_binding_id = target.id
                    chat, project = target_scope.chat_id, target.project_alias
                    await self._validate_submitted_chat(chat)
                    settings = None
                    workspace, checked_project_revision = None, None
                else:
                    if "target_binding_id" in data:
                        raise ScheduleError("新话题模式不接受 target_binding_id。")
                    chat = _text(data["chat_id"] if "chat_id" in data else chat_default, "chat_id")
                    project = _text(data["project"] if "project" in data else project_default, "project")
                    chat_kind = await self._validate_submitted_chat(chat)
                    settings = await self._resolve_session_settings(data, binding=binding, chat_kind=chat_kind)
                    workspace = self._workspace_policy(data.get("workspace", {"mode": "project"}))
                    checked_project_revision = await self._check_workspace(
                        workspace, project=project, expected_revision=data.get("expected_project_revision"),
                    )
                rule = self._rule(data, now=now)
                enabled = data.get("enabled", True)
                _boolean(enabled, "enabled")
                auto_archive = data.get("auto_archive", False)
                _boolean(auto_archive, "auto_archive")
                result = self._store.create(
                    name=_text(data.get("name"), "name"),
                    instructions=_text(data.get("instructions"), "instructions"),
                    project_alias=project, app_id=self.app_id, chat_id=chat,
                    schedule=rule, enabled=enabled, source=source,
                    session_settings=settings,
                    workspace=workspace, checked_project_revision=checked_project_revision,
                    target_kind=target_kind, target_binding_id=target_binding_id,
                    auto_archive=auto_archive,
                    request_id=_text(data.get("request_id"), "request_id"), now=now,
                    request_payload=request_payload,
                )
                self._wake()
                return await self._mutation(
                    result, now, checked_workspace=(project, workspace) if workspace is not None else None,
                )
            plan = self._store.get(
                _text(data.get("plan_id"), "plan_id"), include_deleted=mode == "runs",
            )
            if plan.app_id != self.app_id:
                raise ScheduleNotFound("当前应用下没有这个定时计划。")
            if mode == "runs":
                size = _page_size(data)
                identity = {"plan_id": plan.id}
                after = _decode_cursor(data.get("cursor"), identity)
            observed: dict[str, str] = {}
            if mode in {"view", "runs"}:
                observed = await self._refresh_pending(plan)
                plan = self._store.get(plan.id, include_deleted=mode == "runs")
                now = self._clock()
            if mode == "view":
                return await self._detail(plan, now, observed=observed)
            if mode == "runs":
                runs = self._store.list_runs(plan.id, after=after, limit=size + 1)
                pending = self._store.pending_for_plan(plan.id)
                lifecycle = plan_lifecycle(plan, now=now, has_pending=pending is not None)
                selected = pending or (runs[0] if runs and not data.get("cursor") else None)
                timezone = plan.schedule.timezone if plan.schedule else "UTC"
                projections = await self._observe_runs([(run, timezone) for run in runs[:size]], observed=observed)
                for value in projections:
                    value["is_last"] = not lifecycle.has_trigger and selected is not None and value["id"] == selected.id
                return {"ok": True, "runs": projections, "snapshot_at": now,
                        "next_cursor": _encode_cursor(runs[size - 1].id, identity) if len(runs) > size else None}
            revision = data.get("expected_revision")
            if type(revision) is not int or revision < 1:
                raise ScheduleError("修改、删除或立即运行必须提供当前 expected_revision。")
            request_id = _text(data.get("request_id"), "request_id")
            if mode == "run_now":
                require_plan(self._policy, plan)
                if self._run_now is None:
                    raise _InputError("unavailable", "调度服务尚未就绪，暂不能立即运行。")
                if plan.target_kind == "new_topic":
                    assert plan.workspace is not None
                    await self._check_workspace(plan.workspace, project=plan.project_alias)
                # The synchronous handler rechecks exact identity, revision and
                # admission, then owns dispatch before this request can cancel.
                result = self._run_now(plan.id, revision, request_id, request_payload)
                return await self._run_receipt(result)
            if mode == "delete":
                inflight = self._store.pending_for_plan(plan.id) is not None
                result = self._store.delete(plan.id, expected_revision=revision, request_id=request_id, now=now, request_payload=request_payload)
                self._wake()
                return {"ok": True, "plan_id": result.plan_id, "revision": result.revision,
                        "inflight": inflight, "replayed": result.replayed}
            self._require_request(plan.target_kind, data)
            self._validate_target_update(data, plan)
            changes = {key: data[key] for key in ("name", "instructions", "chat_id", "enabled", "auto_archive") if key in data}
            if "enabled" in changes:
                _boolean(changes["enabled"], "enabled")
            if "auto_archive" in changes:
                _boolean(changes["auto_archive"], "auto_archive")
            if "project" in data:
                changes["project_alias"] = _text(data["project"], "project")
            if "chat_id" in changes:
                changes["chat_id"] = _text(changes["chat_id"], "chat_id")
            checked_project_revision = None
            if plan.target_kind == "new_topic":
                workspace = self._workspace_policy(data["workspace"]) if "workspace" in data else plan.workspace
                assert workspace is not None
                project = changes.get("project_alias", plan.project_alias)
                if workspace != plan.workspace or project != plan.project_alias:
                    checked_project_revision = await self._check_workspace(
                        workspace, project=project, expected_revision=data.get("expected_project_revision"),
                    )
                if "workspace" in data:
                    changes["workspace"] = workspace
            if "session_settings" in data or "chat_id" in changes:
                chat_kind = await self._validate_submitted_chat(changes.get("chat_id", plan.chat_id))
                if "session_settings" in data or changes.get("chat_id", plan.chat_id) != plan.chat_id:
                    changes["session_settings"] = await self._resolve_session_settings(data, previous=plan.session_settings, chat_kind=chat_kind)
            if "schedule" in data or "timezone" in data:
                changes["schedule"] = self._rule(data, now=now, previous=plan.schedule)
            result = self._store.update(plan.id, expected_revision=revision, request_id=request_id, changes=changes, now=now, request_payload=request_payload,
                                        checked_project_revision=checked_project_revision,
                                        expected_project_revision=data.get("expected_project_revision"))
            self._wake()
            return await self._mutation(
                result, now,
                checked_workspace=(project, workspace) if checked_project_revision is not None else None,
            )
        except (BackendUnsupported, InvalidSkillReference, ScheduleError, SessionSettingsError, BindingNotFound, ScopeNotFound, ProjectNotFound, ProjectConflict) as error:
            return _failure(error)

    async def preview(self, request: Mapping[str, Any], *, native_thread_id: str | None = None, scope_key: str | None = None) -> dict[str, Any]:
        try:
            if not isinstance(request, Mapping):
                raise ScheduleError("预览请求必须是对象。")
            now = self._clock()
            scope, binding = self._source(native_thread_id, scope_key)
            plan = self._store.get(_text(request["plan_id"], "plan_id")) if request.get("plan_id") else None
            if plan is not None and plan.app_id != self.app_id:
                raise ScheduleNotFound("当前应用下没有这个定时计划。")
            target_kind = _target_kind(request.get("target_kind", plan.target_kind if plan else "new_topic"))
            self._require_request(target_kind, request)
            if plan is not None:
                self._validate_target_update(request, plan)
            if target_kind == "binding":
                self._reject_binding_overrides(request)
                target_scope, target = self._binding_target(
                    {"target_binding_id": plan.target_binding_id} if plan else request, binding=binding,
                )
                await self._validate_chat(target_scope.chat_id)
                settings = None
                effective = SessionSettings.from_binding(target).to_dict()
            else:
                if request.get("target_binding_id") is not None:
                    raise ScheduleError("新话题模式不接受 target_binding_id。")
                chat = request["chat_id"] if request.get("chat_id") is not None else (plan.chat_id if plan else scope.chat_id if scope else None)
                kind = await self._validate_chat(_text(chat, "chat_id")) if chat is not None else None
                settings = await self._resolve_session_settings(request, binding=binding, previous=plan.session_settings if plan else None, chat_kind=kind)
                effective = settings.to_dict()
            rule = self._rule(request, now=now, previous=plan.schedule if plan else None)
            auto_archive = request.get("auto_archive", plan.auto_archive if plan else False)
            _boolean(auto_archive, "auto_archive")
            boundary = max(now, plan.processed_through or now) if plan else now
            return {"ok": True, "schedule": rule.to_dict(),
                    "preview": _preview(rule, boundary),
                    "target_kind": target_kind,
                    "auto_archive": auto_archive,
                    "session_settings": settings.to_dict() if settings is not None else None,
                    "effective_session_settings": effective, "default_timezone": self.default_timezone}
        except (BackendUnsupported, InvalidSkillReference, ScheduleError, SessionSettingsError, BindingNotFound, ScopeNotFound, ProjectNotFound, ProjectConflict) as error:
            return _failure(error)

    def _require_request(self, kind: str, data: Mapping[str, Any]) -> None:
        workspace = data.get("workspace")
        settings = data.get("session_settings")
        instructions = data.get("instructions")
        require_schedule_inputs(self._policy, kind, instructions=instructions if isinstance(instructions, str) else "",
                                auto_archive=data.get("auto_archive") is True,
                                settings=settings if isinstance(settings, Mapping) else None,
                                workspace_mode=workspace.get("mode", "project") if isinstance(workspace, Mapping) else "project")

    @staticmethod
    def _reject_binding_overrides(request: Mapping[str, Any]) -> None:
        if "auto_archive" in request:
            raise ScheduleError("执行成功后自动归档仅适用于新话题计划。")
        if {"project", "chat_id", "session_settings", "workspace", "expected_project_revision"}.intersection(request):
            raise ScheduleError("Agent 会话计划沿用目标会话的 Project、位置、配置和实际工作目录，不接受独立覆盖。")

    @staticmethod
    def _workspace_policy(value: Any) -> WorkspacePolicy:
        try:
            return WorkspacePolicy.from_dict(value)
        except WorkspacePolicyError as error:
            raise _InputError("invalid_workspace", str(error)) from error

    def _worktree_service(self) -> WorktreeService:
        service = self._worktrees() if self._worktrees is not None else None
        if service is None:
            raise WorktreeError("unavailable", "worktree 服务暂不可用，请稍后重试。")
        return service

    @staticmethod
    def _project_revision(value: Any) -> int | None:
        if value is not None and (type(value) is not int or value < 1):
            raise ScheduleError("expected_project_revision 必须是正整数。")
        return value

    async def _check_workspace(
        self, workspace: WorkspacePolicy, *, project: str, expected_revision: int | None = None,
    ) -> int:
        expected_revision = self._project_revision(expected_revision)
        self._bindings.require_project_not_deleting(project)
        record = self._bindings.get_project(project)
        if not record.enabled:
            raise ProjectDisabled(project)
        if expected_revision is not None and record.revision != expected_revision:
            raise _InputError("project_changed", "Project 已改变，请重新加载 worktree 选项。")
        if workspace.mode != "project":
            try:
                async with asyncio.timeout(_READ_TIMEOUT_SECONDS):
                    await self._worktree_service().validate_policy(
                        workspace, project_alias=project, expected_project_revision=record.revision,
                    )
            except WorktreeError as error:
                raise _InputError("workspace_unavailable", str(error)) from error
            except TimeoutError as error:
                raise _InputError("workspace_unavailable", "worktree 状态读取超时，请稍后重试；本次未创建 worktree。") from error
        return record.revision

    def _binding_target(self, request: Mapping[str, Any], *, binding: Any = None) -> tuple[Any, Any]:
        target_id = request.get("target_binding_id")
        if target_id is None:
            if binding is None:
                raise _InputError("context_required", "无法确定目标 Agent 会话；请提供 options 返回的准确 target_binding_id。")
            target_id = binding.id
        target = self._bindings.get(_text(target_id, "target_binding_id"))
        scope = self._bindings.get_scope(target.scope_key)
        if scope.app_id != self.app_id:
            raise BindingNotFound("当前应用下没有这个目标 Agent 会话。")
        return scope, target

    def _validate_target_update(self, request: Mapping[str, Any], plan: Plan) -> None:
        if "target_kind" in request and _target_kind(request["target_kind"]) != plan.target_kind:
            raise ScheduleError("计划的执行目标类型不可修改；请新建计划。")
        if "target_binding_id" in request and request["target_binding_id"] != plan.target_binding_id:
            raise ScheduleError("计划的目标会话不可修改；请新建计划。")
        if plan.target_kind == "binding":
            self._reject_binding_overrides(request)

    async def model_catalog_options(self) -> tuple[ModelCatalog | None, dict[str, str] | None]:
        """Load only model choices when an existing form draft is redrawn."""
        if not self._policy.supports(CapabilityItem.SCHEDULE_TOPIC) or not self._policy.allows(OperationId.STORED_MODEL):
            return None, None
        try:
            async with asyncio.timeout(5):
                assert self._stored_models is not None
                return await self._stored_models.model_catalog(), None
        except Exception as error:
            return None, {"code": "model_catalog_unavailable", "message": catalog_failure_text(
                error, f"{self._policy.display_name} 模型目录暂不可用；可保留已有模型设置或选择{self._policy.inherited_model_label}，稍后再选择新模型。")}

    async def _resolve_session_settings(self, request: Mapping[str, Any], *, binding: Any = None,
                                        previous: SessionSettings | None = None, chat_kind: str | None = None) -> SessionSettings:
        patch = request.get("session_settings", {})
        SessionSettings().merge(patch)  # Reject malformed input before native I/O.
        catalog = None
        catalog_error = None
        if previous is not None:
            base = previous
        elif binding is not None:
            base = SessionSettings.from_binding(binding)
        elif "turn_settings" not in patch:
            catalog, catalog_error = await self.model_catalog_options()
            base = SessionSettings.new_defaults(catalog)
        else:
            base = SessionSettings.new_defaults(None)
        settings = base.merge(patch)
        self._require_request("new_topic", {"session_settings": settings.to_dict()})
        if chat_kind == "p2p" and settings.message_context_mode.value == "catch-up":
            if "message_context_mode" in patch:
                raise SessionSettingsError("私聊目标只支持 current-only；请将 message_context_mode 设为 current-only。")
            settings = settings.merge({"message_context_mode": "current-only"})
        if settings.turn_settings is not None and (previous is None or settings.turn_settings != previous.turn_settings):
            if catalog is None and catalog_error is None:
                catalog, catalog_error = await self.model_catalog_options()
            if catalog is None:
                assert catalog_error is not None
                raise _InputError(catalog_error["code"], catalog_error["message"])
            try:
                settings = settings.validate_catalog(catalog)
            except ModelCatalogError as error:
                raise _InputError("invalid_model_settings",
                    f"{error}可通过 options 读取当前可选项；已有计划的其他设置可以单独修改。") from error
        return settings

    async def options(self, *, native_thread_id: str | None = None, scope_key: str | None = None,
                      chat_id: str | None = None, binding_query: str | None = None,
                      project: str | None = None, expected_project_revision: int | None = None) -> dict[str, Any]:
        result, _ = await self.form_options(native_thread_id=native_thread_id, scope_key=scope_key,
            chat_id=chat_id, binding_query=binding_query, project=project, expected_project_revision=expected_project_revision)
        return result

    async def workspace_catalog_options(
        self, project: str, expected_project_revision: int | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        """Refresh workspace choices without reloading unrelated form inputs."""
        project = _text(project, "project")
        expected_project_revision = self._project_revision(expected_project_revision)
        try:
            async with asyncio.timeout(_READ_TIMEOUT_SECONDS):
                return await self._worktree_service().options(
                    project_alias=project, expected_project_revision=expected_project_revision,
                ), None
        except WorktreeError as failure:
            return None, {"code": failure.code, "message": str(failure)}
        except TimeoutError:
            return None, {"code": "workspace_unavailable", "message": "worktree 选项读取超时，请稍后刷新。"}
        except Exception as error:
            logger.error("Scheduled workspace options read failed type=%s", type(error).__name__)
            return None, {"code": "internal_error", "message": "worktree 选项读取发生内部错误，请检查服务日志。"}

    async def form_options(self, *, native_thread_id: str | None = None, scope_key: str | None = None,
                           chat_id: str | None = None, binding_query: str | None = None,
                           project: str | None = None, expected_project_revision: int | None = None) -> tuple[dict[str, Any], ModelCatalog | None]:
        """Load independent presentation inputs without losing editable defaults."""
        try:
            if not self._policy.declares(OperationId.SCHEDULE):
                raise BackendUnsupported("定时任务")
            if binding_query is not None:
                if not isinstance(binding_query, str) or len(binding_query) > 200:
                    raise ScheduleError("binding_query 须为最多 200 字符的查询文本。")
                binding_query = binding_query.strip() or None
            scope, binding = self._source(native_thread_id, scope_key)
            project = _text(project, "project") if project is not None else binding.project_alias if binding else None
            expected_project_revision = self._project_revision(expected_project_revision)
            if project is None and expected_project_revision is not None:
                raise ScheduleError("expected_project_revision 需要指定 Project。")
            chat = _text(chat_id, "chat_id") if chat_id is not None else scope.chat_id if scope else None

            async def chat_options():
                if chat is None:
                    return None, None
                try:
                    return await self._validate_chat(chat), None
                except _InputError as error:
                    return None, _failure(error)["error"]

            async def binding_options():
                if not self._policy.supports(CapabilityItem.SCHEDULE_BINDING):
                    return [], False, None
                try:
                    targets, truncated = await self._binding_options(chat=chat, binding=binding, search=binding_query)
                    return targets, truncated, None
                except (BindingQueryBusy, BindingQueryClosed, BindingQueryTimeout):
                    return [], False, {"code": "binding_options_unavailable", "message": "Agent 会话选项暂不可用，请稍后重试。"}

            async def workspace_options():
                if project is None or not self._policy.supports(CapabilityItem.SCHEDULE_TOPIC, CapabilityItem.WORKTREES):
                    return None, None
                return await self.workspace_catalog_options(project, expected_project_revision)

            # Each group has its own bounded read and independent error. Their
            # budgets overlap so slow groups cannot consume the MCP budget in
            # sequence and discard another group's already available choices.
            groups = await asyncio.gather(
                chat_options(), self.model_catalog_options(), binding_options(), workspace_options(),
                return_exceptions=True,
            )
            for group in groups:
                if isinstance(group, BaseException):
                    raise group
            (kind, chat_error), (catalog, error), (targets, truncated, binding_error), (workspaces, workspace_error) = groups
            settings = SessionSettings.from_binding(binding) if binding else SessionSettings.new_defaults(catalog)
            if kind == "p2p":
                settings = settings.merge({"message_context_mode": "current-only"})
            return {"ok": True, "session_settings": settings.to_dict(), "models": _models(catalog, speed=self._policy.supports(CapabilityItem.SPEED)),
                    "workspace_options": workspaces, "workspace_options_error": workspace_error,
                    "source_binding_id": binding.id if binding else None,
                    "binding_targets": targets, "bindings_truncated": truncated,
                    "binding_options_error": binding_error,
                    "chat_kind": kind, "chat_info_error": chat_error,
                    "context_mode_available": self._policy.supports(CapabilityItem.CATCH_UP) and (kind != "p2p" if kind is not None else None),
                    "model_catalog_error": error}, catalog
        except (BackendUnsupported, InvalidSkillReference, ScheduleError, SessionSettingsError, BindingNotFound, ScopeNotFound) as error:
            return _failure(error), None

    async def _binding_options(self, *, chat: str | None, binding: Any, search: str | None) -> tuple[list[dict[str, Any]], bool]:
        page = await self._bindings.query_bindings(
            query=BindingQuery(chat_id=chat, app_id=self.app_id, search=search), limit=100,
        )
        targets = {}
        if binding is not None:
            scope = self._bindings.get_scope(binding.scope_key)
            matches = search is None or any(
                search.lower() in value.lower()
                for value in (binding.id, binding.project_alias, scope.chat_id, scope.topic_id or "")
            )
            if matches and (chat is None or scope.chat_id == chat):
                targets[binding.id] = (scope, binding)
        targets.update((item.binding.id, (item.scope, item.binding)) for item in page.items)
        result = []
        for scope, target in targets.values():
            available = False
            try:
                available = (
                    self._bindings.get_project(target.project_alias).enabled and target.active
                    and not self._bindings.project_delete_in_progress(target.project_alias)
                )
            except ProjectNotFound:
                pass
            result.append({
                "id": target.id, "label": self._binding_label(scope, target),
                "scope_key": scope.scope_key, "chat_id": scope.chat_id,
                "project_alias": target.project_alias, "current": target.active,
                "available": available,
            })
        return result, page.next_cursor is not None

    @staticmethod
    def _binding_label(scope: Any, binding: Any) -> str:
        location = scope.chat_id + (f" / {scope.topic_id}" if scope.topic_id else "")
        return f"{binding.project_alias} · {binding.short_id} · {location}"

    def _rule(self, data: Mapping[str, Any], *, now: float, previous: ScheduleRule | None = None) -> ScheduleRule:
        raw = data.get("schedule")
        if raw is None and previous is not None:
            raw = previous.to_dict()
            if data.get("timezone"):
                raw.pop("timezone", None)
        if not isinstance(raw, dict):
            raise ScheduleError("请提供结构化 schedule。")
        raw = dict(raw)
        timezone = data.get("timezone")
        if timezone is not None and not isinstance(timezone, str):
            raise ScheduleError("timezone 必须是 IANA 时区名称。")
        if raw.get("timezone") is not None and not isinstance(raw["timezone"], str):
            raise ScheduleError("schedule.timezone 必须是 IANA 时区名称。")
        if timezone:
            if raw.get("timezone") and raw["timezone"] != timezone:
                raise ScheduleError("schedule 与外层 timezone 不一致。")
            raw["timezone"] = timezone
        if not raw.get("timezone"):
            raw["timezone"] = previous.timezone if previous else self.default_timezone
        if not raw["timezone"]:
            raise _InputError("timezone_required", "无法确定服务的本地时区，请显式选择 IANA 时区。")
        if raw.get("kind") == "interval" and raw.get("anchor") is None:
            raw["anchor"] = previous.anchor if previous and previous.kind == "interval" else now
        rule = ScheduleRule.from_dict(raw)
        # An unchanged ended definition remains editable. A recurring rule may
        # also be deliberately shortened to end now; only a new definition or
        # a changed one-shot time must provide a future opportunity.
        if (previous is None or (rule.kind == "once" and rule != previous)) and rule.next_after(now) is None:
            raise ScheduleError("时间规则没有未来触发，请检查执行时间和截止条件。")
        return rule

    async def _validate_chat(self, chat_id: str) -> str:
        if self._chat_info is None:
            raise _InputError("unavailable", "飞书聊天信息服务暂不可用。")
        try:
            async with asyncio.timeout(5):
                info = await self._chat_info.get_chat_info(chat_id)
        except Exception as error:
            raise _InputError("chat_unavailable", "无法访问目标飞书聊天，请检查 chat_id 和机器人是否可访问该聊天。") from error
        kind = public_chat_kind(info)
        if kind is None:
            raise _InputError("chat_kind_unknown", "无法确认目标飞书聊天类型，请稍后重试或检查 chat_id；这不代表当前聊天是单聊。")
        return kind

    async def _validate_submitted_chat(self, chat_id: str) -> str:
        if self._chat_target_validator is None:
            raise _InputError("chat_query_unavailable", "飞书聊天校验暂不可用，请稍后重试。")
        try:
            return (await self._chat_target_validator(chat_id)).chat_kind
        except ChatTargetError as error:
            raise _InputError(error.code, str(error)) from error

    async def _run_receipt(self, result: MutationResult) -> dict[str, Any]:
        if not result.run_id:
            raise ScheduleError("手动执行回执缺少 Run ID，请检查数据完整性；不能重新触发。")
        receipt: dict[str, Any] = {
            "ok": True, "accepted": True, "plan_id": result.plan_id,
            "revision": result.revision, "run_id": result.run_id,
            "replayed": result.replayed, "run": None,
        }
        try:
            run = self._store.get_run(result.run_id)
        except ScheduleNotFound:
            # A bounded request receipt can outlive a released Run. It still
            # proves acceptance of that exact run, never permission to rerun.
            return receipt
        plan = self._store.get(result.plan_id, include_deleted=True)
        receipt["run"] = await self._run(
            run, timezone=plan.schedule.timezone if plan.schedule else "UTC",
            deadline=asyncio.get_running_loop().time() + _READ_TIMEOUT_SECONDS,
            slots=asyncio.Semaphore(1),
        )
        return receipt

    async def _mutation(self, result: Any, now: float, *,
                        checked_workspace: tuple[str, WorkspacePolicy] | None = None) -> dict[str, Any]:
        plan = self._store.get(result.plan_id, include_deleted=True)
        if plan.deleted:
            return {"ok": True, "plan_id": result.plan_id, "revision": result.revision,
                    "replayed": result.replayed, "deleted": True,
                    "inflight": self._store.pending_for_plan(plan.id) is not None}
        return {**await self._detail(plan, now, checked_workspace=checked_workspace), "replayed": result.replayed,
                "operation_revision": result.revision}

    async def _detail(self, plan: Plan, now: float, *, observed: Mapping[str, str] | None = None,
                      checked_workspace: tuple[str, WorkspacePolicy] | None = None) -> dict[str, Any]:
        value, = await self._plans((plan,), now, observed=observed, checked_workspace=checked_workspace)
        return {"ok": True, "plan": value, "snapshot_at": now,
                "preview": _preview(plan.schedule, max(now, plan.processed_through or now)) if plan.schedule else [],
                "inflight": value["inflight"]}

    async def _plans(self, plans: Sequence[Plan], now: float, *, observed: Mapping[str, str] | None = None,
                     checked_workspace: tuple[str, WorkspacePolicy] | None = None) -> list[dict[str, Any]]:
        # Snapshot all Channel-owned lifecycle inputs before the first await.
        # Native observation enriches execution only; it never changes barriers
        # or the ended predicate used to select this page.
        snapshots = [self._plan(plan, now) for plan in plans]
        projections, workspace_errors = await asyncio.gather(
            self._observe_runs([
                (run, plan.schedule.timezone if plan.schedule else "UTC")
                for plan, (_value, run) in zip(plans, snapshots) if run is not None
            ], observed=observed),
            self._workspace_errors(plans, checked_workspace=checked_workspace),
        )
        by_id = {run["id"]: run for run in projections}
        for plan, (value, run) in zip(plans, snapshots):
            if plan.target_kind == "new_topic":
                assert plan.workspace is not None
                error = workspace_errors.get(self._workspace_read_key(plan.project_alias, plan.workspace))
                value["workspace_available"] = error is None
                value["workspace_error"] = error
                if error is not None:
                    if value["blocked_reason"] is None:
                        value["blocked_reason"] = "workspace_unavailable"
                    if value["suspended_reason"] is None:
                        value["suspended_reason"] = "workspace_unavailable"
                    value["can_run_now"] = False
            if run is not None:
                projection = by_id[run.id]
                value["execution"].update({
                    key: projection[key] for key in (
                        "status", "native_thread_id", "scope_key", "feishu_url",
                        "worktree_id", "worktree", "agent_self_assessment",
                    )
                })
        return [value for value, _run in snapshots]

    async def _workspace_errors(self, plans: Sequence[Plan], *,
                                checked_workspace: tuple[str, WorkspacePolicy] | None = None,
                                ) -> dict[tuple[str, WorkspacePolicy], dict[str, str] | None]:
        """One bounded, deduplicated read of each selected resource per request."""
        keys = {
            self._workspace_read_key(plan.project_alias, plan.workspace) for plan in plans
            if not plan.deleted and plan.target_kind == "new_topic"
            and plan.workspace is not None and plan.workspace.mode != "project"
        }
        if checked_workspace is not None:
            keys.discard(self._workspace_read_key(*checked_workspace))
        deadline = asyncio.get_running_loop().time() + _READ_TIMEOUT_SECONDS
        slots = asyncio.Semaphore(_READ_CONCURRENCY)

        async def read(key: tuple[str, WorkspacePolicy]) -> tuple[tuple[str, WorkspacePolicy], dict[str, str] | None]:
            project, workspace = key
            try:
                async with asyncio.timeout_at(deadline):
                    async with slots:
                        await self._worktree_service().validate_policy(workspace, project_alias=project)
                return key, None
            except WorktreeError as error:
                return key, {"code": error.code, "message": str(error)}
            except TimeoutError:
                return key, {"code": "workspace_unavailable", "message": "worktree 状态读取超时，请稍后刷新；不会切回项目目录。"}
            except Exception as error:
                logger.error("Scheduled workspace state read failed type=%s", type(error).__name__)
                return key, {"code": "internal_error", "message": "worktree 状态读取发生内部错误，请检查服务日志。"}

        return dict(await asyncio.gather(*(read(key) for key in keys)))

    @staticmethod
    def _workspace_read_key(project: str, workspace: WorkspacePolicy) -> tuple[str, WorkspacePolicy]:
        # New policies read repository eligibility only; the selected ref is
        # resolved at execution and does not require another repository read.
        return project, WorkspacePolicy("new") if workspace.mode == "new" else workspace

    def _plan(self, plan: Plan, now: float) -> tuple[dict[str, Any], Run | None]:
        value = asdict(plan)
        value["session_settings"] = plan.session_settings.to_dict() if plan.session_settings is not None else None
        value["workspace"] = plan.workspace.to_dict() if plan.workspace is not None else None
        value["workspace_available"] = None
        value["workspace_error"] = None
        value["effective_workspace"] = None
        value["effective_session_settings"] = value["session_settings"]
        value["target_label"] = plan.chat_id
        value["schedule"] = plan.schedule.to_dict() if plan.schedule else None
        timezone = plan.schedule.timezone if plan.schedule else "UTC"
        value["next_due_local"] = iso_minutes(plan.next_due_at, timezone) if plan.next_due_at is not None else None
        pending = self._store.pending_for_plan(plan.id)
        lifecycle = plan_lifecycle(plan, now=now, has_pending=pending is not None)
        value["lifecycle"] = asdict(lifecycle)
        value["status"] = "ended" if lifecycle.ended else "enabled" if plan.enabled else "paused"
        value["inflight"] = pending is not None
        value["blocked_reason"] = "blocked_unknown" if pending and pending.barrier == "unknown" else None
        latest = self._store.list_runs(plan.id, limit=1)
        value["latest_run"] = None
        if latest:
            run = latest[0]
            value["latest_run"] = {
                "id": run.id, "due_at": run.due_at, "phase": run.phase,
                "trigger_source": run.trigger_source, "agent_self_assessment": _agent_self_assessment(run),
                "error_code": run.error_code, "binding_id": run.binding_id,
                "worktree_id": run.worktree_id, "worktree": self._worktree_receipt(run),
                "due_local": iso_minutes(run.due_at, timezone),
            }
        selected = pending or (latest[0] if latest else None)
        value["execution"] = {
            "kind": "current" if pending else "latest" if selected else "none",
            "status": "expired" if lifecycle.ended else "not_started",
            "is_last": selected is not None and not lifecycle.has_trigger,
            "run_id": selected.id if selected else None,
            "agent_self_assessment": None,
            "trigger_source": selected.trigger_source if selected else None,
            "due_at": selected.due_at if selected else None,
            "due_local": iso_minutes(selected.due_at, timezone) if selected else None,
            "native_thread_id": None, "scope_key": None, "feishu_url": None,
            "worktree_id": selected.worktree_id if selected else None,
            "worktree": self._worktree_receipt(selected) if selected else None,
        }
        try:
            if not self._bindings.get_project(plan.project_alias).enabled:
                value["blocked_reason"] = "project_disabled"
        except ProjectNotFound:
            value["blocked_reason"] = "project_unavailable"
        if self._bindings.project_delete_in_progress(plan.project_alias):
            value["blocked_reason"] = "project_deleting"
        value["suspended_reason"] = value["blocked_reason"] if value["blocked_reason"] in {"project_disabled", "project_unavailable", "project_deleting"} else None
        if plan.target_kind == "binding":
            reason = self._store.binding_target_error(plan)
            if reason is not None:
                value["suspended_reason"] = reason
                value["blocked_reason"] = reason
            try:
                scope, binding = self._binding_target({"target_binding_id": plan.target_binding_id})
                value["target_label"] = self._binding_label(scope, binding)
                value["effective_session_settings"] = SessionSettings.from_binding(binding).to_dict()
                value["effective_workspace"] = {
                    "working_cwd": binding.working_cwd, "worktree_id": binding.worktree_id,
                    "source": "binding", "native_cwd_unresolved": binding.native_thread_id is not None,
                }
            except (BindingNotFound, ScopeNotFound):
                pass
        value["can_run_now"] = not plan.deleted and not value["blocked_reason"] and not value["inflight"]
        return value, selected

    async def _refresh_pending(self, plan: Plan) -> dict[str, str]:
        """Keep explicit detail/history refresh as the existing recovery entry."""
        if plan.target_kind == "binding":
            # A Turn's later state never establishes whether this input was
            # accepted. Binding runs describe input handoff only.
            return {}
        pending = self._store.pending_for_plan(plan.id)
        if pending is None:
            return {}
        if self._refresh is None:
            raise _InputError("unavailable", "调度服务尚未就绪，暂不能核查未结束的定时执行。")
        return {pending.id: await self._refresh(plan.id) or "unavailable"}

    async def _observe_runs(self, runs: Sequence[tuple[Run, str]], *, observed: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        deadline = asyncio.get_running_loop().time() + _READ_TIMEOUT_SECONDS
        slots = asyncio.Semaphore(_READ_CONCURRENCY)
        return list(await asyncio.gather(*(
            self._run(run, timezone=timezone, deadline=deadline, slots=slots, observed=(observed or {}).get(run.id))
            for run, timezone in runs
        )))

    async def _run(self, run: Run, *, timezone: str, deadline: float, slots: asyncio.Semaphore, observed: str | None = None) -> dict[str, Any]:
        value = asdict(run)
        del value["self_reported_outcome"]
        value["agent_self_assessment"] = _agent_self_assessment(run)
        value["worktree"] = self._worktree_receipt(run)
        status = run.error_code or ("starting" if run.barrier == "held" else "unknown")
        if run.barrier == "unknown" or run.error_code == "publishing_unknown":
            status = "unknown"
        value.update(status=status, due_local=iso_minutes(run.due_at, timezone), native_thread_id=None, scope_key=None, feishu_url=None)
        anchor_id = run.origin_message_id if run.target_kind == "binding" else run.root_message_id
        if anchor_id:
            value["feishu_url"] = "https://applink.feishu.cn/client/chat/open?" + urlencode({"openChatId": run.chat_id, "messageId": anchor_id})
        if run.binding_removed:
            value["status"] = "deleted"
            return value
        if run.target_kind == "binding":
            if run.disposition in {"started", "steered"}:
                value["status"] = "input_" + run.disposition
            elif status == "unknown" or run.error_code in {"input_unknown", "publishing_unknown"}:
                value["status"] = "input_unknown"
            if run.binding_id:
                try:
                    binding = self._bindings.get(run.binding_id)
                    value.update(native_thread_id=binding.native_thread_id, scope_key=binding.scope_key)
                except BindingNotFound:
                    pass
            return value
        if run.binding_id:
            try:
                binding = self._bindings.get(run.binding_id)
            except BindingNotFound:
                value["status"] = "unavailable"
                return value
            value.update(native_thread_id=binding.native_thread_id, scope_key=binding.scope_key)
            if run.initial_turn_id:
                if observed is not None:
                    value["status"] = observed
                    return value
                try:
                    async with asyncio.timeout_at(deadline):
                        async with slots:
                            status = await self._runtime.read_scheduled_turn(binding.id, run.initial_turn_id, deadline=deadline)
                    value["status"] = status if status in _NATIVE_STATUSES else "unknown"
                except Exception as diagnostic_error:
                    logger.warning(
                        "scheduled Run status read unavailable",
                        extra={
                            "run_id": run.id,
                            "binding_id": binding.id,
                            "thread_id": binding.native_thread_id,
                            "turn_id": run.initial_turn_id,
                            "chat_id": run.chat_id,
                            "error_type": type(diagnostic_error).__name__,
                        },
                    )
                    value["status"] = "unavailable"
        return value

    def _worktree_receipt(self, run: Run) -> dict[str, Any] | None:
        """Project only the exact persisted creation receipt, never live Git state."""
        if run.worktree_id is None:
            return None
        try:
            record = self._bindings.worktrees.get(run.worktree_id)
        except WorktreeNotFound:
            return {"id": run.worktree_id, "root": None, "cwd": None, "creation_state": None}
        return {"id": record.id, "root": record.root, "cwd": record.cwd, "creation_state": record.creation_state}


def _agent_self_assessment(run: Run) -> str | None:
    if run.target_kind != "new_topic" or not run.binding_id:
        return None
    if run.binding_removed:
        return run.self_reported_outcome
    return run.self_reported_outcome or "unreported"


def _models(catalog: ModelCatalog | None, *, speed: bool) -> list[dict[str, Any]]:
    if catalog is None:
        return []
    return [{
        "id": model.id, "model": model.model, "display_name": model.display_name,
        "description": model.description, "is_default": model.is_default,
        "default_effort_id": model.default_effort_id, "default_service_tier_id": model.default_service_tier_id,
        "efforts": [{"id": effort.id, "description": effort.description} for effort in model.efforts],
        "service_tiers": [{"id": STANDARD_SERVICE_TIER_ID, "name": "Standard", "description": "Codex 标准服务层"},
                          *[{"id": tier.id, "name": tier.name, "description": tier.description}
                            for tier in model.service_tiers if tier.id != STANDARD_SERVICE_TIER_ID]] if speed else [],
    } for model in catalog.models]


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScheduleError(f"请提供 {field}。")
    return value.strip()


def _target_kind(value: Any) -> str:
    if not isinstance(value, str) or value not in {"new_topic", "binding"}:
        raise ScheduleError("target_kind 必须为 new_topic 或 binding。")
    return value


def _boolean(value: Any, field: str) -> None:
    if type(value) is not bool:
        raise ScheduleError(f"{field} 必须为 true 或 false。")


def _page_size(data: Mapping[str, Any]) -> int:
    size = data.get("limit", 20)
    if type(size) is not int or not 1 <= size <= 50:
        raise ScheduleError("每页数量须为 1 到 50。")
    return size


def _fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]


def _encode_cursor(after: str, identity: object) -> str:
    return base64.urlsafe_b64encode(json.dumps([after, _fingerprint(identity)]).encode()).decode().rstrip("=")


def _decode_cursor(value: Any, identity: object) -> str | None:
    if value is None:
        return None
    try:
        if not isinstance(value, str) or len(value) > 512:
            raise ValueError
        decoded = json.loads(base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True))
        if not isinstance(decoded, list) or len(decoded) != 2 or not isinstance(decoded[0], str) or decoded[1] != _fingerprint(identity):
            raise ValueError
        return decoded[0]
    except (ValueError, binascii.Error, UnicodeDecodeError) as error:
        raise ScheduleError("分页游标无效或筛选条件已改变，请从第一页重新查询。") from error


def iso_minutes(stamp: float, timezone: str = "UTC") -> str:
    return datetime.fromtimestamp(stamp, ZoneInfo(timezone)).isoformat(timespec="minutes")


def _preview(rule: ScheduleRule, now: float) -> list[dict[str, str]]:
    return [{"utc": iso_minutes(stamp), "local": iso_minutes(stamp, rule.timezone)}
            for stamp in rule.preview(now)]


def _failure(error: Exception) -> dict[str, Any]:
    if isinstance(error, ProjectDeleting):
        return {"ok": False, "error": {"code": "project_deleting", "message": "该 Project 正在删除，请等待操作完成后刷新，或选择其他可用的 Project。"}}
    if isinstance(error, ProjectDisabled):
        return {"ok": False, "error": {"code": "project_disabled", "message": "该 Project 已停用，请选择其他可用的 Project，或通过 /projects 重新启用后重试。"}}
    if isinstance(error, ProjectNotFound):
        return {"ok": False, "error": {"code": "not_found", "message": "找不到该 Project，请选择已登记的 Project，或先通过 /projects 登记并启用。"}}
    code = getattr(error, "code", "invalid_schedule")
    if isinstance(error, (ScheduleNotFound, ProjectNotFound, BindingNotFound, ScopeNotFound)):
        code = "not_found"
    return {"ok": False, "error": {"code": code, "message": str(error)}}
