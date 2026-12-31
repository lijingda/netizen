"""Exercise the same operation through the published Feishu and Admin entries."""

import asyncio
import json
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime
from html.parser import HTMLParser
import unittest
from unittest.mock import AsyncMock, Mock, patch

import yaml
from openai_codex import InvalidRequestError
from openai_codex.generated.v2_all import ThreadItemsListResponse, ThreadTurnsListResponse

from netizen_cli.admin.auth import AdminAuth
from netizen_cli.admin.transport import Request
from netizen_cli.admin.users import AdminUsers
from netizen_cli.admin.web import API_ROUTES, AdminWebApplication
from netizen_cli.backends import (
    CORE_API_ROUTES, CORE_COMMANDS, OPERATIONS, BackendDeclaration, BackendPolicy, BackendUnsupported,
    CapabilityItem, OperationId, Provider, SessionCloseOnRelease, SessionStopScope,
)
from netizen_cli.config_file import ConfigFileEditor, ConfigFileSnapshot
from netizen_cli.turn_file_settings import TurnFilesConfigService
from netizen_cli.domain import ActiveState, CardControlName, ControlName, FeishuScope, NativeCapability, ScopeKind
from netizen_cli.experience import COMMAND_SPECS, InvalidInteraction, parse_message
from netizen_cli.runtime.codex.runtime import CodexRuntime
from netizen_cli.delegation_envelope import delegated_prompt
from netizen_cli.management.blocking_io import BlockingIOExecutorSaturated
from tests.support.codex_contract import assert_reference
from netizen_cli.management import CurrentBindingTarget, ExactBindingTarget
from netizen_cli.runtime.contracts import ActiveTurnSnapshot, NativeThreadMetadata
from netizen_cli.schedules.models import ScheduleRule
from netizen_cli.session_deletion import DeleteReservation, SessionDeletion
from netizen_cli.session_handoffs import SessionHandoffs, SessionRelease, require_release_idle
from netizen_cli.runtime.contracts import (ReleaseDisposition, StopDisposition, ThreadDeleteUnavailable, ThreadLifecycleError,
    ThreadRunningConfiguration, ThreadStopping, TurnObservationUnavailable)
from netizen_cli.session_providers import SessionNames
from netizen_cli.worktrees.policy import WorkspacePolicy
from tests.support.channel_cards import (
    _card_button_value,
    _elements,
    direct_button_event,
    direct_card_event,
)
from tests.support.channel_fixtures import channel_fixture
from tests.support.channel_messages import FakeMessage
from netizen_cli.runtime.codex.mcp import codex_caller
from tests.support.codex_policy import CODEX_FORM


class EntryClassificationTest(unittest.TestCase):
    def test_registered_entries_have_exactly_one_classification(self):
        routes = Counter(CORE_API_ROUTES)
        commands = Counter(CORE_COMMANDS)
        cards = Counter()
        for operation in OPERATIONS.values():
            routes.update(operation.routes)
            commands.update(operation.commands)
            cards.update(operation.cards)
        self.assertEqual(routes, Counter(API_ROUTES.keys()))
        self.assertEqual(cards, Counter(card.value for card in CardControlName))
        names = {control.value for control in ControlName} | {"model", "effort", "fast", "speed"}
        for spec in COMMAND_SPECS:
            names.update((spec.name, *spec.aliases))
        self.assertEqual(commands, Counter(names))

    def test_unclassified_entries_are_refused(self):
        policy = BackendPolicy("codex")
        self.assertIsNotNone(policy.command_refusal("future"))
        with self.assertRaises(BackendUnsupported):
            policy.require_card("future")
        with self.assertRaises(BackendUnsupported):
            policy.require_api("GET", "/future")

    def test_core_routes_inside_a_disabled_family_stay_closed(self):
        policy = BackendPolicy("codex").bind(lambda provider: provider in {Provider.ORDINARY, Provider.HOST})
        route = ("GET", "/schedules/future")
        with patch("netizen_cli.backends.CORE_API_ROUTES", CORE_API_ROUTES | {route}):
            with self.assertRaises(BackendUnsupported):
                policy.require_api(*route)
            BackendPolicy("codex").require_api(*route)


