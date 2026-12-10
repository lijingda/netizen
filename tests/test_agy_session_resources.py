import asyncio
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock

from netizen_cli.builtin_skills import BuiltinSkillError
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.management import CurrentBindingTarget
from netizen_cli.mcp_callers import CallerIdentity
from netizen_cli.mcp_transport import McpEndpoint
from netizen_cli.runtime.agy.session_resources import AgySessionResources
from netizen_cli.schedules.models import ScheduleRule
from netizen_cli.schedules.outcome_mcp import OutcomeMcpRunner, TOOL
from netizen_cli.session_models import SessionModelChanged
from netizen_cli.worktrees.policy import WorkspacePolicy
from tests.test_agy_execution import ERROR, expect_prompt, response
from tests.support.agy_channel import AgyChannelFixture
from tests.test_agy_process import ScriptedAcpTest


def configs(model="a", effort="small"):
    choices = [{"value": "small", "name": "Small"}, {"value": "large", "name": "Large"}]
    return [{"id": "model", "name": "Model", "type": "select", "currentValue": model,
             "options": [{"value": "a", "name": "Alpha"}, {"value": "b", "name": "Beta"}]},
            {"id": "thought_level", "name": "Thinking", "type": "select", "currentValue": effort,
             "options": [{"group": "g", "name": "Group", "options": choices}]},
            {"id": "other", "name": "Other", "type": "boolean", "currentValue": True}]


def config_write(field, value):
    return {"expect": "session/set_config_option", "params": {"configId": field, "value": value, "sessionId": "s"}}


