import asyncio
import contextlib
import io
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from netizen_cli import cli
from netizen_cli.admin.transport import Request
from netizen_cli.admin.users import AdminUsers
from netizen_cli.backends import BackendPolicy, BackendUnsupported, CapabilityItem, OperationId, instance_backend
from netizen_cli.bindings import BindingStore, BindingTaskFeedback, BindingTurnSettings
from netizen_cli.cli_setup import SetupError, require_agy_available, resolve_setup_backend
from netizen_cli.feishu_app_onboarding import _registration_options
from netizen_cli.domain import FeishuScope, ScheduledConversation, ScheduledOrigin, ScopeKind
from netizen_cli.main import ServiceCore
from netizen_cli.ordinary_sessions import PreparedPrompt
from netizen_cli.projects import ProjectRegistry
from netizen_cli.runtime.agy.process import AgyUnavailable
from netizen_cli.runtime.contracts import ScheduledInitialStartConflict, ScheduledTurnReadError, ThreadCompacting, TurnStartFailed
from netizen_cli.schedules.models import ScheduleRule
from netizen_cli.session_settings import SessionSettings
from netizen_cli.session_views import BackgroundWork
from netizen_cli.settings import Settings
from netizen_cli.lark_app import encode_lark_app
from netizen_cli.worktrees.policy import WorkspacePolicy
from tests.support.channel_cards import elements
from tests.support.channel_messages import FakeChannel, FakeMessage
from tests.support.channel_results import sent_result
from tests.test_agy_catalog import page
from tests.test_agy_execution import ERROR, expect_prompt, response, start_tool, text_update
from tests.test_agy_process import LOGIN_ERROR, ScriptedAcpTest, handshake
from tests.test_agy_session_resources import configs
from tests.test_agy_stored_models import catalogue, write