class RenameControls(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.in_editor = False
        self.hidden = {}
        self.feed(page.decode())

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            self.in_editor = attributes.get("id") == "session-rename-editor"
        if self.in_editor:
            key = attributes.get("id")
            if tag == "p" and key is None and "hint" in attributes.get("class", "").split():
                key = "save-hint"
            if key:
                self.hidden[key] = "hidden" in attributes

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_editor = False


class SessionOperationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = await self.enterAsyncContext(channel_fixture())
        self.scope = FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)
        await self.fx.new()
        self.binding = self.fx.store.active_binding(self.scope.key)
        self.fx.runtime.materialize(self.binding.id, "native", cwd=self.fx.project)
        self.fx.runtime.thread_metadata_values["native"] = NativeThreadMetadata(
            "native", "Before", ""
        )
        self.open_admin(self.fx.project_root, self.fx.management, "ou_admin")

    def open_admin(self, root, management, identity, **options):
        users = AdminUsers(root, "cli_test")
        member = users.add_initial(identity)
        auth = AdminAuth(users)
        self.admin = AdminWebApplication(auth=auth, management=management, **options)
        self.admin.configure_authorities(("localhost",))
        self.admin.open_admission()
        self.addCleanup(self.admin.close_auth)
        token = auth.issue_session(
            member.identity,
            source_ip="127.0.0.1",
            expected_add_revision=member.add_revision,
        ).token
        self.headers = (
            (b"Host", b"localhost"),
            (b"Origin", b"http://localhost"),
            (b"Cookie", ("netizen_admin_session=" + token).encode()),
            (b"Content-Type", b"application/json"),
        )

    async def request(self, path, data=None):
        return await self.admin.handle(
            Request(
                b"GET" if data is None else b"POST",
                path.encode(),
                b"1.1",
                self.headers,
                b"" if data is None else json.dumps(data).encode(),
                ("127.0.0.1", 1234),
                ("127.0.0.1", 80),
                "request",
            )
        )

    async def actions(self):
        response = await self.request("/api/v1/sessions?inventoryState=active")
        self.assertEqual(response.status, 200)
        return json.loads(response.body)["items"][0]["actions"]

    async def test_decoded_admin_conversation(self):
        runtime = CodexRuntime(codex=Mock(), bindings=self.fx.store, terminal_cleanup=Mock())
        self.addAsyncCleanup(runtime.cancel_tasks)
        history = AsyncMock()
        history.list_turns.return_value = ThreadTurnsListResponse.model_validate({"nextCursor": "older", "data": [
            {"id": "new", "status": "completed", "startedAt": 100, "completedAt": 102, "items": [
                {"type": "agentMessage", "id": "answer", "phase": "final_answer", "text": "**final** <tag>"}]},
            {"id": "old", "status": "failed", "error": {"message": "provider failed"}, "items": [
                {"type": "userMessage", "id": "user", "content": [{"type": "text", "text": "inspect"}]}]},
        ]})
        delegation = {"type": "functionCallOutput", "id": "input", "name": "send_message_to_thread",
                      "namespace": "codex_tui", "output": delegated_prompt("source-thread", "check")}
        history.first_item.side_effect = lambda _, turn_id: ThreadItemsListResponse.model_validate(
            {"data": [{"turnId": turn_id, "item": delegation}] if turn_id == "new" else []})
        self.enterContext(patch("netizen_cli.runtime.codex.queries.AppServerThreadHistory", return_value=history))
        self.enterContext(patch.object(self.fx.runtime, "thread_conversation_exact", runtime.thread_conversation_exact, create=True))
        path = f"/api/v1/sessions/conversation?bindingId={self.binding.id}&threadId=native"

        async def get(url):
            response = await self.request(url)
            body = json.loads(response.body)
            if "readAt" in body:
                self.assertIsNotNone(datetime.fromisoformat(body["readAt"]).tzinfo)
                body["readAt"] = "<read time>"
            return [response.status, body]

        preview = await get(path)
        with patch.object(self.fx.management.file_reads, "submit", side_effect=BlockingIOExecutorSaturated):
            raw = await get(path)
        history.list_turns.side_effect = InvalidRequestError(-32600, "invalid cursor")
        error = await get(path + "&cursor=expired")
        assert_reference(self, "admin_conversation", {"preview": preview, "raw": raw, "expired": error,
            "list": [[c.args, c.kwargs] for c in history.list_turns.await_args_list],
            "firstItem": [c.args for c in history.first_item.await_args_list]})

    async def test_decoded_probe_surfaces(self):
        result = {}
        probes = {name: Mock() for name in ("skill_catalog", "account_rate_limits", "thread_delete_control",
                 "goal_control", "side_boundary_control", "thread_subscription_control", "background_terminal_inspector")}

        def resolved(options):
            runtime = CodexRuntime(codex=Mock(), bindings=self.fx.store, terminal_cleanup=Mock(), **options)
            self.addAsyncCleanup(runtime.cancel_tasks)
            return runtime.available_capabilities

        for name, options in (("absent", {}), ("available", probes)):
            capabilities = resolved(options)
            self.fx.runtime.available_capabilities = capabilities
            parsed = {}
            for text in ("/delete", "/release", "/goal", "/side", "/usage", "$code-review inspect",
                         "/sessions archived", "/fork", "/compact", "/config", "inspect"):
                try:
                    value = parse_message(scope=self.scope, message_id="origin", sender_id="owner", text=text,
                                          available_capabilities=capabilities, policy=self.fx.management.policy)
                except InvalidInteraction as error:
                    parsed[text] = {"rejected": str(error)}
                else:
                    parsed[text] = asdict(value)
            card = await self.command("/sessions")
            actions = await self.actions()
            result[name] = {"capabilities": sorted(c.value for c in capabilities), "inputs": parsed,
                "buttons": [b["text"]["content"] for b in _elements(card.card, "button")],
                "grants": {key: action["target"] for key, action in actions.items()}}
        result["missingOne"] = {name: sorted(c.value for c in resolved(probes | {name: None})) for name in probes}
        assert_reference(self, "probe_surfaces", result)

    async def test_compaction_and_quota_require_their_own_channel_ports(self):
        from netizen_cli.runtime.codex.channel import codex_channel_modules
        from tests.support.channel_fixtures import side_channel_fixture

        for port, operation, other in (
            ("compaction", OperationId.COMPACT, OperationId.USAGE),
            ("quota", OperationId.USAGE, OperationId.COMPACT),
        ):
            def modules(runtime):
                return replace(codex_channel_modules(runtime), **{port: None})

            with self.subTest(port=port), patch("tests.support.codex_channel.codex_channel_modules", modules):
                async with side_channel_fixture() as fx:
                    fx.runtime.available_capabilities = frozenset(NativeCapability)
                    policy = fx.management.policy
                    self.assertTrue(policy.declares(operation))
                    self.assertTrue(policy.allows(other))
                    for surface in ("command", "card", "api"):
                        with self.assertRaises(BackendUnsupported):
                            policy.require(operation, surface)
                    command = "/" + operation.value

                    async def send(text, topic=None):
                        message = FakeMessage(text, message_id=f"om-{topic}-{text[1:]}", chat_id="oc-direct",
                                              thread_id=topic, mentioned_bot=False)
                        await fx.app.handle_message(message)
                        return fx.channel.replies[-1][1]

                    self.assertNotIn(command, str(await send("/help")))
                    self.assertIn("不支持", str(await send(command)))
                    if operation is OperationId.USAGE:
                        source = FakeMessage("/side", message_id="om-side", chat_id="oc-direct", mentioned_bot=False)
                        fx.binding_for(source)
                        fx.queue_promoted_topic(chat_id="oc-direct", root_id="om-root", seed_id="om-seed", topic_id="omt-side")
                        await fx.app.handle_message(source)
                        self.assertIsNotNone(fx.store.side_topic_for_source(app_id="cli_test", source_message_id=source.id))
                        self.assertNotIn(command, str(await send("/help", "omt-side")))
                        self.assertIn("不支持", str(await send(command, "omt-side")))

    async def test_records_port_supplies_safe_diagnostic_to_admin(self):
        from netizen_cli.management_errors import ConversationReadError

        records = AsyncMock()
        path = f"/api/v1/sessions/conversation?bindingId={self.binding.id}&threadId=native"
        with patch.object(self.fx.management, "conversation_records", records):
            for message in ("没有找到记录文件", "记录格式无法识别"):
                records.read_page.side_effect = ConversationReadError("unavailable", message=message)
                response = await self.request(path)
                body = json.loads(response.body)
                self.assertEqual((response.status, body["code"], body["message"]),
                                 (503, "conversation_unavailable", message))
        self.assertEqual(self.fx.runtime.thread_summary_calls, [])

    async def test_sparse_declaration_closes_each_entry_before_execution(self):
        from netizen_cli.sessions.mcp import SessionMcpRunner
        from netizen_cli.schedules.mcp import ScheduleMcpRunner
        from netizen_cli.work_items.mcp import WorkItemMcpRunner
        from netizen_cli.schedules.outcome_mcp import OutcomeMcpRunner
        from types import SimpleNamespace

        declaration = BackendDeclaration("fixture", "Fixture", frozenset({CapabilityItem.SILENCE, CapabilityItem.ACTIVE_DIRECTORY}))
        self.fx = await self.enterAsyncContext(channel_fixture(policy=BackendPolicy("fixture", declaration=declaration)))
        policy = self.fx.management.policy
        self.assertTrue(policy.allows(OperationId.NEW))
        creation = await self.command("/new")
        hint = next(row["content"] for row in _elements(creation.card, "markdown") if "默认设置" in row["content"])
        self.assertIn(declaration.display_name, hint)
        self.assertNotIn("/config", hint)
        self.binding = self.fx.store.create_channel_binding(scope=self.scope, project_alias="test", creator_id="ou_owner")
        self.fx.runtime.materialize(self.binding.id, "native", cwd=self.fx.project)
        self.fx.runtime.thread_metadata_values["native"] = NativeThreadMetadata("native", "Before", "")
        self.open_admin(self.fx.project_root, self.fx.management, "ou_admin")
        self.fx.runtime.available_capabilities = frozenset(NativeCapability)
        for command in ("/projects", "/sessions", "/status"):
            with self.subTest(command=command):
                card = await self.command(command)
                text = str(card.card)
                self.assertIn(declaration.display_name, text)
                self.assertNotIn("Codex", text)
        page = await self.request("/")
        self.assertEqual(page.status, 200)
        self.assertIn(f'title="{declaration.display_name} '.encode(), page.body)
        help_text = await self.command("/help")
        self.assertNotIn("/goal", str(help_text))
        self.assertIn("不支持", str(await self.command("/archive")))
        with patch.object(self.fx.app, "_handle_fork_card_action", new_callable=AsyncMock) as fork:
            await self.fx.app.handle_card_action(direct_button_event({"kind": "netizen_fork"}))
            fork.assert_not_awaited()
        card = await self.request("/api/v1/sessions/archive", {})
        self.assertEqual((card.status, json.loads(card.body)["code"]), (409, "backend_unsupported"))
        with self.assertRaises(BackendUnsupported):
            await self.fx.management.archive_current_binding(target=CurrentBindingTarget(self.scope.key, self.binding.id))
        self.assertNotIn("archive", await self.actions())
        self.assertEqual(self.fx.runtime.thread_summary_calls, [])
        self.fx.runtime.thread_catalog_calls.clear()
        for query in ("searchTerm=test", "sortBy=updatedAt", "inventoryState=archived"):
            response = await self.request("/api/v1/sessions?" + query)
            self.assertEqual((response.status, json.loads(response.body)["code"]), (409, "backend_unsupported"))
        self.assertEqual(self.fx.runtime.thread_catalog_calls, [])
        self.assertEqual(self.fx.runtime.submit_calls, [])
        with self.assertRaises(BackendUnsupported):
            await self.fx.app.dispatch_scheduled_run(Mock())
        runner = SessionMcpRunner(policy, decode_caller=codex_caller)
        self.assertEqual([t.name for t in (await runner._list_tools(None, None)).tools], ["suppress_reply"])
        for mcp, name in (
            (runner, "create_thread"),
            (ScheduleMcpRunner(policy, decode_caller=codex_caller), "cron_manage"),
            (OutcomeMcpRunner(policy, decode_caller=codex_caller), "report_run_outcome"),
            (WorkItemMcpRunner(policy, decode_caller=codex_caller), "create_item"),
        ):
            if mcp is not runner:
                self.assertEqual((await mcp._list_tools(None, None)).tools, [])
            mcp._callback, mcp._admission = AsyncMock(), True
            result = await mcp._call_tool(None, SimpleNamespace(name=name, arguments={}))
            self.assertTrue(result.is_error)
            mcp._callback.assert_not_called()

    async def test_delete_port_rechecks_grants_and_cards_without_native_summary_or_archive(self):
        native = AsyncMock()
        probe_open = True
        lock = asyncio.Lock()
        owner = None
        reserved = []

        def reserve(binding):
            nonlocal owner
            self.assertTrue(lock.locked())
            self.assertIsNone(owner)
            owner = binding
            reserved.append(binding.id)

            def finish():
                nonlocal owner
                self.assertTrue(lock.locked())
                owner = None

            return DeleteReservation(lambda: owner is binding, finish, finish, self.fail, lambda: AsyncMock())

        def require_native():
            if not probe_open:
                raise ThreadDeleteUnavailable("Readiness gate closed.")
            return native

        def guard(binding_id):
            self.assertTrue(lock.locked())
            if owner is not None and owner.id == binding_id:
                raise ThreadLifecycleError("Delete in progress")

        def deletion_factory(store):
            return SessionDeletion(store, lambda _: lock, lambda: None, guard, reserve, require_native, "Sample")

        policy = BackendPolicy("sample", declaration=BackendDeclaration("sample", "Sample", frozenset({
            CapabilityItem.ACTIVE_DIRECTORY, CapabilityItem.DELETE,
        })))
        self.fx = await self.enterAsyncContext(channel_fixture(policy=policy, deletion_factory=deletion_factory))
        self.binding = self.fx.store.create_channel_binding(scope=self.scope, project_alias="test", creator_id="ou_user")
        self.fx.runtime.materialize(self.binding.id, "exact", cwd=self.fx.project)
        self.fx.runtime.thread_metadata_values["exact"] = NativeThreadMetadata("exact", None, "")
        self.open_admin(self.fx.project_root, self.fx.management, "ou_admin")

        # Feishu and Admin both use the installed deletion port, independent of the Codex SDK probe.
        confirmation = await self.command("/delete")
        self.assertIn("Sample 会话", str(confirmation.card))
        self.assertNotIn("派生会话", str(confirmation.card))
        self.assertNotIn("App/CLI", str(confirmation.card))
        page = (await self.request("/")).body.decode()
        self.assertIn('data-delete-warning="Sample 会话和 Netizen 中的会话记录都会永久消失，无法恢复。"', page)
        self.assertNotIn('data-delete-running=', page)
        confirm = _card_button_value(confirmation, "永久删除当前会话")
        grant = (await self.actions())["deleteMaterialized"]
        self.assertEqual(self.fx.runtime.thread_summary_calls, [])

        direct_card_event(self.fx.channel, {})
        for intent in ("binding.delete.archived.prepare", "binding.delete.archived"):
            await self.fx.app.handle_card_action(direct_button_event(dict(confirm, intent=intent)))
        target = ExactBindingTarget(self.scope.key, self.binding.id, self.binding.id)
        with self.assertRaises(BackendUnsupported):
            await self.fx.management.delete_archived_exact_binding(target=target, expected_native_thread_id="exact")
        self.assertEqual(reserved, [])
        native.delete.assert_not_awaited()

        probe_open = False
        self.assertNotIn("deleteMaterialized", await self.actions())
        denied = await self.request("/api/v1/sessions/delete-materialized", self.payload(grant))
        self.assertEqual((denied.status, json.loads(denied.body)["code"]), (409, "stale_or_conflict"))
        await self.fx.app.handle_card_action(direct_button_event(confirm))
        self.assertEqual(self.fx.store.active_binding(self.scope.key).id, self.binding.id)
        self.assertEqual(reserved, [])
        native.delete.assert_not_awaited()

        async def exact_write(thread_id):
            self.assertEqual(thread_id, "exact")
            self.assertEqual(owner.id, self.binding.id)
            async with asyncio.timeout(1), lock, self.fx.management._scope_coordinator.hold(self.scope.key):
                self.assertEqual(self.fx.store.get(owner.id).native_thread_id, thread_id)
            with self.assertRaisesRegex(ThreadLifecycleError, "Delete in progress"):
                await self.fx.management.delete_exact_binding(target=target, expected_native_thread_id=thread_id)

        native.delete.side_effect = exact_write
        probe_open = True
        await self.fx.app.handle_card_action(direct_button_event(confirm))
        native.delete.assert_awaited_once_with("exact")
        self.assertEqual(reserved, [self.binding.id])
        self.assertIsNone(self.fx.store.active_binding(self.scope.key))
        self.assertEqual(self.fx.runtime.delete_binding_calls, [])

    async def test_explicit_close_survives_pointer_switch_and_uses_its_own_release_grant(self):
        attached = set()
        state = None
        lock = asyncio.Lock()
        closed = []
        started = asyncio.Event()

        async def release(binding_id):
            started.set()
            async with lock:
                binding = self.fx.store.get(binding_id)
                if binding.native_thread_id is None:
                    return ReleaseDisposition.NOT_MATERIALIZED
                require_release_idle(state)
                if binding.id not in attached:
                    return ReleaseDisposition.NOT_SUBSCRIBED
                attached.remove(binding.id)
                closed.append(binding.native_thread_id)
                return ReleaseDisposition.RELEASED

        handoffs = SessionHandoffs(workspace=Mock(), release=SessionRelease(release, lambda snapshot: snapshot.binding_id in attached))
        declaration = BackendDeclaration("sample", "Sample", frozenset({CapabilityItem.RELEASE, CapabilityItem.ACTIVE_DIRECTORY}),
                                         close_on_release=SessionCloseOnRelease())
        self.fx = await self.enterAsyncContext(channel_fixture(handoffs=handoffs, policy=BackendPolicy("sample", declaration=declaration)))
        self.fx.runtime.available_capabilities = frozenset({NativeCapability.RELEASE})
        first = (await self.fx.management.create_current_binding(scope=self.scope, creator_id="owner", project_alias="test")).binding
        self.fx.runtime.materialize(first.id, "first", cwd=self.fx.project)
        self.fx.runtime.thread_metadata_values["first"] = NativeThreadMetadata("first", None, "")
        attached.add(first.id)
        second = (await self.fx.management.create_current_binding(scope=self.scope, creator_id="owner", project_alias="test")).binding
        self.assertEqual(attached, {first.id})
        self.assertEqual(self.fx.runtime.active_binding_change_calls, [])
        self.open_admin(self.fx.project_root, self.fx.management, "ou_admin")
        self.assertIn("停止其后台工作", str(await self.command("/help")))
        self.assertIn("关闭当前会话连接会停止", (await self.request("/")).body.decode())
        self.assertEqual(await self.command("/release"), declaration.close_on_release.result(ReleaseDisposition.NOT_MATERIALIZED))
        self.assertEqual(closed, [])
        self.assertIsNone((await self.fx.management.binding_status_exact(first.id)).subscription_state)
        grant = (await self.actions())["release"]
        for state, error in ((ActiveState.RUNNING, ThreadRunningConfiguration), (ActiveState.STOPPING, ThreadStopping),
                             (ActiveState.OBSERVATION_UNAVAILABLE, TurnObservationUnavailable)):
            with self.assertRaises(error):
                await self.fx.management.release_exact_binding(target=ExactBindingTarget(self.scope.key, first.id, second.id))
        self.assertEqual(attached, {first.id})
        state = None
        started.clear()
        async with lock:
            task = asyncio.create_task(self.request("/api/v1/sessions/release", self.payload(grant)))
            async with asyncio.timeout(2):
                await started.wait()
            self.assertFalse(task.done())
            self.assertEqual(closed, [])
        response = await task
        self.assertEqual(response.status, 200, response.body)
        self.assertIn("后台工作已停止", json.loads(response.body)["message"])
        self.assertNotIn("release", await self.actions())
        self.fx.runtime.materialize(second.id, "second", cwd=self.fx.project)
        attached.add(second.id)
        self.assertIn("后台工作已停止", await self.command("/release"))
        self.assertEqual(closed, ["first", "second"])
        self.assertEqual(self.fx.store.get(first.id).native_thread_id, "first")

    def payload(self, grant, **extra):
        return {
            key: grant[key] for key in ("csrfToken", "actionToken", "target")
        } | extra

    async def command(self, text):
        await self.fx.app.handle_message(FakeMessage(text, message_id="om_command"))
        return self.fx.channel.replies[-1][1]


    async def test_codex_admin_rename_accepts_up_to_120_utf8_bytes(self):
        for count, status in ((30, 200), (31, 400), (61, 400)):
            with self.subTest(count=count):
                grant = (await self.actions())["rename"]
                result = await self.request("/api/v1/sessions/rename", self.payload(grant, name="🦊" * count))
                self.assertEqual(result.status, status, result.body)
        self.assertEqual(self.fx.runtime.rename_binding_calls, [(self.binding.id, "🦊" * 30)])


    async def test_exact_stop_controls_confirm_scope_and_report_the_actual_disposition(self):
        scope = SessionStopScope("正在停止任务和后台工作。", "任务和后台工作正在停止。", confirmation="停止任务和后台工作？")
        declaration = replace(self.fx.management.policy.declaration, stop_scope=scope)
        policy = BackendPolicy(declaration.id, declaration=declaration)
        self.fx.runtime.active[self.binding.id] = ActiveTurnSnapshot(self.binding.id, "native", "turn", "owner", ActiveState.RUNNING)
        with patch.object(self.admin, "_backend_policy", policy), patch.object(self.fx.app, "_policy", policy):
            self.assertIn(f'data-stop-confirmation="{scope.confirmation}"', (await self.request("/")).body.decode())
            for disposition in (StopDisposition.REQUESTED, StopDisposition.STOPPING, StopDisposition.SENT_UNCONFIRMED):
                self.fx.runtime.stop_result = disposition
                notice = disposition.unconfirmed_notice or (scope.already_stopping if disposition is StopDisposition.STOPPING else scope.acknowledgement)
                card = await self.command("/sessions")
                button = next(b for b in _elements(card.card, "button") if b["text"]["content"] == "停止")
                self.assertEqual(button["confirm"]["text"]["content"], scope.confirmation)
                direct_card_event(self.fx.channel, {})
                await self.fx.app.handle_card_action(direct_button_event(button["behaviors"][0]["value"]))
                self.assertIn(notice, str(self.fx.channel.updates[-1][1]))
                grant = (await self.actions())["stop"]
                result = await self.request("/api/v1/sessions/stop", self.payload(grant))
                self.assertEqual((result.status, json.loads(result.body)["message"]), (200, notice))

    async def test_stored_model_port_is_shared_by_new_defaults_and_scheduled_topics(self):
        for stored in (True, False):
            items = {CapabilityItem.SCHEDULE_TOPIC}
            if stored:
                items.add(CapabilityItem.MODEL_INTENT)
            policy = BackendPolicy("sample", declaration=BackendDeclaration("sample", "Sample", frozenset(items)))
            models = AsyncMock()
            models.model_catalog.return_value = self.fx.runtime.catalog
            async with channel_fixture(policy=policy, stored_models=models) as fx:
                await fx.app.handle_message(FakeMessage("/new", message_id="picker"))
                options = await fx.management.defaults.manage({"mode": "options"})
                plan_catalog, error = await fx.management.schedules.model_catalog_options()
                self.assertIsNone(error)
                self.assertEqual(bool(options["models"]), stored)
                self.assertEqual(plan_catalog, self.fx.runtime.catalog if stored else None)
                self.assertEqual(models.model_catalog.await_count, 3 if stored else 0)
                self.assertEqual(fx.runtime.model_catalog_calls, 0)
                if not stored:
                    with self.assertRaises(BackendUnsupported):
                        await fx.management.resolve_turn_settings(model_id="stale", effort_id="high", service_tier_id="fast")
                    models.resolve_model_settings.assert_not_awaited()

    def test_model_and_progress_authority_are_independent(self):
        for model_editable, progress_editable in ((True, False), (False, True)):
            view = replace(CODEX_FORM, model_editable=model_editable, progress_editable=progress_editable)
            feedback = view.defaults(None).task_feedback
            self.assertFalse(feedback.progress_card_enabled)
            view.validate(model_editable, feedback)
            card = replace(feedback, progress_card_enabled=True)
            if progress_editable:
                view.validate(model_editable, card)
            else:
                with self.assertRaises(BackendUnsupported):
                    view.validate(model_editable, card)
            if not model_editable:
                with self.assertRaises(BackendUnsupported):
                    view.validate(True, feedback)

    async def test_manual_only_form_and_authenticated_dispatch(self):
        names = self.fx.management.names
        old_card = await self.command("/rename")
        old_generate = _card_button_value(old_card, "自动生成")
        old_actions = await self.actions()
        original_page = await self.request("/sessions/ordinary")
        original = RenameControls(original_page.body).hidden
        self.assertFalse(original["session-rename-generate"])
        self.assertFalse(original["save-hint"])
        with patch.object(
            self.fx.management, "names", SessionNames(writer=names.writer)
        ):
            self.assertIn("/rename", await self.command("/"))
            form = await self.command("/rename")
            self.assertNotIn("自动生成", str(form.card))
            self.assertIn("保存后名称同步显示在 Codex App/CLI。", str(form.card))
            field = _elements(form.card, "input")[0]["name"]
            await self.fx.app.handle_card_action(
                direct_card_event(
                    self.fx.channel, {field: "saved"}, message_id="om_form"
                )
            )
            self.assertEqual(
                self.fx.runtime.rename_binding_calls, [(self.binding.id, "saved")]
            )
            await self.fx.app.handle_card_action(
                direct_button_event(old_generate, message_id="om_form")
            )
            self.assertFalse(self.fx.app._rename_name_generations)
            actions = await self.actions()
            self.assertIn("rename", actions)
            self.assertNotIn("generateName", actions)
            page = await self.request("/sessions/ordinary")
            controls = RenameControls(page.body).hidden
            self.assertIn("保存后名称同步显示在 Codex App/CLI。".encode(), page.body)
            self.assertTrue(controls["session-rename-generate"])
            self.assertFalse(controls["save-hint"])
            denied = await self.request(
                "/api/v1/sessions/generate-name",
                self.payload(old_actions["generateName"]),
            )
            self.assertEqual(
                (denied.status, json.loads(denied.body)["code"]),
                (409, "backend_unsupported"),
            )
            saved = await self.request(
                "/api/v1/sessions/rename",
                self.payload(actions["rename"], name="admin saved"),
            )
            self.assertEqual(saved.status, 200)
            self.assertEqual(
                self.fx.runtime.rename_binding_calls[-1],
                (self.binding.id, "admin saved"),
            )
            self.assertEqual(self.fx.runtime.generate_name_calls, [])

    async def test_candidate_never_implies_write_even_with_a_valid_prior_grant_or_card(
        self,
    ):
        old_action = (await self.actions())["rename"]
        old_card = await self.command("/rename")
        field = _elements(old_card.card, "input")[0]["name"]
        with patch.object(
            self.fx.management,
            "names",
            SessionNames(generate=self.fx.management.names.generate),
        ):
            self.assertNotIn("/rename", await self.command("/help"))
            self.assertIn("不支持", await self.command("/rename write"))
            await self.fx.app.handle_card_action(
                direct_card_event(
                    self.fx.channel, {field: "old card"}, message_id="om_old"
                )
            )
            self.assertNotIn("rename", await self.actions())
            response = await self.request(
                "/api/v1/sessions/rename", self.payload(old_action, name="old grant")
            )
            self.assertEqual(
                (response.status, json.loads(response.body)["code"]),
                (409, "backend_unsupported"),
            )
            with self.assertRaises(BackendUnsupported):
                await self.fx.management.rename_current_binding(
                    target=CurrentBindingTarget(self.scope.key, self.binding.id),
                    name="direct",
                )
        self.assertEqual(self.fx.runtime.rename_binding_calls, [])
        self.assertEqual(self.fx.runtime.generate_name_calls, [])

    async def test_no_generator_with_unassembled_thread_namer(self):
        from netizen_cli.runtime.codex.runtime import CodexRuntime
        from netizen_cli.management import ManagementRuntimePort
        from netizen_cli.runtime.codex.ordinary import CodexOrdinarySessions
        from tests.test_codex_runtime import FakeCodex, FakeTerminalCleanup

        codex = FakeCodex()
        runtime = CodexRuntime(codex=codex, bindings=self.fx.store, terminal_cleanup=FakeTerminalCleanup(codex.events))
        self.addAsyncCleanup(runtime.cancel_tasks)
        port = ManagementRuntimePort(runtime, ordinary=CodexOrdinarySessions(runtime))
        self.assertIsNotNone(port.names.writer)
        self.assertIsNone(port.names.generate)

    async def test_new_handler_requires_explicit_classification(self):
        path = "/sessions/rename/future"
        with patch.dict(API_ROUTES, {("GET", path): API_ROUTES["GET", "/identity"]}):
            reply = await self.request("/api/v1" + path)
            self.assertEqual((reply.status, json.loads(reply.body)["code"]), (409, "backend_unsupported"))
        reply = await self.request("/api/v1" + path)
        self.assertEqual(reply.status, 404)

    async def test_admin_turn_files_save_rejects_invalid_values_and_stale_revision(self):
        path = self.fx.project_root / "config.yaml"
        path.write_text("instance: {}\n")
        self.fx.management._turn_files_config = TurnFilesConfigService(
            config_editor=ConfigFileEditor(ConfigFileSnapshot.read(path)),
        )
        route = "/api/v1/turn-files/settings"

        async def read():
            response = await self.request(route)
            self.assertEqual(response.status, 200)
            view = json.loads(response.body)
            self.assertEqual(view["settings"], {"enabled": False})
            return view["actions"]["save"]

        old = await read()
        invalid = await self.request(route, self.payload(await read(), settings={"enabled": 1}))
        self.assertEqual((invalid.status, json.loads(invalid.body)["code"]), (400, "invalid_turn_files_settings"))
        saved = await self.request(route, self.payload(await read(), settings={"enabled": True}))
        self.assertEqual(saved.status, 200)
        self.assertEqual(json.loads(saved.body)["settings"], {"enabled": True})
        stale = await self.request(route, self.payload(old, settings={"enabled": False}))
        self.assertEqual((stale.status, json.loads(stale.body)["code"]), (409, "stale_turn_files_settings"))
        self.assertTrue(self.fx.management.turn_files_enabled)
        self.assertEqual(yaml.safe_load(path.read_text()), {"instance": {}, "turnFiles": {"enabled": True}})

    async def test_agy_admin_refuses_turn_files_and_marks_navigation_unavailable(self):
        policy = BackendPolicy("agy")
        with patch.object(self.admin, "_backend_policy", policy):
            page = await self.request("/")
            self.assertEqual(page.status, 200)
            unavailable = page.body.split(b'data-unavailable="', 1)[1].split(b'"', 1)[0].split()
            self.assertIn(b"files", unavailable)
            for payload in (None, {"settings": {"enabled": True}}):
                response = await self.request("/api/v1/turn-files/settings", payload)
                self.assertEqual((response.status, json.loads(response.body)["code"]), (409, "backend_unsupported"))

    async def test_protected_api_descendants_and_delete_grant(self):
        declaration = BackendDeclaration("sample", "Sample", frozenset())
        policy = BackendPolicy("sample", declaration=declaration).bind(lambda p: p in {Provider.ORDINARY, Provider.HOST})
        with patch.object(self.admin, "_backend_policy", policy):
            for family in ("schedules", "side-topics", "session-tools", "session-tool-access", "progress-card",
                           "question-notifications", "turn-files", "sessions/conversation", "sessions/delete-materialized"):
                with self.subTest(family=family):
                    reply = await self.request("/api/v1/" + family + "/future")
                    self.assertEqual((reply.status, json.loads(reply.body)["code"]), (409, "backend_unsupported"))
            self.assertNotIn("deleteMaterialized", await self.actions())

    async def test_unknown_entries_and_absent_schedule_service(self):
        card = await self.command("/rename")
        action = dict(
            _card_button_value(card, "自动生成"), intent="binding.name.unknown"
        )
        direct_card_event(self.fx.channel, {}, message_id="om_unknown")
        await self.fx.app.handle_card_action(
            direct_button_event(action, message_id="om_unknown")
        )
        self.assertFalse(self.fx.app._rename_name_generations)
        self.assertEqual(self.fx.runtime.rename_binding_calls, [])
        self.assertEqual(self.fx.runtime.generate_name_calls, [])
        result = await self.request("/api/v1/sessions/rename-extra", {})
        self.assertEqual(result.status, 404)
        store = self.fx.store.schedules
        plan = store.create(
            name="reserved topic", instructions="check", project_alias=self.binding.project_alias,
            app_id=self.scope.app_id, chat_id=self.scope.chat_id, workspace=WorkspacePolicy(),
            schedule=ScheduleRule("interval", "UTC", every_minutes=1, anchor=100), request_id="create", now=100,
        )
        claim = store.claim_due(plan.plan_id, app_id=self.scope.app_id, now=160)
        store.set_run(claim.run.id, phase="publishing_topic", topic_id="reserved")
        with patch.object(self.fx.management, "schedules", None):
            message = FakeMessage("/stop", message_id="om_stop", thread_id="reserved")
            with patch.object(self.fx.app, "_control") as control:
                await self.fx.app.handle_message(message)
                self.assertEqual(self.fx.channel.replies[-1], (message.id, "定时任务正在启动，请稍后重发。"))
                control.assert_not_awaited()
            with self.assertRaises(BackendUnsupported):
                await self.fx.app.dispatch_scheduled_run(None)
            result = await self.request("/api/v1/schedules/run-now", {})
            self.assertEqual(
                (result.status, json.loads(result.body)["code"]),
                (409, "backend_unsupported"),
            )
