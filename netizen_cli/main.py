"""Assemble the shared Feishu Channel and the instance-selected native backend."""

from __future__ import annotations

import os

# The launcher makes this one descriptor inheritable only for its final exec.
# Restore CLOEXEC before importing SDK modules so import-time subprocesses could
# never inherit the service-lifetime lock.
_EARLY_LIFETIME_DESCRIPTOR = os.environ.get("NETIZEN_LIFETIME_LOCK_FD", "")
if _EARLY_LIFETIME_DESCRIPTOR.isdecimal():
    try:
        os.set_inheritable(int(_EARLY_LIFETIME_DESCRIPTOR), False)
    except OSError:
        # _adopt_lifetime_lock() reports the authoritative validation error.
        pass
del _EARLY_LIFETIME_DESCRIPTOR

import time

_IMPORT_STARTED_AT = time.monotonic()

import asyncio
import concurrent.futures
import contextlib
import logging
import signal
import stat
import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, replace
from functools import partial
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Literal, Protocol, assert_never

from lark_channel import (
    ChatQueueConfig,
    ChannelConfig,
    Events,
    FeishuChannel,
    InboundConfig,
    LogLevel,
    OutboundConfig,
    PolicyConfig,
    SafetyConfig,
    SecurityConfig,
    TextBatchConfig,
)
import lark_oapi as lark
from openai_codex import AsyncCodex, CodexConfig

from .admin.web import AdminWebRunner, local_admin_url
from .config_file import ConfigFileEditor
from .process_messages import ProcessMessages
from .progress_card_config import ProgressCardConfigService
from .group_access import GroupAccessService
from .question_notifications import QuestionNotificationConfigService
from .turn_file_settings import TurnFilesConfigService
from .worktrees.settings import WorktreeSettingsService
from .admin.users import AdminIdentity, AdminUsers, AdminUsersError
from .admin.feishu import FeishuClient
from .cli_setup import require_admin_binding, SetupError
from .backends import BackendPolicy, OperationId, instance_backend
from .domain import NativeCapability
from .mcp_callers import CallerDecoder
from .schedules.port import SchedulingPort
from .runtime.agy.delivery import AgyReplyChannel
from .runtime.agy.models import AgyStoredModels
from .runtime.agy.ordinary import AgyOrdinarySessions
from .runtime.agy.process import AgyLoginRequired
from .runtime.agy.history import AgyConversationRecords
from .runtime.agy.session_resources import AgySessionResources
from .bindings import BindingStore, SideTopicRecord
from .builtin_skills import prepare_builtin_skills
from .cli_data import (
    InstanceDataError,
    StartupRejected,
    acquire_lifetime_lock,
    prepare_instance,
)
from .runtime.modules import ChannelModules
from .runtime.codex.channel import attach_codex_channel, codex_channel_modules
from .channel_app import ChannelApplication
from .attachments import AttachmentStore
from .chat_avatars import CHAT_AVATAR_HOSTS
from .runtime.codex.runtime import CodexRuntime
from .runtime.codex.status import codex_read_providers
from .instance import resolve_instance_root
from .management import (
    InstanceManagementService,
    ManagementRuntimePort,
    ScopeCoordinator,
)
from .management.chat_directory import FeishuChatDirectory
from .topic_reply_anchor import FeishuTopicReplyAnchorResolver
from .runtime.codex.account_rate_limits import AppServerAccountRateLimits
from .projects import ProjectError, ProjectRegistry
from .runtime.codex.sdk_gap_adapter import (
    AppServerConnectionWatch,
    AppServerGoalControl,
    AppServerSideBoundaryControl,
    AppServerSkillCatalog,
    AppServerSkillRoots,
    AppServerThreadDeleteControl,
    AppServerThreadSubscriptionControl,
    SdkGapCapabilityUnavailable,
)
from .settings import Settings
from .mcp_transport import EmbeddedMcpRunner
from .schedules.mcp import ScheduleMcpRunner
from .schedules.outcome_mcp import OutcomeMcpRunner
from .schedules.scheduler import Scheduler
from .schedules.service import require_plan
from .work_items.mcp import WorkItemMcpRunner
from .work_items.service import WorkItemService
from .work_items.settings import WorkItemConfigService
from .sessions.mcp import SessionMcpRunner
from .sessions.policy import SessionPolicyService, session_tool_names
from .sessions.service import SessionService
from .ordinary_sessions import OrdinarySessionPort, SessionShutdownPort
from .runtime.codex.mcp import codex_caller
from .runtime.codex.ordinary import CodexOrdinarySessions
from .model_settings import StoredModelSettings
from .session_deletion import SessionDeletion
from .session_handoffs import SessionHandoffs
from .management.service import codex_session_handoffs
from .session_providers import ConversationRecords, SessionDirectory, StatusSource
from .runtime.codex.session_reads import CodexSessionReads
from .runtime.codex.thread_history import AppServerThreadHistory
from .runtime.codex.terminal_cleanup import PinnedExperimentalTerminalCleanup
from .runtime.codex.turn_plan_observer import (
    PinnedTurnActivityObserver,
    TurnActivityObservationUnavailable,
)

_IMPORT_SECONDS = time.monotonic() - _IMPORT_STARTED_AT


logger = logging.getLogger(__name__)


_CODEX_SERVICE_CONFIG_OVERRIDES = ("allow_login_shell=false",)
_CODEX_EXECUTOR_WORKERS = 256
_SHUTDOWN_BUDGET_SECONDS = 60.0
_READY_MARKER_CONTENT = b"netizen service ready\n"
_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_BACKUP_COUNT = 2
_LOG_EXTRA_VALUE_MAX_LENGTH = 160
_STANDARD_LOG_RECORD_FIELDS = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", (), None))
) | {"message", "asctime"}


def _log_startup_timing(stage: str, started_at: float) -> float:
    now = time.monotonic()
    logger.info("netizen startup: %s completed in %.3fs", stage, now - started_at)
    return now


def _configure_platform_trust() -> None:
    """Use the native macOS trust store for application-owned TLS."""

    if sys.platform != "darwin":
        return
    import truststore

    # Netizen is the application entry point, so application-wide injection is
    # intentional. It lets the Channel WebSocket honor Keychain-managed roots
    # without generating a CA bundle or inventing another environment policy.
    truststore.inject_into_ssl()