class AgyAssemblyTests(ScriptedAcpTest):
    async def test_setup_probes_executable_and_handshake_before_root_writes_and_explains_access(self):
        # The peer records reaching a barrier even when it is already released.
        (self.directory / "release").touch()
        unexpected = ({"expect": "session/new"}, {"barrier": "release"}, {"reply": "session/new", "error": LOGIN_ERROR})

        def check_probe(count):
            pids = self.starts()
            self.assertEqual(len(pids), count)
            self.assert_exited(pids[-1])
            self.assertFalse((self.directory / "waiting").exists(), "setup sent session/new")

        root = self.directory / "instance"
        version = handshake()
        version["agentInfo"]["version"] = "1.6.3"
        self.script(result=version, login=unexpected)
        output, errors = io.StringIO(), io.StringIO()
        with self.environment(), patch("netizen_cli.cli_services.ServiceManager") as manager:
            manager.return_value.inspect.return_value = None
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                code = await asyncio.to_thread(cli.main, ["setup", "--backend", "agy", "--root", str(root), "--json"])
            self.assertEqual(code, 1)
            self.assertIn("1.6.4", json.loads(output.getvalue())["reason"])
            self.assertIn("仅所有者本人", errors.getvalue())
            self.assertIn("不要在有其他成员的群聊中启用", errors.getvalue())
            self.assertFalse(root.exists())
            check_probe(1)
            self.script(login=unexpected)
            await asyncio.to_thread(require_agy_available)
            check_probe(2)
            self.executable.rename(self.directory / "missing")
            with self.assertRaisesRegex(SetupError, "找不到 agy"):
                await asyncio.to_thread(require_agy_available)
            self.assertEqual(len(self.starts()), 2)
            (self.directory / "missing").rename(self.executable)
            def helper(module, arguments, **kwargs):
                if module.endswith("feishu_app_onboarding"):
                    self.assertEqual(arguments, ["--backend", "agy"])
                    self.assertIn("Antigravity", _registration_options(None, arguments[1])["app_preset"]["desc"])
                    return {"version": 1, "appId": "cli_test", "appSecret": "fixture"}
                return {"version": 1, "missingScopes": {"tenant": [], "user": []}}

            output = io.StringIO()
            with (patch("netizen_cli.cli_setup._helper", side_effect=helper),
                  contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors)):
                code = await asyncio.to_thread(cli.main, ["setup", "--backend", "agy", "--root", str(root),
                    "--admin-open-id", "ou_owner", "--json"])
            self.assertEqual(code, 0, output.getvalue())
            self.assertEqual(json.loads(output.getvalue())["backend"], "agy")
            manager.return_value.register.assert_called_once()
            check_probe(3)
        self.assertEqual(resolve_setup_backend(root, None), "agy")
        with self.assertRaisesRegex(SetupError, "fixed at setup"):
            resolve_setup_backend(root, "codex")
        self.assertEqual(instance_backend({}), "codex")

    async def test_registered_capabilities(self):
        policy = BackendPolicy("agy")
        self.assertEqual(policy.display_name, "Antigravity")
        self.assertEqual({item.value for item in policy.declaration.items}, {
            "steer", "image-input", "model-status", "context-usage", "background-work", "compact", "quota",
            "active-directory", "session-summary", "conversation-records", "delete", "fork",
            "release", "model-intent", "skill-root", "activity", "blocking-requests", "schedule-topic",
            "schedule-binding", "work-item-tools", "worktrees", "project-delete"})
        self.assertTrue(policy.declaration.opening_only_assessment)
        self.assertTrue(policy.allows(OperationId.DELETE_BINDING))
        self.assertFalse(policy.supports(CapabilityItem.SUBSCRIPTION_STATUS))
        self.assertTrue(BackendPolicy("codex").supports(CapabilityItem.BACKGROUND_WORK))

    async def assembled(self, *steps, session_tools=True, **script_options):
        self.script(*steps, **script_options)
        config = self.directory / "config.yaml"
        project = self.directory / "project"
        project.mkdir()
        config.write_text(json.dumps({"instance": {"backend": "agy", "dataDir": str(self.directory / "state"),
            "projectRoot": str(self.directory)}, "projects": {"test": str(project)}, "adminWeb": {"host": "127.0.0.1"},
            "workItems": {"enabled": True}, "sessionTools": {"enabled": session_tools}}))
        profile = self.directory / "lark-app" / "config.json"
        profile.parent.mkdir(mode=0o700)
        profile.write_bytes(encode_lark_app("cli_test", "fixture"))
        profile.chmod(0o600)
        AdminUsers(self.directory, "cli_test").add_initial("ou_user")
        self.settings = Settings.from_file(config, environment={})
        self.store = BindingStore()
        self.channel = FakeChannel()
        self.channel.update_policy = Mock()
        self.projects = ProjectRegistry(store=self.store, project_root=self.directory, projects=self.settings.projects)
        self.core = ServiceCore(settings=self.settings, channel=self.channel, store=self.store,
            projects=self.projects, instance_root=self.directory)
        with (self.environment(), patch("netizen_cli.main.AsyncCodex", side_effect=AssertionError("unexpected Codex client")),
              patch("netizen_cli.builtin_skills.builtin_skill_root", return_value=self.skill_root / ".agents" / "skills")):
            await self.core.start()
        self.addAsyncCleanup(self.core.close)
        self.core.open_admission()
        return self.core.application, self.core._backend.ordinary

    async def test_native_process_uses_the_bound_admin_listener(self):
        with patch.dict(os.environ, NETIZEN_ADMIN_URL="http://stale:1234"):
            _, runtime = await self.assembled()
            self.assertEqual(os.environ["NETIZEN_ADMIN_URL"], "http://stale:1234")
        _, port = self.core._admin.addresses[0]
        self.assertEqual(runtime.process._published_environment["NETIZEN_ADMIN_URL"], f"http://127.0.0.1:{port}")
        self.assertEqual(runtime.process._published_environment["NETIZEN_ROOT"], str(self.directory))

    async def test_missing_login_warns_at_startup_and_input_retries_from_native(self):
        with self.assertLogs("netizen_cli.main", level="WARNING") as logs:
            app, runtime = await self.assembled(login=self.login(LOGIN_ERROR))
        self.assertIn("没有读到有效的 agy 登录", "".join(logs.output))
        self.assertIsNone(runtime.number)
        self.assertEqual(self.modes(), [None, "1"])
        self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user", task_feedback=BindingTaskFeedback(completion_mention_enabled=False))
        self.script({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
                    expect_prompt("work"), text_update("done"), response("work"), {"expect": "session/cancel"})
        await app.handle_message(FakeMessage("work", message_id="work"))
        self.assertTrue(await runtime.wait_idle(5))
        self.assertEqual(self.channel.replies[-1], ("work", "done"))
        self.assertEqual(self.modes(), [None, "1", None])

    async def test_incompatible_handshake_still_fails_service_start(self):
        invalid = handshake()
        del invalid["agentCapabilities"]["sessionCapabilities"]["resume"]
        with self.assertRaisesRegex(AgyUnavailable, "缺少所需的会话功能"):
            await self.assembled(result=invalid)
        self.assertEqual(self.modes(), [None])

    async def offered_servers(self, *, session_tools):
        _, runtime = await self.assembled(session_tools=session_tools)
        return {e.namespace.rsplit("_", 1)[0]: e.tool_names for e in runtime.resources._endpoints}

    async def test_session_switch_on_offers_the_worktree_tools(self):
        offered = await self.offered_servers(session_tools=True)
        self.assertEqual(offered["netizen_sessions"], ("list_worktrees", "create_worktree"))
        self.assertEqual(offered["netizen_scheduler"], ("cron_manage",))
        self.assertIn("netizen_items", offered)

    async def test_session_switch_off_offers_no_empty_session_server(self):
        offered = await self.offered_servers(session_tools=False)
        self.assertNotIn("netizen_sessions", offered)
        self.assertEqual(offered["netizen_scheduler"], ("cron_manage",))
        self.assertIn("netizen_items", offered)

    async def test_feishu_commands_show_only_available_controls_and_native_effects(self):
        row = {"sessionId": "s", "cwd": str(self.directory / "project"), "title": "原生标题"}
        app, _ = await self.assembled(*catalogue(self.login_cwd), *page(row), login=())
        declaration = self.core._management.policy.declaration

        async def command(text, **location):
            await app.handle_message(FakeMessage(text, message_id=text, **location))
            return self.channel.replies[-1][1]

        help_text = await command("/help")
        self.assertIn(declaration.stop_scope.summary, help_text)
        self.assertIn("查看共享 Antigravity 账号的剩余额度和重置时间", help_text)
        self.assertIn("任务状态、后台工作和上下文用量", help_text)
        for unavailable in ("archived", "速度"):
            self.assertNotIn(unavailable, help_text)
        new = await command("/new", chat_type="group", chat_id="oc_group")
        self.assertTrue(elements(new.card, "form"))
        self.assertNotIn("new_speed", str(new.card))
        directory = (await command("/sessions")).card
        self.assertNotIn("排序", str(directory["header"]))
        self.assertNotIn("已归档", str(directory["body"]))
        self.assertNotIn("/sessions archived", str(directory["body"]))

        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user")
        status = (await command("/status")).card
        self.assertNotIn("会话预览", str(status))
        self.assertIn("后台工作：无", [row["content"] for row in elements(status, "plain_text")])
        buttons = {row["behaviors"][0]["value"]["command"]: row for row in elements(status, "button")}
        self.assertNotIn("archive", buttons)
        self.assertEqual(buttons["stop"]["confirm"]["text"]["content"], declaration.stop_scope.confirmation)
        self.assertEqual(buttons["stop"]["behaviors"][0]["value"]["target_id"], binding.id)
        panel, = elements(status, "collapsible_panel")
        self.assertNotIn("订阅", str(panel["header"]))
        self.store.assign_native_thread_id(binding.id, "s")
        delete = (await command("/delete")).card
        self.assertIn("原生标题", str(delete["body"]))
        self.assertIn(declaration.native_session_label, str(delete["body"]))
        self.assertNotIn("Thread", str(delete["body"]))
        self.assertEqual(delete["header"]["template"], "red")

    async def test_group_form_options_keep_chat_kind(self):
        await self.assembled(*catalogue(self.login_cwd), *catalogue(), login=())
        management = self.core._management
        self.channel.chat_types["oc_group"] = "topic"
        for service in (management.defaults, management.schedules):
            with self.subTest(service=type(service).__name__):
                options = await service.manage({"mode": "options", "chat_id": "oc_group"})
                self.assertEqual(options["chat_kind"], "group")

    async def test_context_usage_and_background_work_on_status_are_scoped_to_the_attachment(self):
        from netizen_cli.session_views import Availability

        usage = {"update": {"sessionUpdate": "usage_update", "used": 13543, "size": 1048576}}
        app, runtime = await self.assembled({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            expect_prompt("work"), start_tool("first"), start_tool("second"), usage, response("work"),
            *page({"sessionId": "s", "cwd": str(self.directory / "project"), "title": "原生标题"}),
            {"expect": "session/list"}, {"reply": "session/list", "error": ERROR},
            {"expect": "session/list"},
            {"batch": [{"update": {"sessionUpdate": "usage_update", "used": 42, "size": 0}},
                       {"reply": "session/list", "result": {"sessions": []}}]}, {"barrier": "exit"}, "exit")
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user")
        context = self.core._management.status_source.context
        background_work = self.core._management.status_source.background_work
        self.assertEqual(context(binding, False).availability, Availability.NOT_APPLICABLE)
        self.assertEqual(await background_work(binding), BackgroundWork(0))
        await app.handle_message(FakeMessage("work", message_id="work"))
        binding = self.store.get(binding.id)
        for anchor, name in (("status", "原生标题"), ("status-error", "暂不可用")):
            with self.subTest(anchor=anchor):
                await app.handle_message(FakeMessage("/status", message_id=anchor))
                status = self.channel.replies[-1][1].card
                self.assertIn(f"名称：{name}", str(status["header"]))
                self.assertNotIn("会话预览", str(status))
                self.assertIn("13,543 / 1,048,576 tokens", str(status))
                self.assertIn("后台工作：2 项在运行", [row["content"] for row in elements(status, "plain_text")])
        self.assertEqual(await background_work(replace(binding, id="other")), BackgroundWork(0))
        self.assertEqual(await background_work(replace(binding, native_thread_id="unattached")), BackgroundWork(0))
        self.assertFalse(context(binding, True).previous_turn)
        await runtime.attached["s"].connection.client.list_sessions()
        self.assertEqual((context(binding, False).usage.used_tokens, context(binding, False).usage.context_window_tokens),
                         (42, None))
        (self.directory / "exit").touch()
        async with asyncio.timeout(5):
            while runtime.number is not None:
                await asyncio.sleep(0.01)
        self.script(*page({"sessionId": "s", "cwd": str(self.directory / "project")}),
                    {"expect": "session/resume"}, {"reply": "session/resume", "result": {}},
                    {"expect": "session/cancel"})
        await runtime.acquire_generation()
        self.assertEqual(await background_work(binding), BackgroundWork(0))
        self.assertEqual(context(binding, False).availability, Availability.UNOBSERVED)
        await runtime.activate_exact(binding.id)
        self.assertEqual(await background_work(binding), BackgroundWork(0))
        self.assertEqual(context(binding, False).availability, Availability.UNOBSERVED)

    async def test_cold_resume_keeps_early_commands_only_for_the_successful_attachment(self):
        row = {"sessionId": "s", "cwd": str(self.directory / "project")}
        commands = {"update": {"sessionUpdate": "available_commands_update",
                               "availableCommands": [{"name": "compact", "description": "Compact"}]}}
        app, runtime = await self.assembled(
            *page(row), {"expect": "session/resume"},
            {"batch": [{"update": {"sessionUpdate": "usage_update", "used": 42, "size": 100}},
                       {"reply": "session/resume", "error": {"code": -32603, "message": "rejected"}}]},
            *page(row), {"expect": "session/resume"},
            {"batch": [commands, {"session": "other", "update": {"sessionUpdate": "available_commands_update",
                                                                  "availableCommands": []}},
                       {"reply": "session/resume", "result": {}}]},
            {"expect": "session/prompt", "as": "compact", "params": {"sessionId": "s",
                "prompt": [{"type": "text", "text": "/compact"}]}}, response("compact"), {"expect": "session/cancel"})
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user")
        self.store.assign_native_thread_id(binding.id, "s")
        await app.handle_message(FakeMessage("/compact", message_id="rejected"))
        self.assertIn("未接受", str(self.channel.replies[-1]))
        self.assertFalse(runtime.pending_metadata)
        self.assertFalse(runtime.attached)
        await app.handle_message(FakeMessage("/compact", message_id="retry"))
        self.assertTrue(await runtime.wait_idle(5))
        self.assertFalse(runtime.pending_metadata)
        self.assertIsNone(runtime.attached["s"].metadata.context_usage)
        self.assertEqual(self.channel.replies[-1], ("retry", "会话上下文压缩已完成。"))

    async def test_native_compaction_reserves_the_session_and_suppresses_ordinary_display(self):
        row = {"sessionId": "s", "cwd": str(self.directory / "project")}
        commands = {"update": {"sessionUpdate": "available_commands_update",
                               "availableCommands": [{"name": "compact", "description": "Compact"}]}}
        app, runtime = await self.assembled(*page(row), {"expect": "session/resume"},
            {"batch": [{"reply": "session/resume", "result": {}}, commands]},
            {"expect": "session/prompt", "as": "compact", "params": {"sessionId": "s",
                "prompt": [{"type": "text", "text": "/compact"}]}},
            text_update("hidden"), {"barrier": "finish"}, response("compact"))
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user")
        await app.handle_message(FakeMessage("/compact", message_id="compact"))
        self.assertIn("尚未", str(self.channel.replies[-1]))
        self.store.assign_native_thread_id(binding.id, "s")
        await app.handle_message(FakeMessage("/compact", message_id="compact"))
        await self.at_barrier()
        self.assertTrue(runtime.is_compacting(binding.id))
        self.assertTrue(runtime.lifecycle.snapshot(binding.id).compacting)
        self.assertIsNone(runtime.active_turn(binding.id))
        self.assertIn("已开始压缩当前 Antigravity 会话", str(self.channel.replies[-1]))
        for message, reason in (("a prompt", "暂不接受新消息"), ("/config", "不能修改会话配置"),
                                ("/stop", "请等待压缩完成"), ("/compact", "已经在压缩")):
            await app.handle_message(FakeMessage(message, message_id=message))
            self.assertIn(reason, str(self.channel.replies[-1]), message)
        (self.directory / "finish").touch()
        self.assertTrue(await runtime.wait_idle(5))
        await runtime._delivery.drain()
        self.assertEqual(self.channel.replies[-1], ("compact", "会话上下文压缩已完成。"))
        self.assertFalse(runtime.is_compacting(binding.id))
        self.assertFalse(self.channel.reactions or self.channel.send_calls or self.channel.updates)

    async def test_compaction_requires_the_latest_command_list_and_an_idle_segment(self):
        commands = {"update": {"sessionUpdate": "available_commands_update", "availableCommands": []}}
        app, runtime = await self.assembled({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            expect_prompt("work"), {"barrier": "answer"}, response("work"),
            {"expect": "session/list"}, {"batch": [commands, {"reply": "session/list", "result": {"sessions": []}}]})
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user")
        work = asyncio.create_task(app.handle_message(FakeMessage("work", message_id="work")))
        await self.at_barrier()
        await app.handle_message(FakeMessage("/compact", message_id="compact"))
        self.assertIn("不能压缩", str(self.channel.replies[-1]))
        (self.directory / "answer").touch()
        await work
        with patch("netizen_cli.runtime.agy.ordinary.COMMAND_LIST_TIMEOUT", 0.03):
            await app.handle_message(FakeMessage("/compact", message_id="compact"))
        self.assertIn("尚未报告可用命令", str(self.channel.replies[-1]))
        await runtime.attached["s"].connection.client.list_sessions()
        await app.handle_message(FakeMessage("/compact", message_id="compact"))
        self.assertIn("当前不支持压缩", str(self.channel.replies[-1]))
        self.assertFalse(runtime.is_compacting(binding.id))

    async def assembled_compaction(self, *steps):
        row = {"sessionId": "s", "cwd": str(self.directory / "project")}
        commands = {"update": {"sessionUpdate": "available_commands_update",
                               "availableCommands": [{"name": "compact", "description": "Compact"}]}}
        app, runtime = await self.assembled(*page(row), {"expect": "session/resume"},
            {"batch": [{"reply": "session/resume", "result": {}}, commands]}, *steps)
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user")
        self.store.assign_native_thread_id(binding.id, "s")
        return app, runtime, binding

    async def test_compaction_errors_release_the_binding_while_the_process_is_alive(self):
        app, runtime, binding = await self.assembled_compaction(
            expect_prompt("cancelled"), response("cancelled", "cancelled"),
            expect_prompt("rejected"), {"reply": "rejected", "error": {"code": -32603, "message": "quota exhausted",
                                                                       "data": {"private": "never expose"}}},
            expect_prompt("malformed"), {"reply": "malformed", "result": {}},
            expect_prompt("next"), text_update("still running"), response("next"), {"expect": "session/cancel"})
        for reason in ("agy 以 cancelled 结束", "quota exhausted", "无法确认压缩结果。"):
            await app.handle_message(FakeMessage("/compact", message_id=reason))
            self.assertTrue(await runtime.wait_idle(5))
            self.assertIn(reason, self.channel.replies[-1][1])
            self.assertNotIn("never expose", self.channel.replies[-1][1])
            self.assertFalse(runtime.is_compacting(binding.id))
        await app.handle_message(FakeMessage("work", message_id="next"))
        await runtime._delivery.drain()
        self.assertEqual(dict(self.channel.replies)["next"].markdown, "still running")
        self.assertEqual(len(self.starts()), 1)

    async def test_compaction_login_rejection_marks_the_attached_process(self):
        app, runtime, _ = await self.assembled_compaction(
            expect_prompt("compact"), {"reply": "compact", "error": LOGIN_ERROR}, {"expect": "session/cancel"})
        await app.handle_message(FakeMessage("/compact", message_id="compact"))
        self.assertTrue(await runtime.wait_idle(5))
        self.assertIn("Authentication required", self.channel.replies[-1][1])
        self.assertEqual(runtime.process.generation_to_replace(), 1)
        self.assertEqual(self.modes(), [None])

    async def test_lost_prompt_stream_ends_the_child_and_both_sessions_work_afterwards(self):
        app, runtime = await self.assembled(
            {"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            expect_prompt("opening"), "disconnect")
        for chat_id in ("oc_direct", "oc_other"):
            self.store.create_channel_binding(scope=FeishuScope("cli_test", chat_id, ScopeKind.DIRECT),
                project_alias="test", creator_id="ou_user", task_feedback=BindingTaskFeedback(completion_mention_enabled=False))

        pid, = self.starts()
        generation = runtime.number
        await asyncio.wait_for(app.handle_message(FakeMessage("work", message_id="opening")), 5)
        self.assertIsNotNone(runtime.active_turn(runtime.attached["s"].binding_id))
        await asyncio.wait_for(runtime.process.wait_for_exit(generation), 5)
        self.assert_exited(pid)
        self.assertEqual(self.starts(), [pid])
        await runtime._delivery.drain()
        self.assertEqual(self.channel.replies, [("opening", "执行进程已退出，本次执行的结果未知。")])

        row = {"sessionId": "s", "cwd": str(self.directory / "project")}
        self.script(*page(row), {"expect": "session/resume", "params": row}, {"reply": "session/resume", "result": {}},
            expect_prompt("next"), text_update("resumed"), response("next"),
            {"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "other"}},
            expect_prompt("other", "other"), text_update("also works", "other"), response("other"),
            {"expect": "session/cancel"}, {"expect": "session/cancel"})
        async with asyncio.timeout(5):
            await app.handle_message(FakeMessage("continue", message_id="next"))
            await app.handle_message(FakeMessage("hello", message_id="other", chat_id="oc_other"))
            await runtime._delivery.drain()
        self.assertCountEqual(self.channel.replies[1:], [("next", "resumed"), ("other", "also works")])
        self.assertEqual(len(self.starts()), 2)

    async def test_compaction_transport_loss_holds_only_its_binding_until_confirmed_exit(self):
        app, runtime, binding = await self.assembled_compaction(
            expect_prompt("compact"), {"barrier": "parallel"},
            {"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "other"}},
            expect_prompt("parallel", "other"), text_update("parallel answer", "other"), response("parallel"),
            {"barrier": "disconnect"}, "disconnect")
        other = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_other", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user")
        client = (await runtime.acquire_generation()).client
        prompt = client.prompt
        disconnected = asyncio.Event()

        async def observe_loss(**params):
            try:
                return await prompt(**params)
            except (ConnectionError, EOFError):
                disconnected.set()
                raise

        with patch.object(client, "prompt", side_effect=observe_loss):
            await app.handle_message(FakeMessage("/compact", message_id="compact"))
            await self.at_barrier()
            (self.directory / "parallel").touch()
            await app.handle_message(FakeMessage("work", message_id="parallel", chat_id="oc_other"))
            await runtime._delivery.drain()
            (self.directory / "disconnect").touch()
            await asyncio.wait_for(disconnected.wait(), 5)
        self.assertEqual(dict(self.channel.replies)["parallel"].markdown, "parallel answer")
        self.assertTrue(runtime.is_compacting(binding.id))
        with self.assertRaises(ThreadCompacting):
            await runtime.capture_submission_admission(binding.id)
        await runtime.capture_submission_admission(other.id)
        notices = [body for anchor, body in self.channel.replies if anchor == "compact"]
        self.assertEqual(len(notices), 1)
        self.assertIn("已开始压缩", notices[0])

        self.script(*page({"sessionId": "s", "cwd": str(self.directory / "project")}),
            {"expect": "session/resume"}, {"reply": "session/resume", "result": {}},
            expect_prompt("resumed"), text_update("resumed answer"), response("resumed"), {"expect": "session/cancel"})
        pid, = self.starts()
        self.assertTrue(await runtime.wait_idle(5))
        self.assert_exited(pid)
        self.assertEqual(self.starts(), [pid])
        self.assertEqual(self.channel.replies[-1], ("compact", "会话上下文压缩未完成：执行进程已退出，压缩结果未知。"))
        self.assertFalse(runtime.is_compacting(binding.id))
        await runtime.capture_submission_admission(other.id)
        await app.handle_message(FakeMessage("continue", message_id="resumed"))
        await runtime._delivery.drain()
        self.assertEqual(dict(self.channel.replies)["resumed"].markdown, "resumed answer")

    async def test_usage_reads_one_bounded_native_snapshot_each_time(self):
        app, _ = await self.assembled()
        calls = self.directory / "usage-calls"
        self.assertFalse(calls.exists())
        output = self.directory / "usage-output"
        mode = self.directory / "usage-mode"
        mode.write_text("ok")
        buckets = [{"window": "other", "remaining_fraction": 1}, {"window": "5h", "remaining_fraction": 0.75},
                   {"window": "weekly", "remaining_fraction": 0.4, "reset_time": "2026-12-14T03:03:07Z"},
                   {"window": "5h", "remaining_fraction": True}, {"window": "weekly", "remaining_fraction": 2},
                   {"window": "5h", "remaining_fraction": 0, "reset_time": "2026-12-14T03:03:07"}]
        groups = [{"name": name, "description": "", "buckets": [dict(item, id="test", name="window") for item in buckets]}
                  for name in ("First group", "Second group")]
        document = json.dumps({"conversation_id": "", "response": "private response", "command": {"data": {"groups": groups}}})
        output.write_text(document.ljust(1024 * 1024))
        await app.handle_message(FakeMessage("/usage", message_id="quota"))
        card = self.channel.replies[-1][1].card
        self.assertEqual(card["header"]["title"]["content"], "Antigravity 账号额度")
        body = card["body"]["elements"][0]["content"]
        for label in ("First group", "Second group"):
            self.assertIn(label, body)
        for label in ("5 小时额度", "每周额度", "剩余 75%", "剩余 40%", "重置时间：未提供", "1797217387000"):
            self.assertEqual(body.count(label), 6 if label.isdigit() else 2, label)
        self.assertNotIn("private response", body)
        failures = [("nonzero", document), ("ok", "invalid json"), ("ok", '{"command":{"data":{"groups":[]}}}'),
                    ("ok", '{"command":{"data":{"groups":[{"name":"x","buckets":[{"window":"unknown"}]}]}}}'),
                    ("large", ""), ("wait", "")]
        for attempt, (case, payload) in enumerate(failures, 2):
            mode.write_text(case)
            output.write_text(payload)
            with patch("netizen_cli.runtime.agy.quota.READ_TIMEOUT", 0.3 if case == "wait" else 5):
                await app.handle_message(FakeMessage("/usage", message_id=case))
            self.assertIn("账号额度暂不可用。请确认服务使用的 Antigravity 已登录", self.channel.replies[-1][1])
            pids = calls.read_text().splitlines()
            self.assertEqual(len(pids), attempt)
            self.assert_exited(int(pids[-1]))
        mode.write_text("ok")
        groups[0]["name"] = ""
        output.write_text(json.dumps({"command": {"data": {"groups": groups[:1]}}}))
        await app.handle_message(FakeMessage("/usage", message_id="unnamed"))
        self.assertIn("**Antigravity**", self.channel.replies[-1][1].card["body"]["elements"][0]["content"])

    async def test_session_lists_offer_idle_stop_only_while_attached(self):
        row = {"sessionId": "s", "cwd": str(self.directory / "project")}
        cancel = {"expect": "session/cancel", "params": {"sessionId": "s"}}
        app, runtime = await self.assembled(*page(row), *page(row), *page(row), {"expect": "session/resume"},
            {"reply": "session/resume", "result": {}}, expect_prompt("opening"),
            {"update": {"sessionUpdate": "usage_update", "used": 32, "size": 128}}, response("opening"),
            *page(row), *page(row), cancel, {"barrier": "canceled"}, cancel)
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user")
        self.store.assign_native_thread_id(binding.id, "s")
        admin = self.core._admin
        member, = admin._auth.users.list()
        token = admin._auth.issue_session(member.identity, source_ip="127.0.0.1", expected_add_revision=member.add_revision).token
        address = admin.addresses[0]
        headers = ((b"Host", f"127.0.0.1:{address[1]}".encode()), (b"Cookie", f"{admin.application._session_cookie}={token}".encode()))
        async def get(path):
            return await admin.application.handle(Request(b"GET", path.encode(), b"1.1", headers, b"", ("127.0.0.1", 1234), address, "list"))
        page_html = await get("/sessions/ordinary")
        self.assertIn(b'data-no-creation-time="active"', page_html.body)
        self.assertIn(b'id="diagnostics-codex-binding" hidden', page_html.body)
        self.assertEqual((await get("/api/v1/sessions?createdFrom=2020-01-01T00:00:00Z")).status, 400)
        async def listed():
            result = await get("/api/v1/sessions")
            self.assertEqual(result.status, 200, result.body)
            return json.loads(result.body)["items"][0]
        async def stop_buttons():
            await app.handle_message(FakeMessage("/sessions", message_id="list"))
            return [button for button in elements(self.channel.replies[-1][1].card, "button")
                    if button["text"]["content"].startswith("停止")]

        async def context_window():
            result = await get(f"/api/v1/runtime-snapshots?bindingIds={binding.id}")
            self.assertEqual(result.status, 200, result.body)
            return json.loads(result.body)["bindings"][0]["contextWindow"]

        self.assertIsNone(await context_window())
        cold = await listed()
        self.assertNotIn("observedModel", cold)
        self.assertNotIn("stop", cold["actions"])
        self.assertEqual(await stop_buttons(), [])
        self.assertFalse(runtime.attached)
        options = await get(f"/api/v1/sessions/options?bindingId={binding.id}&threadId=s")
        self.assertEqual(options.status, 400)
        self.assertFalse(runtime.attached)

        await app.handle_message(FakeMessage("work", message_id="opening"))
        await runtime._delivery.drain()
        button, = await stop_buttons()
        self.assertEqual(button["text"]["content"], "停止后台工作")
        self.assertEqual(button["confirm"]["text"]["content"], self.core._management.policy.declaration.stop_scope.confirmation)
        self.assertEqual(await context_window(), {"usedTokens": 32, "contextWindowTokens": 128})
        attached = await listed()
        self.assertEqual(attached["idleStopLabel"], button["text"]["content"])
        grant = attached["actions"]["stop"]
        payload = {k: grant[k] for k in ("target", "csrfToken", "actionToken")}
        post_headers = headers + ((b"Origin", f"http://127.0.0.1:{address[1]}".encode()), (b"Content-Type", b"application/json"))
        result = await admin.application.handle(Request(b"POST", b"/api/v1/sessions/stop", b"1.1", post_headers,
            json.dumps(payload).encode(), ("127.0.0.1", 1234), address, "stop"))
        self.assertEqual(result.status, 200, result.body)
        self.assertEqual(json.loads(result.body)["disposition"], "sent-unconfirmed")
        await self.at_barrier()
        (self.directory / "canceled").touch()

    async def test_terminal_during_shutdown_keeps_its_normal_card(self):
        app, runtime = await self.assembled({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            expect_prompt("opening"), {"expect": "session/cancel", "params": {"sessionId": "s"}}, response("opening", "cancelled"))
        self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user",
            task_feedback=BindingTaskFeedback(progress_card_enabled=True, completion_mention_enabled=False))
        self.channel.reply_results.append(sent_result("running-card", chat_id="oc_direct"))
        async with asyncio.timeout(8):
            owner = asyncio.create_task(app.handle_message(FakeMessage("work", message_id="opening")))
            while not self.channel.replies:
                await asyncio.sleep(0.01)
            await self.core.close()
            await owner
        (mid, card), = self.channel.updates
        self.assertEqual(mid, "running-card")
        self.assertIn("任务已中断", str(card))
        self.assertNotIn("结果未知", str((self.channel.updates, self.channel.replies)))

    async def shutdown_with_pending_typing(self, *, expire):
        app, runtime = await self.assembled({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            expect_prompt("opening"), {"expect": "session/cancel"}, response("opening", "cancelled"))
        self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user",
            task_feedback=BindingTaskFeedback(progress_card_enabled=True, completion_mention_enabled=False))
        self.channel.reply_results.append(sent_result("running-card", chat_id="oc_direct"))
        typing, release, published, draining, unknown = (asyncio.Event() for _ in range(5))
        add, reply, wait = self.channel.add_reaction, self.channel.reply, runtime.wait_idle
        results = []

        async def gated_add(anchor, emoji):
            if emoji == "Typing":
                typing.set()
                await release.wait()
            return await add(anchor, emoji)

        async def record_reply(message, content, opts=None):
            result = await reply(message, content, opts)
            if "结果未知" in str(content):
                unknown.set()
            published.set()
            return result

        async def wait_idle(timeout):
            await owner  # The cancelled prompt handed off its terminal while Typing is still blocked.
            draining.set()
            results.append(await wait(0 if expire else timeout))
            return results[-1]

        with (patch.object(self.channel, "add_reaction", gated_add), patch.object(self.channel, "reply", record_reply),
              patch.object(runtime, "wait_idle", wait_idle)):
            async with asyncio.timeout(8):
                owner = asyncio.create_task(app.handle_message(FakeMessage("work", message_id="opening")))
                await typing.wait()
                await published.wait()
                closing = asyncio.create_task(self.core.close())
                try:
                    await draining.wait()
                    if expire:
                        await unknown.wait()
                    else:
                        self.assertEqual(results, [])
                finally:
                    release.set()
                    await closing
        self.assertEqual(results, [not expire])
        notices = [(anchor, text) for anchor, text in self.channel.replies if isinstance(text, str)]
        if expire:
            self.assertIn("结果未知", str(self.channel.updates))
            self.assertIn(("opening", "服务正在停止，本次执行的结果未知。"), notices)
        else:
            (mid, card), = self.channel.updates
            self.assertEqual(mid, "running-card")
            self.assertIn("任务已中断", str(card))
            self.assertEqual(notices, [])

    async def test_shutdown_drains_terminal_waiting_on_typing(self):
        await self.shutdown_with_pending_typing(expire=False)

    async def test_shutdown_reports_unknown_when_typing_exceeds_budget(self):
        await self.shutdown_with_pending_typing(expire=True)

    async def test_service_message_opens_and_delivers_and_closed_tools_cannot_write(self):
        app, runtime = await self.assembled({"expect": "session/new", "params": {"additionalDirectories": [str(self.skill_root)]}},
            {"reply": "session/new", "result": {"sessionId": "synthetic", "configOptions": configs()}},
            expect_prompt("user", "synthetic"), {"barrier": "answer"},
            text_update("synthetic result", session="synthetic"), response("user"),
            {"expect": "session/cancel", "params": {"sessionId": "synthetic"}})
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user", task_feedback=BindingTaskFeedback(completion_mention_enabled=False))
        for name in ("archive", "goal", "skills"):
            await app.handle_message(FakeMessage("/" + name, message_id=name))
            self.assertRegex(str(self.channel.replies[-1]), "不支持|未知命令")
        self.assertIsNone(self.store.get(binding.id).native_thread_id)
        with self.assertRaises(BackendUnsupported):
            self.core._management.policy.require(OperationId.GENERATE_NAME)
        self.assertEqual(set(self.core._mcp), {"session", "schedule", "work-item", "outcome"})
        self.assertNotIn("create_thread", self.core._mcp["work-item"]._mcp.instructions)
        self.assertNotIn("follow-up", self.core._mcp["outcome"]._mcp.instructions)
        self.assertNotIn("Codex", self.core._mcp["schedule"]._mcp.instructions)
        session = self.core._mcp["session"]
        self.assertCountEqual(session.endpoint.tool_names, ["list_worktrees", "create_worktree"])
        forbidden = await session._call_tool(SimpleNamespace(meta={}),
            SimpleNamespace(name="create_thread", arguments={}))
        self.assertEqual(forbidden.structured_content["error"]["code"], "backend_unsupported")
        task = asyncio.create_task(app.handle_message(FakeMessage("task", message_id="message")))
        await self.at_barrier()
        self.assertEqual(runtime.active_turn(binding.id).thread_id, "synthetic")
        self.assertEqual(runtime.turn_progress(binding.id).thread_id, "synthetic")
        materialized = self.store.get(binding.id)
        model = await self.core._management.status_source.model(materialized)
        self.assertEqual((model.model.value, model.effort.value, model.speed), ("Alpha", "Small", None))
        self.assertEqual(model.model.source, "会话配置")
        self.assertEqual(model.effort.source, model.model.source)
        (self.directory / "answer").touch()
        await asyncio.wait_for(task, 5)
        await runtime._delivery.drain()
        self.assertEqual(self.channel.replies[-1], ("message", "synthetic result"))
        self.assertEqual(self.store.get(binding.id).native_thread_id, "synthetic")
        self.assertIsNone(runtime.active_turn(binding.id))
        self.assertIsNotNone(app.blocking_requests)
        await self.core.close()
        self.assert_exited(self.starts()[0])

    async def check_steer_receipt(self, *, fallback=False, rejected=False, cancel=False):
        reply = {"reply": "steer", "error": ERROR} if rejected else response("steer")
        app, runtime = await self.assembled(
            {"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            expect_prompt("open"), expect_prompt("steer"), response("open"), {"barrier": "finish"},
            text_update("result"), reply, {"expect": "session/cancel"})
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user", task_feedback=BindingTaskFeedback(completion_mention_enabled=False))
        if fallback:
            self.channel.fail_once_reaction_on = "OnIt"
        add = self.channel.add_reaction
        opened, attempted, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def add_reaction(anchor, emoji):
            if emoji == "Typing":
                opened.set()
            if emoji == "OnIt":
                attempted.set()
                if cancel:
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()
            return await add(anchor, emoji)

        def check_display():
            self.assertEqual([r for r in self.channel.reactions if r[1] == "OnIt"],
                             [] if cancel else [("steer", "OnIt")])
            self.assertEqual(self.channel.replies.count(("steer", "已接收调整。")), int(fallback))

        with (patch.object(self.channel, "add_reaction", add_reaction),
              patch.object(app, "handle_ordinary_completion", wraps=app.handle_ordinary_completion) as complete):
            async with asyncio.timeout(8), asyncio.TaskGroup() as group:
                opening = group.create_task(app.handle_message(FakeMessage("work", message_id="open")))
                await opened.wait()
                steer = group.create_task(app.handle_message(FakeMessage("adjust", message_id="steer")))
                try:
                    await self.at_barrier()
                    await opening
                    await attempted.wait()
                    self.assertFalse(steer.done())
                    self.assertEqual(runtime.turn_progress(binding.id).steer_count, 1)
                    check_display()
                    if cancel:
                        steer.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await steer
                        self.assertTrue(stopped.is_set())
                finally:
                    (self.directory / "finish").touch()
            self.assertTrue(await runtime.wait_idle(5))
            complete.assert_awaited_once()
            self.assertEqual(complete.await_args.args[0].activity.steer_count, 1)
        check_display()
        self.assertEqual(self.channel.replies.count(("steer", "synthetic rejection")), int(rejected))

    async def test_steer_receipt_and_count_precede_own_reply_once(self):
        await self.check_steer_receipt()

    async def test_steer_receipt_reaction_failure_falls_back_once(self):
        with self.assertLogs("netizen_cli.channel_app", level="ERROR"):
            await self.check_steer_receipt(fallback=True)

    async def test_steer_receipt_does_not_suppress_later_rejection(self):
        await self.check_steer_receipt(rejected=True)

    async def test_steer_receipt_task_is_joined_on_caller_cancellation(self):
        await self.check_steer_receipt(cancel=True)

    async def test_rejected_model_prevents_scheduled_prompt_and_reports_native_reason(self):
        await self.assembled({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "native"}},
            {"expect": "session/set_config_option", "params": {"sessionId": "native", "configId": "model", "value": "obsolete"}},
            {"reply": "session/set_config_option", "error": {"code": -32602, "message": "Unknown fixture model"}},
            {"expect": "session/close", "params": {"sessionId": "native"}}, {"reply": "session/close", "result": {}})
        self.channel.send_results.append(sent_result("root", chat_id="chat", root_id="root", thread_id="topic"))
        plan = self.store.schedules.create(name="plan", instructions="work", project_alias="test",
            workspace=WorkspacePolicy(), session_settings=SessionSettings(BindingTurnSettings("obsolete", "large", "default")),
            app_id="cli_test", chat_id="chat", schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
            request_id="rejection", now=100)
        claim = self.store.schedules.claim_due(plan.plan_id, app_id="cli_test", now=160)
        scheduler = self.core._scheduler
        scheduler._dispatch_claim(claim)
        await scheduler._dispatches[claim.run.id][1]
        run = self.store.schedules.get_run(claim.run.id)
        self.assertEqual((run.barrier, run.error_code, run.initial_turn_id), ("released", "input_rejected", None))
        self.assertIn("Unknown fixture model", str(self.channel.replies))
        self.assertIn("/config", str(self.channel.replies))

    async def test_cancelled_scheduled_model_write_releases_run_and_next_input_materializes_afresh(self):
        pending, _ = write("model", "b", session="provisional")
        app, runtime = await self.assembled(
            {"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "provisional"}},
            pending, {"barrier": "cancel-opener"},
            {"receive": [{"cancel_request": "session/set_config_option"}, {"method": "session/close", "params": {"sessionId": "provisional"}}]},
            {"reply": "session/close", "result": {}},
            {"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "fresh"}},
            *write("model", "b", session="fresh"), expect_prompt("human", "fresh"), response("human"),
            {"expect": "session/cancel", "params": {"sessionId": "fresh"}})
        settings = SessionSettings(BindingTurnSettings("b", "small", "default"))
        plan = self.store.schedules.create(workspace=WorkspacePolicy(), name="plan", instructions="work", project_alias="test",
            session_settings=settings, app_id="cli_test", chat_id="chat",
            schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100), request_id="cancel", now=100)
        run_id = self.store.schedules.claim_due(plan.plan_id, app_id="cli_test", now=160).run.id
        self.store.schedules.set_run(run_id, phase="publishing_topic", root_message_id="root", topic_id="topic", origin_message_id="seed")
        binding = self.store.create_scheduled_binding(run_id=run_id, scope=FeishuScope("cli_test", "chat", ScopeKind.TOPIC, "topic"),
                                                      session_settings=settings)
        task = asyncio.create_task(runtime.submit_initial(run_id=run_id, binding=binding, cwd=self.directory, input="scheduled",
            owner_id="scheduler", origin=ScheduledOrigin("cli_test", "chat", "seed", ScheduledConversation("topic"), plan.plan_id, run_id)))
        await self.at_barrier()
        self.assertIsNone(self.store.get(binding.id).native_thread_id)
        task.cancel()
        (self.directory / "cancel-opener").touch()
        with self.assertRaises(asyncio.CancelledError):
            await task
        run = self.store.schedules.get_run(run_id)
        self.assertEqual((run.barrier, run.error_code, run.initial_turn_id), ("released", "input_rejected", None))
        self.assertIsNone(self.store.get(binding.id).native_thread_id)
        await app.handle_message(FakeMessage("human input", message_id="human", chat_id="chat", chat_type="group", thread_id="topic"))
        self.assertEqual(self.store.get(binding.id).native_thread_id, "fresh")

    async def test_scheduled_opening_requires_held_reservation_before_registering_new_session(self):
        _, runtime = await self.assembled(
            {"expect": "session/new"}, {"barrier": "release"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            {"expect": "session/close", "params": {"sessionId": "s"}}, {"reply": "session/close", "result": {}})
        plan = self.store.schedules.create(workspace=WorkspacePolicy(), name="plan", instructions="work", project_alias="test",
            app_id="cli_test", chat_id="chat", schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
            request_id="scheduled", now=100)
        run_id = self.store.schedules.claim_due(plan.plan_id, app_id="cli_test", now=160).run.id
        self.store.schedules.set_run(run_id, phase="publishing_topic", root_message_id="root", topic_id="topic", origin_message_id="seed")
        binding = self.store.create_scheduled_binding(run_id=run_id, scope=FeishuScope("cli_test", "chat", ScopeKind.TOPIC, "topic"))
        task = asyncio.create_task(runtime.submit_initial(run_id=run_id, binding=binding, cwd=self.directory, input="scheduled",
            owner_id="scheduler", origin=ScheduledOrigin("cli_test", "chat", "seed", ScheduledConversation("topic"), plan.plan_id, run_id)))
        await self.at_barrier()
        self.store.schedules.set_run(run_id, barrier="unknown", error_code="initial_start_unknown")
        client = (await runtime.process.acquire()).client
        with patch.object(client, "prompt") as prompt, patch.object(client, "close_session", wraps=client.close_session) as close:
            (self.directory / "release").touch()
            with self.assertRaises(ScheduledInitialStartConflict):
                await asyncio.wait_for(task, 4)
            prompt.assert_not_called()
            close.assert_called_once_with(session_id="s")
        self.assertIsNone(self.store.get(binding.id).native_thread_id)
        self.assertFalse(runtime.attached)

    async def test_unanswered_scheduled_opening_keeps_unknown_receipt_through_exit(self):
        app, runtime = await self.assembled({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            expect_prompt("scheduled"), "disconnect", {"barrier": "exit"}, "exit")
        self.channel.send_results.append(sent_result("root", chat_id="chat", root_id="root", thread_id="topic"))
        plan = self.store.schedules.create(workspace=WorkspacePolicy(), name="plan", instructions="work", project_alias="test",
            app_id="cli_test", chat_id="chat", schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
            request_id="scheduled", now=100)
        claim = self.store.schedules.claim_due(plan.plan_id, app_id="cli_test", now=160)
        async with asyncio.timeout(5):
            await app.dispatch_scheduled_run(claim)
            run = self.store.schedules.get_run(claim.run.id)
            self.assertEqual((run.phase, run.barrier, run.error_code), ("starting_turn", "unknown", "initial_start_unknown"))
            self.assertEqual((run.initial_turn_id, run.self_reported_outcome), (None, None))
            self.assertEqual(self.channel.replies, [])
            (self.directory / "exit").touch()
            while runtime.number is not None:
                await asyncio.sleep(0.01)
            await runtime._delivery.drain()
        self.assertEqual(self.store.schedules.get_run(run.id), run)
        self.assertEqual(self.channel.replies, [("root", "执行进程已退出，本次执行的结果未知。")])

    async def test_scheduled_initial_owns_exact_segment_and_has_no_historical_reader(self):
        app, runtime = await self.assembled({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "native"}},
            expect_prompt("scheduled", "native"), expect_prompt("follow", "native"), response("follow"),
            {"expect": "session/cancel"}, {"barrier": "complete"}, response("scheduled", "cancelled"),
            {"expect": "session/cancel", "params": {"sessionId": "native"}})
        plan = self.store.schedules.create(workspace=WorkspacePolicy(), name="test", instructions="fixture", project_alias="test",
            app_id="cli_test", chat_id="chat", schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
            request_id="manual-fixture", now=100)
        claim = self.store.schedules.claim_due(plan.plan_id, app_id="cli_test", now=160)
        run_id = claim.run.id
        self.store.schedules.set_run(run_id, phase="publishing_topic", root_message_id="root", topic_id="topic", origin_message_id="seed")
        binding = self.store.create_scheduled_binding(run_id=run_id, scope=FeishuScope("cli_test", "chat", ScopeKind.TOPIC, "topic"))
        with self.assertRaises(ScheduledInitialStartConflict):
            await runtime.capture_submission_admission(binding.id)
        async def message(text):
            await asyncio.wait_for(app.handle_message(FakeMessage(text, message_id=text, chat_id="chat",
                chat_type="group", thread_id="topic")), 5)

        await message("early")
        self.assertIn("定时任务正在启动", str(self.channel.replies[-1]))
        port = self.core._backend.modules.scheduling
        write = await port.initial.submit_initial(run_id=run_id, binding=binding, cwd=self.directory, input="scheduled input",
            owner_id="scheduled_plan:" + plan.plan_id, origin=ScheduledOrigin("cli_test", "chat", "seed",
                ScheduledConversation("topic"), plan.plan_id, run_id))
        opened = runtime.active_turn(binding.id)
        await message("follow")
        self.assertEqual(runtime.turn_progress(binding.id).steer_count, 1)
        run = self.store.schedules.get_run(run_id)
        self.assertEqual((run.phase, run.barrier, run.initial_turn_id), ("starting_turn", "held", None))
        outcome = self.core._mcp["outcome"]
        params = SimpleNamespace(name="report_run_outcome", arguments={"outcome": "succeeded"})
        self.assertTrue((await outcome._call_tool(SimpleNamespace(meta={"threadId": "native"}), params)).is_error)
        self.assertTrue((await outcome._call_tool(SimpleNamespace(meta={
            "antigravity.google/conversation_id": "native"}), params)).structured_content["recorded"])
        await message("/stop")
        self.assertIn("子任务和后台工作", str(self.channel.replies[-1]))
        await self.at_barrier()
        (self.directory / "complete").touch()
        accepted = await write.wait_accepted()
        accepted.release_receipt_attempt()
        await runtime._delivery.drain()
        run = self.store.schedules.get_run(run_id)
        self.assertEqual((run.initial_turn_id, run.barrier, run.self_reported_outcome), (opened.turn_id, "released", "succeeded"))
        with self.assertRaises(ScheduledTurnReadError):
            await port.read_scheduled_turn(binding.id, opened.turn_id)

    async def check_opening_persistence_failure(self, *, release):
        app, runtime = await self.assembled({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            expect_prompt("opening"), {"barrier": "finish"}, text_update("actual terminal"), response("opening"))
        plan = self.store.schedules.create(workspace=WorkspacePolicy(), name="plan", instructions="fixture", project_alias="test",
            app_id="cli_test", chat_id="chat", schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
            request_id="manual", now=100)
        run_id = self.store.schedules.claim_due(plan.plan_id, app_id="cli_test", now=160).run.id
        self.store.schedules.set_run(run_id, phase="publishing_topic", root_message_id="root", topic_id="topic", origin_message_id="seed")
        binding = self.store.create_scheduled_binding(run_id=run_id, scope=FeishuScope("cli_test", "chat", ScopeKind.TOPIC, "topic"))
        writer = await runtime.submit_initial(run_id=run_id, binding=binding, cwd=self.directory, input="opening",
            owner_id="scheduler", origin=ScheduledOrigin("cli_test", "chat", "seed", ScheduledConversation("topic"), plan.plan_id, run_id))
        await self.at_barrier()
        stream = runtime.attached["s"]
        segment = stream.segment
        fail = patch.object(stream, "_release_opening", side_effect=OSError()) if release else patch.object(
            runtime.run_handoff, "mark_started", side_effect=OSError())
        with fail, patch.object(app, "handle_ordinary_completion") as delivered:
            (self.directory / "finish").touch()
            if release:
                (await asyncio.wait_for(writer.wait_accepted(), 4)).release_receipt_attempt()
            else:
                with self.assertRaises(TurnStartFailed):
                    await asyncio.wait_for(writer.wait_accepted(), 4)
            await asyncio.wait_for(runtime._delivery.drain(), 4)
            delivered.assert_awaited_once()
            result, = delivered.await_args.args
            self.assertEqual((result.turn_id, result.final_response), (segment.execution.target.turn_id, "actual terminal"))
        self.assertIsNone(runtime.active_turn(binding.id))
        self.assertFalse(segment.execution.writes)
        run = self.store.schedules.get_run(run_id)
        self.assertEqual(run.initial_turn_id, result.turn_id if release else None)
        self.assertEqual(run.barrier, "held")

    async def test_terminal_survives_opening_receipt_persistence_failure(self):
        await self.check_opening_persistence_failure(release=False)

    async def test_terminal_survives_opening_barrier_release_failure(self):
        await self.check_opening_persistence_failure(release=True)

    async def check_dispatch_budget(self, kind, *, steer=False):
        _, runtime = await self.assembled(
            {"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "native"}},
            *([expect_prompt("human", "native")] if steer else []),
            expect_prompt("scheduled", "native"), {"barrier": "settle"},
            text_update("result", session="native"), response("scheduled"), *([response("human")] if steer else []),
            {"expect": "session/cancel", "params": {"sessionId": "native"}})
        if kind == "binding":
            binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "chat", ScopeKind.GROUP),
                project_alias="test", creator_id="ou_user")
            human = None
            if steer:
                human = await runtime.submit(binding=binding, cwd=self.directory, input=PreparedPrompt("human"),
                    owner_id="ou_user", origin=FakeMessage("human", message_id="human"),
                    admission=await runtime.capture_submission_admission(binding.id), skill_names=())
            target = {"workspace": None, "target_binding_id": binding.id, "session_settings": None}
            anchor = sent_result("anchor", chat_id="chat")
        else:
            target = {"workspace": WorkspacePolicy()}
            anchor = sent_result("root", chat_id="chat", root_id="root", thread_id="topic")
        self.channel.send_results.append(anchor)
        plan = self.store.schedules.create(name="plan", instructions="work", project_alias="test", target_kind=kind,
            app_id="cli_test", chat_id="chat", schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100),
            request_id="budget", now=100, **target)
        claim = self.store.schedules.claim_due(plan.plan_id, app_id="cli_test", now=160)
        scheduler = self.core._scheduler
        budgets = []
        timeout = asyncio.timeout
        def capture(seconds):
            budget = timeout(seconds)
            if seconds == 123.875:
                budgets.append(budget)
            return budget
        with (patch("netizen_cli.schedules.scheduler.DISPATCH_TIMEOUT_SECONDS", 123.875),
              patch("netizen_cli.schedules.scheduler.BINDING_DISPATCH_TIMEOUT_SECONDS", 123.875),
              patch("asyncio.timeout", side_effect=capture)):
            scheduler._dispatch_claim(claim)
            task = scheduler._dispatches[claim.run.id][1]
            try:
                await self.at_barrier()
                run = self.store.schedules.get_run(claim.run.id)
                self.assertEqual((run.phase, run.barrier, run.initial_turn_id), ("starting_turn", "held", None))
                self.assertEqual(len(budgets), 1)
                # The peer can receive the prompt before the dispatcher pauses its budget.
                async with asyncio.timeout(5):
                    while budgets[0].when() is not None and not task.done():
                        await asyncio.sleep(0)
                self.assertIsNone(budgets[0].when())
                self.assertFalse(task.done())
                self.assertTrue(await scheduler.drain_project_creation("test", asyncio.get_running_loop().time()))
                exact = runtime.active_turn(run.binding_id).turn_id
            finally:
                (self.directory / "settle").touch()
            await asyncio.wait_for(task, 5)
        self.assertIsNotNone(budgets[0].when())
        if steer:
            (await human.wait_accepted()).release_receipt_attempt()
        await runtime._delivery.drain()
        run = self.store.schedules.get_run(claim.run.id)
        if kind == "binding":
            self.assertEqual(run.disposition, "steered" if steer else "started")
        self.assertEqual((run.initial_turn_id, run.barrier, run.error_code), (exact, "released", None))

    async def test_scheduled_topic_deadline_bounds_creation_and_receipt_delivery(self):
        await self.check_dispatch_budget("new_topic")

    async def test_scheduled_binding_deadline_bounds_creation_and_receipt_delivery(self):
        await self.check_dispatch_budget("binding")

    async def test_scheduled_steer_owns_its_deadline_independently_of_the_opening_input(self):
        await self.check_dispatch_budget("binding", steer=True)
