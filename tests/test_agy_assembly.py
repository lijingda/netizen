import asyncio
import contextlib
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from netizen_cli import cli
from netizen_cli.admin.transport import Request
from netizen_cli.admin.users import AdminUsers
from netizen_cli.backends import BackendPolicy, BackendUnsupported, CapabilityItem, OperationId, instance_backend
from netizen_cli.bindings import BindingStore, BindingTaskFeedback
from netizen_cli.cli_setup import SetupError, require_agy_available, resolve_setup_backend
from netizen_cli.feishu_app_onboarding import _registration_options
from netizen_cli.domain import FeishuScope, ScheduledConversation, ScheduledOrigin, ScopeKind
from netizen_cli.main import ServiceCore
from netizen_cli.ordinary_sessions import PreparedPrompt
from netizen_cli.projects import ProjectRegistry
from netizen_cli.runtime.contracts import ScheduledInitialStartConflict, ScheduledTurnReadError, TurnStartFailed
from netizen_cli.schedules.models import ScheduleRule
from netizen_cli.settings import Settings
from netizen_cli.lark_app import encode_lark_app
from netizen_cli.worktrees.policy import WorkspacePolicy
from tests.support.channel_cards import callback, direct_card_event, elements, form_values
from tests.support.channel_messages import FakeChannel, FakeMessage
from tests.support.channel_results import sent_result
from tests.test_agy_catalog import page
from tests.test_agy_execution import expect_prompt, response, text_update
from tests.test_agy_process import ScriptedAcpTest, handshake
from tests.test_agy_session_resources import configs, config_write