def _skip_contact_lookup(_open_ids: list[str]) -> dict[str, str]:
    # The chat roster supplies sender names without directory permissions.
    return {}


def build_channel(settings: Settings, store: BindingStore) -> FeishuChannel:
    return FeishuChannel(
        config=ChannelConfig(resolve_sender_names=True),
        name_lookup=_skip_contact_lookup,
        app_id=settings.app_id,
        app_secret=settings.app_secret,
        log_level=LogLevel.WARNING,
        policy=PolicyConfig(
            dm_policy="open",
            group_policy="open",
            require_mention=True,
            respond_to_mention_all=False,
        ),
        safety=SafetyConfig(
            text_batch=TextBatchConfig(delay_ms=0, long_delay_ms=0),
            # Scope/Thread serialization belongs to CodexRuntime. The SDK's
            # queue is keyed only by chat_id and would incorrectly serialize
            # independent Feishu topics in the same group.
            chat_queue=ChatQueueConfig(enabled=False, merge_while_busy=False),
        ),
        # ADR 0011's exact-version first-level quote adapter consumes the
        # public InboundMessage.raw relation fields. Keep that contract
        # explicit instead of relying on the SDK's current default.
        inbound=InboundConfig(include_raw=True),
        outbound=OutboundConfig(
            reply_mode="static",
            text_chunk_limit=3_500,
            # URL inputs must also pass chat_avatars.avatar_url; this SDK
            # setting alone does not reject every unlisted public host.
            ssrf_allowlist=list(CHAT_AVATAR_HOSTS),
        ),
        security=SecurityConfig(mode=settings.security_mode),
        dedup_store=store,
    )


McpRole = Literal["schedule", "session", "work-item", "outcome"]


class NativeTransport(Protocol):
    async def close(self) -> None: ...


class NativeConnectionLost(RuntimeError):
    """The shared native connection cannot recover within this service."""


@dataclass(frozen=True, slots=True)
class BackendAssembly:
    ordinary: OrdinarySessionPort
    shutdown: SessionShutdownPort
    management: ManagementRuntimePort
    policy: BackendPolicy
    modules: ChannelModules
    directory: SessionDirectory
    status_source: StatusSource
    transport: NativeTransport | None = None
    wait_closed: Callable[[], Awaitable[None]] | None = None
    stored_models: StoredModelSettings | None = None
    deletions: SessionDeletion | None = None
    handoffs: SessionHandoffs | None = None
    conversation_records: ConversationRecords | None = None
    attach: Callable[[ChannelApplication, InstanceManagementService], None] | None = None
    expired_sides: tuple[SideTopicRecord, ...] = ()
    recovery_started_at: float | None = None


BackendFactory = Callable[[SessionPolicyService, ProgressCardConfigService, dict[str, str]], Awaitable[BackendAssembly]]


_AGY_POLICY = BackendPolicy("agy")


def agy_backend(runtime: AgyOrdinarySessions, instance_root: Path) -> BackendAssembly:
    """Wire the agy session and Channel ports independently of MCP startup."""
    lifecycle = runtime.lifecycle

    def attach(application: ChannelApplication, management: InstanceManagementService) -> None:
        # Keep protocol conformance checked despite this module's arg-type override.
        channel: AgyReplyChannel = application
        runtime.attach_channel(channel)
        management.conversation_records = AgyConversationRecords(
            runtime.process, management.file_reads, runtime.active_turn,
        )

    return BackendAssembly(
        ordinary=runtime, shutdown=runtime,
        management=ManagementRuntimePort(None, ordinary=runtime, controls=runtime),
        policy=_AGY_POLICY,
        modules=ChannelModules(
            scheduling=SchedulingPort(initial=runtime, handoff=runtime.run_handoff),
            activity=runtime, compaction=runtime,
            quota=runtime.process.quota_reader(instance_root),
            probes=lambda: frozenset({
                NativeCapability.DELETE, NativeCapability.RELEASE, NativeCapability.ACCOUNT_RATE_LIMITS,
            }),
        ),
        stored_models=AgyStoredModels(runtime.process, instance_root / "model-catalog"),
        status_source=StatusSource(lifecycle.snapshot, model=runtime.model_status, context=runtime.context_usage,
                                   background_work=runtime.background_work),
        handoffs=lifecycle.handoffs, deletions=lifecycle.deletions, directory=runtime.directory, attach=attach,
    )


