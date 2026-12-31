"""Explicit Channel test environments with caller-owned async lifetimes."""

from __future__ import annotations

import itertools
import tempfile
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass, field
from pathlib import Path

from lark_channel import OutboundCard

from netizen_cli.runtime.codex.status import codex_read_providers
from netizen_cli.worktrees.policy import WorkspacePolicy
from netizen_cli.turn_file_settings import TurnFilesConfigService, TurnFilesSettings
from netizen_cli.backends import BackendPolicy
from netizen_cli.bindings import BindingStore, BindingTaskFeedback
from netizen_cli.cards import goal_card
from tests.support.codex_channel import CodexTestChannel
from netizen_cli.domain import FeishuScope, NativeCapability, ScopeKind
from netizen_cli.runtime.codex.ordinary import CodexOrdinarySessions
from netizen_cli.management import (
    InstanceManagementService,
    ManagementRuntimePort,
    ScopeCoordinator,
)
from netizen_cli.model_settings import StoredModelSettings
from netizen_cli.session_deletion import SessionDeletion
from netizen_cli.session_handoffs import SessionHandoffs
from netizen_cli.ordinary_sessions import OrdinarySessionPort
from netizen_cli.projects import ProjectRegistry
from netizen_cli.runtime.contracts import GoalSnapshot, Submission, SubmitDisposition
from netizen_cli.schedules.models import ScheduleRule
from netizen_cli.schedules.scheduler import Scheduler
from tests.support.channel_messages import FakeChannel, FakeMessage, FakeTopicReplyAnchor
from tests.support.channel_results import sent_result
from tests.support.channel_runtime import StubRuntime
from tests.support.chat_targets import FakeChatTargetDirectory


@dataclass
class ChannelFixture:
    project_root: Path
    project: Path
    store: BindingStore
    channel: FakeChannel
    runtime: StubRuntime
    projects: ProjectRegistry
    management: InstanceManagementService
    app: CodexTestChannel
    topic_reply_anchor: FakeTopicReplyAnchor | None

    def enable_turn_files(self) -> None:
        self.management._turn_files_config = TurnFilesConfigService(TurnFilesSettings(enabled=True))

    async def new(self, *, message_id: str = "om_new") -> FakeMessage:
        message = FakeMessage("/new", message_id=message_id)
        await self.create_binding(
            FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)
        )
        return message

    async def create_binding(self, scope: FeishuScope):
        return await self.app._management.create_current_binding(
            scope=scope,
            creator_id="ou_user",
            project_alias="test",
        )

    async def register_goal_card(
        self,
        *,
        scope: FeishuScope,
        binding,
        goal: GoalSnapshot,
        message_id: str,
        runtime_state: str,
        logical_turn_id: str = "goal-one",
    ) -> OutboundCard:
        if binding.native_thread_id is None:
            self.runtime.materialize(binding.id, goal.thread_id, cwd=self.project)
            binding = self.store.get(binding.id)
        return goal_card(
            scope=scope, binding_id=binding.id, short_id=binding.short_id,
            project_alias=binding.project_alias, goal=goal, runtime_state=runtime_state,
        )



@dataclass
class SideChannelFixture(ChannelFixture):
    """An ordinary Channel environment with Side support and unlimited IDs."""

    def binding_for(
        self,
        message: FakeMessage,
        *,
        task_feedback: BindingTaskFeedback = BindingTaskFeedback(),
    ):
        scope = self.app._scope(message)
        binding = self.store.create_channel_binding(
            scope=scope,
            project_alias="test",
            creator_id="ou_owner",
            task_feedback=task_feedback,
        )
        self.runtime.materialize(binding.id, f"native-{binding.id}", cwd=self.project)
        return self.store.get(binding.id)

    def queue_promoted_topic(
        self,
        *,
        chat_id: str,
        root_id: str,
        seed_id: str,
        topic_id: str,
    ) -> None:
        self.channel.send_results.extend(
            (
                sent_result(root_id, chat_id=chat_id),
                sent_result(
                    seed_id,
                    chat_id=chat_id,
                    thread_id=topic_id,
                    root_id=root_id,
                    parent_id=root_id,
                ),
            )
        )


@dataclass
class ScheduledChannelFixture(ChannelFixture):
    submissions: list[dict] = field(default_factory=list)
    receipts: list[str] = field(default_factory=list)

    def manager_plan(self, name, *, chat_id="oc_group", enabled=True):
        created = self.store.schedules.create(workspace=WorkspacePolicy(), name=name, instructions="独立指令：" + name,
            project_alias="work", app_id="app", chat_id=chat_id, enabled=enabled,
            schedule=ScheduleRule("interval", "UTC", every_minutes=60, anchor=100),
            request_id="manager-" + name, now=100)
        return created.plan_id

    def enable_manual_claims(self):
        claims = []
        self.management.schedules._clock = lambda: 160.0

        def claim_manual(plan_id, expected_revision, request_id, request_payload):
            result, claim = self.store.schedules.claim_manual(plan_id, app_id="app",
                expected_revision=expected_revision, request_id=request_id, request_payload=request_payload, now=160)
            if claim is not None:
                claims.append(claim)
            return result

        self.management.schedules.set_run_now_handler(claim_manual)
        return claims

    async def submit_initial(self, **kwargs):
        self.submissions.append(kwargs)
        binding = kwargs["binding"]
        self.runtime.materialize(binding.id, "native-" + kwargs["run_id"], cwd=kwargs["cwd"])
        self.store.schedules.set_run(kwargs["run_id"], phase="handed_off", initial_turn_id="turn-initial")
        return Submission(
            SubmitDisposition.STARTED, binding.id, "native-" + kwargs["run_id"],
            "turn-initial", lambda: self.receipts.append(kwargs["run_id"]),
            task_feedback=binding.task_feedback,
        )


