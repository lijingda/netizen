import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from unittest.mock import Mock

from netizen_cli.attachments import AttachmentStore
from netizen_cli.backends import BackendPolicy
from netizen_cli.bindings import BindingStore, BindingTaskFeedback
from netizen_cli.channel_app import ChannelApplication
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.main import agy_backend
from netizen_cli.management import InstanceManagementService, ScopeCoordinator
from netizen_cli.progress_card_config import ProgressCardConfigService
from netizen_cli.projects import ProjectRegistry
from netizen_cli.runtime.agy.ordinary import AgyOrdinarySessions
from netizen_cli.sessions.policy import SessionPolicyService
from netizen_cli.work_items.service import WorkItemService
from netizen_cli.work_items.settings import WorkItemConfigService, WorkItemSettings
from netizen_cli.worktrees.settings import WorktreeSettingsService
from tests.support.channel_messages import FakeChannel, FakeMessage, FakeTopicReplyAnchor
from tests.support.channel_results import sent_result
from tests.support.chat_targets import FakeChatTargetDirectory
from tests.support.process_transport import ProcessTransport


class AgyChannelFixture:
    """Channel assembly for a test with a temporary scripted ACP peer."""

    async def channel(self, *, cards=False, policy: BackendPolicy | None = None):
        self.store = BindingStore()
        self.addCleanup(self.store.close)
        cleanup = await self.enterAsyncContext(AsyncExitStack())
        self.blocked = Mock(return_value=False)
        progress = ProgressCardConfigService()
        with self.environment():
            self.runtime = AgyOrdinarySessions(self.store, defaults=lambda: progress.current,
                blocked_by_lifecycle=self.blocked, resources=self.resources, login_cwd=self.login_cwd)
        backend = agy_backend(self.runtime, self.directory)
        if policy is not None:
            backend = replace(backend, policy=policy)

        app_id = "cli_test"
        self.transport = FakeChannel()
        projects = ProjectRegistry(store=self.store, project_root=self.directory, projects={"test": self.directory})
        attachments = AttachmentStore(self.directory / "attachments")
        self.management = InstanceManagementService(
            bindings=self.store, projects=projects, scope_coordinator=ScopeCoordinator(),
            runtime=backend.management, policy=backend.policy, directory=backend.directory,
            status_source=backend.status_source, conversation_records=backend.conversation_records,
            stored_models=backend.stored_models, deletions=backend.deletions, handoffs=backend.handoffs,
            chat_labels=self.transport, chat_directory=FakeChatTargetDirectory(self.transport),
            root=self.directory, attachment_store=attachments, progress_card_config=progress,
        )
        cleanup.push_async_callback(self.management.close)
        self.management.enable_worktrees(settings=WorktreeSettingsService(default_root=self.directory / "worktrees"))
        self.app = ChannelApplication(
            app_id=app_id, channel=self.transport, ordinary=backend.ordinary, modules=backend.modules,
            bindings=self.store, projects=projects, management=self.management,
            process_messages=ProcessTransport([]).port, topic_reply_anchor=FakeTopicReplyAnchor(),
            instance_root=self.directory, attachment_store=attachments,
        )
        cleanup.push_async_callback(self.app.close)
        cleanup.push_async_callback(self.runtime.close)
        self.management.work_items = WorkItemService(
            self.store, app_id, WorkItemConfigService(WorkItemSettings(), editor=None, tools_loaded=False),
            SessionPolicyService(), self.management.policy, backend.modules.sides,
        )
        assert backend.attach is not None
        backend.attach(self.app, self.management)
        self.binding = self.store.create_channel_binding(scope=FeishuScope(app_id, "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user", task_feedback=BindingTaskFeedback(
                completion_mention_enabled=False, progress_card_enabled=cards))
        if cards:
            self.transport.reply_results.append(sent_result("running-card", chat_id="oc_direct"))

    def new_session(self, *between):
        return [{"expect": "session/new", "params": {"cwd": str(self.directory)}}, *between,
                {"reply": "session/new", "result": {"sessionId": "s"}}]

    def message(self, anchor, text="fixture"):
        return self.app.handle_message(FakeMessage(text, message_id=anchor))

    async def until(self, predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)