class ServiceCore:
    """Objects that must live on FeishuChannel's background event loop."""

    def __init__(
        self,
        *,
        settings: Settings,
        channel: FeishuChannel,
        store: BindingStore,
        projects: ProjectRegistry,
        instance_root: Path,
    ) -> None:
        self._settings = settings
        self._channel = channel
        self._store = store
        self._projects = projects
        self._instance_root = instance_root.resolve()
        self._backend: BackendAssembly | None = None
        self._transport: NativeTransport | None = None
        self._runtime: SessionShutdownPort | None = None
        self._management: InstanceManagementService | None = None
        self._feishu_read_client: Any | None = None
        self._admin: AdminWebRunner | None = None
        self._mcp: dict[McpRole, EmbeddedMcpRunner] = {}
        self._session_service: SessionService | None = None
        self._session_policy: SessionPolicyService | None = None
        self._scheduler: Scheduler | None = None
        self.application: ChannelApplication | None = None
        self._started = False
        self._closed = False
        self._start_loop: asyncio.AbstractEventLoop | None = None
        self._connection_watch: asyncio.Task[None] | None = None
        self.connection_lost: concurrent.futures.Future[None] = concurrent.futures.Future()

    async def _bind_mcp(self, role: McpRole, runner: EmbeddedMcpRunner, *, optional: bool = False) -> bool:
        if role in self._mcp:
            raise RuntimeError(f"{role} MCP server already registered")
        self._mcp[role] = runner
        try:
            await runner.bind()
        except Exception as error:
            if not optional:
                raise
            del self._mcp[role]
            label = "scheduled outcome" if role == "outcome" else role
            logger.warning("%s MCP bind failed: %s", label, type(error).__name__[:80])
            return False
        return True

    def _listeners(self, *roles: McpRole) -> Iterator[tuple[McpRole, EmbeddedMcpRunner]]:
        for role in roles:
            if (runner := self._mcp.get(role)) is not None:
                yield role, runner

    def _backend_factory(self, users: AdminUsers) -> BackendFactory:
        backend = instance_backend({"backend": self._settings.backend})
        if not users.has_admins:
            raise SetupError("Admin administrator missing; run netizen setup --root for this instance")
        match backend:
            case "agy":
                return self._assemble_agy
            case "codex":
                return self._assemble_codex
            case _:
                assert_never(backend)


    async def _bind_backend_mcp(self, policy: BackendPolicy, decode_caller: CallerDecoder) -> tuple[
        ScheduleMcpRunner, SessionMcpRunner, OutcomeMcpRunner | None, WorkItemMcpRunner | None,
    ]:
        enabled = self._settings.session_tools.enabled
        session_tools = session_tool_names(policy, enabled=enabled)
        schedule_mcp = ScheduleMcpRunner(policy, decode_caller=decode_caller, session_tools=session_tools)
        await self._bind_mcp("schedule", schedule_mcp)
        session_mcp = SessionMcpRunner(policy, decode_caller=decode_caller, enabled=enabled)
        await self._bind_mcp("session", session_mcp)
        outcome_mcp: OutcomeMcpRunner | None = OutcomeMcpRunner(policy, decode_caller=decode_caller)
        if not await self._bind_mcp("outcome", outcome_mcp, optional=True):
            outcome_mcp = None
        item_mcp: WorkItemMcpRunner | None = None
        if self._settings.work_items.enabled and policy.declares(OperationId.WORK_ITEM_TOOLS):
            item_mcp = WorkItemMcpRunner(policy, decode_caller=decode_caller, session_tools=session_tools)
            if not await self._bind_mcp("work-item", item_mcp, optional=True):
                item_mcp = None

        return schedule_mcp, session_mcp, outcome_mcp, item_mcp

    async def _assemble_agy(
        self, session_policy: SessionPolicyService, progress_card_config: ProgressCardConfigService,
        environment: dict[str, str],
    ) -> BackendAssembly:
        # Listeners remain closed until attach and open_admission complete.
        schedule, session, outcome, items = await self._bind_backend_mcp(_AGY_POLICY, lambda meta, use: runtime.caller(meta, use))
        # A listener left without tools (the session switch off on agy) is not offered to sessions.
        resources = AgySessionResources(tuple(r.endpoint for r in (schedule, session, items)
                                              if r is not None and r.endpoint.tool_names),
            outcome=(self._settings.app_id, outcome.endpoint) if outcome is not None else None)
        runtime = AgyOrdinarySessions(self._store, defaults=lambda: progress_card_config.current, resources=resources,
                                     login_cwd=self._instance_root / "model-catalog", environment=environment)
        self._runtime = runtime
        await prepare_builtin_skills(resources)
        try:
            await runtime.acquire_generation()
        except AgyLoginRequired as error:
            logger.warning("%s", error)
        backend = agy_backend(runtime, self._instance_root)

        def attach(application: ChannelApplication, management: InstanceManagementService) -> None:
            assert backend.attach is not None
            backend.attach(application, management)
            self._session_service = SessionService(bindings=self._store, app_id=self._settings.app_id,
                policy=session_policy, backend_policy=backend.policy, directory=backend.directory,
                worktrees=management.worktrees, workspace=runtime.lifecycle)
            self._attach_mcp(application, management, self._session_service, schedule, session, outcome, items)

        return replace(backend, attach=attach)

    @staticmethod
    def _attach_mcp(application: ChannelApplication, management: InstanceManagementService,
                    service: SessionService, schedule: ScheduleMcpRunner, session: SessionMcpRunner,
                    outcome: OutcomeMcpRunner | None, items: WorkItemMcpRunner | None) -> None:
        schedules = management.schedules
        assert schedules is not None

        async def manage_schedule(request: dict[str, Any], thread_id: str | None) -> dict[str, Any]:
            return await schedules.manage(request, native_thread_id=thread_id)

        schedule.attach(manage_schedule)
        session.attach(service.call)
        if items is not None:
            items.attach(management.work_item_service().call)
        if outcome is not None:
            outcome.attach(application.report_run_outcome)

    async def _assemble_codex(
        self, session_policy: SessionPolicyService, progress_card_config: ProgressCardConfigService,
        environment: dict[str, str],
    ) -> BackendAssembly:
        stage_started_at = time.monotonic()
        # Quiet Goals and the connection watch each block an SDK worker.
        # Leave room for other sessions and interrupts. Threads start on demand.
        asyncio.get_running_loop().set_default_executor(
            concurrent.futures.ThreadPoolExecutor(max_workers=_CODEX_EXECUTOR_WORKERS)
        )
        # Bind the native MCP transport before App Server initializes its
        # catalog. Calls remain closed until the shared application is ready.
        policy = BackendPolicy("codex")
        schedule_mcp, session_mcp, outcome_mcp, item_mcp = await self._bind_backend_mcp(policy, codex_caller)

        def outcome_thread_config(app_id: str) -> dict[str, object] | None:
            if outcome_mcp is not None and app_id == self._settings.app_id:
                return outcome_mcp.thread_config()
            return None
        stage_started_at = _log_startup_timing("Schedule MCP listener", stage_started_at)

        expired_sides = self._store.expire_live_side_topics()
        if expired_sides:
            logger.info(
                "expired Side Topics from a previous process",
                extra={"count": len(expired_sides)},
            )
        client = AsyncCodex(
            CodexConfig(
                config_overrides=(
                    *_CODEX_SERVICE_CONFIG_OVERRIDES,
                    *schedule_mcp.config_overrides,
                    *session_mcp.config_overrides,
                    *(item_mcp.config_overrides if item_mcp else ()),
                ),
                env={
                    **environment,
                    **schedule_mcp.app_server_env,
                    **session_mcp.app_server_env,
                    **(item_mcp.app_server_env if item_mcp else {}),
                    **(outcome_mcp.app_server_env if outcome_mcp else {}),
                },
            )
        )
        self._transport = client
        await client.__aenter__()
        # Release-local Skills must be active before catalogs, recovery or
        # any native Thread can be reached. Failure closes this startup.
        await prepare_builtin_skills(AppServerSkillRoots(client))
        recovery_started_at = _log_startup_timing("Codex connection", stage_started_at)
        terminal_cleanup = PinnedExperimentalTerminalCleanup(client)
        thread_subscription_control = AppServerThreadSubscriptionControl(
            client
        )
        skill_catalog = None
        account_rate_limits = None
        goal_control = None
        side_boundary_control = None
        thread_delete_control = None
        turn_plan_observer = None
        wait_closed = None
        try:
            wait_closed = AppServerConnectionWatch(client).wait_closed
        except SdkGapCapabilityUnavailable as error:
            logger.warning("native connection watch unavailable: %s", error)
        try:
            skill_catalog = AppServerSkillCatalog(client)
        except SdkGapCapabilityUnavailable as error:
            logger.warning("native Skills unavailable: %s", error)
        try:
            account_rate_limits = AppServerAccountRateLimits(client)
        except SdkGapCapabilityUnavailable as error:
            logger.warning("native account rate limits unavailable: %s", error)
        try:
            goal_control = AppServerGoalControl(client)
        except SdkGapCapabilityUnavailable as error:
            logger.warning("native Goal unavailable: %s", error)
        try:
            side_boundary_control = AppServerSideBoundaryControl(
                client, can_report_to_parent="send_message_to_thread" in session_mcp.endpoint.tool_names,
            )
        except SdkGapCapabilityUnavailable as error:
            logger.warning("native Side unavailable: %s", error)
        try:
            thread_delete_control = AppServerThreadDeleteControl(client)
        except SdkGapCapabilityUnavailable as error:
            logger.warning("native Thread Delete unavailable: %s", error)
        try:
            turn_plan_observer = PinnedTurnActivityObserver(client)
        except TurnActivityObservationUnavailable as error:
            logger.warning("native Turn activity observation unavailable: %s", error)
        runtime = CodexRuntime(
            codex=client,
            outcome_thread_config=outcome_thread_config if outcome_mcp else None,
            bindings=self._store,
            terminal_cleanup=terminal_cleanup,
            skill_catalog=skill_catalog,
            account_rate_limits=account_rate_limits,
            goal_control=goal_control,
            side_boundary_control=side_boundary_control,
            thread_subscription_control=thread_subscription_control,
            background_terminal_inspector=terminal_cleanup,
            thread_delete_control=thread_delete_control,
            turn_plan_observer=turn_plan_observer,
            progress_card_defaults=lambda: progress_card_config.current,
        )
        self._runtime = runtime
        ordinary = CodexOrdinarySessions(runtime)
        management_port = ManagementRuntimePort(runtime, ordinary=ordinary)
        reads = codex_read_providers(runtime, policy)

        def attach(application: ChannelApplication, management: InstanceManagementService) -> None:
            attach_codex_channel(runtime, application)
            self._session_service = SessionService(
                bindings=self._store,
                sides=runtime,
                app_id=self._settings.app_id,
                policy=session_policy, backend_policy=policy,
                create_thread=application.create_session_thread,
                send_message=application.send_session_message,
                suppress_reply=application.suppress_reply,
                reads=CodexSessionReads(client, AppServerThreadHistory(client)), directory=reads["directory"],
                worktrees=management.worktrees, workspace=management.handoffs.workspace,
            )
            self._attach_mcp(application, management, self._session_service, schedule_mcp, session_mcp, outcome_mcp, item_mcp)

        return BackendAssembly(
            ordinary=ordinary, management=management_port, handoffs=codex_session_handoffs(management_port), deletions=runtime.session_deletion, stored_models=runtime,
            **reads,
            modules=codex_channel_modules(runtime), policy=policy, shutdown=runtime, transport=client,
            wait_closed=wait_closed,
            attach=attach, expired_sides=expired_sides, recovery_started_at=recovery_started_at,
        )

    async def start(self) -> None:
        self._start_loop = asyncio.get_running_loop()
        stage_started_at = time.monotonic()
        try:
            # Admin is mandatory. Identity validation and the closed listener
            # precede native/Channel admission; no interactive authorization here.
            users = AdminUsers(self._instance_root, self._settings.app_id)
            assemble = self._backend_factory(users)
            self._admin = AdminWebRunner(
                host=self._settings.admin_web.host,
                port=self._settings.admin_web.port,
                users=users,
                feishu_client=FeishuClient(self._settings.app_id, self._settings.app_secret),
                instance_root=self._instance_root,
                config_path=self._settings.config_path,
                config_snapshot=self._settings.config_snapshot,
                access_host=self._settings.admin_web.access_host,
            )
            await self._admin.bind()
            environment = {
                **os.environ,
                "NETIZEN_ROOT": str(self._instance_root),
                "NETIZEN_ADMIN_URL": local_admin_url(self._admin.addresses),
            }
            config_editor = (ConfigFileEditor(self._admin.config_snapshot)
                             if self._admin.config_snapshot is not None else None)
            group_access = GroupAccessService(
                self._settings.group_access, config_editor=config_editor,
            )
            progress_card_config = ProgressCardConfigService(
                self._settings.progress_card, config_editor=config_editor,
            )
            question_notification_config = QuestionNotificationConfigService(
                self._settings.question_notifications, config_editor=config_editor,
            )
            turn_files_config = TurnFilesConfigService(
                self._settings.turn_files, config_editor=config_editor,
            )
            stage_started_at = _log_startup_timing("Admin listener", stage_started_at)

            self._session_policy = SessionPolicyService(self._settings.session_tools, config_editor=config_editor)
            backend = await assemble(self._session_policy, progress_card_config, environment)
            self._backend = backend
            self._transport = backend.transport
            scope_coordinator = ScopeCoordinator()
            self._feishu_read_client = (
                lark.Client.builder()
                .app_id(self._settings.app_id)
                .app_secret(self._settings.app_secret)
                .timeout(10)
                .log_level(lark.LogLevel.WARNING)
                .build()
            )
            attachment_store = AttachmentStore(self._instance_root / "attachments")
            self._management = InstanceManagementService(
                bindings=self._store,
                projects=self._projects,
                runtime=backend.management, policy=backend.policy, directory=backend.directory,
                status_source=backend.status_source, conversation_records=backend.conversation_records,
                stored_models=backend.stored_models, deletions=backend.deletions, handoffs=backend.handoffs,
                scope_coordinator=scope_coordinator,
                chat_labels=self._channel,
                chat_directory=FeishuChatDirectory(self._feishu_read_client),
                root=self._instance_root,
                attachment_store=attachment_store,
                progress_card_config=progress_card_config,
                question_notification_config=question_notification_config,
                turn_files_config=turn_files_config,
            )
            self._management.enable_worktrees(settings=WorktreeSettingsService(
                self._settings.worktrees, default_root=self._instance_root / "worktrees",
                config_editor=config_editor,
            ))
            if self._admin is not None:
                self._admin.attach_management(
                    self._management, session_policy=self._session_policy, group_access=group_access,
                )
            self.application = ChannelApplication(
                app_id=self._settings.app_id,
                channel=self._channel,
                ordinary=backend.ordinary, modules=backend.modules,
                bindings=self._store,
                projects=self._projects,
                process_messages=ProcessMessages.for_app(self._settings.app_id, self._settings.app_secret),
                topic_reply_anchor=FeishuTopicReplyAnchorResolver(
                    self._feishu_read_client
                ),
                management=self._management,
                admin_urls=self._admin.urls if self._admin is not None else (),
                admin_loopback_only=self._admin.loopback_only if self._admin is not None else None,
                instance_root=self._instance_root,
                attachment_store=attachment_store,
                group_access=group_access,
                is_instance_admin=lambda app_id, open_id: users.get_membership(
                    AdminIdentity(app_id, open_id),
                ) is not None,
            )
            self._management.work_items = WorkItemService(
                self._store, self._settings.app_id,
                WorkItemConfigService(self._settings.work_items, editor=config_editor, tools_loaded="work-item" in self._mcp),
                self._session_policy, self._management.policy, backend.modules.sides,
            )
            if backend.attach is not None:
                backend.attach(self.application, self._management)
            schedules = self._management.schedules
            if backend.modules.scheduling is not None and schedules is not None:
                self._scheduler = Scheduler(
                    bindings=self._store, runtime=backend.modules.scheduling,
                    app_id=self._settings.app_id, handoff=backend.modules.scheduling.handoff,
                    dispatch=self.application.dispatch_scheduled_run, validate_plan=lambda plan: require_plan(backend.policy, plan),
                )
                schedules.set_wake_handler(self._scheduler.wake)
                schedules.set_refresh_handler(self._scheduler.refresh)
                schedules.set_run_now_handler(self._scheduler.run_now)
                self._management.set_schedule_creation_drain(self._scheduler.drain_project_creation)
                await self._scheduler.recover()
            if backend.expired_sides:
                await self.application.refresh_expired_side_cards(backend.expired_sides)
            self._started = True
            _log_startup_timing("runtime recovery", backend.recovery_started_at if backend.recovery_started_at is not None else stage_started_at)
        except BaseException:
            await self._close_partial_start()
            raise

    def open_admission(self) -> None:
        if not self._started or self.application is None:
            raise RuntimeError("service core is not ready for admission")
        if self._admin is not None:
            self._admin.open_admission()
        for _, runner in self._listeners("schedule", "session", "outcome"):
            runner.open_admission()
        if self._scheduler is not None:
            self._scheduler.start()
        if (item := self._mcp.get("work-item")) is not None:
            item.open_admission()
        # A failed Channel start can destroy this loop without closing the transport.
        # Only start the blocking SDK wait once the Channel is up.
        if self._backend is not None and self._backend.wait_closed is not None:
            self._connection_watch = asyncio.create_task(self._watch_connection(self._backend.wait_closed))

    async def _watch_connection(self, wait_closed: Callable[[], Awaitable[None]]) -> None:
        await wait_closed()
        logger.error("native connection lost, shutting down the service")
        self.connection_lost.set_result(None)

    @property
    def _session_shutdown(self) -> SessionShutdownPort | None:
        if self._backend is not None:
            return self._backend.shutdown
        # A factory can fail after taking ownership but before returning its assembly.
        return self._runtime

    async def _drain_native(self, deadline: float, *, partial_start: bool = False) -> None:
        shutdown = self._session_shutdown
        if shutdown is None:
            return
        if partial_start:
            shutdown.close_admission()
            await _cleanup_with_budget(
                "partial Runtime task cleanup", shutdown.cancel_tasks, deadline=deadline, cap=5,
            )
            return
        interrupted = await _cleanup_with_budget(
            "native Turn interrupt",
            lambda: shutdown.interrupt_all(deadline=deadline),
            deadline=deadline,
            cap=15,
        )
        if interrupted:
            remaining = max(
                0.0,
                min(15.0, deadline - asyncio.get_running_loop().time()),
            )
            idle = remaining > 0 and await shutdown.wait_idle(
                timeout=remaining
            )
            if not idle:
                logger.warning("native Turns did not drain before SDK close")
        else:
            logger.warning(
                "native Turn cleanup did not complete; skipping completion drain"
            )

    async def _close_partial_start(self) -> None:
        deadline = asyncio.get_running_loop().time() + _SHUTDOWN_BUDGET_SECONDS
        if self._scheduler is not None:
            self._scheduler.close_admission()
            await _cleanup_with_budget(
                "partial Scheduler close", self._scheduler.close,
                deadline=deadline, cap=5,
            )
            await _cleanup_with_budget(
                "partial scheduled dispatch drain", lambda: self._scheduler.drain(deadline),
                deadline=deadline, cap=10,
            )
        for role, runner in self._listeners("work-item", "schedule", "session", "outcome"):
            runner.close_admission()
            if role == "work-item":
                await _cleanup_with_budget("partial work-item MCP drain", partial(runner.drain, deadline),
                                           deadline=deadline, cap=5)
            await _cleanup_with_budget(f"partial {role} MCP close", runner.close, deadline=deadline, cap=5)
        if self._admin is not None:
            await _cleanup_with_budget(
                "partial Admin listener close",
                self._admin.close_listener,
                deadline=deadline,
                cap=5,
            )
            await _cleanup_with_budget(
                "partial Admin handler drain",
                lambda: self._admin.drain(deadline),
                deadline=deadline,
                cap=10,
            )
            self._admin.close_auth()
        if self._management is not None:
            await _cleanup_with_budget(
                "partial management I/O close",
                lambda: self._management.close(deadline=deadline),
                deadline=deadline,
                cap=10,
            )
        await self._drain_native(deadline, partial_start=True)
        if self._transport is not None:
            await _cleanup_with_budget(
                "partial native transport close",
                self._transport.close,
                deadline=deadline,
                cap=10,
            )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._connection_watch is not None:
            self._connection_watch.cancel()
            await asyncio.gather(self._connection_watch, return_exceptions=True)
        if self._management is not None:
            self._management.set_service_ready(False)
        deadline = asyncio.get_running_loop().time() + _SHUTDOWN_BUDGET_SECONDS
        management_closed = self._management is None
        try:
            if self._scheduler is not None:
                self._scheduler.close_admission()
            for _, runner in self._listeners("schedule", "work-item", "session", "outcome"):
                runner.close_admission()
            if self._admin is not None:
                self._admin.close_admission()
            try:
                self._channel.update_policy(
                    dm_policy="disabled",
                    group_policy="disabled",
                )
            except Exception:
                logger.exception("failed to disable Feishu admission")
            if (shutdown := self._session_shutdown) is not None:
                shutdown.close_admission()
            if self._scheduler is not None:
                await _cleanup_with_budget(
                    "Scheduler timer close", self._scheduler.close,
                    deadline=deadline, cap=3,
                )
            if self._admin is not None:
                await _cleanup_with_budget(
                    "Admin listener close",
                    self._admin.close_listener,
                    deadline=deadline,
                    cap=5,
                )
            safety = getattr(self._channel, "safety", None)
            if safety is not None:
                await _cleanup_with_budget(
                    "Feishu handler drain",
                    safety.dispose,
                    deadline=deadline,
                    cap=10,
                )
            if self._admin is not None:
                await _cleanup_with_budget(
                    "Admin handler drain",
                    lambda: self._admin.drain(deadline),
                    deadline=deadline,
                    cap=_SHUTDOWN_BUDGET_SECONDS,
                )
            for role, runner in self._listeners("schedule", "session", "work-item", "outcome"):
                await _cleanup_with_budget(f"{role} MCP handler drain", partial(runner.drain, deadline),
                                           deadline=deadline, cap=10)
            if self._scheduler is not None:
                await _cleanup_with_budget(
                    "scheduled dispatch drain", lambda: self._scheduler.drain(deadline),
                    deadline=deadline, cap=10,
                )
            if self._management is not None:
                management_closed = await _cleanup_with_budget(
                    "management I/O drain",
                    lambda: self._management.close(deadline=deadline),
                    deadline=deadline,
                    cap=15,
                )
            await self._drain_native(deadline)
        finally:
            try:
                try:
                    if self.application is not None:
                        await _cleanup_with_budget(
                            "Feishu presentation cleanup",
                            self.application.close,
                            deadline=deadline,
                            cap=4,
                        )
                finally:
                    # A cancelled or timed-out drain leaves submitted I/O running.
                    # Give it one final bounded join within the same shutdown budget.
                    if not management_closed and self._management is not None:
                        await _cleanup_with_budget(
                            "management I/O final cleanup",
                            lambda: self._management.close(deadline=deadline),
                            deadline=deadline,
                            cap=4,
                        )
            finally:
                try:
                    if self._transport is not None:
                        await _cleanup_with_budget(
                            "native transport close",
                            self._transport.close,
                            deadline=deadline,
                            cap=10,
                        )
                finally:
                    if (shutdown := self._session_shutdown) is not None:
                        await _cleanup_with_budget(
                            "Runtime task cleanup",
                            shutdown.cancel_tasks,
                            deadline=deadline,
                            cap=5,
                        )
                    if self._admin is not None:
                        self._admin.close_auth()
                    for role, runner in self._listeners("schedule", "session", "work-item", "outcome"):
                        await _cleanup_with_budget(f"{role} MCP transport close", runner.close, deadline=deadline, cap=5)
                    await _cleanup_with_budget(
                        "Binding Store close",
                        self._store.aclose,
                        deadline=deadline,
                        cap=5,
                    )