class AgyAssemblyTests(ScriptedAcpTest):
    async def test_setup_probes_executable_and_handshake_before_root_writes_and_explains_access(self):
        root = self.directory / "instance"
        version = handshake()
        version["agentInfo"]["version"] = "1.5.25"
        self.script(result=version)
        output, errors = io.StringIO(), io.StringIO()
        with self.environment(), patch("netizen_cli.cli_services.ServiceManager") as manager:
            manager.return_value.inspect.return_value = None
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                code = await asyncio.to_thread(cli.main, ["setup", "--backend", "agy", "--root", str(root), "--json"])
            self.assertEqual(code, 1)
            self.assertIn("1.5.26", json.loads(output.getvalue())["reason"])
            self.assertIn("仅所有者本人", errors.getvalue())
            self.assertIn("不要在有其他成员的群聊中启用", errors.getvalue())
            self.assertFalse(root.exists())
            self.assert_exited(self.starts()[0])
            self.script()
            await asyncio.to_thread(require_agy_available)
            self.assert_exited(self.starts()[1])
            self.executable.rename(self.directory / "missing")
            with self.assertRaisesRegex(SetupError, "找不到 agy"):
                await asyncio.to_thread(require_agy_available)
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
            self.assert_exited(self.starts()[2])
        self.assertEqual(resolve_setup_backend(root, None), "agy")
        with self.assertRaisesRegex(SetupError, "fixed at setup"):
            resolve_setup_backend(root, "codex")
        self.assertEqual(instance_backend({}), "codex")

    async def test_registered_capabilities(self):
        policy = BackendPolicy("agy")
        self.assertEqual(policy.display_name, "Antigravity")
        self.assertEqual({item.value for item in policy.declaration.items}, {
            "steer", "image-input", "model-status", "active-directory", "conversation-records", "delete", "fork",
            "release", "model-apply", "skill-root", "activity", "blocking-requests", "schedule-topic",
            "schedule-binding", "work-item-tools", "worktrees", "project-delete"})
        self.assertTrue(policy.declaration.opening_only_assessment)
        self.assertTrue(policy.allows(OperationId.DELETE_BINDING))
        self.assertFalse(policy.supports(CapabilityItem.SUBSCRIPTION_STATUS))

    async def assembled(self, *steps):
        self.script(*steps)
        config = self.directory / "config.yaml"
        project = self.directory / "project"
        project.mkdir()
        config.write_text(json.dumps({"instance": {"backend": "agy", "dataDir": str(self.directory / "state"),
            "projectRoot": str(self.directory)}, "projects": {"test": str(project)}, "adminWeb": {"host": "127.0.0.1"}}))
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

    async def test_feishu_commands_show_only_available_controls_and_native_effects(self):
        app, _ = await self.assembled(*page())
        declaration = self.core._management.policy.declaration

        async def command(text, **location):
            await app.handle_message(FakeMessage(text, message_id=text, **location))
            return self.channel.replies[-1][1]

        help_text = await command("/help")
        self.assertIn(declaration.stop_scope.summary, help_text)
        for unavailable in ("archived", "速度", "群聊消息范围", "后续新任务生效", "上下文用量"):
            self.assertNotIn(unavailable, help_text)
        new = await command("/new", chat_type="group", chat_id="oc_group")
        self.assertTrue(elements(new.card, "form"))
        self.assertNotIn("消息范围", str(new.card))
        directory = (await command("/sessions")).card
        self.assertNotIn("排序", str(directory["header"]))
        self.assertNotIn("已归档", str(directory["body"]))
        self.assertNotIn("/sessions archived", str(directory["body"]))

        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user")
        status = (await command("/status")).card
        buttons = {row["behaviors"][0]["value"]["command"]: row for row in elements(status, "button")}
        self.assertNotIn("archive", buttons)
        self.assertEqual(buttons["stop"]["confirm"]["text"]["content"], declaration.stop_scope.confirmation)
        self.assertEqual(buttons["stop"]["behaviors"][0]["value"]["target_id"], binding.id)
        panel, = elements(status, "collapsible_panel")
        self.assertNotIn("订阅", str(panel["header"]))
        self.store.assign_native_thread_id(binding.id, "s")
        delete = (await command("/delete")).card
        self.assertIn(declaration.native_session_label, str(delete["body"]))
        self.assertNotIn("Thread", str(delete["body"]))
        self.assertEqual(delete["header"]["template"], "red")

    async def test_admin_list_uses_available_dates_and_observed_native_model(self):
        row = {"sessionId": "s", "cwd": str(self.directory)}
        app, runtime = await self.assembled(*page(row), *page(row),
            {"expect": "session/resume"}, {"reply": "session/resume", "result": {"configOptions": configs("b", "large")}},
            *page(row), {"expect": "session/cancel"})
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
        self.assertNotIn("observedModel", await listed())
        self.assertFalse(runtime.attached)
        options = await get(f"/api/v1/sessions/options?bindingId={binding.id}&threadId=s")
        self.assertEqual(options.status, 200, options.body)
        self.assertEqual((await listed())["observedModel"], "Beta")

    async def test_one_config_submit_reports_native_and_feedback_outcomes(self):
        app, runtime = await self.assembled(
            {"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s", "configOptions": configs()}},
            expect_prompt("first"), response("first"),
            config_write("model", "b"), {"reply": "session/set_config_option", "result": {"configOptions": configs("b", "large")}},
            expect_prompt("run"), {"barrier": "started"}, config_write("model", "a"),
            {"reply": "session/set_config_option", "result": {"configOptions": configs("a", "large")}},
            config_write("thought_level", "small"), {"reply": "session/set_config_option", "result": {"configOptions": configs("a", "small")}},
            {"barrier": "release"}, response("run"),
            config_write("model", "b"), {"reply": "session/set_config_option", "result": {}},
            {"expect": "session/list"}, {"batch": [{"update": {"sessionUpdate": "config_option_update", "configOptions": configs()}},
                {"reply": "session/list", "result": {"sessions": []}}]}, {"expect": "session/cancel"})
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user")
        await app.handle_message(FakeMessage("first", message_id="first"))
        await runtime._delivery.drain()

        titles = {}

        async def editor():
            await app.handle_message(FakeMessage("/config", message_id="config"))
            return self.channel.replies[-1][1]

        async def submit(template, *, card=None, update_succeeds=True, **changes):
            card = card or await editor()
            self.assertEqual(len(elements(card.card, "form")), 1)
            self.assertEqual(len(elements(card.card, "button")), 1)
            fields = form_values(card)
            event = direct_card_event(self.channel, fields | changes, message_id="om_settings")
            event.action.value = callback(card, "保存会话配置")
            updates, replies = len(self.channel.updates), len(self.channel.replies)
            self.channel.card_update_success = update_succeeds
            await app.handle_card_action(event)
            self.assertEqual([target for target, _ in self.channel.updates[updates:]], [event.message_id])
            result = self.channel.updates[-1][1]
            self.assertFalse(elements(result, "form"))
            self.assertIn(binding.project_alias, result["header"]["subtitle"]["content"])
            self.assertIn(binding.short_id, result["header"]["subtitle"]["content"])
            self.assertEqual(result["header"]["template"], template)
            title = result["header"]["title"]["content"]
            self.assertEqual(titles.setdefault(template, title), title)
            text = "\n".join(item["content"] for item in elements(result["body"], "plain_text"))
            self.assertEqual(self.channel.replies[replies:], [] if update_succeeds else [(event.message_id, result["header"]["subtitle"]["content"] + "\n" + text)])
            return text

        changed = await submit("green", native_model="b", config_task_reactions="task-feedback:v2:on")
        self.assertIn("Beta", changed)
        self.assertIn(binding.task_feedback.reply_type_label, changed)
        self.assertTrue(self.store.get(binding.id).task_feedback.reaction_pulse_enabled)
        await submit("green", update_succeeds=False, config_task_reactions="task-feedback:v2:off")
        self.assertFalse(self.store.get(binding.id).task_feedback.reaction_pulse_enabled)
        await submit("blue")
        idle = await editor()

        owner = asyncio.create_task(app.handle_message(FakeMessage("run", message_id="run")))
        try:
            await self.at_barrier()
            (self.directory / "started").touch()
            with patch.object(runtime, "configure_context_exact", wraps=runtime.configure_context_exact) as save:
                await submit("red", card=idle, config_task_reactions="task-feedback:v2:on")
                partial = await submit("orange", card=idle, native_model="a", config_task_reactions="task-feedback:v2:on")
                self.assertIn("Alpha", partial)
                running = await editor()
                self.assertEqual(set(form_values(running)), {"native_model", "native_effort"})
                self.assertIn(binding.task_feedback.reply_type_label, str(running.card["body"]))
                self.assertIn("Small", await submit("green", card=running, native_effort="small"))
                self.assertEqual(save.await_count, 2)
            self.assertFalse(self.store.get(binding.id).task_feedback.reaction_pulse_enabled)
        finally:
            (self.directory / "release").touch()
            await asyncio.wait_for(owner, 4)

        await runtime._delivery.drain()
        failed = await submit("red", native_model="b")
        self.assertIn("/release 再发送 /config", failed)
        self.assertEqual(len(set(titles.values())), 4)
        await app.handle_message(FakeMessage("/config", message_id="after-unknown"))
        _, unavailable = self.channel.replies[-1]
        self.assertIn("关闭连接会停止后台工作", str(unavailable.card))
        self.assertFalse(any(k.startswith("native_") for k in form_values(unavailable)))
        await runtime.attached["s"].connection.client.list_sessions()
        await app.handle_message(FakeMessage("/config", message_id="after-update"))
        _, refreshed = self.channel.replies[-1]
        self.assertEqual(form_values(refreshed)["native_model"], "a")
        self.assertNotIn("/release", str(refreshed.card))

    async def test_native_model_editors_resume_exact_sessions_and_status_only_observes(self):
        def resume(session):
            cwd = str(self.directory / session)
            return (*page({"sessionId": session, "cwd": cwd}),
                    {"expect": "session/resume", "params": {"sessionId": session, "cwd": cwd}},
                    {"reply": "session/resume", "result": {"configOptions": configs("b", "large")}})

        app, runtime = await self.assembled(
            *page({"sessionId": "card", "cwd": str(self.directory)}),  # /status reads cwd
            *page(), *resume("card"), *page(), *resume("web"),
            {"expect": "session/list"}, {"batch": [
                {"session": "card", "update": {"sessionUpdate": "config_option_update",
                                               "configOptions": [configs("unlisted")[0]]}},
                {"reply": "session/list", "result": {"sessions": []}},
            ]},
            {"expect": "session/cancel"}, {"expect": "session/cancel"})
        def persisted(chat, session):
            binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", chat, ScopeKind.DIRECT),
                project_alias="test", creator_id="ou_user")
            self.store.assign_native_thread_id(binding.id, session)
            return binding

        persisted("oc_direct", "card")
        web = persisted("other", "web")

        async def check_status(model, effort):
            await app.handle_message(FakeMessage("/status", message_id="status"))
            body = self.channel.replies[-1][1].card["body"]
            lines = [item["content"] for item in elements(body, "plain_text")]
            self.assertIn(f"Model：{model}", lines)
            self.assertIn(f"Effort：{effort}", lines)

        await check_status("未观测", "未观测")
        self.assertFalse(runtime.attached)
        await app.handle_message(FakeMessage("/config", message_id="config"))
        card = self.channel.replies[-1][1]
        self.assertIn("原生会话模型配置暂不可用", str(card.card))
        self.assertFalse(any(k.startswith("native_") or k == "config_model" for k in form_values(card)))
        self.assertFalse(runtime.attached)
        for _ in range(2):
            await app.handle_message(FakeMessage("/config", message_id="config"))
            fields = form_values(self.channel.replies[-1][1])
            self.assertEqual((fields["native_model"], fields["native_effort"]), ("b", "large"))
        await check_status("Beta", "Large")
        admin = self.core._admin
        member, = admin._auth.users.list()
        token = admin._auth.issue_session(member.identity, source_ip="127.0.0.1", expected_add_revision=member.add_revision).token
        address = admin.addresses[0]
        headers = ((b"Host", f"127.0.0.1:{address[1]}".encode()),
                   (b"Cookie", f"{admin.application._session_cookie}={token}".encode()))
        path = f"/api/v1/sessions/options?bindingId={web.id}&threadId=web"
        for expected in (503, 200, 200):
            response = await admin.application.handle(Request(b"GET", path.encode(), b"1.1", headers, b"",
                ("127.0.0.1", 1234), address, "options"))
            self.assertEqual(response.status, expected, response.body)
            data = json.loads(response.body)
            if expected == 503:
                self.assertIn("原生会话模型配置暂不可用", data["message"])
                self.assertNotIn("web", runtime.attached)
            else:
                self.assertEqual((data["fields"]["model"]["current"], data["fields"]["effort"]["current"]), ("b", "large"))
        self.assertEqual(set(runtime.attached), {"card", "web"})
        # Fence the script: a second opening of either editor must not send a second resume.
        await runtime.attached["web"].connection.client.list_sessions()
        await check_status("unlisted", "未观测")

    async def test_service_message_opens_and_delivers_and_closed_tools_cannot_write(self):
        app, runtime = await self.assembled({"expect": "session/new", "params": {"additionalDirectories": [str(self.skill_root)]}},
            {"reply": "session/new", "result": {"sessionId": "synthetic", "configOptions": configs()}},
            expect_prompt("user", "synthetic"), {"barrier": "answer"},
            text_update("synthetic result", session="synthetic"), response("user"),
            {"expect": "session/cancel", "params": {"sessionId": "synthetic"}})
        binding = self.store.create_channel_binding(scope=FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT),
            project_alias="test", creator_id="ou_user", task_feedback=BindingTaskFeedback(completion_mention_enabled=False))
        for name in ("archive", "compact", "goal", "skills"):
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
        self.assertEqual(runtime.options(materialized).effort.current, "small")
        (self.directory / "answer").touch()
        await asyncio.wait_for(task, 5)
        await runtime._delivery.drain()
        self.assertEqual(self.channel.replies[-1], ("message", "synthetic result"))
        self.assertEqual(self.store.get(binding.id).native_thread_id, "synthetic")
        self.assertIsNone(runtime.active_turn(binding.id))
        self.assertIsNotNone(app.blocking_requests)
        await self.core.close()
        self.assert_exited(self.starts()[0])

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
                    admission=await runtime.capture_submission_admission(binding.id), context_commit=None, skill_names=())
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
