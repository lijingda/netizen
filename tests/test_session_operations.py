"""Exercise the same operation through the published Feishu and Admin entries."""

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime
from html.parser import HTMLParser
import unittest
from unittest.mock import AsyncMock, Mock, patch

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
from netizen_cli.domain import ActiveState, CardControlName, ControlName, FeishuScope, NativeCapability, ScopeKind
from netizen_cli.experience import COMMAND_SPECS, InvalidInteraction, parse_message
from netizen_cli.codex_runtime import CodexRuntime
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
from netizen_cli.session_settings import SessionFormView, SessionSettings, SessionSettingsError
from netizen_cli.session_models import ModelField, ModelWriteRejected, SessionModelOptions
from netizen_cli.worktrees.policy import WorkspacePolicy
from tests.support.channel_cards import (
    _card_button_value,
    _elements,
    direct_button_event,
    direct_card_event,
    form_values,
    new_form_values,
)
from tests.support.channel_fixtures import channel_fixture
from tests.support.channel_messages import FakeMessage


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


class NativeModelProvider:
    def __init__(self):
        self.config = SessionModelOptions(
            ModelField("a", (("a", "Model A"), ("b", "Model B"))),
            ModelField("low", (("low", "Low"), ("high", "High"))),
            ModelField("slow", (("slow", "Slow"), ("fast", "Fast"))))
        self.writes = []
        self.reads = []
        self.fail = None

    def options(self, binding):
        self.reads.append(binding.native_thread_id)
        return self.config

    async def load_options(self, binding):
        return self.options(binding)

    @asynccontextmanager
    async def edit(self, binding):
        assert binding.native_thread_id == "native"
        yield self

    async def write(self, name, value):
        self.writes.append((name, value))
        if self.fail and self.fail[0] == name:
            raise self.fail[1]
        self.config = replace(self.config, **{name: replace(getattr(self.config, name), current=value)})
        return self.config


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
        self.enterContext(patch("netizen_cli.runtime.queries.AppServerThreadHistory", return_value=history))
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
        runner = SessionMcpRunner(policy)
        self.assertEqual([t.name for t in (await runner._list_tools(None, None)).tools], ["suppress_reply"])
        for mcp, name in ((runner, "create_thread"), (ScheduleMcpRunner(policy), "cron_manage"),
                          (OutcomeMcpRunner(policy), "report_run_outcome"),
                          (WorkItemMcpRunner(policy), "create_item")):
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


    async def native_model_editor(self, *items):
        port = NativeModelProvider()
        policy = BackendPolicy("sample", declaration=BackendDeclaration("sample", "Sample",
            frozenset({CapabilityItem.MODEL_APPLY, CapabilityItem.ACTIVE_DIRECTORY, *items})))
        self.fx = await self.enterAsyncContext(channel_fixture(policy=policy, session_models=port))
        self.open_admin(self.fx.project_root, self.fx.management, "ou_admin")
        await self.fx.new()
        self.binding = self.fx.store.active_binding(self.scope.key)
        return port

    async def test_model_card_and_admin_bind_to_native_options_and_report_individual_writes(self):
        port = await self.native_model_editor()
        self.assertNotIn("config_model", form_values(await self.command("/model")))
        self.assertNotIn("new_model", form_values(await self.command("/new")))
        self.assertEqual(port.reads, [])
        lazy = await self.request("/api/v1/sessions?inventoryState=lazy")
        lazy_grant = json.loads(lazy.body)["items"][0]["actions"]["configure"]
        self.fx.runtime.materialize(self.binding.id, "native", cwd=self.fx.project)
        self.fx.runtime.thread_metadata_values["native"] = NativeThreadMetadata("native", None, "")
        path = f"/api/v1/sessions/options?bindingId={self.binding.id}&threadId="
        self.assertEqual((await self.request(path + "wrong")).status, 409)
        self.assertEqual(port.reads, [])
        config = await self.command("/config")
        options = json.loads((await self.request(path + "native")).body)
        self.assertEqual(set(options["fields"]), {"model", "effort"})
        fields = form_values(config)
        self.assertEqual({k: v for k, v in fields.items() if k.startswith("native_")},
                         {"native_model": "a", "native_effort": "low"})
        action = _card_button_value(config, "保存会话配置")
        self.assertEqual(action["stamp"], options["stamp"])
        refused = await self.request("/api/v1/sessions/configure", self.payload(lazy_grant,
            nativeModel={"stamp": options["stamp"], "values": {"model": "b", "effort": "high"}}))
        self.assertEqual(refused.status, 400)
        self.assertEqual(port.writes, [])
        event = direct_card_event(self.fx.channel, fields | {"native_model": "b", "native_effort": "high",
                                                             "config_task_reactions": "task-feedback:v2:on"})
        event.action.value = action
        port.fail = ("effort", ModelWriteRejected())
        await self.fx.app.handle_card_action(event)
        self.assertEqual(port.writes, [("model", "b"), ("effort", "high")])
        message_id, result = self.fx.channel.updates[-1]
        self.assertEqual(message_id, event.message_id)
        self.assertEqual(result["header"]["template"], "orange")
        self.assertIn("Model B", str(result))
        self.assertIn("思考强度", str(result))
        self.assertTrue(self.fx.store.get(self.binding.id).task_feedback.reaction_pulse_enabled)
        await self.fx.app.handle_card_action(event)
        self.assertEqual(len(port.writes), 2)
        route = "/api/v1/sessions/configure"
        values = {"model": "a", "effort": "high"}
        native = {"stamp": options["stamp"], "values": values}
        async def submit(body):
            return await self.request(route, self.payload((await self.actions())["configure"], nativeModel=body))
        self.assertEqual((await submit(native)).status, 409)
        self.assertEqual((await submit({**native, "values": {}})).status, 409)
        native["stamp"] = json.loads((await self.request(path + "native")).body)["stamp"]
        for forged in ({"model": "bad"}, {"model": "a", "effort": "bad"}, {"unknown": "a"}, {**values, "speed": "fast"}):
            self.assertGreaterEqual((await submit({**native, "values": forged})).status, 400)
        self.assertEqual(len(port.writes), 2)
        port.fail = ("effort", TimeoutError())
        payload = self.payload((await self.actions())["configure"], nativeModel=native)
        response = await self.request(route, payload)
        self.assertEqual(response.status, 200, response.body)
        receipt = json.loads(response.body)
        self.assertEqual([receipt[k] for k in ("confirmed", "failed", "outcome")], [["model"], "effort", "unknown"])
        self.assertIn("Model A", receipt["message"])
        self.assertIn("思考强度", receipt["message"])
        self.assertEqual((await self.request(route, payload)).status, 409)
        self.assertEqual(port.writes[2:], [("model", "a"), ("effort", "high")])
        self.assertIsNone(self.fx.store.get(self.binding.id).turn_settings)
        self.assertTrue(all(call["settings"] is None for call in self.fx.runtime.configure_settings_calls))
        self.assertEqual(self.fx.runtime.model_catalog_calls, 0)

    async def test_admin_combined_model_and_feedback_handoff(self):
        port = await self.native_model_editor()
        self.fx.runtime.materialize(self.binding.id, "native", cwd=self.fx.project)
        self.fx.runtime.thread_metadata_values["native"] = NativeThreadMetadata("native", None, "")
        async def save(model, stamp=None):
            page = json.loads((await self.request("/api/v1/sessions")).body)["items"][0]
            options = json.loads((await self.request(f"/api/v1/sessions/options?bindingId={self.binding.id}&threadId=native")).body)
            feedback = page["sessionSettings"]
            feedback["reaction_pulse_enabled"] = not feedback["reaction_pulse_enabled"]
            payload = self.payload(page["actions"]["configure"], sessionSettings=feedback,
                nativeModel={"stamp": stamp or options["stamp"], "values": model})
            route = "/api/v1/sessions/configure"
            result = await self.request(route, payload)
            self.assertEqual(result.status, 200, result.body)
            self.assertEqual((await self.request(route, payload)).status, 409)
            return json.loads(result.body)

        port.fail = ("effort", ModelWriteRejected())
        result = await save({"model": "b", "effort": "high"})
        self.assertEqual((result["confirmed"], result["failed"], result["feedback"]["outcome"]), (["model"], "effort", "confirmed"))
        self.assertEqual(port.writes, [("model", "b"), ("effort", "high")])
        self.assertTrue(self.fx.store.get(self.binding.id).task_feedback.reaction_pulse_enabled)
        result = await save({"model": "a"}, stamp="stale")
        self.assertEqual((result["outcome"], result["feedback"]["outcome"]), ("rejected", "confirmed"))
        self.assertFalse(self.fx.store.get(self.binding.id).task_feedback.reaction_pulse_enabled)
        with patch.object(self.fx.management, "configure_exact_binding", side_effect=TimeoutError()):
            result = await save({"model": "a"})
        self.assertEqual((result["confirmed"], result["feedback"]["outcome"], result["failed"]),
                         (["model"], "unknown", "sessionSettings"))

    async def test_feishu_and_admin_apply_only_submitted_native_selects(self):
        port = await self.native_model_editor()
        self.fx.runtime.materialize(self.binding.id, "native", cwd=self.fx.project)
        self.fx.runtime.thread_metadata_values["native"] = NativeThreadMetadata("native", None, "")

        async def feishu(values):
            card = await self.command("/config")
            fields = {key: value for key, value in form_values(card).items() if not key.startswith("native_")}
            event = direct_card_event(self.fx.channel, fields | {"native_" + k: v for k, v in values.items()})
            event.action.value = _card_button_value(card, "保存会话配置")
            await self.fx.app.handle_card_action(event)
            result = self.fx.channel.updates[-1][1]
            self.assertEqual(result["header"]["template"], "green" if values else "blue")
            return str(result["body"])

        async def admin(values):
            view = await self.request(f"/api/v1/sessions/options?bindingId={self.binding.id}&threadId=native")
            native = {"stamp": json.loads(view.body)["stamp"], "values": values}
            response = await self.request("/api/v1/sessions/configure",
                self.payload((await self.actions())["configure"], nativeModel=native))
            self.assertEqual(response.status, 200, response.body)
            result = json.loads(response.body)
            self.assertEqual(result["confirmed"], list(values))
            self.assertIsNone(result["failed"])
            return result["message"]

        for submit, model in ((feishu, "b"), (admin, "a")):
            with self.subTest(entry=submit.__name__):
                port.writes.clear()
                label = dict(port.config.model.choices)[model]
                self.assertIn(label, await submit({"model": model}))
                self.assertNotIn(label, await submit({}))
                self.assertEqual(port.writes, [("model", model)])
                self.assertEqual(port.config.effort.current, "low")

    async def test_apply_only_creation_defaults_and_saved_plans_do_not_store_model_intent(self):
        port = await self.native_model_editor(CapabilityItem.SCHEDULE_TOPIC)
        picker = await self.command("/new")
        await self.fx.app.handle_card_action(direct_card_event(self.fx.channel, new_form_values(picker)))
        binding = self.fx.store.active_binding(self.scope.key)
        self.assertNotEqual(self.binding.id, binding.id)
        self.assertIsNone(binding.turn_settings)
        host_config = await self.command("/config")
        for card in (picker, host_config):
            hint = next(row["content"] for row in _elements(card.card, "markdown") if "默认设置" in row["content"])
            self.assertIn("Sample", hint)
            self.assertIn("/config", hint)
        event = direct_card_event(self.fx.channel, form_values(host_config))
        event.action.value = _card_button_value(host_config, "保存会话配置")
        event.action.form_value["config_task_reactions"] = "task-feedback:v2:on"
        await self.fx.app.handle_card_action(event)
        self.assertTrue(self.fx.store.get(binding.id).task_feedback.reaction_pulse_enabled)
        defaults = self.fx.management.defaults
        await defaults.manage({"mode": "save", "kind": "chat", "chat_id": self.scope.chat_id,
            "expected_revision": None, "project": "test", "session_settings": SessionSettings().to_dict()})
        self.assertIsNone((await defaults.resolve(self.scope.chat_id)).session_settings.turn_settings)
        plan = await self.fx.management.schedules.manage({"mode": "create", "name": "daily", "instructions": "review",
            "request_id": "save-native", "schedule": {"kind": "interval", "timezone": "UTC", "every_minutes": 15}},
            scope_key=self.scope.key, source="card")
        self.assertTrue(plan["ok"], plan)
        self.assertIsNone(self.fx.store.schedules.get(plan["plan"]["id"]).session_settings.turn_settings)
        self.assertEqual((port.reads, port.writes, self.fx.runtime.model_catalog_calls), ([], [], 0))

        self.fx.runtime.materialize(binding.id, "native", cwd=self.fx.project)
        port.config = SessionModelOptions()
        attached = await self.command("/config")
        self.assertNotIn("首条消息", str(attached.card))
        self.assertIn("config_task_reactions", form_values(attached))

    async def test_old_two_form_save_asks_to_reopen_instead_of_dropping_native_selections(self):
        port = await self.native_model_editor()
        self.fx.runtime.materialize(self.binding.id, "native", cwd=self.fx.project)
        card = await self.command("/config")
        fields = {k: v for k, v in form_values(card).items() if not k.startswith("native_")}
        fields["config_task_reactions"] = "task-feedback:v2:on"
        event = direct_card_event(self.fx.channel, fields)
        event.action.value = {"config_target": _card_button_value(card, "保存会话配置")["config_target"]}
        await self.fx.app.handle_card_action(event)
        self.assertEqual(self.fx.runtime.configure_settings_calls, [])
        self.assertEqual(port.writes, [])
        self.assertIn("重新发送 /config", str(self.fx.channel.updates[-1][1]))

    async def test_admin_model_change_preserves_a_native_change_to_an_unedited_field(self):
        port = await self.native_model_editor()
        self.fx.runtime.materialize(self.binding.id, "native", cwd=self.fx.project)
        self.fx.runtime.thread_metadata_values["native"] = NativeThreadMetadata("native", None, "")
        original_write = port.write
        async def write(name, value):
            await original_write(name, value)
            if name == "model":
                port.config = replace(port.config, model=ModelField(value, ((value, "Updated label"),)),
                                      effort=replace(port.config.effort, current="high"))
            return port.config
        with patch.object(port, "write", write):
            view = await self.request(f"/api/v1/sessions/options?bindingId={self.binding.id}&threadId=native")
            native = {"stamp": json.loads(view.body)["stamp"], "values": {"model": "b", "effort": "low"}}
            receipt = await self.request("/api/v1/sessions/configure",
                self.payload((await self.actions())["configure"], nativeModel=native))
        self.assertEqual(receipt.status, 200, receipt.body)
        saved = json.loads(receipt.body)
        self.assertEqual(saved["confirmed"], ["model"])
        self.assertIn("Model B", saved["message"])
        self.assertEqual(port.writes, [("model", "b")])
        self.assertEqual(port.config.effort.current, "high")

    async def test_native_editor_validates_identity_revision_and_independent_dimensions(self):
        port = await self.native_model_editor(CapabilityItem.SPEED)
        port.config = replace(port.config, model=None, speed=ModelField("slow", (("slow", "Slow"), ("fast", ""))))
        self.fx.runtime.materialize(self.binding.id, "native", cwd=self.fx.project)
        config = await self.command("/model")
        self.assertEqual({k: v for k, v in form_values(config).items() if k.startswith("native_")},
                         {"native_effort": "low", "native_speed": "slow"})
        target = CurrentBindingTarget(self.scope.key, self.binding.id)
        values = {"effort": "high", "speed": "fast"}
        async def apply(thread="native", revisions=(1, 1, 1)):
            return await self.fx.management.apply_session_models(target, thread_id=thread, revisions=revisions,
                stamp=_card_button_value(config, "保存会话配置")["stamp"], values=values)
        for thread, revisions in [("native", (1, 1, 2)), ("other", (1, 1, 1))]:
            with self.assertRaises(SessionSettingsError):
                await apply(thread, revisions)
        for state in (ActiveState.STOPPING, ActiveState.OBSERVATION_UNAVAILABLE):
            self.fx.runtime.active[self.binding.id] = ActiveTurnSnapshot(self.binding.id, "native", "turn", "owner", state)
            with self.assertRaises(SessionSettingsError):
                await apply()
        del self.fx.runtime.active[self.binding.id]
        self.assertEqual(port.writes, [])
        receipt = await apply()
        self.assertEqual(receipt.confirmed, ("effort", "speed"))
        for label in ("思考强度", "High", "速度", "fast"):
            self.assertIn(label, receipt.message)
        self.assertEqual(port.writes, list(values.items()))
        config = await self.command("/model")
        event = direct_card_event(self.fx.channel, form_values(config) | {"native_effort": "low", "native_speed": "slow"})
        event.action.value = _card_button_value(config, "保存会话配置")
        await self.fx.new()
        await self.fx.app.handle_card_action(event)
        self.assertEqual(port.writes, list(values.items()))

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
            view = SessionFormView(model_editable, progress_editable)
            feedback = view.defaults(None).task_feedback
            self.assertEqual(feedback.progress_card_enabled, progress_editable)
            view.validate(model_editable, feedback)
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
        from netizen_cli.codex_runtime import CodexRuntime
        from netizen_cli.management import ManagementRuntimePort
        from netizen_cli.runtime.codex_ordinary import CodexOrdinarySessions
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

    async def test_protected_api_descendants_and_delete_grant(self):
        declaration = BackendDeclaration("sample", "Sample", frozenset())
        policy = BackendPolicy("sample", declaration=declaration).bind(lambda p: p in {Provider.ORDINARY, Provider.HOST})
        with patch.object(self.admin, "_backend_policy", policy):
            for family in ("schedules", "side-topics", "session-tools", "session-tool-access", "progress-card",
                           "question-notifications", "sessions/conversation", "sessions/delete-materialized"):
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