async def run(
    settings: Settings,
    *,
    instance_root: Path,
    ready_file: Path | None = None,
) -> None:
    stage_started_at = time.monotonic()
    # Initialization belongs to explicit setup. A lost database must never turn
    # into a fresh empty instance merely because Runtime was restarted.
    store = BindingStore(settings.data_dir / "channel.sqlite3", create=False)
    stage_started_at = _log_startup_timing("database", stage_started_at)
    try:
        try:
            projects = ProjectRegistry(
                store=store,
                project_root=settings.project_root,
                projects=settings.projects,
            )
        except ProjectError as error:
            raise StartupRejected(str(error)) from error
        channel = build_channel(settings, store)
    except BaseException:
        store.close()
        raise
    core = ServiceCore(
        settings=settings,
        channel=channel,
        store=store,
        projects=projects,
        instance_root=instance_root,
    )
    _log_startup_timing("Projects and Channel construction", stage_started_at)
    shutdown = asyncio.Event()
    stop_requested = False
    loop = asyncio.get_running_loop()
    core.connection_lost.add_done_callback(lambda _: loop.call_soon_threadsafe(shutdown.set))

    def request_stop() -> None:
        nonlocal stop_requested
        stop_requested = True
        shutdown.set()

    for signal_name in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signal_name, request_stop)
        except NotImplementedError:  # pragma: no cover - Windows
            pass

    core_started = False
    try:
        await _await_channel_future(channel.schedule(core.start()))
        core_started = True
        assert core.application is not None
        stage_started_at = time.monotonic()
        await _start_channel_input(channel, core.application, ready_file=ready_file)
        _log_startup_timing("Feishu connection", stage_started_at)
        await _await_channel_future(channel.schedule(_open_core_admission(core, ready_file=ready_file)))
        logger.info(
            "netizen service ready",
            extra={"projects": len(projects.list())},
        )
        await shutdown.wait()
    finally:
        try:
            if core_started:
                # A failed Channel start tears down the SDK loop that hosts the
                # core; its objects cannot be closed from the replacement loop.
                start_loop = core._start_loop
                if start_loop is not None and (
                    start_loop.is_closed() or not start_loop.is_running()
                ):
                    logger.warning(
                        "Feishu Channel stopped the service event loop after a failed start. "
                        "Skipping service-core cleanup because admission was never opened."
                    )
                else:
                    await _await_channel_future(channel.schedule(core.close()))
        finally:
            try:
                await asyncio.to_thread(channel.stop)
                if not core._closed:
                    store.close()
            finally:
                if ready_file is not None:
                    _clear_ready_marker(ready_file)
    # A service manager can signal both processes together, in either order.
    if core.connection_lost.done() and not stop_requested:
        raise NativeConnectionLost("native connection lost")