class SessionResourcesTests(AgyChannelFixture, ScriptedAcpTest):
    def scheduled(self, app_id, topic="topic"):
        schedule = ScheduleRule("interval", "UTC", every_minutes=1, anchor=100)
        plan = self.store.schedules.create(workspace=WorkspacePolicy(), name=app_id + topic, instructions="Fixture",
            project_alias="test", app_id=app_id, chat_id="chat", schedule=schedule, request_id=app_id + topic, now=100)
        claim = self.store.schedules.claim_due(plan.plan_id, app_id=app_id, now=160)
        self.store.schedules.set_run(claim.run.id, phase="publishing_topic", root_message_id="root-" + topic, topic_id=topic,
                                     origin_message_id="seed-" + topic)
        return self.store.create_scheduled_binding(run_id=claim.run.id, scope=FeishuScope(app_id, "chat", ScopeKind.TOPIC, topic))

    async def test_new_resume_and_fork_mount_current_instance_resources(self):
        def endpoint(name):
            return McpEndpoint(name, "http://127.0.0.1:1/" + name, (name,), secrets.token_urlsafe(24))

        def mounts(*entries):
            return {"additionalDirectories": [str(self.skill_root)], "mcpServers": [
                {"type": "http", "url": e.url, "name": e.namespace, "headers": [
                    {"name": "Authorization", "value": "Bearer " + e.bearer_token}]} for e in entries]}

        base, outcome = endpoint("ordinary"), endpoint("run")
        self.resources = AgySessionResources((base,), outcome=("cli_test", outcome))
        await self.channel()
        with self.assertRaises(BuiltinSkillError):
            self.resources.for_binding(self.store, self.binding.id)
        with self.assertRaises(BuiltinSkillError):
            await self.resources.prepare_root(self.directory)
        await self.resources.prepare_root(self.skill_root / ".agents" / "skills")
        scheduled = self.scheduled("cli_test")
        cold_run = self.scheduled("cli_test", "cold-topic")
        self.store.assign_native_thread_id(cold_run.id, "cold-run")
        foreign = self.scheduled("foreign")
        self.store.assign_native_thread_id(self.binding.id, "cold")
        self.script({"expect": "session/new", "params": mounts(base, outcome)}, {"reply": "session/new", "result": {"sessionId": "s"}},
                    {"expect": "session/fork", "params": {"sessionId": "s", "cwd": str(self.directory), **mounts(base)}},
                    {"reply": "session/fork", "result": {"sessionId": "child", "configOptions": []}},
                    {"expect": "session/list"}, {"reply": "session/list", "result": {
                        "sessions": [{"sessionId": "cold", "cwd": str(self.directory)}]}},
                    {"expect": "session/resume", "params": {"sessionId": "cold", **mounts(base)}},
                    {"reply": "session/resume", "result": {"configOptions": configs("b")}},
                    {"expect": "session/list"}, {"reply": "session/list", "result": {
                        "sessions": [{"sessionId": "cold-run", "cwd": str(self.directory)}]}},
                    {"expect": "session/resume", "params": {"sessionId": "cold-run", **mounts(base, outcome)}},
                    {"reply": "session/resume", "result": {}},
                    {"expect": "session/new", "params": mounts(base)}, {"reply": "session/new", "result": {"sessionId": "foreign"}})
        async with self.runtime.lock(scheduled.id):
            s = await self.runtime.attach_locked(scheduled.id, self.directory)
            fork = await self.resources.fork(s.connection.client, s.session_id, s.cwd)
            self.assertEqual(fork.session_id, "child")
        async with self.runtime.lock(self.binding.id):
            await self.runtime.attach_locked(self.binding.id, None)
        self.assertEqual(self.runtime.options(self.store.get(self.binding.id)).model.current, "b")
        async with self.runtime.lock(cold_run.id):
            await self.runtime.attach_locked(cold_run.id, None)
        async with self.runtime.lock(foreign.id):
            await self.runtime.attach_locked(foreign.id, self.directory)

    async def test_caller_uses_only_native_metadata_and_live_segment_for_this_call(self):
        await self.channel()
        self.script(*self.new_session(), expect_prompt("one"), {"barrier": "release"}, response("one"))
        owner = asyncio.create_task(self.message("opener"))
        await self.at_barrier()
        meta = {"antigravity.google/conversation_id": "s", "antigravity.google/root_conversation_id": "wrong"}
        caller = self.runtime.caller
        turn = self.runtime.active_turn(self.binding.id).turn_id
        self.assertEqual(caller(meta, "work_item"), CallerIdentity("s", False))
        child = {**meta, "antigravity.google/conversation_id": "child", "antigravity.google/parent_conversation_id": "s"}
        self.assertEqual(caller(child, "work_item"), CallerIdentity("child", True))
        for use in ("schedule", "session"):
            self.assertEqual(caller(child, use).session_id, "child")
        with self.assertRaises(ValueError):
            caller({**meta, "antigravity.google/parent_conversation_id": None}, "work_item")
        runner = OutcomeMcpRunner(decode_caller=caller)
        callback = AsyncMock(return_value={"recorded": True})
        runner.attach(callback)
        runner._admission = True  # Exercise the registered tool handler without opening a listener.
        args = SimpleNamespace(name=TOOL, arguments={"outcome": "succeeded"})
        for bad in (child, {"antigravity.google/root_conversation_id": "s"}, {"arguments": meta}):
            self.assertTrue((await runner._call_tool(SimpleNamespace(meta=bad), args)).is_error)
        self.assertFalse((await runner._call_tool(SimpleNamespace(meta=meta), args)).is_error)
        callback.assert_awaited_once_with(source_thread_id="s", source_turn_id=turn, outcome="succeeded")
        (self.directory / "release").touch()
        await asyncio.wait_for(owner, 4)
        self.assertTrue((await runner._call_tool(SimpleNamespace(meta=meta), args)).is_error)
        self.assertEqual(callback.await_count, 1)

    async def test_session_model_apply_uses_refreshed_options_and_reports_partial_write(self):
        await self.channel()
        self.script({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s", "configOptions": configs()}},
            config_write("model", "b"), {"reply": "session/set_config_option", "result": {"configOptions": configs("b")}},
            config_write("thought_level", "large"), {"reply": "session/set_config_option", "error": ERROR},
            config_write("thought_level", "large"), {"reply": "session/set_config_option", "result": {"configOptions": configs("b", "large")}},
            {"expect": "session/list"}, {"batch": [{"update": {"sessionUpdate": "config_option_update", "configOptions": configs()}},
                {"reply": "session/list", "result": {"sessions": []}}]},
            config_write("thought_level", "large"), "disconnect", {"barrier": "release"}, "exit")
        async with self.runtime.lock(self.binding.id):
            stream = await self.runtime.attach_locked(self.binding.id, self.directory)
        target = CurrentBindingTarget(self.binding.scope_key, self.binding.id)
        view = await self.management.session_model_options(self.binding.id, "s")
        self.assertEqual(tuple(view.fields), ("model", "effort"))
        self.assertEqual(view.fields["effort"].choices, (("small", "Small"), ("large", "Large")))
        async def apply(stamp, model):
            return await self.management.apply_session_models(target, thread_id="s", revisions=(1, 1, 1), stamp=stamp,
                                                             values={"model": model, "effort": "large"})

        receipt = await apply(view.stamp, "b")
        self.assertEqual((receipt.confirmed, receipt.failed, receipt.outcome), (("model",), "effort", "rejected"))
        new_view = await self.management.session_model_options(self.binding.id, "s")
        self.assertEqual(new_view.fields["model"].current, "b")
        with self.assertRaises(SessionModelChanged):
            await apply(view.stamp, "b")
        receipt = await apply(new_view.stamp, "b")
        self.assertEqual((receipt.confirmed, receipt.outcome), (("effort",), "confirmed"))
        self.assertEqual((await self.management.session_model_options(self.binding.id, "s")).fields["effort"].current, "large")
        await stream.connection.client.list_sessions()
        self.assertEqual((await self.management.session_model_options(self.binding.id, "s")).stamp, view.stamp)
        receipt = await asyncio.wait_for(apply(view.stamp, "a"), 4)
        self.assertEqual((receipt.confirmed, receipt.failed, receipt.outcome), ((), "effort", "unknown"))
        remaining = await self.management.session_model_options(self.binding.id, "s")
        self.assertEqual(tuple(remaining.fields), ("model",))
        self.assertIn("/release 再发送 /config", remaining.unavailable_notice)
        self.assertIn(remaining.unavailable_notice, receipt.message)
        self.assertIn("停止后台工作", receipt.message)
        (self.directory / "release").touch()
