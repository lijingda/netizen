import asyncio
from unittest.mock import Mock

from netizen_cli.backends import BackendPolicy
from netizen_cli.bindings import BindingStore, BindingTaskFeedback
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.runtime.agy.models import AgyStoredModels
from netizen_cli.runtime.agy.ordinary import AgyOrdinarySessions
from tests.support.channel_fixtures import ChannelFixture, _assembled_channel
from tests.support.channel_messages import FakeMessage
from tests.support.channel_results import sent_result


class AgyChannelFixture:
    """Channel assembly for a test with a temporary scripted ACP peer."""

    async def channel(self, *, cards=False, policy=BackendPolicy("codex")):
        self.store = BindingStore()
        self.addCleanup(self.store.close)
        self.blocked = Mock(return_value=False)
        with self.environment():
            self.runtime = AgyOrdinarySessions(self.store, defaults=ProgressCardSettings,
                blocked_by_lifecycle=self.blocked,
                resources=self.resources)
        f = await self.enterAsyncContext(_assembled_channel(self.directory, self.directory, self.store,
            app_id="cli_test", project_alias="test", fixture_type=ChannelFixture, history=None, ordinary=self.runtime, policy=policy,
            stored_models=AgyStoredModels(self.runtime.process, self.directory / "model-catalog")))
        self.runtime.attach_channel(f.app)
        self.addAsyncCleanup(self.runtime.close)
        self.app, self.transport, self.management = f.app, f.channel, f.management
        self.binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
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