async def _start_channel_input(
    channel: FeishuChannel,
    application: ChannelApplication,
    *,
    ready_file: Path | None,
) -> None:
    _register_channel_handlers(channel, application)
    await channel.start_background()


async def _open_core_admission(core: ServiceCore, *, ready_file: Path | None = None) -> None:
    core.open_admission()
    if ready_file is not None:
        _publish_ready_marker(ready_file)
        assert core._management is not None
        core._management.set_service_ready(True)


async def _await_channel_future(
    future: concurrent.futures.Future[Any],
) -> Any:
    return await asyncio.wrap_future(future)


async def _cleanup_step(
    label: str,
    operation: Awaitable[object],
    *,
    timeout: float,
) -> bool:
    try:
        await asyncio.wait_for(operation, timeout=timeout)
    except TimeoutError:
        logger.warning("%s timed out after %.1fs", label, timeout)
        return False
    except Exception:
        logger.exception("%s failed", label)
        return False
    return True


async def _cleanup_with_budget(
    label: str,
    operation: Callable[[], Awaitable[object]],
    *,
    deadline: float,
    cap: float,
) -> bool:
    remaining = min(cap, deadline - asyncio.get_running_loop().time())
    if remaining <= 0:
        logger.warning("%s skipped because the shutdown budget was exhausted", label)
        return False
    return await _cleanup_step(label, operation(), timeout=remaining)


