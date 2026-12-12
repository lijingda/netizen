import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from netizen_cli.management import InstanceManagementService
from netizen_cli.backends import BackendDeclaration, BackendPolicy, BackendUnsupported, CapabilityItem as Item, Provider
from netizen_cli.codex_runtime import CodexRuntime
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.runtime.codex_status import codex_status_source
from netizen_cli.runtime.contracts import NativeConversationPage, NativeThreadCatalogPage, NativeThreadMetadata
from netizen_cli.session_inventory import NativeSessionCursor
from netizen_cli.session_providers import DirectoryPage, SessionDirectory, StatusSource
from netizen_cli.session_views import Availability, BackgroundWork, ContextUsageField, ModelStatusFields, SessionField, SessionInventoryState, SessionQuery
from tests.support.channel_cards import elements
from tests.support.channel_fixtures import channel_fixture
from tests.support.channel_messages import FakeMessage


def declaration(*items):
    return BackendPolicy("sample", declaration=BackendDeclaration("sample", "Sample", frozenset(items)))


class SessionReadPortsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = await self.enterAsyncContext(channel_fixture())
        self.service = self.fx.management
        self.scope = FeishuScope("cli_test", "oc_direct", ScopeKind.DIRECT)
        self.bindings = []
        for name in ("first", "second", "current"):
            binding = (await self.fx.create_binding(self.scope)).binding
            self.fx.runtime.materialize(binding.id, name, cwd=self.fx.project)
            self.bindings.append(self.fx.store.get(binding.id))
        self.deadline = asyncio.get_running_loop().time() + 5

    async def test_conversation_provider_is_available_only_after_installation(self):
        service = InstanceManagementService(
            bindings=self.fx.store, projects=self.fx.projects, runtime=self.service._runtime,
            scope_coordinator=self.service.scope_coordinator, policy=declaration(Item.CONVERSATION_RECORDS),
            directory=SessionDirectory(), status_source=self.service.status_source,
        )
        self.addAsyncCleanup(service.close)
        self.assertFalse(service.has_provider(Provider.CONVERSATION_RECORDS))
        with self.assertRaises(BackendUnsupported):
            await service.binding_conversation(self.bindings[-1].id, thread_id="current", deadline=self.deadline)
        records = AsyncMock()
        records.read_page.return_value = NativeConversationPage("current")
        service.conversation_records = records
        self.assertTrue(service.has_provider(Provider.CONVERSATION_RECORDS))
        await service.binding_conversation(self.bindings[-1].id, thread_id="current", deadline=self.deadline)
        records.read_page.assert_awaited_once()

    async def test_native_scan_keeps_order_and_exact_current_across_filtered_pages(self):
        # More candidates than a SQLite join batch. The oldest row comes first.
        outside = tuple(NativeThreadMetadata(str(i), None, "", updated_at=10) for i in range(101))
        first = NativeThreadMetadata("first", None, "", updated_at=1)
        second = NativeThreadMetadata("second", "Automatic title", "", updated_at=20)
        raw = NativeThreadCatalogPage((*outside, first, second), None)
        read = AsyncMock(side_effect=[NativeThreadCatalogPage(outside, "matches"), raw, raw])
        self.service.directory = SessionDirectory(active_page=DirectoryPage(read, 200, frozenset()))
        self.service.policy = declaration(Item.ACTIVE_DIRECTORY)
        page = await self.service.query_scope_sessions(scope=self.scope, limit=1, deadline=self.deadline)
        self.assertEqual([row.native.metadata for row in page.items], [first])
        self.assertEqual(page.current.record.binding, self.bindings[-1])
        self.assertIsNone(page.current.native.metadata)
        self.assertEqual(page.next_cursor, NativeSessionCursor("matches", 102, 200))
        rest = await self.service.query_sessions(query=SessionQuery(updated_from=5), cursor=page.next_cursor,
                                                 deadline=self.deadline)
        self.assertEqual([row.native.metadata for row in rest.items], [second])
        self.assertIsNone(rest.next_cursor)
        self.assertEqual([call.kwargs["cursor"] for call in read.await_args_list], [None, "matches", "matches"])
        self.assertEqual(self.fx.runtime.thread_summary_calls, [])

    async def test_each_read_can_be_the_only_declared_item(self):
        current = self.bindings[-1]
        row = NativeThreadMetadata("current", None, "")
        active = AsyncMock(return_value=NativeThreadCatalogPage((row,), None))
        archived = AsyncMock(return_value=NativeThreadCatalogPage((row,), None))
        summary = AsyncMock(return_value=row)
        records = AsyncMock()
        records.read_page.return_value = NativeConversationPage("current")
        self.service.directory = SessionDirectory(DirectoryPage(active, 100, frozenset()), DirectoryPage(archived, 100, frozenset()), summary)
        self.service.conversation_records = records
        for only in (Item.ACTIVE_DIRECTORY, Item.ARCHIVED_DIRECTORY, Item.SESSION_SUMMARY, Item.CONVERSATION_RECORDS):
            with self.subTest(only=only):
                self.service.policy = declaration(only).bind(self.service.has_provider)
                for item, state in ((Item.ACTIVE_DIRECTORY, SessionInventoryState.ACTIVE),
                                    (Item.ARCHIVED_DIRECTORY, SessionInventoryState.ARCHIVED)):
                    query = self.service.query_sessions(query=SessionQuery(inventory_state=state), deadline=self.deadline)
                    if item is only:
                        self.assertEqual((await query).items[0].native.metadata, row)
                    else:
                        with self.assertRaises(BackendUnsupported):
                            await query
                metadata = await self.service.binding_metadata_exact(current.id, deadline=self.deadline)
                self.assertEqual(metadata, row if only is Item.SESSION_SUMMARY else None)
                read = self.service.binding_conversation(current.id, thread_id="current", deadline=self.deadline)
                if only is Item.CONVERSATION_RECORDS:
                    self.assertEqual(await read, NativeConversationPage("current"))
                else:
                    with self.assertRaises(BackendUnsupported):
                        await read
        self.assertEqual([read.await_count for read in (active, archived, summary, records.read_page)], [1] * 4)
        records.read_page.assert_awaited_once_with(current, thread_id="current", cursor=None, limit=10,
                                                   previous_page=None, deadline=self.deadline)

    async def test_status_reads_only_declared_fields_without_goal_or_catalog(self):
        current = self.bindings[-1]
        self.fx.channel.replies.clear()
        snapshot = self.fx.runtime.binding_runtime_snapshot(current.id)
        for item in (Item.MODEL_STATUS, Item.CONTEXT_USAGE, Item.SUBSCRIPTION_STATUS, Item.BACKGROUND_WORK):
            with self.subTest(item=item):
                model = AsyncMock(return_value=ModelStatusFields(SessionField(Availability.OBSERVED, "native", "m", 123)))
                context = Mock(return_value=ContextUsageField(Availability.UNOBSERVED, "context", 123))
                subscription = Mock(return_value=None)
                background_work = AsyncMock(return_value=BackgroundWork(3))
                self.service.status_source = StatusSource(lambda _: snapshot, model, context, subscription, background_work)
                policy = declaration(item)
                with (patch.object(self.service, "policy", policy), patch.object(self.fx.app, "_policy", policy),
                      patch.object(self.fx.runtime, "goal_snapshot", side_effect=AssertionError("closed Goal"))):
                    await self.fx.app.handle_message(FakeMessage("/status", message_id="om_status"))
                content = str(self.fx.channel.replies[-1][1].card)
                self.assertEqual("Model：m" in content, item is Item.MODEL_STATUS)
                self.assertNotIn("Speed：", content)
                self.assertEqual("上下文窗口：" in content, item is Item.CONTEXT_USAGE)
                self.assertEqual("Netizen 订阅：" in content, item is Item.SUBSCRIPTION_STATUS)
                self.assertEqual("后台工作：3 项在运行" in content, item is Item.BACKGROUND_WORK)
                self.assertEqual((model.await_count, context.call_count, subscription.call_count, background_work.await_count),
                                 (item is Item.MODEL_STATUS, item is Item.CONTEXT_USAGE,
                                  item is Item.SUBSCRIPTION_STATUS, item is Item.BACKGROUND_WORK))
        self.assertEqual(self.fx.runtime.thread_summary_calls, [])

    def terminal_runtime(self, read, count):
        runtime = CodexRuntime(codex=Mock(), bindings=self.fx.store, terminal_cleanup=Mock(),
                               background_terminal_inspector=SimpleNamespace(running_count=count))
        self.addAsyncCleanup(runtime.cancel_tasks)
        runtime._thread_handle = Mock(return_value=SimpleNamespace(read=read))
        return runtime

    async def test_codex_background_work_reads_only_matching_loaded_threads(self):
        binding = self.bindings[-1]
        read = AsyncMock()
        count = AsyncMock()
        runtime = self.terminal_runtime(read, count)
        observe = codex_status_source(runtime, BackendPolicy("codex")).background_work
        self.assertEqual(await observe(replace(binding, native_thread_id=None)), BackgroundWork(0))
        runtime._thread_handle.assert_not_called()
        count.assert_not_awaited()
        for status, thread_id, page, expected in (
            ("notLoaded", "current", None, BackgroundWork(0)),
            ("idle", "current", (0, False), BackgroundWork(0)),
            ("active", "current", (3, False), BackgroundWork(3)),
            ("idle", "current", (50, True), BackgroundWork(50, True)),
            ("systemError", "current", None, BackgroundWork(None)),
            ("notLoaded", "other", None, BackgroundWork(None)),
        ):
            with self.subTest(status=status, thread_id=thread_id, page=page):
                runtime._thread_handle.reset_mock()
                read.reset_mock()
                count.reset_mock()
                read.return_value = SimpleNamespace(thread=SimpleNamespace(id=thread_id, status=SimpleNamespace(type=status)))
                count.return_value = page
                self.assertEqual(await observe(binding), expected)
                runtime._thread_handle.assert_called_once_with("current")
                read.assert_awaited_once_with(include_turns=False)
                if page is None:
                    count.assert_not_awaited()
                else:
                    count.assert_awaited_once_with("current")
        runtime._background_terminal_inspector = None
        read.return_value = SimpleNamespace(thread=SimpleNamespace(id="current", status=SimpleNamespace(type="idle")))
        self.assertEqual(await observe(binding), BackgroundWork(None))

    async def test_codex_background_work_failures_and_timeout_are_unknown(self):
        binding = self.bindings[-1]

        async def blocked(*args, **kwargs):
            await asyncio.Event().wait()

        for stage in ("read", "list"):
            for timeout in (False, True):
                with self.subTest(stage=stage, timeout=timeout):
                    native = SimpleNamespace(id="current", status=SimpleNamespace(type="active"))
                    read = AsyncMock(return_value=SimpleNamespace(thread=native))
                    count = AsyncMock()
                    failing = read if stage == "read" else count
                    failing.side_effect = blocked if timeout else RuntimeError("private payload")
                    runtime = self.terminal_runtime(read, count)
                    observe = codex_status_source(runtime, BackendPolicy("codex")).background_work
                    with (patch("netizen_cli.channel.constants.SESSION_QUERY_TIMEOUT_SECONDS", 0),
                          self.assertLogs("netizen_cli.codex_runtime", level="WARNING") as logs):
                        self.assertEqual(await asyncio.wait_for(observe(binding), 2), BackgroundWork(None))
                    record, = logs.records
                    self.assertEqual((record.binding_id, record.thread_id, record.error_type),
                                     (binding.id, "current", "TimeoutError" if timeout else "RuntimeError"))
                    self.assertNotIn("private payload", str(logs.output))
                    self.assertEqual(count.await_count, int(stage == "list"))

    async def test_background_work_status_lines(self):
        for work, line in (
            (BackgroundWork(0), "后台工作：无"),
            (BackgroundWork(2), "后台工作：2 项在运行"),
            (BackgroundWork(50, True), "后台工作：50 项以上在运行"),
            (BackgroundWork(None), "后台工作：无法确认"),
        ):
            with self.subTest(work=work):
                self.service.status_source = replace(self.service.status_source, background_work=AsyncMock(return_value=work))
                await self.fx.app.handle_message(FakeMessage("/status", message_id="om_status"))
                card = self.fx.channel.replies[-1][1].card
                self.assertIn(line, [row["content"] for row in elements(card, "plain_text")])
