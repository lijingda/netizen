from __future__ import annotations

import json
import unittest
from dataclasses import fields, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from netizen_cli.mcp_callers import CallerIdentity
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.ordinary_sessions import BackgroundActivity, ExecutionHostGone
from netizen_cli.runtime.admission import OrdinaryAdmission
from netizen_cli.runtime.execution_host import HostedExecutions
from netizen_cli.runtime.turn_start import StartedTurn
from netizen_cli.schedules.deferred import DeferredRunHandoff
from netizen_cli.schedules.models import ScheduleRule
from netizen_cli.schedules.outcome_mcp import OutcomeMcpRunner, TOOL
from tests.support.channel_fixtures import scheduled_channel_fixture
from tests.support.channel_results import goal_activity_snapshot, sent_result, turn_activity_snapshot
from netizen_cli.runtime.codex.mcp import codex_caller
from tests.support.codex_policy import CODEX_POLICY


class OutcomeToolTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runner = OutcomeMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
        await self.runner.bind()
        self.addAsyncCleanup(self.runner.close)
        self.callback = AsyncMock(return_value={"recorded": True})
        self.runner.attach(self.callback)
        self.runner.open_admission()
        self.meta = {"threadId": "parent", "x-codex-turn-metadata": {"thread_id": "parent", "turn_id": "turn"}}

    async def call(self, meta, **args):
        return await self.runner._call_tool(SimpleNamespace(meta=meta), SimpleNamespace(name=TOOL, arguments=args))

    async def test_exact_mount_tool_schema_and_receipt(self):
        self.assertEqual(self.runner.thread_config(), {"mcp_servers." + self.runner.namespace: {
            "url": self.runner.url, "bearer_token_env_var": next(iter(self.runner.app_server_env)),
            "enabled": True, "enabled_tools": [TOOL], "default_tools_approval_mode": "approve",
        }})
        self.assertFalse(hasattr(self.runner, "config_overrides"))
        tool, = (await self.runner._list_tools(None, None)).tools
        self.assertEqual(tool.name, TOOL)
        self.assertEqual(tool.input_schema, {"type": "object", "properties": {
            "outcome": {"type": "string", "enum": ["succeeded", "failed"]}}, "required": ["outcome"], "additionalProperties": False})
        meta = {**self.meta, "x-codex-turn-metadata": json.dumps(self.meta["x-codex-turn-metadata"])}
        result = await self.call(meta, outcome="succeeded")
        self.assertFalse(result.is_error)
        self.callback.assert_awaited_once_with(source_thread_id="parent", source_turn_id="turn", outcome="succeeded")

    async def test_invalid_arguments_metadata_and_closed_admission(self):
        for args in ({}, {"outcome": None}, {"outcome": []}, {"outcome": "unreported"},
                     {"outcome": "failed", "reason": "reason"}, {"outcome": "failed", "thread_id": "parent"}):
            with self.subTest(args=args):
                result = await self.call(self.meta, **args)
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content["error"]["code"], "invalid_call_context")
                self.assertIn("Do not retry", result.structured_content["error"]["message"])
        for inner in (None, "{", [], {"thread_id": "parent"}, {"turn_id": "turn"},
                      {"thread_id": "other", "turn_id": "turn"}, {"thread_id": "parent", "turn_id": ["turn"]},
                      {"thread_id": "parent", "turn_id": "turn", "subagent_kind": "thread_spawn"},
                      {"thread_id": "parent", "turn_id": "turn", "subagent_kind": []}):
            with self.subTest(inner=inner):
                result = await self.call({"threadId": "parent", "x-codex-turn-metadata": inner}, outcome="failed")
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content["error"]["code"], "invalid_call_context")
        for outer in (None, [], {"x-codex-turn-metadata": self.meta["x-codex-turn-metadata"]}):
            self.assertTrue((await self.call(outer, outcome="failed")).is_error)
        self.runner.close_admission()
        error = (await self.call(self.meta, outcome="failed")).structured_content["error"]
        self.assertEqual(error["code"], "unavailable")
        self.assertIn("later Turn", error["message"])
        self.callback.assert_not_awaited()

    async def test_uncertain_callback_is_not_repeated(self):
        self.callback.side_effect = TimeoutError()
        with self.assertLogs("netizen_cli.schedules.outcome_mcp", "WARNING") as logs:
            result = await self.call(self.meta, outcome="failed")
        self.assertTrue(result.is_error)
        self.assertEqual(result.structured_content["error"]["code"], "outcome_unknown")
        self.assertIn("later Turn", result.structured_content["error"]["message"])
        self.assertEqual(logs.records[0].error_type, "TimeoutError")
        self.callback.assert_awaited_once()


class OutcomeChannelTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        f = self.f = await self.enterAsyncContext(scheduled_channel_fixture())
        plan_id = f.manager_plan("review")
        claim = f.store.schedules.claim_due(plan_id, app_id="app", now=3700)
        f.channel.send_results.append(sent_result("om_root", chat_id="oc_group", thread_id="omt_fresh", root_id="om_root"))
        await f.app.dispatch_scheduled_run(claim)
        request, = f.submissions
        self.binding = request["binding"]
        self.run_id = claim.run.id
        self.thread_id = "native-" + self.run_id

    async def report(self, turn_id, outcome="succeeded", thread=None):
        return await self.f.app.report_run_outcome(
            source_thread_id=thread or self.thread_id, source_turn_id=turn_id, outcome=outcome)

    async def test_decoded_execution_is_rechecked_at_the_outcome_write(self):
        current = "first"
        def decode(meta, use):
            self.assertEqual(use, "report_run_outcome")
            return CallerIdentity(self.thread_id, is_child=meta.get("child", False), execution_id=current)

        runner = OutcomeMcpRunner(CODEX_POLICY, decode_caller=decode)
        async def dispatch(**kwargs):
            self.f.runtime.turn_activity_values[self.binding.id] = turn_activity_snapshot(
                binding_id=self.binding.id, thread_id=self.thread_id, turn_id="replacement")
            return await self.f.app.report_run_outcome(**kwargs)

        callback = AsyncMock(side_effect=dispatch)
        runner.attach(callback)
        runner._admission = True
        params = SimpleNamespace(name=TOOL, arguments={"outcome": "failed"})
        for child, execution in ((True, "first"), (False, None), (False, "first")):
            current = execution
            reply = await runner._call_tool(SimpleNamespace(meta={"child": child}), params)
            self.assertEqual(reply.structured_content["error"]["code"], "invalid_call_context")
        callback.assert_awaited_once_with(source_thread_id=self.thread_id, source_turn_id="first", outcome="failed")
        self.assertNotEqual(self.f.store.schedules.get_run(self.run_id).self_reported_outcome, "failed")
        current = "replacement"
        self.assertFalse((await runner._call_tool(SimpleNamespace(meta={}), params)).is_error)
        self.assertEqual(self.f.store.schedules.get_run(self.run_id).self_reported_outcome, "failed")

    async def test_host_exit_keeps_the_exact_opening_barrier_and_prior_assessment(self):
        self.f.store.schedules.record_self_reported_outcome(self.run_id, self.binding.id, "failed")
        original = self.f.store.schedules.get_run(self.run_id)
        host = HostedExecutions(OrdinaryAdmission(self.f.store, self.fail, "sample"), Mock())
        for session, turn, expected in ((self.thread_id, "later", "held"), ("other", original.initial_turn_id, "held"),
                                         (self.thread_id, original.initial_turn_id, "unknown")):
            generation = host.start_generation()
            host.open(generation, StartedTurn(self.binding.id, session, turn), origin="scheduled")
            host.host_gone(ExecutionHostGone(generation))
            run = self.f.store.schedules.get_run(self.run_id)
            self.assertEqual(run.barrier, expected)
            self.assertEqual((run.phase, run.initial_turn_id, run.self_reported_outcome, run.delivery_state),
                             (original.phase, original.initial_turn_id, "failed", original.delivery_state))
        self.assertEqual(run.error_code, "read_unavailable")

    async def test_agent_initiated_activity_cannot_report_for_its_topic(self):
        original = self.f.store.schedules.get_run(self.run_id)
        snapshot = turn_activity_snapshot(binding_id=self.binding.id, thread_id=self.thread_id, turn_id="agent")
        self.f.runtime.turn_activity_values[self.binding.id] = BackgroundActivity(**{
            field.name: getattr(snapshot, field.name) for field in fields(snapshot)})
        self.assertEqual((await self.report("agent"))["error"]["code"], "invalid_call_context")
        self.assertEqual(self.f.store.schedules.get_run(self.run_id), original)

    async def test_opening_only_assessment_refuses_later_current_execution(self):
        app = self.f.app
        app._policy = replace(app._policy, declaration=replace(app._policy.declaration, opening_only_assessment=True))
        app._modules = replace(app._modules, scheduling=replace(app._modules.scheduling, handoff=DeferredRunHandoff(self.f.store)))
        for execution, outcome in (("turn-initial", "succeeded"), ("followup", "failed")):
            self.f.runtime.turn_activity_values[self.binding.id] = turn_activity_snapshot(
                binding_id=self.binding.id, thread_id=self.thread_id, turn_id=execution)
            result = await self.report(execution, outcome)
            if execution == "turn-initial":
                self.assertTrue(result["recorded"])
            else:
                self.assertEqual(result["error"]["code"], "invalid_call_context")
        self.assertEqual(self.f.store.schedules.get_run(self.run_id).self_reported_outcome, "succeeded")

    async def test_initial_followup_goal_and_deleted_plan_receipts(self):
        for turn_id, outcome in (("turn-initial", "failed"), ("followup", "succeeded")):
            self.f.runtime.turn_activity_values[self.binding.id] = turn_activity_snapshot(
                binding_id=self.binding.id, thread_id=self.thread_id, turn_id=turn_id)
            result = await self.report(turn_id, outcome)
            self.assertEqual(result["task"], {"plan_name": "review", "triggered_at": "1970-01-01T01:01+00:00"})
            self.assertEqual((result["recorded"], result["outcome"]), (True, outcome))
        self.assertEqual((await self.report("turn-initial"))["error"]["code"], "invalid_call_context")
        run = self.f.store.schedules.get_run(self.run_id)
        self.assertEqual(run.self_reported_outcome, "succeeded")
        self.f.store.schedules.delete(run.plan_id, expected_revision=1, request_id="delete")
        self.f.runtime.turn_activity_values.clear()
        self.f.runtime.goal_activity_values[self.binding.id] = replace(
            goal_activity_snapshot(binding_id=self.binding.id), thread_id=self.thread_id)
        result = await self.report("goal-turn-final", "failed")
        self.assertIsNone(result["task"]["plan_name"])
        self.assertEqual(self.f.store.schedules.get_run(self.run_id).self_reported_outcome, "failed")

    async def test_rejects_noncurrent_sources_missing_or_removed_runs(self):
        ordinary = self.f.store.create_channel_binding(scope=FeishuScope("app", "oc_other", ScopeKind.GROUP),
            project_alias="work", creator_id="owner")
        self.f.store.assign_native_thread_id(ordinary.id, "ordinary")
        existing = self.f.store.schedules.create(
            name="follow up", instructions="continue", app_id="app", chat_id="oc_other", project_alias="work",
            schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100), request_id="existing",
            now=100, target_kind="binding", target_binding_id=ordinary.id, session_settings=None, workspace=None)
        self.assertIsNotNone(self.f.store.schedules.claim_due(existing.plan_id, app_id="app", now=160))
        self.f.runtime.turn_activity_values[ordinary.id] = turn_activity_snapshot(
            binding_id=ordinary.id, thread_id="ordinary", turn_id="turn-initial")
        self.f.runtime.side_snapshots["side"] = SimpleNamespace(
            thread_id="side-thread", parent_binding_id=self.binding.id, turn_id="turn-initial")
        for source in ("side-thread", "fork", "other-client", "ordinary"):
            self.assertEqual((await self.report("turn-initial", thread=source))["error"]["code"], "not_scheduled_topic")
        self.assertEqual((await self.report("turn-initial"))["error"]["code"], "invalid_call_context")
        self.f.runtime.turn_activity_values[self.binding.id] = turn_activity_snapshot(
            binding_id=self.binding.id, thread_id=self.thread_id, turn_id="turn-initial")
        self.f.runtime.lifecycle_states[self.binding.id] = "archiving"
        self.assertEqual((await self.report("turn-initial"))["error"]["code"], "invalid_call_context")
        self.f.runtime.lifecycle_states.clear()
        with patch.object(self.f.store.schedules, "record_self_reported_outcome", return_value=False):
            self.assertEqual((await self.report("turn-initial"))["error"]["code"], "run_unavailable")
        self.f.store.schedules.set_run(self.run_id, binding_removed=True)
        self.assertEqual((await self.report("turn-initial"))["error"]["code"], "run_unavailable")