def _log_channel_error(error: object) -> None:
    logger.error("Feishu Channel error: %s", type(error).__name__)


def _register_channel_handlers(
    channel: FeishuChannel,
    application: ChannelApplication,
) -> None:
    channel.on(Events.MESSAGE, application.handle_message)
    channel.on(Events.CARD_ACTION, application.handle_card_action)
    channel.on(Events.ERROR, _log_channel_error)


def _scrub_channel_environment() -> None:
    # Hygiene only: with the accepted same-user/full-access Pilot boundary,
    # Codex can still read the protected secret file if explicitly instructed.
    # NETIZEN_ROOT stays as the non-secret, exact instance context for tools.
    os.environ.pop("FEISHU_APP_SECRET", None)
    os.environ.pop("FEISHU_APP_SECRET_FILE", None)
    os.environ.pop("NETIZEN_LARK_APP_CONFIG", None)
    os.environ.pop("NETIZEN_ADMIN_SECRET", None)
    os.environ.pop("NETIZEN_ADMIN_SECRET_FILE", None)
    os.environ.pop("NETIZEN_CONFIG_PATH", None)
    os.environ.pop("NETIZEN_LOG_FILE", None)
    os.environ.pop("NETIZEN_MANAGED_LAUNCH_AGENT", None)
    os.environ.pop("NETIZEN_READY_FILE", None)