@asynccontextmanager
async def _assembled_channel(
    root: Path, project: Path, store: BindingStore, *, app_id: str,
    project_alias: str, fixture_type: type[ChannelFixture],
    topic_reply_anchor: FakeTopicReplyAnchor | None, ordinary: OrdinarySessionPort | None = None,
    policy: BackendPolicy = BackendPolicy("codex"), stored_models: StoredModelSettings | None = None,
    handoffs: SessionHandoffs | None = None,
    deletion_factory: Callable[[BindingStore], SessionDeletion] | None = None,
):
    channel = FakeChannel()
    runtime = StubRuntime()
    runtime.binding_store = store
    if ordinary is None:
        ordinary = CodexOrdinarySessions(runtime)
    projects = ProjectRegistry(store=store, project_root=root, projects={project_alias: project})
    management = InstanceManagementService(
        **codex_read_providers(runtime, policy),
        bindings=store, projects=projects, runtime=ManagementRuntimePort(runtime, ordinary=ordinary),
        scope_coordinator=ScopeCoordinator(), policy=policy, stored_models=stored_models,
        handoffs=handoffs, deletions=deletion_factory(store) if deletion_factory else None, chat_directory=FakeChatTargetDirectory(channel),
    )
    async with AsyncExitStack() as resources:
        resources.push_async_callback(management.close)
        app = CodexTestChannel(
            app_id=app_id, channel=channel, runtime=runtime, ordinary=ordinary, bindings=store,
            projects=projects, management=management, topic_reply_anchor=topic_reply_anchor,
        )
        resources.push_async_callback(app.close)
        fixture = fixture_type(root, project, store, channel, runtime, projects, management, app, topic_reply_anchor)
        yield fixture


@asynccontextmanager
async def channel_fixture(*, ordinary: OrdinarySessionPort | None = None, policy: BackendPolicy = BackendPolicy("codex"),
                          stored_models: StoredModelSettings | None = None,
                          handoffs: SessionHandoffs | None = None, deletion_factory: Callable[[BindingStore], SessionDeletion] | None = None):
    """The standard direct/group Channel fixture, including topic reply lookup."""
    ids = iter((
        "11111111-0000-0000-0000-000000000001",
        "22222222-0000-0000-0000-000000000002",
        "33333333-0000-0000-0000-000000000003",
        "44444444-0000-0000-0000-000000000004",
    ))
    with tempfile.TemporaryDirectory() as directory, closing(BindingStore(id_factory=lambda: next(ids))) as store:
        root = Path(directory)
        project = root / "project"
        project.mkdir()
        async with _assembled_channel(
            root, project, store, app_id="cli_test", project_alias="test",
            fixture_type=ChannelFixture, topic_reply_anchor=FakeTopicReplyAnchor(), handoffs=handoffs, deletion_factory=deletion_factory, ordinary=ordinary, policy=policy, stored_models=stored_models,
        ) as fixture:
            yield fixture


@asynccontextmanager
async def side_channel_fixture():
    ids = itertools.count(1)
    with tempfile.TemporaryDirectory() as directory, closing(BindingStore(id_factory=lambda: f"record-{next(ids)}")) as store:
        root = Path(directory)
        project = root / "project"
        project.mkdir()
        async with _assembled_channel(
            root, project, store, app_id="cli_test", project_alias="test",
            fixture_type=SideChannelFixture, topic_reply_anchor=None,
        ) as fixture:
            fixture.runtime.available_capabilities = frozenset({NativeCapability.SIDE})
            yield fixture


@asynccontextmanager
async def scheduled_channel_fixture():
    with tempfile.TemporaryDirectory() as directory, closing(BindingStore(wall_clock=lambda: 160.0)) as store:
        root = Path(directory)
        async with _assembled_channel(
            root, root, store, app_id="app", project_alias="work",
            fixture_type=ScheduledChannelFixture, topic_reply_anchor=FakeTopicReplyAnchor(),
        ) as fixture:
            fixture.runtime.submit_initial = fixture.submit_initial
            scheduler = Scheduler(store, fixture.runtime, "app", fixture.app.dispatch_scheduled_run,
                                  wall_clock=lambda: 160.0)
            fixture.management.schedules.set_refresh_handler(scheduler.refresh)
            try:
                yield fixture
            finally:
                await scheduler.close()
