import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from netizen_cli.backends import BackendDeclaration, BackendPolicy, BackendUnsupported, CapabilityItem as Item
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.runtime.contracts import NativeConversationPage, NativeThreadCatalogPage, NativeThreadMetadata
from netizen_cli.session_inventory import NativeSessionCursor
from netizen_cli.session_providers import DirectoryPage, SessionDirectory, StatusSource
from netizen_cli.session_views import Availability, ContextUsageField, ModelStatusFields, SessionField, SessionInventoryState, SessionQuery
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

    async def test_native_page_keeps_size_order_empty_continuation_and_exact_current(self):
        # More candidates than a SQLite join batch. The oldest row comes first.
        outside = tuple(NativeThreadMetadata(str(i), None, "", updated_at=10) for i in range(101))
        first = NativeThreadMetadata("first", None, "", updated_at=1)
        second = NativeThreadMetadata("second", "Automatic title", "", updated_at=20)
        read = AsyncMock(side_effect=[NativeThreadCatalogPage((*outside, first, second), "next"),
                                      NativeThreadCatalogPage(outside, "last"),
                                      NativeThreadCatalogPage((first, second), None)])
        self.service.directory = SessionDirectory(active_page=DirectoryPage(read))
        self.service.policy = declaration(Item.ACTIVE_DIRECTORY)
        page = await self.service.query_scope_sessions(scope=self.scope, limit=1, deadline=self.deadline)
        self.assertEqual([row.native.metadata for row in page.items], [first, second])
        self.assertEqual(page.current.record.binding, self.bindings[-1])
        self.assertIsNone(page.current.native.metadata)
        self.assertEqual(page.next_cursor, NativeSessionCursor("next"))
        empty = await self.service.query_sessions(cursor=page.next_cursor, deadline=self.deadline)
        self.assertEqual((empty.items, empty.next_cursor), ((), NativeSessionCursor("last")))
        filtered = await self.service.query_sessions(query=SessionQuery(updated_from=5), cursor=empty.next_cursor,
                                                    deadline=self.deadline)
        self.assertEqual([row.native.metadata for row in filtered.items], [second])
        self.assertEqual([call.kwargs["cursor"] for call in read.await_args_list], [None, "next", "last"])
        self.assertEqual(self.fx.runtime.thread_summary_calls, [])

    async def test_each_read_can_be_the_only_declared_item(self):
        current = self.bindings[-1]
        row = NativeThreadMetadata("current", None, "")
        active = AsyncMock(return_value=NativeThreadCatalogPage((row,), None))
        archived = AsyncMock(return_value=NativeThreadCatalogPage((row,), None))
        summary = AsyncMock(return_value=row)
        records = AsyncMock()
        records.read_page.return_value = NativeConversationPage("current")
        self.service.directory = SessionDirectory(DirectoryPage(active), DirectoryPage(archived), summary)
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
        for item in (Item.MODEL_STATUS, Item.CONTEXT_USAGE, Item.SUBSCRIPTION_STATUS):
            with self.subTest(item=item):
                model = AsyncMock(return_value=ModelStatusFields(SessionField(Availability.OBSERVED, "native", "m", 123)))
                context = Mock(return_value=ContextUsageField(Availability.UNOBSERVED, "context", 123))
                subscription = Mock(return_value=None)
                self.service.status_source = StatusSource(lambda _: snapshot, model, context, subscription)
                policy = declaration(item)
                with (patch.object(self.service, "policy", policy), patch.object(self.fx.app, "_policy", policy),
                      patch.object(self.fx.runtime, "goal_snapshot", side_effect=AssertionError("closed Goal"))):
                    await self.fx.app.handle_message(FakeMessage("/status", message_id="om_status"))
                content = str(self.fx.channel.replies[-1][1].card)
                self.assertEqual("Model：m" in content, item is Item.MODEL_STATUS)
                self.assertNotIn("Speed：", content)
                self.assertEqual("上下文窗口：" in content, item is Item.CONTEXT_USAGE)
                self.assertEqual("Netizen 订阅：" in content, item is Item.SUBSCRIPTION_STATUS)
                self.assertEqual((model.await_count, context.call_count, subscription.call_count),
                                 (item is Item.MODEL_STATUS, item is Item.CONTEXT_USAGE, item is Item.SUBSCRIPTION_STATUS))
        self.assertEqual(self.fx.runtime.thread_summary_calls, [])