def _managed_absolute_path(raw: str, *, label: str) -> Path:
    path = Path(raw)
    if not path.is_absolute() or path == Path(path.anchor):
        raise StartupRejected(f"{label} must be an absolute non-root path: {path}")
    return path


def _validate_instance_path(path: Path, expected: Path, *, label: str) -> None:
    if not path.is_absolute() or path.resolve() != expected:
        raise StartupRejected(f"{label} must belong to NETIZEN_ROOT: expected {expected}, got {path}")


def _validate_instance_environment(
    root: Path, config_path: Path, environment: dict[str, str],
) -> None:
    """Reject mixed instance paths before opening logs, credentials or state."""
    _validate_instance_path(config_path, root / "config.yaml", label="NETIZEN_CONFIG_PATH")
    expected_paths = {
        "NETIZEN_LARK_APP_CONFIG": root / "lark-app" / "config.json",
        "NETIZEN_LOG_FILE": root / "state" / "netizen.log",
        "NETIZEN_READY_FILE": root / "state" / "service.ready",
        "NETIZEN_LIFETIME_LOCK_FILE": root / "state" / "service.lifetime.lock",
    }
    for name, expected in expected_paths.items():
        if name in environment:
            _validate_instance_path(Path(environment[name]), expected, label=name)


def _adopt_lifetime_lock() -> int | None:
    raw_descriptor = os.environ.pop("NETIZEN_LIFETIME_LOCK_FD", None)
    raw_path = os.environ.pop("NETIZEN_LIFETIME_LOCK_FILE", None)
    if raw_descriptor is None and raw_path is None:
        return None
    if raw_descriptor is None or raw_path is None:
        raise StartupRejected("managed service lifetime lock environment is incomplete")
    if not raw_descriptor.isdecimal():
        raise StartupRejected("NETIZEN_LIFETIME_LOCK_FD is not a file descriptor")
    descriptor = int(raw_descriptor)
    lock_path = _managed_absolute_path(
        raw_path,
        label="NETIZEN_LIFETIME_LOCK_FILE",
    )
    if lock_path.is_symlink():
        raise StartupRejected(f"service lifetime lock must not be a symlink: {lock_path}")
    try:
        descriptor_metadata = os.fstat(descriptor)
        path_metadata = lock_path.stat()
    except OSError as error:
        raise StartupRejected(f"could not adopt service lifetime lock: {error}") from error
    if (
        not stat.S_ISREG(descriptor_metadata.st_mode)
        or descriptor_metadata.st_uid != os.geteuid()
        or (descriptor_metadata.st_dev, descriptor_metadata.st_ino)
        != (path_metadata.st_dev, path_metadata.st_ino)
    ):
        raise StartupRejected("service lifetime lock FD does not match its managed path")
    os.set_inheritable(descriptor, False)
    return descriptor


