"""Authenticated in-process Admin Web application and lifecycle runner."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import html
import importlib.resources
import ipaddress
import io
import inspect
import json
import logging
import socket
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from functools import partial
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

import psutil

from .auth import (
    ActionCsrfRejected,
    AdmissionClosed,
    AdminAuth,
    AdminAuthError,
    AuthCapacityExceeded,
    ConsumedActionGrant,
    ExpectedValue,
    LoginRejected,
    MalformedActionGrant,
    SessionRejected,
    StaleActionGrant,
)
from .errors import AdminWebError
from .file_previews import PreviewUnavailable, render_markdown
from .answer_previews import conversation_raw_text_within_limit, render_conversation_page
from .credentials import AdminCredentials
from .feishu import AuthExpired, FeishuClient, FeishuError
from .login import AdminLogin
from .users import (
    AdminIdentity, AdminUsers, AdminUsersError, AdminUsersUnavailable,
    AdminPermissionDenied, AdminRosterTooLarge, LastAdministrator,
)
from .presentation import (
    _binding_result,
    _chat_label_json,
    _chat_open_url,
    _jsonable,
    _project_result,
    _release_disposition_message,
    _runtime_binding_json,
    _runtime_side_json,
    _side_parent_json,
    _schedule_plan_json,
    _stop_disposition_message,
    _topic_open_url,
)
from .queries import (
    _created_range_query,
    _current_query,
    _decode_session_cursor,
    _decode_cursor,
    _decode_project_cursor,
    _decode_side_cursor,
    _encode_session_cursor,
    _encode_cursor,
    _encode_project_cursor,
    _encode_side_cursor,
    _fingerprint,
    _id_query,
    _optional_bool_query,
    _optional_one,
    _optional_text_query,
    _page_size,
    _require_query_keys,
    _scope_kinds_query,
    _session_inventory_state,
    _session_page_size,
    _session_order_query,
    _text_set_query,
    _updated_range_query,
)
from .transport import AdminHttpState, AdminHttpTransport, Request, Response
from .port_config import ConfigConflict, ConfigUnavailable, AdminPortConfigurationError, ConfigFileSnapshot, persist_admin_port
from ..session_inventory import NATIVE_SESSION_PAGE_SIZE
from ..bindings import ThreadBinding
from ..session_providers import SessionDirectory
from ..session_views import Availability
from ..backends import BackendDeclaration, CapabilityItem, CODEX_DECLARATION, OperationId, OPERATIONS
from ..backends import BackendUnsupported
from ..instance import instance_digest
from ..error_messages import describe_error
from ..chat_avatars import CHAT_AVATAR_IMAGE_SOURCES, avatar_url
from ..settings import validate_access_host
from ..bindings import (
    AmbiguousBinding,
    BindingNotFound,
    BindingQuery,
    BindingQueryBusy,
    BindingQueryClosed,
    BindingQueryLimitExceeded,
    BindingQueryTimeout,
    BindingContextRevisionConflict,
    BindingFeedbackRevisionConflict,
    BindingSettingsRevisionConflict,
    ProjectConflict as StoredProjectConflict,
    ScopeNotFound,
    SideTopicNotFound,
    SideTopicQuery,
    SideTopicState,
)
from ..management.blocking_io import (
    BlockingIODrainTimeout,
    BlockingIOExecutorClosed,
    BlockingIOExecutorSaturated,
    BlockingIOResultUnknown,
    BlockingIOShutdownTimeout,
)
from ..management.updates import UpdateError
from ..management.chat_directory import AvailableChat, ChatDirectoryError
from ..runtime.contracts import (
    TerminalStateUnknown,
    NativeThreadCatalogState,
    RuntimeClosed,
    SideCloseFailed,
    SideSessionConflict,
    SideSessionNotFound,
    ThreadArchived,
    ThreadBackgroundTerminalsActive,
    ThreadCatalogError,
    ThreadCatalogDeadlineExceeded,
    ThreadCompacting,
    ThreadDeleteUnavailable,
    ThreadGoalActive,
    ThreadLifecycleError,
    ThreadLifecycleStateUnknown,
    ThreadNotArchived,
    ThreadNotMaterialized,
    ThreadOccupied,
    ThreadReleaseError,
    ThreadReleaseStateUnknown,
    ThreadRunningConfiguration,
)
from ..domain import MentionContextMode, ScopeKind
from ..management import (
    ConversationReadError,
    ActivePointerChanged,
    BindingStatusProjection,
    ChatLabel,
    BindingScopeMismatch,
    CurrentSideTarget,
    ExactBindingTarget,
    InstanceManagementService,
    NativeThreadMissing,
    ProjectDeletionResult,
    RuntimePrecondition,
    RuntimeStateChanged,
    SessionInventoryItem,
    SessionInventoryState,
    SessionQuery,
    SideIdentityMismatch,
)
from ..projects import (
    ProjectAlreadyExists,
    ProjectDisabled,
    ProjectError,
    StaleProject,
    UnknownProject,
)
from ..project_files import FileBrowseError, file_language
from ..schedules.models import AmbiguousLocalTime, ScheduleError, resolve_once_local
from ..defaults import DefaultConfigurationError
from ..session_settings import SessionSettings, SessionSettingsError
from ..session_models import SessionModelChanged, SessionModelUnavailable, model_values
from ..group_access import GroupAccessRule, GroupAccessService
from ..sessions.policy import SessionAccessPolicy, SessionPolicyService
from ..worktrees.errors import WorktreeError
from ..work_items.errors import WorkItemError
from ..work_items.models import DependencyFilter, RelationType, Status, item_number
from ..work_items.settings import WorkItemSettings
from ..progress_card_settings import ProgressCardSettings
from ..question_notifications import QuestionNotificationSettings


logger = logging.getLogger(__name__)


_SESSION_COOKIE = "netizen_admin_session"
_PREAUTH_COOKIE = "netizen_admin_preauth"
_JSON_TYPE = "application/json"
_QUERY_DEADLINE_SECONDS = 5.0
MAX_CONVERSATION_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_CONVERSATION_RAW_TEXT_BYTES = 1024 * 1024
_SESSION_QUERY_DEADLINE_SECONDS = 10.0
_CHAT_LABEL_QUERY_DEADLINE_SECONDS = 8.0
_MUTATION_DEADLINE_SECONDS = 15.0
_MAX_QUERY_FIELDS = 256
_MAX_JSON_FIELDS = 20
_RUNTIME_SNAPSHOT_BATCH_SIZE = 50
_AUTO_PORTS = range(8787, 8887)
_CONTENT_VIEWER_ASSETS = (
    "work-items.js",
    "content-preview.js", "content-preview.css", "file-browser.js", "project-files.js", "attachment-files.js", "path-files.js", "conversation.js", "time-range.js", "session-lists.js", "session-batch.js",
    "vendor/ace/ace.js",
    "vendor/ace/ext-diff.js",
    "vendor/ace/mode-python.js", "vendor/ace/mode-javascript.js",
    "vendor/ace/mode-json.js", "vendor/ace/mode-markdown.js",
)
_ADMIN_PAGE_PATHS = frozenset({
    "/", "/projects", "/sessions/ordinary", "/sessions/temporary",
    "/schedules", "/defaults", "/maintenance", "/system", "/worktrees",
    "/attachments", "/progress-card", "/question-notifications", "/admins",
    "/group-access", "/session-tools", "/items",
})

_SECURITY_HEADERS = (
    (b"Cache-Control", b"no-store"),
    (
        b"Content-Security-Policy",
        (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            f"img-src 'self' {CHAT_AVATAR_IMAGE_SOURCES} blob:; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'"
        ).encode("ascii"),
    ),
    (b"X-Content-Type-Options", b"nosniff"),
    # Basic HTML form submissions serialize Origin as "null" under
    # no-referrer.  same-origin keeps cross-origin referrers suppressed while
    # preserving the exact Origin required by the login CSRF boundary.
    (b"Referrer-Policy", b"same-origin"),
    (b"X-Frame-Options", b"DENY"),
)

# ADR 0080: the fixed official selector is a trusted same-origin dependency.
# The exception applies to the authenticated Admin document, not the login page.
_SELECTOR_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-eval' "
    "https://lf3-cdn-tos.bytegoofy.com/obj/goofy/locl/lark/external_js_sdk/h5-js-sdk-1.2.21.js "
    "https://sf1-scmcdn-cn.feishucdn.com/obj/feishu-static/locl/lark/external_js_sdk/; "
    "style-src 'self' 'unsafe-inline' https://sf1-scmcdn-cn.feishucdn.com; "
    f"img-src 'self' data: blob: {CHAT_AVATAR_IMAGE_SOURCES} https://*.feishucdn.com https://*.feishu.cn; "
    "connect-src 'self' https://open.feishu.cn https://internal-api-lark-api.feishu.cn "
    "https://internal-api-space.feishu.cn https://accounts.feishu.cn/suite/passport/users/get_info; "
    "frame-src https://open.feishu.cn https://www.feishu.cn https://accounts.feishu.cn; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
).encode("ascii")


class AdminMutationDrainTimeout(TimeoutError):
    pass


@dataclass(frozen=True, slots=True)
class AdminActionTarget:
    resource: str
    target_id: str
    scope_key: str | None = None


@dataclass(frozen=True, slots=True)
class AdminActionPreconditions:
    active_binding_id: ExpectedValue[str]
    project_revision: ExpectedValue[int]
    settings_revision: ExpectedValue[int]
    context_revision: ExpectedValue[int]
    feedback_revision: ExpectedValue[int]
    native_thread_id: ExpectedValue[str]
    activity_revision: ExpectedValue[int]
    physical_turn_id: ExpectedValue[str]
    side_app_id: ExpectedValue[str]
    side_chat_id: ExpectedValue[str]
    side_topic_id: ExpectedValue[str]
    side_root_message_id: ExpectedValue[str]
    inventory_fingerprint: ExpectedValue[str]
    schedule_revision: ExpectedValue[int]
    default_revision: ExpectedValue[int]
    default_order_revision: ExpectedValue[int]
    admin_revision: ExpectedValue[int] = ExpectedValue.dont_check()
    session_policy_revision: ExpectedValue[str] = ExpectedValue.dont_check()
    cascade_delete: ExpectedValue[bool] = ExpectedValue.dont_check()
    worktree_settings_revision: ExpectedValue[str] = ExpectedValue.dont_check()
    progress_card_settings_revision: ExpectedValue[str] = ExpectedValue.dont_check()
    attachment_root_identity: ExpectedValue[str] = ExpectedValue.dont_check()
    attachment_file_version: ExpectedValue[str] = ExpectedValue.dont_check()
    question_notification_revision: ExpectedValue[str] = ExpectedValue.dont_check()
    group_access_revision: ExpectedValue[str] = ExpectedValue.dont_check()
    work_items_revision: ExpectedValue[str] = ExpectedValue.dont_check()


@dataclass(frozen=True, slots=True)
class _RequestContext:
    request: Request
    method: str
    path: str
    query: Mapping[str, list[str]]
    authority: str
    source_ip: str
    session_token: str | None
    session_log_handle: str | None


T = TypeVar("T")


class _ActionGrantPlan:
    """Keep response placeholders local until all exact facts have been read."""

    def __init__(self, auth: AdminAuth, session_token: object) -> None:
        self._auth = auth
        self._session_token = session_token
        self._actions: list[tuple[str, AdminActionTarget, AdminActionPreconditions]] = []
        self._placeholders: list[dict[str, object]] = []

    def add(
        self,
        action_kind: str,
        target: AdminActionTarget,
        preconditions: AdminActionPreconditions,
    ) -> dict[str, object]:
        placeholder: dict[str, object] = {
            "actionKind": action_kind,
            "target": _action_target_json(target),
        }
        self._actions.append((action_kind, target, preconditions))
        self._placeholders.append(placeholder)
        return placeholder

    def issue(self) -> None:
        try:
            issued = self._auth.issue_actions(self._session_token, self._actions)
        except AuthCapacityExceeded:
            raise AdminWebError(
                503,
                "action_capacity",
                "操作凭据容量已满，请稍后刷新页面。",
            ) from None
        for placeholder, grant in zip(self._placeholders, issued, strict=True):
            placeholder["csrfToken"] = grant.csrf_token
            placeholder["actionToken"] = grant.action_token


def render_delete_notices(page: bytes, backend: BackendDeclaration) -> bytes:
    warning = html.escape(backend.delete_warning())
    history = f"及 {backend.display_name} 派生历史" if backend.deletion.descendants else ""
    worktree_warning = html.escape(f"同时永久删除关联会话{history}，无法恢复。")
    attributes = f'data-delete-warning="{warning}" data-worktree-delete-warning="{worktree_warning}"'
    if backend.deletion.stops_tasks:
        attributes += f' data-delete-running="{html.escape(backend.display_name)} 会关闭正在运行的任务"'
    return page.replace(b"<body", f"<body {attributes}".encode(), 1).replace(
        b"__NETIZEN_PROJECT_DELETE_WARNING__", html.escape(backend.delete_warning(project=True)).encode()
    )


class AdminWebApplication:
    """HTTP application with no direct access to CodexRuntime or SQLite."""

    def __init__(
        self,
        *,
        auth: AdminAuth,
        management: InstanceManagementService,
        instance_root: Path | None = None,
        credentials: AdminCredentials | None = None,
        login: AdminLogin | None = None,
        session_policy: SessionPolicyService | None = None,
        group_access: GroupAccessService | None = None,
    ) -> None:
        self._auth = auth
        self._management = management
        self._backend_policy = management.policy
        self._instance_root = instance_root
        self._users = auth.users
        self._credentials = credentials
        self._login_flow = login
        self._session_policy = session_policy
        self._group_access = group_access
        suffix = f"_{instance_digest(instance_root)}" if instance_root is not None else ""
        self._session_cookie = _SESSION_COOKIE + suffix
        self._preauth_cookie = _PREAUTH_COOKIE + suffix
        self._ready = False
        self._authorities: frozenset[str] = frozenset()
        self._origins: frozenset[str] = frozenset()
        self._mutation_tasks: set[asyncio.Task[object]] = set()
        self._assets = _load_assets()

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def mutation_task_count(self) -> int:
        return len(self._mutation_tasks)

    def configure_authorities(self, authorities: Sequence[str]) -> None:
        if self._ready:
            raise RuntimeError("cannot change Admin authorities after admission")
        normalized = frozenset(authority.lower() for authority in authorities)
        if not normalized or any(not authority for authority in normalized):
            raise ValueError("Admin authority allowlist must not be empty")
        self._authorities = normalized
        self._origins = frozenset(f"http://{authority}" for authority in normalized)

    def open_admission(self) -> None:
        if not self._authorities:
            raise RuntimeError("Admin authorities are not configured")
        if not self._auth.admission_open:
            raise RuntimeError("Admin authentication admission is closed")
        self._ready = True

    def close_admission(self) -> None:
        self._ready = False

    def close_auth(self) -> None:
        self._ready = False
        if self._login_flow is not None:
            self._login_flow.close()
        if self._credentials is not None:
            self._credentials.close()
        self._auth.close()

    async def drain(self, deadline: float) -> None:
        while self._mutation_tasks:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AdminMutationDrainTimeout(
                    "Admin mutations did not drain before shutdown deadline"
                )
            done, _pending = await asyncio.wait(
                tuple(self._mutation_tasks),
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                raise AdminMutationDrainTimeout(
                    "Admin mutations did not drain before shutdown deadline"
                )

    async def handle(self, request: Request) -> Response:
        try:
            context = self._context(request)
            response = await self._dispatch(context)
        except AdminWebError as error:
            response = _json_error(
                request.request_id,
                error.status,
                error.code,
                error.message,
            )
        except Exception as error:
            mapped = _map_error(error, self._backend_policy.display_name)
            if mapped is None:
                # Exception text can originate in filesystem/native adapters
                # and may contain cwd, title, preview, or request-derived data.
                # Keep the server-side signal useful without serializing it.
                logger.error(
                    "admin request failed request_id=%s error_type=%s",
                    request.request_id,
                    type(error).__name__,
                )
                mapped = AdminWebError(500, "internal_error", "服务内部错误。")
            response = _json_error(
                request.request_id,
                mapped.status,
                mapped.code,
                mapped.message,
            )
        return _secure(response)

    def _context(self, request: Request) -> _RequestContext:
        authority = _single_header(request, b"host").decode("ascii").lower()
        if authority not in self._authorities:
            raise AdminWebError(
                400, "invalid_host",
                "请求 Host 不受信任。请使用 /admin 返回的地址访问；用主机名访问需配置 adminWeb.accessHost。",
            )
        try:
            target = request.target.decode("ascii")
        except UnicodeDecodeError:
            raise AdminWebError(400, "invalid_target", "请求 URL 无效。") from None
        split = urlsplit(target)
        if not split.path.startswith("/") or split.scheme or split.netloc or split.fragment:
            raise AdminWebError(400, "invalid_target", "请求 URL 无效。")
        try:
            query = parse_qs(
                split.query,
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=_MAX_QUERY_FIELDS,
            )
        except ValueError:
            raise AdminWebError(400, "invalid_query", "查询参数无效。") from None
        cookies = _cookies(request)
        peer = request.peer
        if not isinstance(peer, tuple) or not peer or not isinstance(peer[0], str):
            raise AdminWebError(400, "invalid_source", "请求来源无效。")
        return _RequestContext(
            request=request,
            method=request.method.decode("ascii"),
            path=split.path,
            query=query,
            authority=authority,
            source_ip=peer[0],
            session_token=cookies.get(self._session_cookie),
            session_log_handle=None,
        )

    async def _dispatch(self, context: _RequestContext) -> Response:
        if context.path == "/health/ready" and context.method == "GET":
            return Response(204 if self._ready else 503)
        if not self._ready:
            raise AdminWebError(503, "not_ready", "管理服务尚未就绪。")
        if context.path == "/static/netizen.svg" and context.method == "GET":
            return Response(200, ((b"Content-Type", b"image/svg+xml"),), self._assets["netizen.svg"])
        if context.path == "/static/admin.css" and context.method == "GET":
            # The login page reuses the same inert stylesheet.  Keep HTML,
            # JavaScript, API routes, and all instance state authenticated.
            return Response(
                200,
                ((b"Content-Type", b"text/css; charset=utf-8"),),
                self._assets["admin.css"],
            )
        if context.path == "/login" and context.method == "GET":
            return self._login_page(context)
        if context.path == "/static/login.js" and context.method == "GET":
            return Response(200, ((b"Content-Type", b"text/javascript; charset=utf-8"),), self._assets["login.js"])
        if context.path.startswith("/api/v1/login/"):
            return await self._login_request(context)

        if context.path in _ADMIN_PAGE_PATHS and context.method == "GET":
            # Only known browser pages redirect to login.  API, protected
            # assets and unknown paths continue to fail closed with JSON 401.
            session = self._authenticate_or_none(context)
            if session is None:
                target = _admin_page_target(context.request.target.decode("ascii"))
                location = "/login" if target == "/" else f"/login?next={quote(target, safe='')}"
                return Response(303, ((b"Location", location.encode("ascii")),))
        else:
            session = self._authenticate(context)
        context = _RequestContext(
            request=context.request,
            method=context.method,
            path=context.path,
            query=context.query,
            authority=context.authority,
            source_ip=context.source_ip,
            session_token=context.session_token,
            session_log_handle=session.log_handle,
        )
        if context.method == "POST":
            self._require_origin(context)
        return await self._dispatch_authenticated(context)

    def _authenticate(self, context: _RequestContext):
        try:
            return self._auth.authenticate(context.session_token)
        except (SessionRejected, AdmissionClosed):
            raise AdminWebError(401, "not_authenticated", "请先登录。") from None

    def _authenticate_or_none(self, context: _RequestContext):
        try:
            return self._auth.authenticate(context.session_token)
        except (SessionRejected, AdmissionClosed):
            return None

    def _require_origin(self, context: _RequestContext) -> None:
        try:
            origin = _single_header(context.request, b"origin").decode("ascii")
        except UnicodeDecodeError:
            raise AdminWebError(403, "invalid_origin", "请求 Origin 不受信任。") from None
        if origin not in self._origins:
            raise AdminWebError(403, "invalid_origin", "请求 Origin 不受信任。")

    def _login_page(self, context: _RequestContext) -> Response:
        targets = context.query.get("next", [])
        target = _admin_page_target(targets[0] if len(targets) == 1 else None)
        if self._authenticate_or_none(context) is not None:
            return Response(303, ((b"Location", target.encode("ascii")),))
        if self._login_flow is not None:
            self._login_flow.discard(_cookies(context.request).get(self._preauth_cookie))
        try:
            challenge = self._auth.issue_preauth(context.source_ip)
        except LoginRejected:
            return Response(
                401,
                headers=(
                    (b"Content-Type", b"text/html; charset=utf-8"),
                    (b"Set-Cookie", _expired_cookie(self._preauth_cookie)),
                ),
                body=_login_html(None, self._instance_root, target),
            )
        page = _login_html(
            challenge.form_nonce,
            self._instance_root,
            target,
        )
        return Response(
            200,
            headers=(
                (b"Content-Type", b"text/html; charset=utf-8"),
                (b"Set-Cookie", _cookie(self._preauth_cookie, challenge.cookie_token)),
            ),
            body=page,
        )

    async def _login_request(self, context: _RequestContext) -> Response:
        flow = self._login_flow
        if flow is None:
            raise AdminWebError(503, "login_unavailable", "飞书登录暂不可用。")
        _require_query_keys(context.query, set())
        cookie = _cookies(context.request).get(self._preauth_cookie)
        route = (context.method, context.path)
        if route == ("GET", "/api/v1/login/state"):
            data, token = await flow.status(cookie=cookie, source=context.source_ip)
            result = _json_response(200, data)
            if token is not None:
                return Response(result.status, result.headers + (
                    (b"Set-Cookie", _cookie(self._session_cookie, token)),
                    (b"Set-Cookie", _expired_cookie(self._preauth_cookie)),
                ), result.body)
            return result
        if route == ("GET", "/api/v1/login/qr"):
            uri = flow.verification_uri(cookie, context.source_ip)
            if uri is None:
                raise AdminWebError(404, "not_found", "当前没有待确认的授权。")
            import qrcode
            import qrcode.image.svg
            output = io.BytesIO()
            qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage).save(output)
            return Response(200, ((b"Content-Type", b"image/svg+xml"),), output.getvalue())
        if context.method == "POST" and context.path in {"/api/v1/login/start", "/api/v1/login/cancel"}:
            self._require_origin(context)
            payload = _parse_json(context.request)
            _require_body_keys(payload, {"nonce"})
            nonce = _required_text(payload, "nonce", maximum=128)
            if context.path.endswith("/start"):
                data = await flow.start(cookie=cookie, nonce=nonce, source=context.source_ip)
                return _json_response(200, data)
            flow.cancel(cookie=cookie, nonce=nonce, source=context.source_ip)
            return _json_response(200, {"state": "cancelled"})
        raise AdminWebError(404, "not_found", "接口不存在。")


    async def _dispatch_authenticated(self, context: _RequestContext) -> Response:
        if context.path.startswith("/api/v1/"):
            path = context.path.removeprefix("/api/v1")
            handler = API_ROUTES.get((context.method, path))
            if handler is None:
                self._backend_policy.require_reserved_api_family(path)
                raise AdminWebError(404, "not_found", "管理接口不存在。")
            self._backend_policy.require_api(context.method, path)
            response = handler(self, context)
            return response if isinstance(response, Response) else await response
        route = (context.method, context.path)
        if context.method == "GET" and context.path.removeprefix("/static/") in _CONTENT_VIEWER_ASSETS and context.path.startswith("/static/"):
            name = context.path.removeprefix("/static/")
            mime = b"text/css; charset=utf-8" if name.endswith(".css") else b"text/javascript; charset=utf-8"
            return Response(200, ((b"Content-Type", mime),), self._assets[name])
        if context.method == "GET" and context.path in _ADMIN_PAGE_PATHS:
            backend_name = html.escape(self._backend_policy.display_name)
            page = self._assets["index.html"].replace(b"__NETIZEN_BACKEND_NAME__", backend_name.encode())
            attributes = [f'data-backend-name="{backend_name}"']
            directory = getattr(self._management, "directory", None)
            if isinstance(directory, SessionDirectory) and (missing_dates := directory.missing_creation_time()):
                attributes.append(f'data-no-creation-time="{" ".join(missing_dates)}"')
            if "codexHome" not in self._backend_policy.declaration.binding_diagnostic_fields:
                page = page.replace(b'<div id="diagnostics-codex-binding">', b'<div id="diagnostics-codex-binding" hidden>')
            stop_scope = self._backend_policy.declaration.stop_scope
            if stop_scope.confirmation:
                attributes.append(f'data-stop-confirmation="{html.escape(stop_scope.confirmation)}"')
            close = self._backend_policy.declaration.close_on_release
            if close is not None:
                attributes.extend((f'data-release-label="{html.escape(close.label)}"',
                                   f'data-release-confirm="{html.escape(close.confirmation)}"'))
            missing_items = [item.value for item in CapabilityItem if not self._backend_policy.supports(item)]
            if missing_items:
                attributes.append('data-missing-items="' + " ".join(missing_items) + '"')
            disabled = [operation.value for operation in OperationId if not self._backend_policy.allows(operation)]
            if disabled:
                attributes.append('data-unavailable="' + " ".join(disabled) + '"')
            if not self._backend_policy.allows(OperationId.STORED_MODEL):
                attributes.append(f'data-inherited-model="{html.escape(self._backend_policy.inherited_model_label)}"')
            page = page.replace(b"<body>", ("<body " + " ".join(attributes) + ">").encode(), 1)
            page = render_delete_notices(page, self._backend_policy.declaration)
            can_generate = self._backend_policy.allows(OperationId.GENERATE_NAME)
            if can_generate:
                rename_hint = "自动生成会清空当前输入；生成后可继续编辑，保存后才会改名。"
            else:
                rename_hint = self._management.names.sync_hint
            page = page.replace(b"__NETIZEN_RENAME_HINT__", html.escape(rename_hint).encode()).replace(
                b" data-netizen-rename-limit",
                b' maxlength="120"',
            ).replace(
                b" data-netizen-generate-name-visibility",
                b"" if can_generate else b" hidden data-provider-hidden",
            ).replace(b"__NETIZEN_INSTANCE_ROOT__", html.escape(_root_label(self._instance_root)).encode())
            return Response(
                200,
                ((b"Content-Type", b"text/html; charset=utf-8"), (b"Content-Security-Policy", _SELECTOR_CSP)),
                page,
            )
        if route == ("GET", "/static/admin.js"):
            return Response(
                200,
                ((b"Content-Type", b"text/javascript; charset=utf-8"),),
                self._assets["admin.js"],
            )
        if route == ("GET", "/static/admin-ui.js"):
            return Response(200, ((b"Content-Type", b"text/javascript; charset=utf-8"),), self._assets["admin-ui.js"])
        if route == ("GET", "/static/config-editor.js"):
            return Response(200, ((b"Content-Type", b"text/javascript; charset=utf-8"),), self._assets["config-editor.js"])
        if route == ("GET", "/static/identity.js"):
            return Response(200, ((b"Content-Type", b"text/javascript; charset=utf-8"),), self._assets["identity.js"])
        if route == ("GET", "/static/group-access.js"):
            return Response(200, ((b"Content-Type", b"text/javascript; charset=utf-8"),), self._assets["group-access.js"])
        if route == ("GET", "/static/session-access.js"):
            return Response(200, ((b"Content-Type", b"text/javascript; charset=utf-8"),), self._assets["session-access.js"])
        if route == ("GET", "/static/worktrees.js"):
            return Response(200, ((b"Content-Type", b"text/javascript; charset=utf-8"),), self._assets["worktrees.js"])
        if route == ("GET", "/static/progress-card.js"):
            return Response(200, ((b"Content-Type", b"text/javascript; charset=utf-8"),), self._assets["progress-card.js"])
        if route == ("GET", "/static/question-notifications.js"):
            return Response(200, ((b"Content-Type", b"text/javascript; charset=utf-8"),), self._assets["question-notifications.js"])
        if context.method == "GET" and context.path in {"/static/chat-picker.js", "/static/chat-picker.css"}:
            name = context.path.removeprefix("/static/")
            content_type = b"text/javascript; charset=utf-8" if name.endswith(".js") else b"text/css; charset=utf-8"
            return Response(200, ((b"Content-Type", content_type),), self._assets[name])
        if route == ("POST", "/logout"):
            self._auth.logout(context.session_token)
            return Response(
                204,
                ((b"Set-Cookie", _expired_cookie(self._session_cookie)),),
            )

        raise AdminWebError(404, "not_found", "管理接口不存在。")

    async def _identity_profile(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        session = self._authenticate(context)
        profile = await self._identity_call(context, self._identity_credentials().profile(session.identity, session.add_revision))
        return _json_response(200, {"openId": profile.open_id, "name": profile.name, "avatarUrl": _user_avatar(profile.avatar_url),
            **({})})

    async def _validate_chat(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, {"chatId"})
        chat_id = _optional_text_query(context.query, "chatId", maximum=256)
        if chat_id is None:
            raise AdminWebError(400, "invalid_chat_id", "请选择群聊。")
        chat = await self._management.validate_available_chat(chat_id)
        return _json_response(200, {"requestId": context.request.request_id, "chat": _available_chat_json(chat)})

    async def _session_options(self, context: _RequestContext) -> Response:
        if context.query:
            _require_query_keys(context.query, {"bindingId", "threadId"})
            self._backend_policy.require(OperationId.MODEL, "api")
            binding = _optional_text_query(context.query, "bindingId", maximum=256)
            thread = _optional_text_query(context.query, "threadId", maximum=256)
            if not binding or not thread:
                raise SessionSettingsError("请选择已物化的原生会话。")
            view = await self._management.session_model_options(binding, thread)
            return _json_response(200, {"requestId": context.request.request_id, **asdict(view)})
        if self._management.defaults is None:
            raise AdminWebError(503, "unavailable", "会话配置选项暂不可用。")
        options = await self._default_manage({"mode": "options"})
        return _json_response(200, {
            "requestId": context.request.request_id,
            "models": options["models"],
            "model_catalog_error": options["model_catalog_error"],
        })

    async def _instance_diagnostics(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        return _json_response(200, {
            **await self._management.instance_diagnostics(),
            "requestId": context.request.request_id,
        })

    async def _updates(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        return self._updates_response(
            context, await self._management.update_status()
        )

    async def _project_files(self, context: _RequestContext) -> Response:
        operation = context.path.rsplit("/", 1)[1]
        allowed = {"project", "worktree"}
        if operation != "root":
            allowed |= {"identity", "path"}
        if operation == "image":
            allowed.add("version")
        _require_query_keys(context.query, allowed)
        project = _optional_text_query(context.query, "project", maximum=64)
        worktree = _optional_text_query(context.query, "worktree", maximum=256)
        if not project:
            raise AdminWebError(400, "invalid_query", "请选择 Project。")
        version = _optional_text_query(context.query, "version", maximum=128) if operation == "image" else None
        args = {"project": project, "worktree": worktree}
        deadline = asyncio.get_running_loop().time() + (
            _SESSION_QUERY_DEADLINE_SECONDS if operation in {"changes", "diff"} else _QUERY_DEADLINE_SECONDS
        )
        try:
            if operation == "root":
                data = await self._management.files.root(**args, deadline=deadline)
            else:
                identity = _optional_text_query(context.query, "identity", maximum=128)
                paths = context.query.get("path", [""])
                if not identity or len(paths) != 1 or len(paths[0].encode("utf-8")) > 4096:
                    raise AdminWebError(400, "invalid_query", "目录身份或相对路径无效，请重新打开文件查看。")
                path = paths[0]
                read_args = {**args, "identity": identity, "path": path, "deadline": deadline}
                if operation == "directory":
                    data = await self._management.files.directory(**read_args)
                elif operation == "changes":
                    data = await self._management.files.changes(**read_args)
                elif operation == "diff":
                    data = await self._management.files.diff(**read_args)
                else:
                    if operation == "image":
                        preview = await self._management.files.content(**read_args)
                        if preview.kind != "image":
                            raise FileBrowseError("unsupported_file", "该文件不支持图片预览。")
                        if version is not None and version != preview.version:
                            raise FileBrowseError("file_changed", "图片已变化，请刷新后重新查看。")
                        self._authenticate(context)
                        return Response(200, ((b"Content-Type", preview.mime.encode("ascii")),), preview.data)
                    query = {"project": project, "identity": identity}
                    if worktree is not None:
                        query["worktree"] = worktree

                    def image_url(relative: str) -> str:
                        return "/api/v1/project-files/image?" + urlencode({**query, "path": relative})

                    def content_data(preview):
                        return _file_content_data(preview, path=path, image_url=image_url)

                    data = await self._management.files.content(**read_args, transform=content_data)
        except (TimeoutError, BlockingIOResultUnknown) as error:
            raise AdminWebError(504, "read_timeout", "文件读取超时，请稍后重试。") from error
        except BlockingIOExecutorClosed as error:
            raise AdminWebError(503, "read_unavailable", "文件查看暂不可用。") from error
        self._authenticate(context)
        return _json_response(200, {**data, "requestId": context.request.request_id})

    async def _path_files(self, context: _RequestContext) -> Response:
        operation = context.path.rsplit("/", 1)[1]
        allowed = {"root"} if operation == "root" else {"root", "identity", "path"}
        if operation == "image":
            allowed.add("version")
        _require_query_keys(context.query, allowed)
        root = _optional_one(context.query, "root")
        if not root:
            raise AdminWebError(400, "invalid_query", "请重新打开文件链接。")
        version = _optional_text_query(context.query, "version", maximum=128) if operation == "image" else None
        deadline = asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS
        service = self._management.path_files
        try:
            if operation == "root":
                data = await service.root(root=root, deadline=deadline)
            else:
                identity = _optional_text_query(context.query, "identity", maximum=128)
                paths = context.query.get("path", [""])
                if not identity or len(paths) != 1 or len(paths[0].encode("utf-8")) > 4096:
                    raise AdminWebError(400, "invalid_query", "目录身份或相对路径无效，请重新打开文件查看。")
                path = paths[0]
                args = {"root": root, "identity": identity, "path": path, "deadline": deadline}
                if operation == "directory":
                    data = await service.directory(**args)
                elif operation == "image":
                    preview = await service.content(**args)
                    if preview.kind != "image":
                        raise FileBrowseError("unsupported_file", "该文件不支持图片预览。")
                    if version is not None and version != preview.version:
                        raise FileBrowseError("file_changed", "图片已变化，请刷新后重新查看。")
                    self._authenticate(context)
                    return Response(200, ((b"Content-Type", preview.mime.encode("ascii")),), preview.data)
                else:
                    def image_url(relative: str) -> str:
                        return "/api/v1/path-files/image?" + urlencode({"root": root, "identity": identity, "path": relative})

                    data = await service.content(**args, transform=lambda preview:
                        _file_content_data(preview, path=path, image_url=image_url))
        except (TimeoutError, BlockingIOResultUnknown) as error:
            raise AdminWebError(504, "read_timeout", "文件读取超时，请稍后重试。") from error
        except BlockingIOExecutorClosed as error:
            raise AdminWebError(503, "read_unavailable", "文件查看暂不可用。") from error
        self._authenticate(context)
        return _json_response(200, {**data, "requestId": context.request.request_id})

    async def _attachment_files(self, context: _RequestContext) -> Response:
        operation = context.path.rsplit("/", 1)[1]
        allowed = set() if operation == "root" else {"identity", "path"}
        if operation in {"image", "delete-options"}:
            allowed.add("version")
        _require_query_keys(context.query, allowed)
        deadline = asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS
        service = self._management.attachments
        try:
            if operation == "root":
                data = await service.root(deadline=deadline)
            else:
                identity = _optional_text_query(context.query, "identity", maximum=128)
                paths = context.query.get("path", [""])
                if not identity or len(paths) != 1 or len(paths[0].encode("utf-8")) > 4096:
                    raise AdminWebError(400, "invalid_query", "附件目录身份或路径无效，请重新打开。")
                path = paths[0]
                args = {"identity": identity, "path": path, "deadline": deadline}
                if operation == "directory":
                    data = await service.directory(**args)
                elif operation == "delete-options":
                    version = _optional_text_query(context.query, "version", maximum=128)
                    if not version:
                        raise AdminWebError(400, "invalid_query", "请刷新后选择要删除的附件。")
                    data = await service.metadata(**args, version=version)
                    self._authenticate(context)
                    data["confirmation"] = "删除后，正在执行或后续任务可能无法读取此附件。需要时请重新发送文件。"
                    data["action"] = self._grant(context, "attachments.delete",
                        AdminActionTarget("attachment-file", path), _empty_preconditions(
                            attachment_root_identity=ExpectedValue.expect(identity),
                            attachment_file_version=ExpectedValue.expect(version)))
                elif operation == "image":
                    version = _optional_text_query(context.query, "version", maximum=128)
                    preview = await service.content(**args)
                    if preview.kind != "image":
                        raise FileBrowseError("unsupported_file", "该附件不支持图片预览。")
                    if version is not None and version != preview.version:
                        raise FileBrowseError("file_changed", "附件已变化，请刷新后重试。")
                    self._authenticate(context)
                    return Response(200, ((b"Content-Type", preview.mime.encode("ascii")),), preview.data)
                else:
                    def image_url(relative: str) -> str:
                        return "/api/v1/attachment-files/image?" + urlencode({"identity": identity, "path": relative})

                    data = await service.content(**args, transform=lambda preview:
                        _file_content_data(preview, path=path, image_url=image_url))
        except (TimeoutError, BlockingIOResultUnknown) as error:
            raise AdminWebError(504, "read_timeout", "附件读取超时，请稍后重试。") from error
        except BlockingIOExecutorClosed as error:
            raise AdminWebError(503, "read_unavailable", "文件附件管理暂不可用。") from error
        self._authenticate(context)
        return _json_response(200, {**data, "requestId": context.request.request_id})

    async def _attachment_delete(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        _, grant = self._redeem(context, "attachments.delete", expected_resource="attachment-file")
        conditions = _grant_preconditions(grant)
        result = await self._mutation(context, "attachments.delete", grant.target.target_id,
            self._management.attachments.delete(
                identity=_expected_value(conditions.attachment_root_identity, "attachment root"),
                path=grant.target.target_id,
                version=_expected_value(conditions.attachment_file_version, "attachment file"),
                deadline=asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS))
        return _json_response(200, {**result, "requestId": context.request.request_id})

    def _updates_response(
        self, context: _RequestContext, status: dict[str, Any]
    ) -> Response:
        payload = dict(status)
        payload["message"] = "程序更新属于 Python 环境级操作，请在对应环境运行 netizen update；管理页只重启当前实例。"
        actions: dict[str, object] = {
            "restart": None,
        }
        if status.get("restartAvailable") is True:
            actions["restart"] = self._grant(
                context,
                "updates.restart",
                AdminActionTarget("instance-restart", status["current"]["installationId"]),
                _empty_preconditions(),
            )
        return _json_response(
            200,
            {**payload, "requestId": context.request.request_id, "actions": actions},
        )

    async def _updates_check(self, context: _RequestContext) -> Response:
        raise AdminWebError(409, "update_unsupported", "请在对应 Python 环境运行 netizen update。")

    async def _updates_install(self, context: _RequestContext) -> Response:
        raise AdminWebError(409, "update_unsupported", "请在对应 Python 环境运行 netizen update。")

    async def _updates_restart(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        _, grant = self._redeem(
            context, "updates.restart", expected_resource="instance-restart"
        )
        operation = await self._mutation(
            context,
            "updates.restart",
            grant.target.target_id,
            self._management.restart_service(installation_id=grant.target.target_id),
        )
        return _json_response(
            202, {"requestId": context.request.request_id, "operation": operation}
        )

    async def _default_manage(self, request: dict[str, object]) -> dict[str, Any]:
        try:
            return await self._management.defaults.manage(request)
        except DefaultConfigurationError as error:
            status = 409 if error.code in {"revision_conflict", "order_conflict", "not_found"} else 400
            if error.code in {"unavailable", "chat_unavailable", "chat_kind_unknown", "model_catalog_unavailable"}:
                status = 503
            raise AdminWebError(status, error.code, str(error)) from error

    def _default_record(
        self, grants: _ActionGrantPlan, rule: dict[str, Any], chat: ChatLabel | None = None,
    ) -> dict[str, Any]:
        target = AdminActionTarget("default-rule", rule["id"])
        preconditions = _empty_preconditions(default_revision=ExpectedValue.expect(rule["revision"]))
        result = {**rule, "actions": {
            mode: grants.add(f"defaults.{mode}", target, preconditions)
            for mode in ("save", "delete")
        }}
        if chat is not None:
            result["chat"] = {
                "chatId": chat.chat_id,
                "chatLabel": chat.display_name,
                "chatLabelResolved": chat.resolved,
                "chatMode": chat.chat_mode,
                "chatType": chat.chat_type,
                "chatOpenUrl": _chat_open_url(chat),
            }
        return result

    async def _defaults(self, context: _RequestContext) -> Response:
        grants = _ActionGrantPlan(self._auth, context.session_token)
        mode = _optional_one(context.query, "mode") or "list"
        allowed = {
            "list": {"mode", "kind", "offset", "limit"},
            "view": {"mode", "chat_id"},
            "options": {"mode", "chat_id", "project", "expected_project_revision"},
        }
        if mode not in allowed:
            raise AdminWebError(400, "invalid_query", "默认配置查询类型无效。")
        _require_query_keys(context.query, allowed[mode])
        request: dict[str, object] = {"mode": mode}
        for key in allowed[mode] - {"mode"}:
            value = _optional_text_query(context.query, key)
            if value is not None:
                if key in {"offset", "limit", "expected_project_revision"}:
                    if not value.isascii() or not value.isdigit():
                        raise AdminWebError(400, "invalid_query", "分页或 Project 版本参数无效。")
                    request[key] = int(value)
                else:
                    request[key] = value
        if mode == "list":
            request.setdefault("kind", "chat")
        result = await self._default_manage(request)
        if mode == "list":
            kind = request.get("kind", "chat")
            chats = await self._management.resolve_chat_labels(
                (rule["chat_id"] for rule in result["items"]),
                deadline=asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS,
            ) if kind == "chat" else {}
            result = {**result, "items": [
                self._default_record(grants, rule, chats.get(rule["chat_id"])) for rule in result["items"]
            ],
                "actions": {"create": grants.add(
                    "defaults.save", AdminActionTarget("default-registry", str(kind)), _empty_preconditions(),
                )}}
            if kind == "group_name":
                result["actions"]["reorder"] = grants.add(
                    "defaults.reorder", AdminActionTarget("default-registry", "group_name"),
                    _empty_preconditions(default_order_revision=ExpectedValue.expect(result["order_revision"])),
                )
        elif mode == "view":
            if result["exact"] is not None:
                result = {**result, "exact": self._default_record(grants, result["exact"])}
            result = {**result, "actions": {"create": grants.add(
                "defaults.save", AdminActionTarget("default-registry", "chat"), _empty_preconditions(),
            )}}
        grants.issue()
        return _json_response(200, {**result, "requestId": context.request.request_id})

    async def _default_save(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        payload = _parse_json(context.request)
        _require_body_keys(payload, _ACTION_KEYS | {"definition"})
        target = _action_target(payload)
        if target.resource not in {"default-registry", "default-rule"}:
            raise AdminWebError(400, "invalid_target", "默认配置目标无效。")
        grant = self._redeem_parsed(context, payload, "defaults.save", target, expected_resource=target.resource)
        definition = payload.get("definition")
        if not isinstance(definition, dict) or set(definition) - {
            "kind", "chat_id", "keyword", "project", "expected_project_revision", "workspace", "session_settings",
        }:
            raise AdminWebError(400, "invalid_input", "默认配置字段无效。")
        request: dict[str, object] = {**definition, "mode": "save", "expected_revision": None}
        if target.resource == "default-rule":
            request.update(id=grant.target.target_id, expected_revision=_expected_value(
                _grant_preconditions(grant).default_revision, "Default revision",
            ))
        elif definition.get("kind") != grant.target.target_id:
            raise AdminWebError(400, "invalid_target", "默认配置类型与操作凭据不一致。")
        result = await self._mutation(context, "defaults.save", grant.target.target_id, self._default_manage(request))
        return _json_response(200, {**result, "requestId": context.request.request_id})

    async def _default_delete(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        _, grant = self._redeem(context, "defaults.delete", expected_resource="default-rule")
        request: dict[str, object] = {"mode": "delete", "id": grant.target.target_id,
            "expected_revision": _expected_value(_grant_preconditions(grant).default_revision, "Default revision")}
        result = await self._mutation(context, "defaults.delete", grant.target.target_id, self._default_manage(request))
        return _json_response(200, {**result, "requestId": context.request.request_id})

    async def _default_reorder(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        payload, grant = self._redeem(context, "defaults.reorder", expected_resource="default-registry", allowed_extra={"rule_ids"})
        request: dict[str, object] = {"mode": "reorder", "rule_ids": payload.get("rule_ids"),
            "order_revision": _expected_value(_grant_preconditions(grant).default_order_revision, "Default order revision")}
        result = await self._mutation(context, "defaults.reorder", grant.target.target_id, self._default_manage(request))
        return _json_response(200, {**result, "requestId": context.request.request_id})

    async def _schedules(self, context: _RequestContext) -> Response:
        grants = _ActionGrantPlan(self._auth, context.session_token)
        mode = _optional_one(context.query, "mode") or "list"
        allowed = {
            "list": {"mode", "chat_id", "project", "enabled", "ended", "cursor"},
            "view": {"mode", "plan_id"},
            "runs": {"mode", "plan_id", "cursor"},
            "preview": {"mode", "schedule", "plan_id", "chat_id", "session_settings", "target_kind", "target_binding_id", "local_at", "utc_offset", "local_end_at", "end_utc_offset"},
            "options": {"mode", "chat_id", "binding_query", "project"},
        }
        if mode not in allowed:
            raise AdminWebError(400, "invalid_query", "定时任务查询类型无效。")
        _require_query_keys(context.query, allowed[mode])
        request: dict[str, object] = {"mode": mode}
        for key in allowed[mode] - {"mode", "enabled", "ended", "schedule", "session_settings"}:
            value = _optional_text_query(context.query, key)
            if value is not None:
                request[key] = value
        if mode == "list":
            request["all"] = True
            for key in ("enabled", "ended"):
                value = _optional_bool_query(context.query, key)
                if value is not None:
                    request[key] = value
        if mode == "preview":
            raw = _optional_text_query(context.query, "schedule", maximum=2048)
            try:
                schedule = json.loads(raw or "null")
            except ValueError:
                raise AdminWebError(400, "invalid_query", "时间规则无效。") from None
            if not isinstance(schedule, dict):
                raise AdminWebError(400, "invalid_query", "时间规则无效。")
            preview_request = {key: value for key, value in request.items() if key != "mode"}
            local_at = preview_request.pop("local_at", None)
            utc_offset = preview_request.pop("utc_offset", None)
            local_end_at = preview_request.pop("local_end_at", None)
            end_utc_offset = preview_request.pop("end_utc_offset", None)
            local_fields = (("at", local_at, utc_offset), ("end_at", local_end_at, end_utc_offset))
            previous = None
            if any(local is not None or offset is not None for _, local, offset in local_fields) and "plan_id" in preview_request:
                current = await self._management.schedules.manage(
                    {"mode": "view", "plan_id": preview_request["plan_id"]}, source="admin",
                )
                _require_schedule_success(current)
                previous = current["plan"]["schedule"]
            for field, local, offset in local_fields:
                if local is None and offset is None:
                    continue
                supported = schedule.get("kind") == "once" if field == "at" else schedule.get("kind") in {"daily", "weekly", "interval"}
                if not supported or local is None or field in schedule:
                    raise AdminWebError(400, "invalid_input", "当地执行时间仅用于一次性规则，截止时间仅用于重复规则，且不能与带偏移时间同时指定。")
                original_at = previous.get(field) if previous and previous["timezone"] == schedule.get("timezone") else None
                try:
                    schedule[field] = resolve_once_local(
                        local, schedule.get("timezone"), original_at=original_at, utc_offset=offset,
                    )
                except AmbiguousLocalTime as error:
                    return _json_response(400, {"requestId": context.request.request_id,
                        "code": "ambiguous_end_time" if field == "end_at" else error.code,
                        "message": str(error), "choices": error.choices})
                except ScheduleError as error:
                    raise AdminWebError(400, error.code, str(error)) from error
            preview_request["schedule"] = schedule
            settings_raw = _optional_text_query(context.query, "session_settings", maximum=4096)
            if settings_raw is not None:
                try:
                    settings = json.loads(settings_raw)
                except ValueError:
                    raise AdminWebError(400, "invalid_query", "会话配置无效。") from None
                if not isinstance(settings, dict):
                    raise AdminWebError(400, "invalid_query", "会话配置无效。")
                preview_request["session_settings"] = settings
            result = await self._management.schedules.preview(preview_request)
        else:
            result = await self._management.schedules.manage(request, source="admin")
        _require_schedule_success(result)
        if mode == "list":
            chats = await self._management.resolve_chat_labels(
                (plan["chat_id"] for plan in result["plans"]),
                deadline=asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS,
            )
            result = {
                **result,
                "plans": [self._schedule_plan(grants, plan, chats[plan["chat_id"]]) for plan in result["plans"]],
                "actions": {"create": grants.add(
                    "schedules.create", AdminActionTarget("schedule-registry", "schedules"),
                    _empty_preconditions(),
                )},
            }
        elif mode == "view":
            plan = result["plan"]
            chats = await self._management.resolve_chat_labels(
                (plan["chat_id"],), deadline=asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS,
            )
            result = {**result, "plan": self._schedule_plan(grants, plan, chats[plan["chat_id"]])}
        grants.issue()
        return _json_response(200, {**result, "requestId": context.request.request_id})

    def _schedule_plan(self, grants: _ActionGrantPlan, plan: dict[str, Any], chat: ChatLabel) -> dict[str, Any]:
        target = AdminActionTarget("schedule", plan["id"])
        preconditions = _empty_preconditions(
            schedule_revision=ExpectedValue.expect(plan["revision"]),
        )
        return {**_schedule_plan_json(plan, chat), "actions": {
            mode: grants.add(f"schedules.{mode}", target, preconditions)
            if mode != "run_now" or plan.get("can_run_now") is True else None
            for mode in ("update", "delete", "run_now")
        }}

    async def _schedule_create(self, context: _RequestContext) -> Response:
        return await self._schedule_mutate(context, "create")

    async def _schedule_update(self, context: _RequestContext) -> Response:
        return await self._schedule_mutate(context, "update")

    async def _schedule_delete(self, context: _RequestContext) -> Response:
        return await self._schedule_mutate(context, "delete")

    async def _schedule_run_now(self, context: _RequestContext) -> Response:
        return await self._schedule_mutate(context, "run_now")

    async def _schedule_mutate(self, context: _RequestContext, mode: str) -> Response:
        _require_query_keys(context.query, set())
        payload, grant = self._redeem(
            context, f"schedules.{mode}",
            expected_resource="schedule-registry" if mode == "create" else "schedule",
            allowed_extra={"definition"} if mode in {"create", "update"} else set(),
        )
        definition = payload.get("definition", {})
        if not isinstance(definition, dict) or set(definition) - {
            "name", "instructions", "project", "expected_project_revision", "chat_id", "schedule", "enabled", "session_settings", "workspace", "target_kind", "target_binding_id", "auto_archive",
        }:
            raise AdminWebError(400, "invalid_input", "定时任务定义字段无效。")
        request: dict[str, object] = {
            **definition,
            "mode": mode,
            # Only an opaque digest crosses into durable management deduplication;
            # browser authentication/action credentials remain process-local.
            "request_id": hashlib.sha256(str(payload["actionToken"]).encode()).hexdigest(),
        }
        if mode != "create":
            request["plan_id"] = grant.target.target_id
            request["expected_revision"] = _expected_value(
                _grant_preconditions(grant).schedule_revision, "Schedule revision",
            )

        async def operate() -> dict[str, Any]:
            result = await self._management.schedules.manage(request, source="admin")
            _require_schedule_success(result)
            return result

        result = await self._mutation(
            context, f"schedules.{mode}", grant.target.target_id,
            operate(),
        )
        return _json_response(202 if mode == "run_now" else 200, {**result, "requestId": context.request.request_id})

    async def _chats(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, {"query", "cursor"})
        values = context.query.get("query", [""])
        if len(values) != 1 or len(values[0]) > 50 or values[0].strip() != values[0]:
            raise AdminWebError(400, "invalid_query", "群名关键词最多 50 个字符，不能包含首尾空白。")
        query = values[0]
        fingerprint = _fingerprint("chats", {"query": query})
        cursor = _decode_cursor(
            _optional_one(context.query, "cursor"), kind="chat", length=1, fingerprint=fingerprint,
        )
        page = await self._management.query_available_chats(
            query=query, page_token=cursor[0] if cursor is not None else None,
        )
        return _json_response(200, {
            "requestId": context.request.request_id,
            "items": [_available_chat_json(chat) for chat in page.items],
            "nextCursor": _encode_cursor("chat", (page.next_page_token,), fingerprint)
            if page.next_page_token is not None else None,
            "notice": page.notice,
        })

    def _worktree_service(self):
        service = getattr(self._management, "worktrees", None)
        if service is None:
            raise AdminWebError(503, "unavailable", "worktree 管理暂不可用。")
        return service

    async def _worktrees(self, context: _RequestContext) -> Response:
        grants = _ActionGrantPlan(self._auth, context.session_token)
        _require_query_keys(context.query, {"project", "cursor", "pageSize"})
        result = await self._worktree_service().query(
            project_alias=_optional_text_query(context.query, "project", maximum=64),
            cursor=_optional_one(context.query, "cursor"),
            limit=_page_size(context.query),
            deadline=asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS,
        )
        items = [{**item, "actions": {"previewDelete": grants.add(
            "worktrees.delete-preview", AdminActionTarget("worktree", item["id"]),
            _empty_preconditions(),
        )}} for item in result["items"]]
        grants.issue()
        return _json_response(200, {**result, "items": items, "requestId": context.request.request_id})

    async def _worktree_creation_options(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, {"project"})
        alias = _optional_text_query(context.query, "project", maximum=64)
        if not alias:
            raise AdminWebError(400, "invalid_input", "请选择 Project。")
        result = await self._worktree_service().creation_options(project_alias=alias)
        actions = {}
        if result["isGit"]:
            actions["create"] = self._grant(
                context, "worktrees.create", AdminActionTarget("project", alias),
                _empty_preconditions(project_revision=ExpectedValue.expect(result["projectRevision"])),
            )
        return _json_response(200, {**result, "actions": actions, "requestId": context.request.request_id})

    async def _worktree_create(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        payload, grant = self._redeem(
            context, "worktrees.create", expected_resource="project", allowed_extra={"mode"}, optional_extra={"ref", "branch"},
        )
        mode = _required_text(payload, "mode", maximum=16)
        if mode not in {"detached", "existing", "new"}:
            raise AdminWebError(400, "invalid_input", "检出方式无效。")
        resource = await self._mutation(context, "worktrees.create", grant.target.target_id,
            self._worktree_service().create(
                project_alias=grant.target.target_id,
                expected_project_revision=_expected_value(_grant_preconditions(grant).project_revision, "Project revision"),
                ref=_optional_text_body(payload, "ref", maximum=1024), mode=mode,
                branch=_optional_text_body(payload, "branch", maximum=1024),
            ),
        )
        return _json_response(200, {"requestId": context.request.request_id, "resource": resource})

    def _config_action(self, context: _RequestContext, action: str, resource: str,
                       editable: bool, preconditions: AdminActionPreconditions) -> dict[str, Any] | None:
        return self._grant(context, action, AdminActionTarget(resource, "instance"), preconditions) if editable else None

    async def _save_config(
        self, context: _RequestContext, *, action: str, resource: str, fields: set[str],
        prepare: Callable[[dict[str, Any], AdminActionPreconditions], Callable[[], Awaitable[T]]],
        invalid: str | None = None, stale: tuple[str, str] | None = None,
        unavailable: str = "", require_instance: bool = True,
    ) -> T:
        payload, grant = self._redeem(context, action, expected_resource=resource, allowed_extra=fields)
        if require_instance and grant.target.target_id != "instance":
            raise StaleActionGrant()
        try:
            operation = prepare(payload, _grant_preconditions(grant))
        except ValueError as error:
            if invalid is None:
                raise
            raise AdminWebError(400, invalid, str(error)) from None

        async def apply() -> T:
            try:
                return await operation()
            except ConfigConflict:
                if stale is None:
                    raise
                raise AdminWebError(409, *stale) from None
            except AdminPortConfigurationError:
                raise AdminWebError(409, "configuration_changed", "实例配置文件已变化；请重启实例加载配置后再保存。") from None
            except (ConfigUnavailable, OSError):
                raise AdminWebError(503, "configuration_unavailable", unavailable) from None

        return await self._mutation(context, action, "instance", apply())

    def _worktree_settings(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        settings = self._worktree_service().settings_view()
        save = self._config_action(context, "worktrees.settings", "worktree-settings", settings["editable"],
            _empty_preconditions(worktree_settings_revision=ExpectedValue.expect(settings["revision"])))
        return _json_response(200, {**settings, "actions": {"save": save} if save else {}, "requestId": context.request.request_id})

    async def _worktree_save_settings(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        result = await self._save_config(context, action="worktrees.settings", resource="worktree-settings",
            fields={"root", "fetchBeforeCreate"}, require_instance=False,
            prepare=lambda payload, conditions: partial(self._worktree_service().update_settings,
                root="" if payload["root"] == "" else _required_text(payload, "root", maximum=4096),
                fetch_before_create=_required_bool(payload, "fetchBeforeCreate"),
                expected_revision=_expected_value(conditions.worktree_settings_revision, "Worktree settings revision"),
            ))
        return _json_response(200, {**result, "requestId": context.request.request_id})

    def _work_item_settings(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        config = self._management.work_item_service().config
        view = config.view()
        save = self._config_action(context, "work-items.settings", "work-item-settings", config.editable,
            _empty_preconditions(work_items_revision=ExpectedValue.expect(view["revision"])))
        return _json_response(200, {**view, "editable": config.editable,
            "actions": {"save": save} if save else {}, "requestId": context.request.request_id,
            "statuses": [{"value": s.value, "label": s.label, "ended": s.ended, "order": s.order} for s in Status],
            "dependencyFilters": [{"value": f.value, "label": f.label} for f in DependencyFilter],
            "relationTypes": [{"value": r.value, "forwardLabel": r.forward_label,
                               "reverseLabel": r.reverse_label, "directed": r.directed,
                               "acyclic": r.acyclic} for r in RelationType]})

    async def _work_item_save_settings(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        config = self._management.work_item_service().config
        await self._save_config(context, action="work-items.settings", resource="work-item-settings",
            fields={"enabled"}, invalid="invalid_work_item_settings",
            stale=("stale_work_item_settings", "事项配置已变化，请刷新后再保存。"),
            unavailable="无法保存事项配置。",
            prepare=lambda payload, conditions: partial(self._management.submit_config_write,
                config.update, WorkItemSettings(_required_bool(payload, "enabled")),
                expected_revision=_expected_value(conditions.work_items_revision, "work item settings revision"),
            ))
        return self._work_item_settings(context)

    async def _work_item_list(self, context: _RequestContext) -> Response:
        query = context.query
        _require_query_keys(query, {"status", "keyword", "partOf", "dependencies", "label", "cursor", "pageSize"})
        values = _text_set_query(query, "status")
        statuses = [s for s in Status if s.value in values] if values else [s for s in Status if not s.ended]
        if values and len(values) != len(statuses):
            raise AdminWebError(400, "invalid_status", "事项状态无效。")
        size = _optional_one(query, "pageSize") or "20"
        if size not in {"20", "50"}:
            raise AdminWebError(400, "invalid_page_size", "每页可显示 20 或 50 项。")
        part_of = _optional_one(query, "partOf")
        if part_of is not None:
            _validate_work_item_id(part_of)
        dependencies = None
        requested = query.get("dependencies")
        if requested is not None:
            dependencies = next((f for f in DependencyFilter if requested == [f.value]), None)
            if dependencies is None:
                options = "、".join(f.value for f in DependencyFilter)
                raise AdminWebError(400, "invalid_dependencies", f"依赖条件只能指定一次，可选值为 {options}。")
        result = await self._management.work_item_service().list_items(
            statuses=statuses, dependencies=dependencies, labels=query.get("label", []),
            keyword=None if query.get("keyword") == [""] else _optional_one(query, "keyword"), part_of=part_of,
            cursor=_optional_one(query, "cursor"), limit=int(size),
        )
        return _json_response(200, {**result, "requestId": context.request.request_id})

    async def _work_item_labels(self, context: _RequestContext) -> Response:
        query = context.query
        _require_query_keys(query, {"keyword", "cursor", "limit"})
        limit = _optional_one(query, "limit") or "20"
        if limit not in {str(i) for i in range(1, 51)}:
            raise AdminWebError(400, "invalid_limit", "每页标签数应为 1 至 50 的整数。")
        result = await self._management.work_item_service().list_labels(keyword=_optional_one(query, "keyword"),
            cursor=_optional_one(query, "cursor"), limit=int(limit))
        return _json_response(200, {**result, "requestId": context.request.request_id})

    async def _work_item_detail(self, context: _RequestContext) -> Response:
        query = context.query
        section = _optional_one(query, "section")
        if section not in (None, "relations", "sessions"):
            raise AdminWebError(400, "invalid_query", "事项详情分页类型无效。")
        keys = {"itemId", "section"}
        if section != "sessions":
            keys.add("relationCursor")
        if section != "relations":
            keys.add("sessionCursor")
        _require_query_keys(query, keys)
        item_id = _optional_one(query, "itemId") or ""
        _validate_work_item_id(item_id)
        result = await self._management.work_item_detail(item_id, section=section,
            relation_cursor=_optional_one(query, "relationCursor"), session_cursor=_optional_one(query, "sessionCursor"),
            deadline=asyncio.get_running_loop().time() + _SESSION_QUERY_DEADLINE_SECONDS)
        if section is not None:
            return _json_response(200, {**result, "requestId": context.request.request_id})
        item = result["item"]
        try:
            html = render_markdown(item["description"], preserve_line_breaks=True)
        except PreviewUnavailable:
            html = None
        return _json_response(200, {**result, "item": {**item, "descriptionHtml": html},
                                    "requestId": context.request.request_id})

    def _progress_card_settings(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        view = self._management.progress_card_settings()
        save = self._config_action(context, "progress-card.settings", "progress-card-settings", view["editable"],
            _empty_preconditions(progress_card_settings_revision=ExpectedValue.expect(view["revision"])))
        return _json_response(200, {**view, "actions": {"save": save} if save else {}, "requestId": context.request.request_id})

    async def _progress_card_save_settings(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        await self._save_config(context, action="progress-card.settings", resource="progress-card-settings",
            fields={"settings"}, invalid="invalid_progress_card_settings",
            stale=("stale_progress_card_settings", "过程卡配置已被修改，请刷新后再保存。"),
            unavailable="无法保存过程卡配置，当前配置未更新。",
            prepare=lambda payload, conditions: partial(self._management.update_progress_card_settings,
                ProgressCardSettings.from_dict(payload["settings"]),
                expected_revision=_expected_value(conditions.progress_card_settings_revision, "progress card settings revision"),
            ))
        return self._progress_card_settings(context)

    def _question_notification_settings(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        view = self._management.question_notification_settings()
        save = self._config_action(context, "question-notifications.settings", "question-notifications-settings", view["editable"],
            _empty_preconditions(question_notification_revision=ExpectedValue.expect(view["revision"])))
        return _json_response(200, {**view, "actions": {"save": save} if save else {}, "requestId": context.request.request_id})

    async def _question_notification_save_settings(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        await self._save_config(context, action="question-notifications.settings", resource="question-notifications-settings",
            fields={"settings"}, invalid="invalid_question_notification_settings",
            stale=("stale_question_notification_settings", "提问通知配置已被修改，请刷新后再保存。"),
            unavailable="无法保存提问通知配置，当前配置未更新。",
            prepare=lambda payload, conditions: partial(self._management.update_question_notification_settings,
                QuestionNotificationSettings.from_dict(payload["settings"]),
                expected_revision=_expected_value(conditions.question_notification_revision, "question notification revision"),
            ))
        return self._question_notification_settings(context)

    async def _worktree_delete_preview(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        payload, grant = self._redeem(
            context, "worktrees.delete-preview", expected_resource="worktree", optional_extra={"deleteSessions"},
        )
        delete_sessions = _required_bool(payload, "deleteSessions") if "deleteSessions" in payload else False
        preview = await self._worktree_service().preview_delete(grant.target.target_id, delete_sessions=delete_sessions)
        actions = {}
        if preview["safe"]:
            actions["delete"] = self._grant(
                context, "worktrees.delete", grant.target,
                _empty_preconditions(
                    inventory_fingerprint=ExpectedValue.expect(preview["fingerprint"]),
                    cascade_delete=ExpectedValue.expect(delete_sessions),
                ),
            )
        # The browser receives a one-shot grant, not a writable inventory token.
        public = {key: value for key, value in preview.items() if key != "fingerprint"}
        return _json_response(200, {**public, "actions": actions, "requestId": context.request.request_id})

    async def _worktree_delete(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        _, grant = self._redeem(context, "worktrees.delete", expected_resource="worktree")
        preconditions = _grant_preconditions(grant)
        try:
            result = await self._mutation(context, "worktrees.delete", grant.target.target_id,
                self._worktree_service().delete(
                    grant.target.target_id,
                    delete_sessions=_expected_value(preconditions.cascade_delete, "Worktree cascade choice"),
                    expected_fingerprint=_expected_value(preconditions.inventory_fingerprint, "Worktree inventory"),
                ),
            )
        except WorktreeError as error:
            if not error.details.get("deletedSessionCount"):
                raise
            result = {"worktreeId": grant.target.target_id, "deleted": False, "code": error.code,
                "deletedSessionCount": error.details["deletedSessionCount"],
                "remainingSessionCount": error.details.get("remainingSessionCount"), "message": str(error)}
        return _json_response(200, {**result, "requestId": context.request.request_id})

    async def _projects(self, context: _RequestContext) -> Response:
        grants = _ActionGrantPlan(self._auth, context.session_token)
        allowed = {"cursor", "pageSize"}
        _require_query_keys(context.query, allowed)
        page_size = _page_size(context.query)
        fingerprint = _fingerprint("projects", {"pageSize": page_size})
        cursor = _decode_project_cursor(_optional_one(context.query, "cursor"), fingerprint)
        deadline = asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS
        page = await self._management.query_projects(
            cursor=cursor,
            limit=page_size,
            deadline=deadline,
        )
        registry_target = AdminActionTarget("project-registry", "new")
        empty = _empty_preconditions()
        actions = {
            "register": grants.add(
                "projects.register",
                registry_target,
                empty,
            ),
            "createDirectory": grants.add(
                "projects.create-directory",
                registry_target,
                empty,
            ),
        }
        items = []
        for item in page.items:
            project = item.aggregate.project
            project_target = AdminActionTarget("project", project.alias)
            preconditions = _empty_preconditions(
                project_revision=ExpectedValue.expect(project.revision)
            )
            project_actions: dict[str, object] = {
                "setEnabled": grants.add(
                    "projects.set-enabled",
                    project_target,
                    preconditions,
                ),
            } if not item.deleting else {}
            if not item.deleting and self._backend_policy.allows(OperationId.PROJECT_DELETE):
                project_actions["previewDelete"] = grants.add("projects.delete-preview", project_target, preconditions)
            items.append(
                {
                    "alias": project.alias,
                    "cwd": project.cwd,
                    "enabled": project.enabled,
                    "deleting": item.deleting,
                    "revision": project.revision,
                    "createdAt": project.created_at,
                    "updatedAt": project.updated_at,
                    "bindingCount": item.aggregate.binding_count,
                    "lazyBindingCount": item.aggregate.lazy_binding_count,
                    "materializedBindingCount": item.aggregate.materialized_binding_count,
                    "lastActivatedAt": item.aggregate.last_activated_at,
                    "actions": project_actions,
                }
            )
        grants.issue()
        return _json_response(
            200,
            {
                "requestId": context.request.request_id,
                "items": items,
                "nextCursor": _encode_project_cursor(page.next_cursor, fingerprint),
                "actions": actions,
            },
        )

    async def _project_options(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, {"cursor", "pageSize"})
        page_size = _page_size(context.query)
        fingerprint = _fingerprint("project-options", {"pageSize": page_size})
        cursor = _decode_project_cursor(_optional_one(context.query, "cursor"), fingerprint)
        page = await self._management.query_project_options(
            cursor=cursor,
            limit=page_size,
            deadline=asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS,
        )
        return _json_response(
            200,
            {
                "requestId": context.request.request_id,
                "items": [
                    {"alias": item.project.alias, "enabled": item.project.enabled}
                    for item in page.items
                ],
                "nextCursor": _encode_project_cursor(page.next_cursor, fingerprint),
            },
        )

    async def _chat_labels(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, {"chatIds"})
        chat_ids = _id_query(context.query, "chatIds")
        if not 1 <= len(chat_ids) <= 100 or any(
            not chat_id.startswith("oc_") or len(chat_id) <= 3
            or not all(character.isascii() and (character.isalnum() or character in "_-")
                       for character in chat_id)
            for chat_id in chat_ids
        ):
            raise AdminWebError(400, "invalid_chat_ids", "请提供 1 到 100 个有效的飞书聊天 ID。")
        labels = await self._management.resolve_chat_labels(
            tuple(dict.fromkeys(chat_ids)),
            deadline=asyncio.get_running_loop().time() + _CHAT_LABEL_QUERY_DEADLINE_SECONDS,
            lookup_budget_seconds=_CHAT_LABEL_QUERY_DEADLINE_SECONDS,
        )
        return _json_response(200, {
            "requestId": context.request.request_id,
            "items": [_chat_label_json(label) for label in labels.values()],
        })

    async def _session_conversation(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, {"bindingId", "threadId", "cursor"})
        binding_id = _optional_text_query(context.query, "bindingId")
        thread_id = _optional_text_query(context.query, "threadId")
        cursor = _optional_text_query(context.query, "cursor", maximum=2048)
        if not binding_id or not thread_id:
            raise AdminWebError(400, "invalid_query", "需要准确的会话标识。")
        deadline = asyncio.get_running_loop().time() + _SESSION_QUERY_DEADLINE_SECONDS
        try:
            # At most two reads of this cursor: a large ten-turn page falls back
            # to one turn without discarding any native cursor interval.
            previous_page = None
            for page_limit in (10, 1):
                page = await self._management.binding_conversation(
                    binding_id, thread_id=thread_id, cursor=cursor, limit=page_limit, deadline=deadline,
                    previous_page=previous_page,
                )
                read_at = datetime.now().astimezone().isoformat()

                def encode(*, preview: bool = True):
                    payload = {
                        "requestId": context.request.request_id, "readAt": read_at,
                        **render_conversation_page(page, preview=preview),
                    }
                    if page_limit == 1:
                        payload["pageMessage"] = "本页内容较大，已改为逐轮加载"
                    response = _json_response(200, payload, ensure_ascii=True)
                    # Validated PNG Base64 is ASCII and needs no JSON escaping.
                    # Image bytes retain their separate existing preview budgets.
                    image_bytes = sum(len(image["data"]) for turn in payload["turns"] for image in turn.get("images", []))
                    if len(response.body) - image_bytes <= MAX_CONVERSATION_RESPONSE_BYTES:
                        return response
                    if page_limit == 10:
                        return None
                    # Keep the complete native identity/cursor, not a skipped Turn.
                    payload["turns"] = [{
                        "turnId": turn.turn_id, "status": turn.status,
                        "startedAt": turn.started_at, "completedAt": turn.completed_at,
                        "inputs": [], "answer": None, "error": None,
                        "oversized": True,
                    } for turn in page.turns]
                    return _json_response(200, payload, ensure_ascii=True)

                try:
                    response = await self._management.file_reads.submit(encode, deadline=deadline)
                except BlockingIOExecutorSaturated:
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError("conversation preview deadline elapsed") from None
                    if not conversation_raw_text_within_limit(page, MAX_CONVERSATION_RAW_TEXT_BYTES):
                        raise
                    # Saturation started no worker. A bounded text-only fallback
                    # is safe here; expired/unknown workers never use this path.
                    response = encode(preview=False)
                self._authenticate(context)
                if response is not None:
                    return response
                previous_page = page
        except ConversationReadError as error:
            if error.kind == "invalid_cursor":
                raise AdminWebError(400, "invalid_cursor", "分页游标已失效，请从最新重新读取。") from error
            raise AdminWebError(503, "conversation_unavailable", error.message or "会话历史暂时不可读取，请稍后刷新。") from error
        except (TimeoutError, BlockingIOResultUnknown) as error:
            raise AdminWebError(504, "conversation_timeout", "对话记录读取超时，请手动重试。") from error
        except (OSError, BlockingIOExecutorClosed, BlockingIOExecutorSaturated) as error:
            raise AdminWebError(503, "conversation_unavailable", "会话历史暂时不可读取，请稍后刷新。") from error
        raise AssertionError("conversation page did not produce a response")

    async def _sessions(self, context: _RequestContext) -> Response:
        grants = _ActionGrantPlan(self._auth, context.session_token)
        allowed = {
            "cursor",
            "pageSize",
            "project",
            "scopeKind",
            "chatId",
            "topicId",
            "identity",
            "inventoryState",
            "searchTerm",
            "current",
            "createdFrom",
            "createdBefore",
            "updatedFrom",
            "updatedBefore",
            "sortBy",
            "sortDirection",
        }
        _require_query_keys(context.query, allowed)
        page_size = _session_page_size(context.query)
        sort_by, sort_direction = _session_order_query(context.query)
        created_from, created_before = _created_range_query(context.query)
        updated_from, updated_before = _updated_range_query(context.query)
        local = BindingQuery(
            project_aliases=_text_set_query(context.query, "project"),
            scope_kinds=_scope_kinds_query(context.query),
            chat_id=_optional_text_query(context.query, "chatId"),
            topic_id=_optional_text_query(context.query, "topicId"),
            identity=_optional_text_query(context.query, "identity"),
            current=_current_query(context.query),
        )
        inventory_state = _session_inventory_state(context.query)
        if inventory_state is not SessionInventoryState.LAZY and {"sortBy", "sortDirection"}.intersection(context.query):
            self._backend_policy.require_item(CapabilityItem.DIRECTORY_SORT, "会话排序")
        search_term = _optional_text_query(context.query, "searchTerm")
        if search_term and inventory_state is SessionInventoryState.LAZY:
            raise AdminWebError(400, "invalid_query", "Lazy 会话不支持搜索。")
        filter_values = {
            "searchTerm": search_term,
            "pageSize": page_size,
            "sortBy": sort_by,
            "sortDirection": sort_direction,
            "local": _jsonable(local),
            "inventoryState": inventory_state.value,
            "createdFrom": created_from,
            "createdBefore": created_before,
            "updatedFrom": updated_from,
            "updatedBefore": updated_before,
        }
        fingerprint = _fingerprint("sessions", filter_values)
        directory = getattr(self._management, "directory", None)
        if (isinstance(directory, SessionDirectory) and inventory_state.value in directory.missing_creation_time()
                and (created_from or created_before)):
            raise AdminWebError(400, "invalid_query", "该会话目录不提供创建时间，请移除创建时间筛选。")
        cursor = _decode_session_cursor(
            _optional_one(context.query, "cursor"), fingerprint,
            inventory_state=inventory_state,
            page_size_bound=directory.page_size_bound(inventory_state.value) if isinstance(directory, SessionDirectory) else NATIVE_SESSION_PAGE_SIZE,
        )
        deadline = (
            asyncio.get_running_loop().time() + _SESSION_QUERY_DEADLINE_SECONDS
        )
        page = await self._management.query_sessions(
            query=SessionQuery(
                search_term=search_term,
                local=local,
                inventory_state=inventory_state,
                sort_by=sort_by,
                sort_direction=sort_direction,
                created_from=datetime.fromisoformat(created_from).timestamp() if created_from else None,
                created_before=datetime.fromisoformat(created_before).timestamp() if created_before else None,
                updated_from=datetime.fromisoformat(updated_from).timestamp() if updated_from else None,
                updated_before=datetime.fromisoformat(updated_before).timestamp() if updated_before else None,
            ),
            cursor=cursor,
            limit=page_size,
            deadline=deadline,
        )
        binding_ids = tuple(item.record.binding.id for item in page.items)
        catalog_states = {
            item.record.binding.id: (
                item.native.state if item.native is not None else None
            )
            for item in page.items
        }
        snapshots_by_id = {}
        for batch in _batches(binding_ids, _RUNTIME_SNAPSHOT_BATCH_SIZE):
            snapshots = await self._management.binding_statuses_exact(
                binding_ids=batch,
                catalog_states={item: catalog_states[item] for item in batch},
                deadline=deadline,
            )
            snapshots_by_id.update(
                (snapshot.binding_id, snapshot) for snapshot in snapshots
            )
        items = []
        for item in page.items:
            binding = item.record.binding
            row = self._session_item(grants, item, snapshots_by_id[binding.id])
            if (binding.native_thread_id and not self._backend_policy.supports(CapabilityItem.MODEL_INTENT)
                    and self._backend_policy.supports(CapabilityItem.MODEL_STATUS)):
                read = self._management.status_source.model
                if read is not None and asyncio.get_running_loop().time() < deadline:
                    try:
                        async with asyncio.timeout_at(deadline):
                            field = (await read(binding)).model
                        if field.availability is Availability.OBSERVED:
                            row["observedModel"] = field.value
                    except Exception as error:
                        logger.warning("session model observation unavailable (%s)", type(error).__name__)
            items.append(row)
        grants.issue()
        return _json_response(
            200,
            {
                "requestId": context.request.request_id,
                "items": items,
                "nextCursor": _encode_session_cursor(page.next_cursor, fingerprint),
                "pageSize": page_size,
            },
        )

    def _session_item(
        self,
        grants: _ActionGrantPlan,
        item: SessionInventoryItem,
        status: BindingStatusProjection,
    ) -> dict[str, object]:
        binding = item.record.binding
        scope = item.record.scope
        runtime = status.snapshot
        target = AdminActionTarget("binding", binding.id, binding.scope_key)
        active_expected = (
            ExpectedValue.expect_none()
            if scope.active_binding_id is None
            else ExpectedValue.expect(scope.active_binding_id)
        )
        native_expected = (
            ExpectedValue.expect_none()
            if binding.native_thread_id is None
            else ExpectedValue.expect(binding.native_thread_id)
        )
        physical_turn_id = runtime.turn.turn_id if runtime.turn is not None else None
        preconditions = _empty_preconditions(
            active_binding_id=active_expected,
            settings_revision=ExpectedValue.expect(binding.settings_revision),
            context_revision=ExpectedValue.expect(binding.context_revision),
            feedback_revision=ExpectedValue.expect(binding.feedback_revision),
            native_thread_id=native_expected,
            activity_revision=ExpectedValue.expect(runtime.activity_revision),
            physical_turn_id=(
                ExpectedValue.expect_none()
                if physical_turn_id is None
                else ExpectedValue.expect(physical_turn_id)
            ),
        )
        lifecycle_preconditions = _empty_preconditions()
        delete_preconditions = _empty_preconditions(
            native_thread_id=native_expected,
        )
        actions: dict[str, object] = {
            "configure": grants.add(
                "sessions.configure", target, preconditions
            )
        }
        native_state = item.native.state if item.native is not None else None
        if (
            binding.message_context_mode is MentionContextMode.CURRENT_ONLY
            and status.pointer_state != "current"
            and native_state is not NativeThreadCatalogState.ARCHIVED
        ):
            actions["activate"] = grants.add(
                "sessions.activate", target, preconditions
            )
        if binding.native_thread_id is None and self._backend_policy.allows(OperationId.DELETE_BINDING):
            actions["deleteLazy"] = grants.add(
                "sessions.delete-lazy", target, preconditions
            )
        for operation in (OperationId.MANUAL_RENAME, OperationId.GENERATE_NAME):
            definition = OPERATIONS[operation]
            if not self._backend_policy.allows(operation):
                continue
            if operation is OperationId.MANUAL_RENAME:
                writer = self._management.names.writer
                eligible = writer is not None and writer.eligible(binding, native_state)
            else:
                eligible = binding.native_thread_id is not None and native_state is NativeThreadCatalogState.ACTIVE
            if eligible:
                actions[definition.action_key] = grants.add(definition.grant, target, preconditions)
        if native_state is NativeThreadCatalogState.ACTIVE:
            if status.can_release and self._backend_policy.allows(OperationId.RELEASE, "api"):
                actions["release"] = grants.add(
                    "sessions.release", target, preconditions
                )
        elif native_state is NativeThreadCatalogState.ARCHIVED and self._backend_policy.allows(OperationId.UNARCHIVE):
            actions["unarchive"] = grants.add(
                "sessions.unarchive", target, preconditions
            )
            if binding.message_context_mode is MentionContextMode.CURRENT_ONLY:
                actions["unarchiveCurrent"] = grants.add(
                    "sessions.unarchive-current", target, preconditions
                )
        # A persistent fork may exist before it appears in native catalogs.
        # Keep exact lifecycle controls available and let the native call decide.
        if (self._backend_policy.allows(OperationId.ARCHIVE) and binding.native_thread_id is not None
                and native_state is not NativeThreadCatalogState.ARCHIVED):
            actions["archive"] = grants.add(
                "sessions.archive",
                target,
                lifecycle_preconditions,
            )
        if (binding.native_thread_id is not None and self._backend_policy.allows(OperationId.DELETE)
                and self._management.native_delete_available):
            actions["deleteMaterialized"] = grants.add(
                "sessions.delete-materialized",
                target,
                delete_preconditions,
            )
        if status.can_stop:
            actions["stop"] = grants.add(
                "sessions.stop", target, preconditions
            )
        metadata = item.native.metadata if item.native is not None else None
        return {
            "bindingId": binding.id,
            "shortId": binding.short_id,
            "scopeKey": binding.scope_key,
            "scopeKind": scope.kind.value,
            "appId": scope.app_id,
            **_chat_label_json(item.chat),
            "topicOpenUrl": (
                _topic_open_url(scope.chat_id, scope.topic_id)
                if scope.kind is ScopeKind.TOPIC and scope.topic_id
                else None
            ),
            "topicId": scope.topic_id,
            "sessionType": (
                "topic" if scope.kind is ScopeKind.TOPIC else "message"
            ),
            "pointerState": status.pointer_state,
            "catalogState": item.inventory_state.value,
            "projectAlias": binding.project_alias,
            "canReadLatestAnswer": self._backend_policy.allows(OperationId.HISTORY, "api") and binding.native_thread_id is not None and native_state in {
                NativeThreadCatalogState.ACTIVE, NativeThreadCatalogState.ARCHIVED,
            },
            "nativeThreadId": binding.native_thread_id,
            "nativeTitle": metadata.name if metadata is not None else None,
            "nativePreview": metadata.preview if metadata is not None else None,
            "updatedAt": metadata.updated_at if metadata is not None else None,
            "creator": binding.creator_id,
            "createdAt": metadata.created_at if metadata is not None else None,
            "registeredAt": binding.created_at,
            "activatedAt": binding.activated_at,
            "sessionSettings": SessionSettings.from_binding(binding).to_dict(),
            "runtime": _runtime_binding_json(status, self._backend_policy),
            "actions": actions,
        }

    async def _runtime_snapshots(self, context: _RequestContext) -> Response:
        if context.query.get("sideIds"):
            self._backend_policy.require(OperationId.SIDE)
        _require_query_keys(
            context.query,
            {"bindingIds", "sideIds", "resolvePrimary"},
        )
        binding_ids = _id_query(context.query, "bindingIds")
        side_ids = _id_query(context.query, "sideIds")
        if len(binding_ids) + len(side_ids) > _RUNTIME_SNAPSHOT_BATCH_SIZE:
            raise ValueError("runtime snapshot request accepts at most 50 IDs")
        resolve_primary = (
            _optional_bool_query(context.query, "resolvePrimary")
        )
        if resolve_primary:
            bindings = await self._management.binding_statuses_exact(
                binding_ids=binding_ids,
                deadline=(
                    asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS
                ),
            )
            side_snapshots = self._management.runtime_snapshots(side_ids=side_ids)
        else:
            snapshots = self._management.runtime_snapshots(
                binding_ids=binding_ids,
                side_ids=side_ids,
            )
            bindings = snapshots.bindings
            side_snapshots = snapshots
        return _json_response(
            200,
            {
                "requestId": context.request.request_id,
                "bindings": [
                    _runtime_binding_json(snapshot, self._backend_policy) for snapshot in bindings
                ],
                "sides": [
                    _runtime_side_json(snapshot) for snapshot in side_snapshots.sides
                ],
                "missingSideIds": list(side_snapshots.missing_side_ids),
            },
        )

    async def _side_topics(self, context: _RequestContext) -> Response:
        grants = _ActionGrantPlan(self._auth, context.session_token)
        allowed = {
            "cursor",
            "pageSize",
            "project",
            "parentBindingId",
            "appId",
            "chatId",
            "topicId",
            "rootMessageId",
            "state",
            "createdFrom",
            "createdBefore",
            "sortBy",
            "sortDirection",
        }
        _require_query_keys(context.query, allowed)
        page_size = _session_page_size(context.query)
        sort_by, sort_direction = _session_order_query(context.query)
        state_values = _text_set_query(context.query, "state")
        try:
            if state_values == ("all",):
                states = None
            elif state_values:
                states = tuple(SideTopicState(value) for value in state_values)
            else:
                states = (SideTopicState.CREATING, SideTopicState.OPEN)
        except ValueError:
            raise AdminWebError(400, "invalid_state", "Side 状态筛选无效。") from None
        created_from, created_before = _created_range_query(context.query)
        query = SideTopicQuery(
            project_aliases=_text_set_query(context.query, "project"),
            parent_binding_id=_optional_text_query(context.query, "parentBindingId"),
            app_id=_optional_text_query(context.query, "appId"),
            chat_id=_optional_text_query(context.query, "chatId"),
            topic_id=_optional_text_query(context.query, "topicId"),
            root_message_id=_optional_text_query(context.query, "rootMessageId"),
            states=states,
            created_from=created_from,
            created_before=created_before,
            sort_by=sort_by,
            sort_direction=sort_direction,
        )
        fingerprint = _fingerprint(
            "side-topics",
            {"pageSize": page_size, "query": _jsonable(query)},
        )
        cursor = _decode_side_cursor(_optional_one(context.query, "cursor"), fingerprint, sort_by=sort_by)
        page = await self._management.query_side_topics(
            query=query,
            cursor=cursor,
            limit=page_size,
            deadline=asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS,
        )
        items = []
        for item in page.items:
            side = item.record.side_topic
            actions: dict[str, object] = {}
            if item.can_close or item.can_stop:
                target = AdminActionTarget("side", side.id, None)
                preconditions = _empty_preconditions(
                    side_app_id=ExpectedValue.expect(side.app_id),
                    side_chat_id=ExpectedValue.expect(side.chat_id),
                    side_topic_id=(
                        ExpectedValue.expect_none()
                        if side.topic_id is None
                        else ExpectedValue.expect(side.topic_id)
                    ),
                    side_root_message_id=(
                        ExpectedValue.expect_none()
                        if side.root_message_id is None
                        else ExpectedValue.expect(side.root_message_id)
                    ),
                )
                actions["close"] = grants.add(
                    "side-topics.close",
                    target,
                    preconditions,
                )
                if item.can_stop:
                    assert item.runtime is not None
                    actions["stop"] = grants.add(
                        "side-topics.stop", target,
                        replace(
                            preconditions,
                            activity_revision=ExpectedValue.expect(item.runtime.revision),
                            physical_turn_id=ExpectedValue.expect(item.runtime.turn_id),
                        ),
                    )
            items.append(
                {
                    "sideId": side.id,
                    "parentBindingId": side.parent_binding_id,
                    "parentSession": _side_parent_json(item),
                    "projectAlias": item.record.project_alias,
                    "appId": side.app_id,
                    **_chat_label_json(item.chat),
                    "topicOpenUrl": (
                        _topic_open_url(side.chat_id, side.topic_id) if side.topic_id else None
                    ),
                    "topicId": side.topic_id,
                    "rootMessageId": side.root_message_id,
                    "sourceMessageId": side.source_message_id,
                    "state": side.state.value,
                    "sessionState": item.session_state,
                    "createdAt": side.created_at,
                    "updatedAt": side.updated_at,
                    "runtime": (
                        _runtime_side_json(item.runtime)
                        if item.runtime is not None
                        else None
                    ),
                    "actions": actions,
                }
            )
        grants.issue()
        return _json_response(
            200,
            {
                "requestId": context.request.request_id,
                "items": items,
                "nextCursor": _encode_side_cursor(page.next_cursor, fingerprint),
            },
        )

    async def _project_register(self, context: _RequestContext) -> Response:
        payload, _grant = self._redeem(
            context,
            "projects.register",
            expected_resource="project-registry",
            allowed_extra={"alias", "path"},
        )
        alias = _required_text(payload, "alias", maximum=64)
        path = _required_text(payload, "path", maximum=4_096)
        project = await self._mutation(
            context,
            "projects.register",
            "project-registry",
            self._management.register_project(
                alias=alias,
                path=path,
                create_directory=False,
                deadline=asyncio.get_running_loop().time()
                + _MUTATION_DEADLINE_SECONDS,
            ),
        )
        return _json_response(
            200,
            _project_result(context.request.request_id, project),
        )

    async def _project_create_directory(
        self,
        context: _RequestContext,
    ) -> Response:
        payload, _grant = self._redeem(
            context,
            "projects.create-directory",
            expected_resource="project-registry",
            allowed_extra={"alias", "path"},
        )
        alias = _required_text(payload, "alias", maximum=64)
        path = _optional_text_body(payload, "path", maximum=4_096)
        project = await self._mutation(
            context,
            "projects.create-directory",
            "project-registry",
            self._management.register_project(
                alias=alias,
                path=path,
                create_directory=True,
                deadline=asyncio.get_running_loop().time()
                + _MUTATION_DEADLINE_SECONDS,
            ),
        )
        return _json_response(
            200,
            _project_result(context.request.request_id, project),
        )

    async def _project_set_enabled(self, context: _RequestContext) -> Response:
        payload, grant = self._redeem(
            context,
            "projects.set-enabled",
            expected_resource="project",
            allowed_extra={"enabled"},
        )
        enabled = _required_bool(payload, "enabled")
        preconditions = _grant_preconditions(grant)
        revision = _expected_value(preconditions.project_revision, "Project revision")
        project = await self._mutation(
            context,
            "projects.set-enabled",
            grant.target.target_id,
            self._management.set_project_enabled(
                alias=grant.target.target_id,
                enabled=enabled,
                expected_revision=revision,
            ),
        )
        return _json_response(
            200,
            _project_result(context.request.request_id, project),
        )

    async def _project_delete_preview(self, context: _RequestContext) -> Response:
        grants = _ActionGrantPlan(self._auth, context.session_token)
        _require_query_keys(context.query, set())
        payload, grant = self._redeem(
            context, "projects.delete-preview", expected_resource="project", optional_extra={"deleteWorktrees"},
        )
        delete_worktrees = _required_bool(payload, "deleteWorktrees") if "deleteWorktrees" in payload else False
        snapshot = await self._management.preview_project_delete(
            alias=grant.target.target_id,
            delete_worktrees=delete_worktrees,
            expected_revision=_expected_value(
                _grant_preconditions(grant).project_revision, "Project revision",
            ),
            deadline=asyncio.get_running_loop().time() + _QUERY_DEADLINE_SECONDS,
        )
        project = snapshot.project
        lazy_count = sum(item.binding.native_thread_id is None for item in snapshot.bindings)
        result = {
            "requestId": context.request.request_id,
            "project": {"alias": project.alias, "cwd": project.cwd, "revision": project.revision},
            "sessionCount": len(snapshot.bindings),
            "lazySessionCount": lazy_count,
            "materializedSessionCount": len(snapshot.bindings) - lazy_count,
            "sideCount": len(snapshot.sides),
            "scheduledPlanCount": len(snapshot.scheduled_plans),
            "scheduledRunCount": len(snapshot.scheduled_runs),
            "worktreeCount": len(snapshot.worktrees),
            "worktrees": [{"id": item.id, "root": item.root, "cwd": item.cwd} for item in snapshot.worktrees],
            "deleteWorktrees": delete_worktrees,
            "actions": {
                "previewDelete": grants.add(
                    "projects.delete-preview", AdminActionTarget("project", project.alias),
                    _empty_preconditions(project_revision=ExpectedValue.expect(project.revision)),
                ),
                "delete": grants.add(
                    "projects.delete", AdminActionTarget("project", project.alias),
                    _empty_preconditions(
                        project_revision=ExpectedValue.expect(project.revision),
                        inventory_fingerprint=ExpectedValue.expect(snapshot.fingerprint),
                        cascade_delete=ExpectedValue.expect(delete_worktrees),
                    ),
                ),
            },
        }
        grants.issue()
        return _json_response(200, result)

    async def _project_delete(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        _, grant = self._redeem(context, "projects.delete", expected_resource="project")
        preconditions = _grant_preconditions(grant)
        result = await self._mutation(
            context, "projects.delete", grant.target.target_id,
            self._management.delete_project(
                alias=grant.target.target_id,
                expected_revision=_expected_value(preconditions.project_revision, "Project revision"),
                expected_inventory_fingerprint=_expected_value(
                    preconditions.inventory_fingerprint, "Project inventory",
                ),
                delete_worktrees=_expected_value(preconditions.cascade_delete, "Project cascade choice"),
            ),
        )
        messages = {
            "outcome_unknown": "有会话的删除结果未确认，请先对账；本次操作不会自动重试。",
            "deadline_exceeded": "删除等待已到期，正在处理的目标可能尚未确认；请先查看剩余会话状态。",
            "inventory_changed": "关联会话在执行期间发生变化，请查看剩余项后重新确认。",
            "side_close_failed": "关联 Side 的关闭未完成，请先处理该 Side。",
            "side_creation_in_progress": "关联 Side 正在创建飞书话题，请等待创建完成后刷新并重新确认。",
            "schedule_creation_in_progress": "关联定时任务仍在创建话题或执行交接结果未决，请查看剩余记录后重新确认。",
            "fork_creation_in_progress": "关联分支仍在创建话题，请等待创建完成后刷新并重新确认。",
            "delete_failed": "删除未全部完成，请查看剩余会话状态后重新确认。",
            "worktree_delete_failed": "受管 worktree 尚未安全删除，请处理剩余项后重新确认。",
            "worktree_creation_in_progress": "受管 worktree 正在创建，请等待交接完成后重新确认。",
        }
        if result.deleted:
            message = f"已删除 Project {result.project_alias} 及关联 Sessions，代码目录已保留。"
        else:
            message = (
                f"Project {result.project_alias} 已保留并停用。"
                f"已清理 {result.deleted_session_count} 个 Sessions，"
                f"剩余 {len(result.remaining_sessions)} 个 Sessions、{result.remaining_side_count} 个 Side。"
                + messages.get(result.code, "部分资源尚未清理，请检查剩余项后重新确认。")
            )
        if result.deleted_plan_count:
            message += f"已删除 {result.deleted_plan_count} 个定时计划；后续会话清理失败也不会恢复计划。"
        return _json_response(200, {
            "requestId": context.request.request_id,
            "deleted": result.deleted,
            "projectAlias": result.project_alias,
            "deleteWorktrees": _expected_value(preconditions.cascade_delete, "Project cascade choice"),
            "deletedSessionCount": result.deleted_session_count,
            "remainingSessionCount": len(result.remaining_sessions),
            "remainingSessions": [
                {"bindingId": binding.id, "shortId": binding.short_id, "scopeKey": binding.scope_key}
                for binding in result.remaining_sessions
            ],
            "remainingSideCount": result.remaining_side_count,
            "deletedPlanCount": result.deleted_plan_count,
            "remainingScheduledRunCount": result.remaining_scheduled_run_count,
            "deletedWorktreeCount": result.deleted_worktree_count,
            "remainingWorktreeCount": result.remaining_worktree_count,
            "failedBindingId": result.failed_binding_id,
            "failedSideId": result.failed_side_id,
            "code": result.code,
            "message": message,
        })

    async def _session_activate(self, context: _RequestContext) -> Response:
        _payload, grant = self._redeem(
            context,
            "sessions.activate",
            expected_resource="binding",
        )
        binding = await self._mutation(
            context,
            "sessions.activate",
            grant.target.target_id,
            self._management.activate_exact_binding(
                target=_binding_target(grant)
            ),
        )
        return _json_response(
            200,
            _binding_result(context.request.request_id, binding),
        )

    async def _session_configure(self, context: _RequestContext) -> Response:
        payload = _parse_json(context.request)
        fields = payload.keys() & {"nativeModel", "sessionSettings"}
        _require_body_keys(payload, _ACTION_KEYS | (fields or {"sessionSettings"}))
        if "nativeModel" in fields:
            self._backend_policy.require(OperationId.MODEL, "api")
            if self._management.session_models is None:
                raise BackendUnsupported("原生会话模型设置")
        grant = self._redeem_parsed(context, payload, "sessions.configure", _action_target(payload),
                                    expected_resource="binding")
        target = _binding_target(grant)
        preconditions = _grant_preconditions(grant)
        revisions = (_expected_value(preconditions.settings_revision, "Binding settings revision"),
                     _expected_value(preconditions.context_revision, "Binding context revision"),
                     _expected_value(preconditions.feedback_revision, "Binding feedback revision"))
        settings = SessionSettings.from_dict(payload["sessionSettings"]) if "sessionSettings" in fields else None
        if "nativeModel" in fields:
            native = payload["nativeModel"]
            if not isinstance(native, dict) or set(native) != {"stamp", "values"}:
                raise SessionSettingsError("原生会话模型配置请求无效。")
            thread = _expected_optional(preconditions.native_thread_id, "native session")
            if not thread:
                raise SessionSettingsError("目标会话尚未物化。")
            if settings is not None:
                self._management.session_form.validate(settings.turn_settings is not None, settings.task_feedback, settings.message_context_mode)
            result = await self._mutation(context, "sessions.configure", target.binding_id,
                self._save_native_configuration(context, target, revisions, thread, _required_text(native, "stamp", maximum=64),
                                                model_values(native["values"]), settings))
            return _json_response(200, {"requestId": context.request.request_id, **result})
        assert settings is not None
        binding = await self._mutation(context, "sessions.configure", target.binding_id,
                                       self._save_session_settings(target, revisions, settings))
        return _json_response(200, _binding_result(context.request.request_id, binding))

    async def _save_session_settings(self, target: ExactBindingTarget, revisions: tuple[int, int, int],
                                     settings: SessionSettings) -> ThreadBinding:
        return await self._management.configure_exact_binding(
            target=target, expected_settings_revision=revisions[0], expected_context_revision=revisions[1],
            expected_feedback_revision=revisions[2], settings=settings.turn_settings,
            task_feedback=settings.task_feedback, message_context_mode=settings.message_context_mode)

    async def _save_native_configuration(
        self, context: _RequestContext, target: ExactBindingTarget, revisions: tuple[int, int, int],
        thread: str, stamp: str, values: dict[str, str], settings: SessionSettings | None,
    ) -> dict[str, object]:
        try:
            receipt = await self._management.apply_session_models(target, thread_id=thread, revisions=revisions,
                                                                  stamp=stamp, values=values)
            result: dict[str, object] = {"confirmed": receipt.confirmed, "failed": receipt.failed,
                    "outcome": receipt.outcome, "recovery": receipt.recovery, "message": receipt.message}
        except Exception as error:
            if settings is None:
                raise
            outcome, message = self._configuration_error(error)
            result = {"confirmed": (), "failed": "nativeModel", "outcome": outcome, "recovery": None, "message": message}
        feedback_outcome, feedback_message = "unchanged", "没有改动。"
        if settings is not None:
            try:
                self._authenticate(context)
                await self._save_session_settings(target, revisions, settings)
                feedback_outcome, feedback_message = "confirmed", "已保存。"
            except Exception as error:
                feedback_outcome, feedback_message = self._configuration_error(error)
                result["failed"] = result["failed"] or "sessionSettings"
        result["feedback"] = {"outcome": feedback_outcome, "message": feedback_message}
        result["message"] = f"模型配置：{result['message']}\n消息与反馈：{feedback_message}"
        return result

    def _configuration_error(self, error: Exception) -> tuple[str, str]:
        mapped = error if isinstance(error, AdminWebError) else _map_error(error, self._backend_policy.display_name)
        if mapped is None or mapped.status >= 500:
            return "unknown", "结果未确认，请刷新会话核对。"
        return "rejected", mapped.message

    async def _session_generate_name(self, context: _RequestContext) -> Response:
        _payload, grant = self._redeem(
            context, OPERATIONS[OperationId.GENERATE_NAME].grant, expected_resource="binding",
        )
        generated = await self._mutation(
            context, OPERATIONS[OperationId.GENERATE_NAME].grant, grant.target.target_id,
            self._management.generate_exact_binding_name(target=_binding_target(grant)),
        )
        return _json_response(200, {
            "requestId": context.request.request_id,
            "bindingId": generated.binding.id,
            "name": generated.name,
        })

    async def _session_rename(self, context: _RequestContext) -> Response:
        payload, grant = self._redeem(
            context,
            OPERATIONS[OperationId.MANUAL_RENAME].grant,
            expected_resource="binding",
            allowed_extra={"name"},
        )
        name = _required_text(payload, "name", maximum=120)
        renamed = await self._mutation(
            context,
            OPERATIONS[OperationId.MANUAL_RENAME].grant,
            grant.target.target_id,
            self._management.rename_exact_binding(
                target=_binding_target(grant),
                name=name,
            ),
        )
        return _json_response(
            200,
            {
                "requestId": context.request.request_id,
                "bindingId": renamed.binding.id,
                "name": renamed.name,
            },
        )

    async def _session_archive(self, context: _RequestContext) -> Response:
        _payload, grant = self._redeem(
            context,
            "sessions.archive",
            expected_resource="binding",
        )
        binding = await self._mutation(
            context,
            "sessions.archive",
            grant.target.target_id,
            self._management.archive_exact_binding(
                target=_lifecycle_binding_target(grant),
            ),
        )
        return _json_response(
            200,
            _binding_result(context.request.request_id, binding),
        )

    async def _session_unarchive(self, context: _RequestContext) -> Response:
        payload = _parse_json(context.request)
        target = _action_target(payload)
        action_kind = _required_text(payload, "actionKind", maximum=128)
        if action_kind not in {"sessions.unarchive", "sessions.unarchive-current"}:
            raise AdminWebError(400, "invalid_action", "恢复动作无效。")
        _require_body_keys(
            payload,
            _ACTION_KEYS | {"actionKind"},
        )
        grant = self._redeem_parsed(
            context,
            payload,
            action_kind,
            target,
            expected_resource="binding",
        )
        operation = (
            self._management.restore_exact_binding_as_current(
                target=_binding_target(grant)
            )
            if action_kind == "sessions.unarchive-current"
            else self._management.restore_exact_binding(target=_binding_target(grant))
        )
        binding = await self._mutation(
            context,
            action_kind,
            grant.target.target_id,
            operation,
        )
        return _json_response(
            200,
            _binding_result(context.request.request_id, binding),
        )

    async def _session_delete_lazy(self, context: _RequestContext) -> Response:
        _payload, grant = self._redeem(
            context,
            "sessions.delete-lazy",
            expected_resource="binding",
        )
        binding = await self._mutation(
            context,
            "sessions.delete-lazy",
            grant.target.target_id,
            self._management.delete_exact_lazy_binding(
                target=_binding_target(grant)
            ),
        )
        return _json_response(
            200,
            _binding_result(context.request.request_id, binding),
        )

    async def _session_delete_materialized(
        self,
        context: _RequestContext,
    ) -> Response:
        _payload, grant = self._redeem(
            context,
            "sessions.delete-materialized",
            expected_resource="binding",
        )
        target = _lifecycle_binding_target(grant)
        expected_native_thread_id = _expected_value(
            _grant_preconditions(grant).native_thread_id,
            "native Thread",
        )
        binding = await self._mutation(
            context,
            "sessions.delete-materialized",
            target.binding_id,
            self._management.delete_exact_binding(
                target=target,
                expected_native_thread_id=expected_native_thread_id,
            ),
        )
        return _json_response(
            200,
            _binding_result(context.request.request_id, binding),
        )

    async def _session_stop(self, context: _RequestContext) -> Response:
        _payload, grant = self._redeem(
            context,
            "sessions.stop",
            expected_resource="binding",
        )
        stopped = await self._mutation(
            context,
            "sessions.stop",
            grant.target.target_id,
            self._management.stop_exact_binding(
                target=_binding_target(grant),
                runtime_precondition=_runtime_precondition(grant),
            ),
        )
        return _json_response(
            200,
            {
                "requestId": context.request.request_id,
                "bindingId": stopped.binding.id,
                "disposition": stopped.disposition.value,
                "message": _stop_disposition_message(stopped.disposition, self._backend_policy.declaration),
            },
        )

    async def _session_release(self, context: _RequestContext) -> Response:
        _payload, grant = self._redeem(
            context,
            "sessions.release",
            expected_resource="binding",
        )
        released = await self._mutation(
            context,
            "sessions.release",
            grant.target.target_id,
            self._management.release_exact_binding(
                target=_binding_target(grant),
                runtime_precondition=_runtime_precondition(grant),
            ),
        )
        return _json_response(
            200,
            {
                "requestId": context.request.request_id,
                "bindingId": released.binding.id,
                "disposition": released.disposition.value,
                "message": (close.result(released.disposition)
                            if (close := self._backend_policy.declaration.close_on_release) is not None
                            else _release_disposition_message(released.disposition)),
            },
        )

    async def _side_stop(self, context: _RequestContext) -> Response:
        _payload, grant = self._redeem(
            context, "side-topics.stop", expected_resource="side",
        )
        preconditions = _grant_preconditions(grant)
        disposition = await self._mutation(
            context, "side-topics.stop", grant.target.target_id,
            self._management.stop_side(
                target=CurrentSideTarget(
                    side_id=grant.target.target_id,
                    app_id=_expected_value(preconditions.side_app_id, "Side app"),
                    chat_id=_expected_value(preconditions.side_chat_id, "Side chat"),
                    topic_id=_expected_optional(preconditions.side_topic_id, "Side topic"),
                    root_message_id=_expected_optional(preconditions.side_root_message_id, "Side root message"),
                ),
                runtime_precondition=RuntimePrecondition(
                    activity_revision=_expected_value(preconditions.activity_revision, "Side revision"),
                    physical_turn_id=_expected_value(preconditions.physical_turn_id, "Side Turn"),
                ),
            ),
        )
        return _json_response(200, {
            "requestId": context.request.request_id,
            "sideId": grant.target.target_id,
            "disposition": disposition.value,
            "message": _stop_disposition_message(disposition),
        })

    async def _side_close(self, context: _RequestContext) -> Response:
        _payload, grant = self._redeem(
            context,
            "side-topics.close",
            expected_resource="side",
        )
        preconditions = _grant_preconditions(grant)
        closed = await self._mutation(
            context,
            "side-topics.close",
            grant.target.target_id,
            self._management.close_side(
                target=CurrentSideTarget(
                    side_id=grant.target.target_id,
                    app_id=_expected_value(preconditions.side_app_id, "Side app"),
                    chat_id=_expected_value(preconditions.side_chat_id, "Side chat"),
                    topic_id=_expected_optional(
                        preconditions.side_topic_id,
                        "Side topic",
                    ),
                    root_message_id=_expected_optional(
                        preconditions.side_root_message_id,
                        "Side root message",
                    ),
                )
            ),
        )
        return _json_response(
            200,
            {
                "requestId": context.request.request_id,
                "sideId": closed.record.id,
                "state": closed.record.state.value,
                "alreadyTerminal": closed.outcome is None,
                "missingRuntimeSession": closed.missing_runtime_session,
            },
        )

    def _identity_credentials(self) -> AdminCredentials:
        if self._credentials is None:
            raise AdminWebError(503, "identity_unavailable", "飞书身份服务暂不可用。")
        return self._credentials

    async def _group_access_view(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        service = self._group_access
        if service is None:
            raise AdminWebError(503, "unavailable", "群聊准入配置暂不可用。")
        view = service.view()
        chats = await self._management.group_access_chats(view["chatIds"])
        return _json_response(200, {**view, **chats,
            "saveAction": self._config_action(context, "group-access.save", "group-access", service.editable,
                _empty_preconditions(group_access_revision=ExpectedValue.expect(view["revision"]))),
        })

    async def _save_group_access(self, context: _RequestContext) -> Response:
        def prepare(payload: dict[str, Any], conditions: AdminActionPreconditions) -> Callable[[], Awaitable[None]]:
            revision = _expected_value(conditions.group_access_revision, "group access")
            service = self._group_access
            if service is None:
                raise AdminWebError(503, "unavailable", "群聊准入配置暂不可用。")
            rule = GroupAccessRule.from_mapping({"mode": payload.get("mode"), "chatIds": payload.get("chatIds")})
            return partial(self._management.update_group_access, service, rule, expected_revision=revision)

        await self._save_config(context, action="group-access.save", resource="group-access",
            fields={"mode", "chatIds"}, prepare=prepare, invalid="invalid_group_access",
            stale=("stale_group_access", "群聊准入已被修改，请刷新后再保存。"),
            unavailable="无法保存群聊准入配置，当前规则未更新。")
        return await self._group_access_view(context)

    def _session_tool_access(self, context: _RequestContext) -> Response:
        _require_query_keys(context.query, set())
        service = self._session_policy
        if service is None:
            raise AdminWebError(503, "unavailable", "跨会话工具权限暂不可用。")
        view = service.view()
        return _json_response(200, {**view,
            "saveAction": self._config_action(context, "session-tool-access.save", "session-tool-access", service.editable,
                _empty_preconditions(session_policy_revision=ExpectedValue.expect(view["revision"]))),
        })

    async def _save_session_tool_access(self, context: _RequestContext) -> Response:
        def prepare(payload: dict[str, Any], conditions: AdminActionPreconditions) -> Callable[[], Awaitable[None]]:
            revision = _expected_value(conditions.session_policy_revision, "session tool access")
            service = self._session_policy
            if service is None:
                raise AdminWebError(503, "unavailable", "跨会话工具权限暂不可用。")
            policy = SessionAccessPolicy.from_mapping({
                "discovery": payload.get("discovery"), "readSend": payload.get("readSend"),
            })
            return partial(self._management.update_session_tool_access, service, policy, expected_revision=revision)

        await self._save_config(context, action="session-tool-access.save", resource="session-tool-access",
            fields={"discovery", "readSend"}, prepare=prepare, invalid="invalid_session_tool_access",
            stale=("stale_session_tool_access", "权限已被修改，请刷新后再保存。"),
            unavailable="无法保存实例权限配置，当前权限未更新。")
        return self._session_tool_access(context)

    async def _identity_call(self, context: _RequestContext, operation: Awaitable[T]) -> T:
        try:
            result = await operation
            self._authenticate(context)
            return result
        except AuthExpired:
            self._auth.logout(context.session_token)
            raise AdminWebError(401, "auth_expired", "飞书凭证已过期，请重新登录。") from None

    def _admin_users(self, context: _RequestContext) -> Response:
        grants = _ActionGrantPlan(self._auth, context.session_token)
        _require_query_keys(context.query, set())
        with self._users.lock:
            session = self._authenticate(context)
            revision = self._users.revision
            preconditions = _empty_preconditions(admin_revision=ExpectedValue.expect(revision))
            members = self._users.list()
            rows = [{
                "openId": member.identity.open_id, "name": member.name,
                "avatarUrl": _user_avatar(member.avatar_url),
                "removeAction": grants.add(
                    "admin-users.remove",
                    AdminActionTarget("admin-user", member.identity.open_id), preconditions) if len(members) > 1 else None,
            } for member in members]
            result = {
                "revision": revision, "currentOpenId": session.identity.open_id, "users": rows,
                "addAction": grants.add(
                    "admin-users.add", AdminActionTarget("admin-users", self._users.app_id), preconditions),
                "selectorAction": grants.add(
                    "admin-users.selector-config", AdminActionTarget("admin-users", self._users.app_id), preconditions),
            }
            grants.issue()
            return _json_response(200, result)

    async def _admin_user_action(self, context: _RequestContext) -> Response:
        action = context.path.rsplit("/", 1)[-1]
        extras = ({"revision", "openId", "entityId", "type", "name", "avatarUrl"} if action == "add"
                  else {"revision", "openId"} if action == "remove" else set())
        payload, grant = self._redeem(context, f"admin-users.{action}",
            expected_resource="admin-user" if action == "remove" else "admin-users", allowed_extra=extras)
        revision = _expected_value(_grant_preconditions(grant).admin_revision, "administrator list")
        session = self._authenticate(context)
        if action == "selector-config":
            if grant.target.target_id != self._users.app_id:
                raise StaleActionGrant()
            result = await self._identity_call(context, self._identity_credentials().selector_config(
                session.identity, session.add_revision, f"http://{context.authority}/",
            ))
            return _json_response(200, result)
        if _required_int(payload, "revision", minimum=1) != revision:
            raise StaleActionGrant()
        open_id = _required_text(payload, "openId", maximum=256)
        identity = AdminIdentity(self._users.app_id, open_id)
        if action == "add":
            if grant.target.target_id != self._users.app_id or payload["type"] != "user" or payload["entityId"] not in (None, open_id):
                raise AdminWebError(400, "invalid_selection", "选人结果无效，请重新选择。")
            name = payload["name"]
            if not isinstance(name, str) or len(name) > 1024 or any(ord(c) < 32 for c in name):
                raise AdminWebError(400, "invalid_selection", "选人姓名无效。")
            raw_avatar = payload["avatarUrl"]
            if raw_avatar is not None and (not isinstance(raw_avatar, str) or len(raw_avatar) > 4096):
                raise AdminWebError(400, "invalid_selection", "选人头像无效。")
            async def apply_add():
                with self._users.lock:
                    self._authenticate(context)
                    self._users.add(identity, actor=session.identity, expected_revision=revision,
                                    name=name, avatar_url=_user_avatar(raw_avatar))
            await self._mutation(context, "admin-users.add", open_id, apply_add())
            return _json_response(200, {"revision": self._users.revision})
        if grant.target.target_id != open_id:
            raise StaleActionGrant()
        async def apply_remove():
            with self._users.lock:
                self._authenticate(context)
                self._users.remove(identity, actor=session.identity, expected_revision=revision)
        await self._mutation(context, "admin-users.remove", open_id, apply_remove())
        result = _json_response(200, {"revision": self._users.revision, "loggedOut": identity == session.identity})
        if identity == session.identity:
            return Response(result.status, result.headers + ((b"Set-Cookie", _expired_cookie(self._session_cookie)),), result.body)
        return result

    def _grant(
        self,
        context: _RequestContext,
        action_kind: str,
        target: AdminActionTarget,
        preconditions: AdminActionPreconditions,
    ) -> dict[str, object]:
        grants = _ActionGrantPlan(self._auth, context.session_token)
        result = grants.add(action_kind, target, preconditions)
        grants.issue()
        return result

    def _redeem(
        self,
        context: _RequestContext,
        action_kind: str,
        *,
        expected_resource: str,
        allowed_extra: set[str] | None = None,
        optional_extra: set[str] | None = None,
    ):
        payload = _parse_json(context.request)
        _require_body_keys(payload, _ACTION_KEYS | (allowed_extra or set()) | ((optional_extra or set()) & payload.keys()))
        target = _action_target(payload)
        grant = self._redeem_parsed(
            context,
            payload,
            action_kind,
            target,
            expected_resource=expected_resource,
        )
        return payload, grant

    def _redeem_parsed(
        self,
        context: _RequestContext,
        payload: Mapping[str, object],
        action_kind: str,
        target: AdminActionTarget,
        *,
        expected_resource: str,
    ):
        if target.resource != expected_resource:
            raise AdminWebError(400, "invalid_target", "操作目标类型无效。")
        try:
            return self._auth.redeem_action(
                context.session_token,
                csrf_token=payload.get("csrfToken"),
                action_token=payload.get("actionToken"),
                action_kind=action_kind,
                target=target,
            )
        except ActionCsrfRejected:
            raise AdminWebError(403, "csrf_rejected", "操作校验失败。") from None
        except MalformedActionGrant:
            raise AdminWebError(400, "invalid_action", "操作凭据无效。") from None
        except (StaleActionGrant, ConsumedActionGrant):
            raise AdminWebError(
                409,
                "stale_or_consumed",
                "操作已过期或已执行，请刷新页面后重试。",
            ) from None
        except AdminAuthError:
            raise AdminWebError(401, "not_authenticated", "请重新登录。") from None

    async def _mutation(
        self,
        context: _RequestContext,
        action_kind: str,
        target_id: str,
        operation: Awaitable[T],
    ) -> T:
        async def execute() -> T:
            started = time.monotonic()
            terminal = "success"
            error_name: str | None = None
            try:
                try:
                    self._auth.authenticate(context.session_token)
                except BaseException:
                    if inspect.iscoroutine(operation):
                        operation.close()
                    raise
                result = await operation
                if isinstance(result, ProjectDeletionResult) and not result.deleted:
                    terminal = "incomplete"
                    error_name = result.code
                elif action_kind == "sessions.configure" and isinstance(result, dict) and result.get("failed"):
                    terminal = "incomplete"
                    error_name = str(result["failed"])
                elif action_kind == "worktrees.delete" and isinstance(result, Mapping) and not result.get("deleted"):
                    terminal = "incomplete"
                    error_name = str(result.get("code", "outcome_unknown"))
                return result
            except BaseException as error:
                terminal = "cancelled" if isinstance(error, asyncio.CancelledError) else "error"
                error_name = type(error).__name__
                raise
            finally:
                event = {
                    "event": "admin_mutation",
                    "requestId": context.request.request_id,
                    "session": context.session_log_handle,
                    "action": action_kind,
                    "targetId": target_id,
                    "terminal": terminal,
                    "elapsedMs": round((time.monotonic() - started) * 1000),
                    "errorType": error_name,
                }
                logger.info(json.dumps(event, separators=(",", ":"), sort_keys=True))

        task: asyncio.Task[T] = asyncio.create_task(
            execute(),
            name=f"netizen-admin:{action_kind}",
        )
        self._mutation_tasks.add(task)
        task.add_done_callback(self._mutation_finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The exact operation remains strongly tracked and is drained by
            # the Admin runner; a disconnected HTTP response is not rollback.
            raise

    def _mutation_finished(self, task: asyncio.Task[object]) -> None:
        self._mutation_tasks.discard(task)
        if not task.cancelled():
            task.exception()


# Authenticated API routes use the path after /api/v1. Login and pages have separate admission.
API_ROUTES: dict[
    tuple[str, str], Callable[[AdminWebApplication, _RequestContext], Response | Awaitable[Response]]
] = {
    ("GET", "/admin-users"): AdminWebApplication._admin_users,
    ("GET", "/attachment-files/content"): AdminWebApplication._attachment_files,
    ("GET", "/attachment-files/delete-options"): AdminWebApplication._attachment_files,
    ("GET", "/attachment-files/directory"): AdminWebApplication._attachment_files,
    ("GET", "/attachment-files/image"): AdminWebApplication._attachment_files,
    ("GET", "/attachment-files/root"): AdminWebApplication._attachment_files,
    ("GET", "/chat-labels"): AdminWebApplication._chat_labels,
    ("GET", "/chats"): AdminWebApplication._chats,
    ("GET", "/chats/validate"): AdminWebApplication._validate_chat,
    ("GET", "/defaults"): AdminWebApplication._defaults,
    ("GET", "/group-access"): AdminWebApplication._group_access_view,
    ("GET", "/identity"): AdminWebApplication._identity_profile,
    ("GET", "/instance-diagnostics"): AdminWebApplication._instance_diagnostics,
    ("GET", "/path-files/content"): AdminWebApplication._path_files,
    ("GET", "/path-files/directory"): AdminWebApplication._path_files,
    ("GET", "/path-files/image"): AdminWebApplication._path_files,
    ("GET", "/path-files/root"): AdminWebApplication._path_files,
    ("GET", "/progress-card/settings"): AdminWebApplication._progress_card_settings,
    ("GET", "/project-files/changes"): AdminWebApplication._project_files,
    ("GET", "/project-files/content"): AdminWebApplication._project_files,
    ("GET", "/project-files/diff"): AdminWebApplication._project_files,
    ("GET", "/project-files/directory"): AdminWebApplication._project_files,
    ("GET", "/project-files/image"): AdminWebApplication._project_files,
    ("GET", "/project-files/root"): AdminWebApplication._project_files,
    ("GET", "/projects"): AdminWebApplication._projects,
    ("GET", "/projects/options"): AdminWebApplication._project_options,
    ("GET", "/question-notifications/settings"): AdminWebApplication._question_notification_settings,
    ("GET", "/runtime-snapshots"): AdminWebApplication._runtime_snapshots,
    ("GET", "/schedules"): AdminWebApplication._schedules,
    ("GET", "/session-tool-access"): AdminWebApplication._session_tool_access,
    ("GET", "/sessions"): AdminWebApplication._sessions,
    ("GET", "/sessions/conversation"): AdminWebApplication._session_conversation,
    ("GET", "/sessions/options"): AdminWebApplication._session_options,
    ("GET", "/side-topics"): AdminWebApplication._side_topics,
    ("GET", "/updates"): AdminWebApplication._updates,
    ("GET", "/work-items"): AdminWebApplication._work_item_list,
    ("GET", "/work-items/detail"): AdminWebApplication._work_item_detail,
    ("GET", "/work-items/labels"): AdminWebApplication._work_item_labels,
    ("GET", "/work-items/settings"): AdminWebApplication._work_item_settings,
    ("GET", "/worktrees"): AdminWebApplication._worktrees,
    ("GET", "/worktrees/create-options"): AdminWebApplication._worktree_creation_options,
    ("GET", "/worktrees/settings"): AdminWebApplication._worktree_settings,
    ("POST", "/admin-users/add"): AdminWebApplication._admin_user_action,
    ("POST", "/admin-users/remove"): AdminWebApplication._admin_user_action,
    ("POST", "/admin-users/selector-config"): AdminWebApplication._admin_user_action,
    ("POST", "/attachment-files/delete"): AdminWebApplication._attachment_delete,
    ("POST", "/defaults/delete"): AdminWebApplication._default_delete,
    ("POST", "/defaults/reorder"): AdminWebApplication._default_reorder,
    ("POST", "/defaults/save"): AdminWebApplication._default_save,
    ("POST", "/group-access/save"): AdminWebApplication._save_group_access,
    ("POST", "/progress-card/settings"): AdminWebApplication._progress_card_save_settings,
    ("POST", "/projects/create-directory"): AdminWebApplication._project_create_directory,
    ("POST", "/projects/delete"): AdminWebApplication._project_delete,
    ("POST", "/projects/delete-preview"): AdminWebApplication._project_delete_preview,
    ("POST", "/projects/register"): AdminWebApplication._project_register,
    ("POST", "/projects/set-enabled"): AdminWebApplication._project_set_enabled,
    ("POST", "/question-notifications/settings"): AdminWebApplication._question_notification_save_settings,
    ("POST", "/schedules/create"): AdminWebApplication._schedule_create,
    ("POST", "/schedules/delete"): AdminWebApplication._schedule_delete,
    ("POST", "/schedules/run-now"): AdminWebApplication._schedule_run_now,
    ("POST", "/schedules/update"): AdminWebApplication._schedule_update,
    ("POST", "/session-tool-access/save"): AdminWebApplication._save_session_tool_access,
    ("POST", "/sessions/activate"): AdminWebApplication._session_activate,
    ("POST", "/sessions/archive"): AdminWebApplication._session_archive,
    ("POST", "/sessions/configure"): AdminWebApplication._session_configure,
    ("POST", "/sessions/delete-lazy"): AdminWebApplication._session_delete_lazy,
    ("POST", "/sessions/delete-materialized"): AdminWebApplication._session_delete_materialized,
    ("POST", "/sessions/generate-name"): AdminWebApplication._session_generate_name,
    ("POST", "/sessions/release"): AdminWebApplication._session_release,
    ("POST", "/sessions/rename"): AdminWebApplication._session_rename,
    ("POST", "/sessions/stop"): AdminWebApplication._session_stop,
    ("POST", "/sessions/unarchive"): AdminWebApplication._session_unarchive,
    ("POST", "/side-topics/close"): AdminWebApplication._side_close,
    ("POST", "/side-topics/stop"): AdminWebApplication._side_stop,
    ("POST", "/updates/check"): AdminWebApplication._updates_check,
    ("POST", "/updates/install"): AdminWebApplication._updates_install,
    ("POST", "/updates/restart"): AdminWebApplication._updates_restart,
    ("POST", "/work-items/settings"): AdminWebApplication._work_item_save_settings,
    ("POST", "/worktrees/create"): AdminWebApplication._worktree_create,
    ("POST", "/worktrees/delete"): AdminWebApplication._worktree_delete,
    ("POST", "/worktrees/delete-preview"): AdminWebApplication._worktree_delete_preview,
    ("POST", "/worktrees/settings"): AdminWebApplication._worktree_save_settings,
}


class AdminWebRunner:
    """Bind, admit, and drain the Admin application on one event loop."""

    def __init__(
        self,
        *,
        host: str,
        port: int | None,
        users: AdminUsers,
        feishu_client: FeishuClient | None = None,
        management: InstanceManagementService | None = None,
        auth: AdminAuth | None = None,
        instance_root: Path | None = None,
        config_path: Path | None = None,
        config_snapshot: ConfigFileSnapshot | None = None,
        access_host: str | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._instance_root = instance_root
        self._config_path = config_path
        self._config_snapshot = config_snapshot
        self._access_host = validate_access_host(access_host) if access_host is not None else None
        self._urls: tuple[str, ...] = ()
        self._loopback_only = False
        self._bound = False
        self._auth = auth or AdminAuth(users)
        if self._auth.users is not users:
            raise ValueError("Admin authentication must use the same administrator store")
        if feishu_client is None:
            from ..lark_app import load_lark_app
            app = load_lark_app(users.path.parent.parent / "lark-app" / "config.json")
            feishu_client = FeishuClient(app.app_id, app.app_secret)
        self._feishu_client = feishu_client
        self._credentials = AdminCredentials(users.path.parent.parent, users, feishu_client)
        self._login = AdminLogin(self._auth, users, self._credentials, feishu_client)
        self._application: AdminWebApplication | None = None
        self._authorities: tuple[str, ...] | None = None
        if management is not None:
            self.attach_management(management)
        self._transport = AdminHttpTransport(host, port if port is not None else 8787, self._handle)

    @property
    def application(self) -> AdminWebApplication:
        application = self._application
        if application is None:
            raise RuntimeError("Admin management application is not attached")
        return application

    @property
    def transport(self) -> AdminHttpTransport:
        return self._transport

    @property
    def addresses(self):
        return self._transport.addresses

    @property
    def instance_root(self) -> Path | None:
        return self._instance_root

    @property
    def config_snapshot(self) -> ConfigFileSnapshot | None:
        """The exact startup snapshot including an automatically allocated port."""
        return self._config_snapshot

    @property
    def urls(self) -> tuple[str, ...]:
        """Bound runtime addresses, never guesses from pending disk settings."""
        return self._urls

    @property
    def loopback_only(self) -> bool:
        return self._loopback_only

    async def bind(self) -> None:
        if self._bound:
            raise RuntimeError("Admin Web runner can only bind once")
        self._bound = True
        try:
            if self._port is None:
                snapshot = self._config_snapshot
                if self._config_path is None or snapshot is None or snapshot.path != self._config_path:
                    raise ValueError("automatic Admin port allocation requires the startup configuration snapshot")
                for port in _AUTO_PORTS:
                    self._transport = AdminHttpTransport(self._host, port, self._handle)
                    try:
                        await self._transport.bind()
                    except OSError as error:
                        if error.errno != errno.EADDRINUSE:
                            raise
                    else:
                        self._config_snapshot = persist_admin_port(snapshot, port)
                        self._port = port
                        break
                else:
                    raise OSError(
                        errno.EADDRINUSE,
                        f"Admin ports 8787–8886 are occupied; configure adminWeb.port in {self._config_path}",
                    )
            else:
                try:
                    await self._transport.bind()
                except OSError as error:
                    if error.errno == errno.EADDRINUSE and self._config_path is not None:
                        raise OSError(
                            errno.EADDRINUSE,
                            f"Admin port {self._port} is occupied; configure adminWeb.port in {self._config_path}",
                        ) from error
                    raise
            assert self._port is not None
            self._authorities = await asyncio.to_thread(
                accepted_authorities,
                self._host,
                self._port,
                self._transport.addresses,
            )
            if self._access_host is not None:
                self._authorities = tuple(sorted({
                    *self._authorities,
                    *(_format_authority(self._access_host, port) for port in _bound_ports(self.addresses)),
                }))
            self._loopback_only = _loopback_addresses(self.addresses)
            self._urls = admin_access_urls(
                self._host, self.addresses, self._authorities, self._access_host,
            )
            if self._application is not None:
                self._application.configure_authorities(self._authorities)
        except BaseException:
            try:
                # Failure before bind has no loop-owned transport to close.
                if self._transport.state is not AdminHttpState.NEW:
                    await self._transport.close()
            finally:
                self._urls = ()
                self._auth.close()
            raise

    def attach_management(self, management: InstanceManagementService, *,
                          session_policy: SessionPolicyService | None = None,
                          group_access: GroupAccessService | None = None) -> None:
        """Attach the sole application service after the closed listener binds."""

        if self._application is not None:
            raise RuntimeError("Admin management application is already attached")
        application = AdminWebApplication(
            auth=self._auth, management=management, instance_root=self._instance_root,
            credentials=self._credentials, login=self._login,
            session_policy=session_policy, group_access=group_access,
        )
        if self._authorities is not None:
            application.configure_authorities(self._authorities)
        self._application = application

    async def _handle(self, request: Request) -> Response:
        application = self._application
        if application is None:
            return _secure(
                _json_error(
                    request.request_id,
                    503,
                    "not_ready",
                    "服务尚未就绪。",
                )
            )
        return await application.handle(request)

    def open_admission(self) -> None:
        self.application.open_admission()
        self._transport.open_admission()

    def close_admission(self) -> None:
        self._transport.close_admission()
        if self._application is not None:
            self._application.close_admission()

    async def close_listener(self) -> None:
        self.close_admission()
        await self._transport.close()
        self._urls = ()

    async def drain(self, deadline: float) -> None:
        try:
            await self._transport.drain(deadline)
            self._urls = ()
            if self._application is not None:
                await self._application.drain(deadline)
        finally:
            await self._feishu_client.aclose()

    def close_auth(self) -> None:
        if self._application is not None:
            self._application.close_auth()
        else:
            self._login.close()
            self._credentials.close()
            self._auth.close()


def accepted_authorities(
    bind_host: str,
    configured_port: int,
    addresses: Sequence[object],
) -> tuple[str, ...]:
    """Build the exact Host allowlist from loopback, interface and bound addresses.

    Machine host names are not discovered; name access is the explicit
    ``adminWeb.accessHost`` setting.
    """

    ports: set[int] = set()
    hosts: set[str] = {"localhost", "127.0.0.1", "::1"}
    for address in addresses:
        if isinstance(address, tuple) and len(address) >= 2:
            if isinstance(address[0], str):
                hosts.add(address[0].split("%", 1)[0])
            if isinstance(address[1], int):
                ports.add(address[1])
    if not ports:
        ports.add(configured_port)
    if bind_host not in {"0.0.0.0", "::", ""}:
        hosts.add(bind_host.split("%", 1)[0])
    try:
        interfaces = psutil.net_if_addrs()
    except OSError as error:
        logger.warning("Admin network interface discovery failed: %s", type(error).__name__)
        interfaces = {}
    for addresses_on_interface in interfaces.values():
        for address in addresses_on_interface:
            if address.family in {socket.AF_INET, socket.AF_INET6}:
                hosts.add(address.address.split("%", 1)[0])
    authorities = {
        _format_authority(host, port)
        for host in hosts
        for port in ports
        if host
    }
    return tuple(sorted(authorities))


def _format_authority(host: str, port: int) -> str:
    normalized = host.rstrip(".").lower()
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        rendered = normalized
    else:
        rendered = f"[{address.compressed}]" if address.version == 6 else address.compressed
    return f"{rendered}:{port}"


def _bound_ports(addresses: Sequence[object]) -> tuple[int, ...]:
    return tuple(sorted({
        address[1] for address in addresses
        if isinstance(address, tuple) and len(address) >= 2 and isinstance(address[1], int)
    }))


def _loopback_addresses(addresses: Sequence[object]) -> bool:
    hosts = [address[0] for address in addresses if isinstance(address, tuple) and address]
    return bool(hosts) and all(ipaddress.ip_address(host).is_loopback for host in hosts)


def admin_access_urls(
    bind_host: str,
    addresses: Sequence[object],
    authorities: Sequence[str],
    access_host: str | None = None,
) -> tuple[str, ...]:
    """A bounded set of URLs using the actual bound port and accepted Hosts."""

    ports = _bound_ports(addresses)
    if not ports:
        return ()
    if access_host is not None:
        selected = [_format_authority(access_host, port) for port in ports]
    elif _loopback_addresses(addresses):
        selected = [
            _format_authority(str(address[0]), int(address[1]))
            for address in addresses if isinstance(address, tuple)
        ]
    elif bind_host not in {"0.0.0.0", "::", ""}:
        selected = [_format_authority(bind_host, port) for port in ports]
    else:
        family_ports = {
            (ipaddress.ip_address(str(address[0])).version, int(address[1]))
            for address in addresses if isinstance(address, tuple) and len(address) >= 2
        }
        selected = []
        for authority in authorities:
            parsed = urlsplit(f"http://{authority}")
            hostname = parsed.hostname
            if not hostname or hostname == "localhost":
                continue
            if parsed.port not in ports:
                continue
            try:
                address = ipaddress.ip_address(hostname)
            except ValueError:
                # A discovered name may resolve only to an unbound address
                # family. Advertise the discovered IPs; accessHost remains
                # the explicit choice for a hostname.
                continue
            if (
                (address.version, parsed.port) not in family_ports
                or address.is_unspecified or address.is_loopback or address.is_link_local
            ):
                continue
            selected.append(authority)
        if not selected:
            selected = [
                _format_authority("127.0.0.1" if family == 4 else "::1", port)
                for family, port in sorted(family_ports)
            ]
    allowed = set(authorities)
    return tuple(f"http://{authority}/" for authority in dict.fromkeys(selected) if authority in allowed)[:4]


def _load_assets() -> dict[str, bytes]:
    root = importlib.resources.files("netizen_cli.admin").joinpath("static")
    assets: dict[str, bytes] = {}
    for name in ("index.html", "admin.css", "admin.js", "admin-ui.js", "config-editor.js", "chat-picker.js", "chat-picker.css", "login.html", "login.js", "identity.js", "session-access.js", "group-access.js", "worktrees.js", "progress-card.js", "question-notifications.js", "netizen.svg", *_CONTENT_VIEWER_ASSETS):
        assets[name] = root.joinpath(name).read_bytes()
    return assets


def _available_chat_json(chat: AvailableChat) -> dict[str, Any]:
    return {
        "chatId": chat.chat_id, "name": chat.name,
        "chatMode": chat.chat_mode, "external": chat.external,
        "avatarUrl": avatar_url(chat.avatar_url),
    }


def _root_label(root: Path | None) -> str:
    return str(root) if root is not None else "非受管开发实例"


def _user_avatar(value: str | None) -> str | None:
    if not value or len(value) > 4096:
        return None
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or any(ord(c) < 33 for c in value)):
            return None
        return value if host.endswith((".feishucdn.com", ".feishu.cn")) else avatar_url(value)
    except ValueError:
        return None


def _admin_page_target(value: str | None) -> str:
    """Keep browser return navigation on exact Admin pages, never arbitrary URLs."""
    # Browsers treat ///projects as a network-path reference, while urlsplit
    # normalizes it to the allowed /projects path with an empty authority.
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/projects"
    if "#" in value or any(ord(char) < 33 or ord(char) > 126 or char == "\\" for char in value):
        return "/projects"
    # Reject encoded control characters/backslashes as well.  Query spaces and
    # UTF-8 text are fine when URL-encoded; the route itself stays an exact match.
    if any(ord(char) < 32 or ord(char) == 127 or char == "\\" for char in unquote(value)):
        return "/projects"
    try:
        parsed = urlsplit(value)
    except ValueError:
        return "/projects"
    if parsed.scheme or parsed.netloc or parsed.fragment or parsed.path not in _ADMIN_PAGE_PATHS:
        return "/projects"
    return value


def _login_html(
    nonce: str | None,
    instance_root: Path | None = None,
    return_target: str = "/projects",
) -> bytes:
    page = importlib.resources.files("netizen_cli.admin").joinpath("static/login.html").read_bytes()
    return page.replace(b"__NETIZEN_LOGIN_NONCE__", html.escape(nonce or "", quote=True).encode()).replace(
        b"__NETIZEN_INSTANCE_ROOT__", html.escape(_root_label(instance_root)).encode(),
    ).replace(
        b"__NETIZEN_LOGIN_NEXT__", html.escape(return_target, quote=True).encode(),
    )


def _secure(response: Response) -> Response:
    existing = {name.lower() for name, _value in response.headers}
    headers = list(response.headers)
    headers.extend(
        (name, value)
        for name, value in _SECURITY_HEADERS
        if name.lower() not in existing
    )
    return Response(response.status, tuple(headers), response.body)


def _json_response(status: int, payload: object, *, ensure_ascii: bool = False) -> Response:
    if ensure_ascii:
        # Keep image-bearing chunks ASCII even when the answer contains emoji.
        # Iteration also avoids one C encoder call holding the GIL across all
        # images; encode each chunk before joining the final response bytes.
        chunks = json.JSONEncoder(
            ensure_ascii=True, separators=(",", ":"), sort_keys=True,
        ).iterencode(payload)
        body = b"".join(chunk.encode("ascii") for chunk in chunks)
    else:
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
        ).encode("utf-8")
    return Response(
        status,
        ((b"Content-Type", b"application/json; charset=utf-8"),),
        body,
    )


def _json_error(
    request_id: str,
    status: int,
    code: str,
    message: str,
) -> Response:
    return _json_response(
        status,
        {"requestId": request_id, "code": code, "message": message},
    )


def _single_header(request: Request, name: bytes) -> bytes:
    values = request.header_values(name)
    if len(values) != 1 or not values[0]:
        raise AdminWebError(400, "invalid_headers", "请求头无效。")
    return values[0]


def _optional_single_header(request: Request, name: bytes) -> bytes | None:
    values = request.header_values(name)
    if not values:
        return None
    if len(values) != 1:
        raise AdminWebError(400, "invalid_headers", "请求头无效。")
    return values[0]


def _cookies(request: Request) -> dict[str, str]:
    raw = _optional_single_header(request, b"cookie")
    if raw is None:
        return {}
    try:
        text = raw.decode("ascii")
        parsed = SimpleCookie()
        parsed.load(text)
    except (UnicodeDecodeError, ValueError):
        raise AdminWebError(400, "invalid_cookie", "Cookie 无效。") from None
    return {name: morsel.value for name, morsel in parsed.items()}


def _cookie(name: str, value: str) -> bytes:
    return (
        f"{name}={value}; Path=/; HttpOnly; SameSite=Strict"
    ).encode("ascii")


def _expired_cookie(name: str) -> bytes:
    return (
        f"{name}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
    ).encode("ascii")


def _content_type(request: Request) -> str:
    raw = _single_header(request, b"content-type")
    try:
        return raw.decode("ascii").split(";", 1)[0].strip().lower()
    except UnicodeDecodeError:
        raise AdminWebError(415, "invalid_content_type", "请求格式不支持。") from None


def _parse_json(request: Request) -> dict[str, object]:
    if _content_type(request) != _JSON_TYPE:
        raise AdminWebError(415, "invalid_content_type", "请求必须使用 JSON。")
    try:
        text = request.body.decode("utf-8")

        def pairs(values: list[tuple[str, object]]) -> dict[str, object]:
            if len(values) > _MAX_JSON_FIELDS:
                raise ValueError("too many JSON fields")
            result: dict[str, object] = {}
            for key, value in values:
                if key in result:
                    raise ValueError("duplicate JSON field")
                result[key] = value
            return result

        value = json.loads(text, object_pairs_hook=pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise AdminWebError(400, "invalid_json", "请求 JSON 无效。") from None
    if not isinstance(value, dict):
        raise AdminWebError(400, "invalid_json", "请求 JSON 必须是对象。")
    return value


def _batches(values: Sequence[str], size: int) -> tuple[tuple[str, ...], ...]:
    if size < 1:
        raise ValueError("batch size must be positive")
    return tuple(
        tuple(values[index : index + size])
        for index in range(0, len(values), size)
    )


def _required_text(
    payload: Mapping[str, object],
    name: str,
    *,
    maximum: int,
) -> str:
    value = payload.get(name)
    if (
        not isinstance(value, str)
        or not value
        or value.strip() != value
        or len(value.encode("utf-8")) > maximum
        or any(ord(character) < 0x20 for character in value)
    ):
        raise AdminWebError(400, "invalid_input", f"字段 {name} 无效。")
    return value


def _optional_text_body(
    payload: Mapping[str, object],
    name: str,
    *,
    maximum: int,
) -> str | None:
    value = payload.get(name)
    if value is None:
        return None
    return _required_text(payload, name, maximum=maximum)


def _required_bool(payload: Mapping[str, object], name: str) -> bool:
    value = payload.get(name)
    if not isinstance(value, bool):
        raise AdminWebError(400, "invalid_input", f"字段 {name} 必须是布尔值。")
    return value


def _required_int(
    payload: Mapping[str, object],
    name: str,
    *,
    minimum: int,
) -> int:
    value = payload.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise AdminWebError(400, "invalid_input", f"字段 {name} 必须是整数。")
    return value


def _require_body_keys(payload: Mapping[str, object], allowed: set[str]) -> None:
    if payload.keys() != allowed:
        missing = allowed - payload.keys()
        unknown = payload.keys() - allowed
        if missing or unknown:
            raise AdminWebError(400, "invalid_input", "请求字段不完整或包含未知字段。")


_ACTION_KEYS = {"csrfToken", "actionToken", "target"}


def _require_schedule_success(result: dict[str, Any]) -> None:
    if result.get("ok") is False:
        error = result["error"]
        code = error["code"]
        status = {
            "revision_conflict": 409, "request_conflict": 409,
            "run_in_progress": 409, "blocked_unknown": 409,
            "project_disabled": 409, "project_unavailable": 409, "project_changed": 409, "workspace_unavailable": 409,
            "not_found": 404, "unavailable": 503,
        }.get(code, 400)
        raise AdminWebError(status, code, error["message"])


def _action_target(payload: Mapping[str, object]) -> AdminActionTarget:
    raw = payload.get("target")
    if not isinstance(raw, dict):
        raise AdminWebError(400, "invalid_target", "操作目标无效。")
    allowed = {"resource", "targetId", "scopeKey"}
    if not set(raw).issubset(allowed) or {"resource", "targetId"} - set(raw):
        raise AdminWebError(400, "invalid_target", "操作目标无效。")
    resource = _required_text(raw, "resource", maximum=64)
    target_id = _required_text(raw, "targetId", maximum=512)
    scope_key = _optional_text_body(raw, "scopeKey", maximum=1_024)
    return AdminActionTarget(resource, target_id, scope_key)


def _action_target_json(
    target: AdminActionTarget,
) -> dict[str, object]:
    return {
        "resource": target.resource,
        "targetId": target.target_id,
        "scopeKey": target.scope_key,
    }


def _empty_preconditions(
    *,
    active_binding_id: ExpectedValue[str] | None = None,
    project_revision: ExpectedValue[int] | None = None,
    settings_revision: ExpectedValue[int] | None = None,
    context_revision: ExpectedValue[int] | None = None,
    feedback_revision: ExpectedValue[int] | None = None,
    native_thread_id: ExpectedValue[str] | None = None,
    activity_revision: ExpectedValue[int] | None = None,
    physical_turn_id: ExpectedValue[str] | None = None,
    side_app_id: ExpectedValue[str] | None = None,
    side_chat_id: ExpectedValue[str] | None = None,
    side_topic_id: ExpectedValue[str] | None = None,
    side_root_message_id: ExpectedValue[str] | None = None,
    inventory_fingerprint: ExpectedValue[str] | None = None,
    schedule_revision: ExpectedValue[int] | None = None,
    default_revision: ExpectedValue[int] | None = None,
    default_order_revision: ExpectedValue[int] | None = None,
    admin_revision: ExpectedValue[int] | None = None,
    session_policy_revision: ExpectedValue[str] | None = None,
    cascade_delete: ExpectedValue[bool] | None = None,
    worktree_settings_revision: ExpectedValue[str] | None = None,
    progress_card_settings_revision: ExpectedValue[str] | None = None,
    attachment_root_identity: ExpectedValue[str] | None = None,
    attachment_file_version: ExpectedValue[str] | None = None,
    question_notification_revision: ExpectedValue[str] | None = None,
    group_access_revision: ExpectedValue[str] | None = None,
    work_items_revision: ExpectedValue[str] | None = None,
) -> AdminActionPreconditions:
    return AdminActionPreconditions(
        active_binding_id or ExpectedValue.dont_check(),
        project_revision or ExpectedValue.dont_check(),
        settings_revision or ExpectedValue.dont_check(),
        context_revision or ExpectedValue.dont_check(),
        feedback_revision or ExpectedValue.dont_check(),
        native_thread_id or ExpectedValue.dont_check(),
        activity_revision or ExpectedValue.dont_check(),
        physical_turn_id or ExpectedValue.dont_check(),
        side_app_id or ExpectedValue.dont_check(),
        side_chat_id or ExpectedValue.dont_check(),
        side_topic_id or ExpectedValue.dont_check(),
        side_root_message_id or ExpectedValue.dont_check(),
        inventory_fingerprint or ExpectedValue.dont_check(),
        schedule_revision or ExpectedValue.dont_check(),
        default_revision or ExpectedValue.dont_check(),
        default_order_revision or ExpectedValue.dont_check(),
        admin_revision or ExpectedValue.dont_check(),
        session_policy_revision or ExpectedValue.dont_check(),
        cascade_delete or ExpectedValue.dont_check(),
        worktree_settings_revision or ExpectedValue.dont_check(),
        progress_card_settings_revision or ExpectedValue.dont_check(),
        attachment_root_identity or ExpectedValue.dont_check(),
        attachment_file_version or ExpectedValue.dont_check(),
        question_notification_revision or ExpectedValue.dont_check(),
        group_access_revision or ExpectedValue.dont_check(),
        work_items_revision or ExpectedValue.dont_check(),
    )


def _grant_preconditions(grant: object) -> AdminActionPreconditions:
    value = getattr(grant, "preconditions", None)
    if not isinstance(value, AdminActionPreconditions):
        raise RuntimeError("Admin action precondition type mismatch")
    return value


def _expected_value(expected: ExpectedValue[T], label: str) -> T:
    if expected.mode.value != "expect_value" or expected.value is None:
        raise RuntimeError(f"{label} action precondition is unavailable")
    return expected.value


def _expected_optional(expected: ExpectedValue[T], label: str) -> T | None:
    if expected.mode.value == "expect_none":
        return None
    return _expected_value(expected, label)


def _binding_target(grant: object) -> ExactBindingTarget:
    target = getattr(grant, "target", None)
    if not isinstance(target, AdminActionTarget) or target.scope_key is None:
        raise RuntimeError("Binding action target type mismatch")
    preconditions = _grant_preconditions(grant)
    expected = preconditions.active_binding_id
    if expected.mode.value == "expect_none":
        active = None
    else:
        active = _expected_value(expected, "active Binding")
    return ExactBindingTarget(
        scope_key=target.scope_key,
        binding_id=target.target_id,
        expected_active_binding_id=active,
    )


def _lifecycle_binding_target(grant: object) -> ExactBindingTarget:
    """Resolve an exact Binding without coupling lifecycle to Scope activity."""

    target = getattr(grant, "target", None)
    if not isinstance(target, AdminActionTarget) or target.scope_key is None:
        raise RuntimeError("Binding action target type mismatch")
    return ExactBindingTarget(
        scope_key=target.scope_key,
        binding_id=target.target_id,
        expected_active_binding_id=None,
    )


def _runtime_precondition(grant: object) -> RuntimePrecondition:
    preconditions = _grant_preconditions(grant)
    activity_revision = _expected_value(
        preconditions.activity_revision,
        "runtime activity revision",
    )
    physical_turn_id = _expected_optional(
        preconditions.physical_turn_id,
        "physical Turn",
    )
    return RuntimePrecondition(activity_revision, physical_turn_id)


def _validate_work_item_id(value: str) -> None:
    try:
        item_number(value)
    except ValueError:
        raise AdminWebError(400, "invalid_input", "事项编号应为 T- 加不带前导零的正整数，例如 T-12，最大为 T-9223372036854775807。") from None


_WORK_ITEM_HTTP_ERRORS = {
    "invalid_keyword": (400, "事项关键词最多可包含 200 个字符。"),
    "invalid_arguments": (400, "最多可选 10 个标签。每个标签规范化后须为 1 至 40 个字符，且不能包含控制字符或换行。"),
    "work_items_disabled": (409, "本实例已关闭事项。"),
    "item_not_found": (404, "未找到该事项。"),
    "invalid_cursor": (400, "事项分页游标无效，请刷新后从第一页查看。"),
    "unavailable": (503, "事项服务暂时不可用。"),
}


_UPDATE_HTTP_ERRORS = {
    "diagnostics_unavailable": (
        503, "diagnostics_unavailable", "无法确认当前实例状态，请检查服务管理器或稍后手动刷新。",
    ),
    "restart_unsupported": (409, "restart_unsupported", "仅绑定当前 Python 环境的受管实例支持 Admin 重启。"),
    "update_busy": (409, "update_busy", "另一个安装或维护操作正在执行，请稍后查看结果。"),
    "update_state_unavailable": (
        503, "update_state_unavailable", "维护状态无法确认，请检查实例维护记录。",
    ),
    "update_lock_unavailable": (
        503, "update_state_unavailable", "无法取得维护锁，请检查实例状态。",
    ),
    "update_installation_changed": (
        409, "update_target_changed", "当前安装已变化，请重新连接。",
    ),
    "update_already_submitted": (409, "update_busy", "维护操作已提交，请查看已有操作结果。"),
    "update_recovery_required": (
        409, "update_recovery_required", "上次维护结果未确认，请检查服务状态并使用 netizen restart 恢复。",
    ),
    "update_cleanup_unavailable": (
        503, "update_cleanup_unavailable", "暂时无法清理上次维护任务，请稍后重试。",
    ),
    "update_submission_unknown": (
        503, "update_state_unavailable", "维护操作提交结果无法确认，请刷新查看；不要重复提交。",
    ),
}


def _map_error(error: BaseException, backend_name: str = CODEX_DECLARATION.display_name) -> AdminWebError | None:
    if isinstance(error, FileBrowseError):
        status = {"invalid_path": 400, "unsafe_path": 403, "permission_denied": 403,
            "not_found": 404, "root_changed": 409, "file_changed": 409,
            "preview_too_large": 413, "unsupported_file": 415, "invalid_encoding": 415,
            "invalid_image": 415}.get(error.code, 503)
        return AdminWebError(status, error.code, str(error))
    if isinstance(error, WorkItemError):
        status, message = _WORK_ITEM_HTTP_ERRORS.get(error.code, (503, "暂时无法读取事项。"))
        return AdminWebError(status, error.code, message)
    if isinstance(error, WorktreeError):
        status = {"invalid_arguments": 400, "not_git": 400, "not_found": 404,
            "unavailable": 503, "outcome_unknown": 503, "configuration_unavailable": 503}.get(error.code, 409)
        return AdminWebError(status, error.code, str(error))
    if isinstance(error, LoginRejected):
        return AdminWebError(401, "login_rejected", "登录请求无效或尝试过于频繁，请稍后重新打开登录页。")
    if isinstance(error, (SessionRejected, AdmissionClosed)):
        return AdminWebError(401, "not_authenticated", "请重新登录。")
    if isinstance(error, StaleActionGrant):
        return AdminWebError(409, "stale_action", "操作授权已过期或名单已变化，请刷新后重试。")
    if isinstance(error, FeishuError):
        return AdminWebError(502, "feishu_error", "飞书请求未完成，请稍后重试。")
    if isinstance(error, TerminalStateUnknown):
        return AdminWebError(409, "terminal_state_unknown", str(error))
    if isinstance(error, BackendUnsupported):
        return AdminWebError(409, "backend_unsupported", str(error))
    if isinstance(error, AdminUsersError):
        if isinstance(error, AdminPermissionDenied):
            return AdminWebError(401, "not_authenticated", "请重新登录。")
        if isinstance(error, AdminRosterTooLarge):
            return AdminWebError(409, error.code, "管理员名单超过 1 MiB，无法保存此更改。")
        if isinstance(error, AdminUsersUnavailable):
            return AdminWebError(503, error.code, "管理员配置暂不可用。")
        return AdminWebError(409, error.code, "不能删除最后一位管理员。" if isinstance(error, LastAdministrator) else "管理员名单已变化，请刷新后重试。")
    if isinstance(error, ChatDirectoryError):
        status = {
            "invalid_query": 400, "invalid_cursor": 400, "invalid_chat_id": 400,
            "not_group_chat": 400, "chat_unavailable": 409, "chat_search_limit": 400,
            "chat_permission_denied": 403, "chat_query_rate_limited": 429,
        }.get(error.code, 503)
        return AdminWebError(status, error.code, str(error))
    if isinstance(error, AdminWebError):
        return error
    if isinstance(error, ThreadOccupied):
        return AdminWebError(409, "thread_occupied", str(error))
    if isinstance(error, UpdateError):
        mapped = _UPDATE_HTTP_ERRORS.get(error.code)
        return AdminWebError(*mapped) if mapped is not None else None
    if isinstance(error, SessionModelChanged):
        return AdminWebError(409, error.code, str(error))
    if isinstance(error, SessionModelUnavailable):
        return AdminWebError(503, "unavailable", str(error))
    if isinstance(error, SessionSettingsError):
        return AdminWebError(400, error.code, str(error))
    if isinstance(error, BindingQueryLimitExceeded):
        return AdminWebError(400, "query_limit", "匹配会话过多，请缩小筛选范围。")
    if isinstance(error, (ValueError, AmbiguousBinding)) and not isinstance(error, ProjectError):
        return AdminWebError(400, "invalid_input", "请求参数无效。")
    if isinstance(
        error,
        (BindingNotFound, ScopeNotFound, SideTopicNotFound, UnknownProject),
    ):
        return AdminWebError(404, "not_found", "目标不存在。")
    if isinstance(
        error,
        (
            ActivePointerChanged,
            BindingScopeMismatch,
            BindingSettingsRevisionConflict,
            BindingContextRevisionConflict,
            BindingFeedbackRevisionConflict,
            RuntimeStateChanged,
            StaleProject,
            StoredProjectConflict,
            ProjectAlreadyExists,
            ProjectDisabled,
            SideIdentityMismatch,
            SideSessionConflict,
            ThreadArchived,
            ThreadNotArchived,
            ThreadNotMaterialized,
            ThreadDeleteUnavailable,
            ThreadCompacting,
            ThreadGoalActive,
            ThreadRunningConfiguration,
            ThreadBackgroundTerminalsActive,
            NativeThreadMissing,
        ),
    ):
        return AdminWebError(409, "stale_or_conflict", "状态已变化，请刷新后重试。")
    if isinstance(error, (BindingQueryBusy, BlockingIOExecutorSaturated)):
        return AdminWebError(429, "busy", "管理服务繁忙，请稍后重试。")
    if isinstance(error, BindingQueryTimeout):
        return AdminWebError(504, "query_timeout", "查询超时，请缩小筛选范围。")
    if isinstance(error, ThreadCatalogDeadlineExceeded):
        return AdminWebError(504, "query_timeout", f"{backend_name} 会话查询超时。")
    if isinstance(error, ThreadCatalogError):
        return AdminWebError(503, "catalog_unavailable", f"{backend_name} 会话目录读取失败，请稍后刷新。")
    if isinstance(error, TimeoutError):
        return AdminWebError(504, "deadline_exceeded", "操作等待超时，请刷新对账。")
    if isinstance(
        error,
        (
            AdmissionClosed,
            AuthCapacityExceeded,
            BindingQueryClosed,
            BlockingIOExecutorClosed,
            BlockingIOResultUnknown,
            BlockingIODrainTimeout,
            BlockingIOShutdownTimeout,
            RuntimeClosed,
            ThreadLifecycleStateUnknown,
            ThreadReleaseStateUnknown,
        ),
    ):
        return AdminWebError(503, "state_unknown", "结果未确认，请刷新对账。")
    if isinstance(error, MalformedActionGrant):
        return AdminWebError(400, "invalid_action", "操作凭据无效。")
    if isinstance(error, ThreadLifecycleError):
        return AdminWebError(409, "operation_rejected", describe_error(error))
    if isinstance(
        error,
        (
            ProjectError,
            SideCloseFailed,
            SideSessionNotFound,
            ThreadReleaseError,
        ),
    ):
        return AdminWebError(409, "operation_rejected", str(error)[:500])
    return None


def _file_content_data(preview, *, path: str, image_url) -> dict:
    """One inert preview projection for both authorized file providers."""
    data = {"path": path, "kind": preview.kind, "size": preview.size,
            "modifiedAt": preview.modified_at, "version": preview.version}
    if preview.kind == "image":
        data["imageUrl"] = image_url(path) + "&" + urlencode({"version": preview.version})
    else:
        language = file_language(path)
        data.update(text=preview.text, language=language)
        if language == "markdown":
            try:
                data["markdownHtml"] = render_markdown(preview.text, path=path, image_url=image_url)
            except PreviewUnavailable as error:
                data["previewMessage"] = str(error)
    return data