def _publish_ready_marker(path: Path) -> None:
    temporary = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}"
    descriptor: int | None = None
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        view = memoryview(_READY_MARKER_CONTENT)
        while view:
            written = os.write(descriptor, view)
            view = view[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except OSError as error:
        raise RuntimeError(f"could not publish service ready marker {path}: {error}") from error
    finally:
        if descriptor is not None:
            with contextlib.suppress(OSError):
                os.close(descriptor)
        with contextlib.suppress(OSError):
            temporary.unlink()


def _clear_ready_marker(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_dir() and not path.is_symlink():
        logger.error("service ready marker became a directory: %s", path)
        return
    try:
        path.unlink()
    except OSError:
        logger.exception("failed to clear service ready marker")


class _NetizenLogFormatter(logging.Formatter):
    """Render audited Netizen diagnostics without expanding third-party logs."""

    def formatMessage(self, record: logging.LogRecord) -> str:
        message = super().formatMessage(record)
        if record.name != "netizen_cli" and not record.name.startswith("netizen_cli."):
            return message
        fields = []
        for key in sorted(record.__dict__.keys() - _STANDARD_LOG_RECORD_FIELDS):
            value = "".join(
                char if char.isprintable() else ascii(char)[1:-1]
                for char in repr(record.__dict__[key])
            )
            if len(value) > _LOG_EXTRA_VALUE_MAX_LENGTH:
                value = value[:_LOG_EXTRA_VALUE_MAX_LENGTH - 3] + "..."
            fields.append(f"{key}={value}")
        return message + (" " + " ".join(fields) if fields else "")


def _configure_logging() -> None:
    raw_log_file = os.environ.get("NETIZEN_LOG_FILE", "")
    handler: logging.Handler
    if not raw_log_file.strip():
        handler = logging.StreamHandler()
    else:
        log_file = _managed_absolute_path(raw_log_file, label="NETIZEN_LOG_FILE")
        if log_file.is_symlink() or (log_file.exists() and not log_file.is_file()):
            raise RuntimeError(f"managed service log is not a regular file: {log_file}")
        handler = RotatingFileHandler(
            log_file,
            maxBytes=_LOG_MAX_BYTES,
            backupCount=_LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        os.chmod(log_file, 0o600)
    handler.setFormatter(_NetizenLogFormatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
    ))
    logging.basicConfig(
        level=logging.INFO,
        handlers=[handler],
        force=True,
    )


def main() -> None:
    try:
        _run_service()
    except NativeConnectionLost:
        # Interpreter shutdown can wait forever for SDK workers blocked after disconnect.
        try:
            logging.shutdown()
        finally:
            os._exit(1)
    except StartupRejected as error:
        if os.environ.get("NETIZEN_CLI_SERVICE") != "1":
            raise
        # systemd Restart=on-failure and launchd SuccessfulExit=false must not
        # loop over unchanged invalid data. No readiness marker is published;
        # `netizen start` still reports failure when readiness is not reached.
        logger.error("Netizen startup rejected: %s; repair the instance and start it again", error)


def _run_service() -> None:
    startup_environment = dict(os.environ)
    lifetime_descriptor = _adopt_lifetime_lock()
    try:
        stage_started_at = time.monotonic()
        if lifetime_descriptor is not None and "NETIZEN_ROOT" not in startup_environment:
            raise StartupRejected("managed service environment is missing NETIZEN_ROOT")
        try:
            instance_root = resolve_instance_root(environ=startup_environment)
        except ValueError as error:
            raise StartupRejected(str(error)) from error
        config_path = Path(startup_environment.get(
            "NETIZEN_CONFIG_PATH",
            str(instance_root / "config.yaml"),
        ))
        _validate_instance_environment(instance_root, config_path, startup_environment)
        # The entry point owns the instance context for both managed and manual
        # starts. Export it before creating any Codex/tool subprocesses.
        os.environ["NETIZEN_ROOT"] = str(instance_root)
        os.environ["NETIZEN_LARK_APP_CONFIG"] = str(instance_root / "lark-app" / "config.json")
        os.environ.pop("NETIZEN_ADMIN_SECRET_FILE", None)
        _configure_platform_trust()
        raw_ready_file = startup_environment.get("NETIZEN_READY_FILE", "")
        if lifetime_descriptor is not None and not raw_ready_file:
            raise StartupRejected("managed service environment is missing NETIZEN_READY_FILE")
        ready_file = (
            _managed_absolute_path(raw_ready_file, label="NETIZEN_READY_FILE")
            if lifetime_descriptor is not None
            else None
        )
        try:
            settings = Settings.from_file(config_path)
        except (ValueError, FileNotFoundError, PermissionError) as error:
            raise StartupRejected(str(error)) from error
        _validate_instance_path(settings.data_dir, instance_root / "state", label="instance.dataDir")
        if lifetime_descriptor is None:
            try:
                lifetime_descriptor = acquire_lifetime_lock(instance_root)
            except (InstanceDataError, FileNotFoundError, PermissionError) as error:
                raise StartupRejected(str(error)) from error
        prepare_instance(instance_root, lifetime_descriptor=lifetime_descriptor)
        try:
            require_admin_binding(instance_root)
        except (SetupError, AdminUsersError, ValueError, OSError) as error:
            raise StartupRejected(str(error)) from error
        _configure_logging()
        logger.info("netizen startup: module imports completed in %.3fs", _IMPORT_SECONDS)
        _scrub_channel_environment()
        _log_startup_timing("configuration", stage_started_at)
        asyncio.run(run(settings, instance_root=instance_root, ready_file=ready_file))
    finally:
        if lifetime_descriptor is not None:
            with contextlib.suppress(OSError):
                os.close(lifetime_descriptor)


if __name__ == "__main__":
    main()
