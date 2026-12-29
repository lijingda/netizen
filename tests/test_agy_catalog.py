import asyncio
from unittest.mock import patch

from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.runtime import limits
from netizen_cli.runtime.contracts import InputRejected, NativeThreadMetadata, ThreadCatalogError
from netizen_cli.session_views import SessionQuery
from tests.support.agy_channel import AgyChannelFixture
from tests.test_agy_process import ScriptedAcpTest


def page(*rows, cursor=None, following=None):
    params = {"cursor": cursor} if cursor is not None else {}
    return ({"expect": "session/list", "params": params}, {"reply": "session/list", "result": {
        "sessions": list(rows), "nextCursor": following}})


class AgyCatalogTests(AgyChannelFixture, ScriptedAcpTest):
    async def test_directory_fills_across_filtered_pages_and_resumes_within_a_native_page(self):
        await self.channel()
        self.store.assign_native_thread_id(self.binding.id, "b")
        second = self.store.create_channel_binding(scope=FeishuScope("cli_test", "two", ScopeKind.DIRECT),
            project_alias="test", creator_id="owner")
        self.store.assign_native_thread_id(second.id, "a")
        position = "opaque: %=/?"
        matches = page({"sessionId": "a", "cwd": "/one", "title": "Alpha"},
                       {"sessionId": "unregistered", "cwd": "/outside"},
                       {"sessionId": "b", "cwd": "/two", "updatedAt": "2025-01-01T00:00:00Z"}, cursor=position)
        self.script(*page({"sessionId": "foreign", "cwd": "/elsewhere"}, following=position), *matches, *matches)
        directory = self.runtime.directory
        self.assertIsNone(directory.archived_page)
        read = directory.active_page
        deadline = asyncio.get_running_loop().time() + 4
        result = await read.query(self.store, SessionQuery(), None, 1, deadline)
        self.assertEqual([(r.metadata.thread_id, r.metadata.name) for r in result.items], [("a", "Alpha")])
        self.assertEqual((result.next_cursor.cursor, result.next_cursor.offset), (position, 1))
        rest = await read.query(self.store, SessionQuery(), result.next_cursor, 2, deadline)
        self.assertEqual([(r.metadata.thread_id, r.metadata.updated_at, r.metadata.created_at)
                          for r in rest.items], [("b", 1735689600, None)])
        self.assertIsNone(rest.next_cursor)

    async def test_exact_summary_follows_native_cursors_and_requires_a_matching_row(self):
        await self.channel()
        decoy = {"sessionId": "target-2", "cwd": "/other", "title": "Other"}
        target = {"sessionId": "target", "cwd": "/one", "title": "Alpha", "updatedAt": "2025-01-01T00:00:00Z"}
        self.script(*page(decoy, target, following="unused"),
                    *page(decoy, following="p"), *page(target, cursor="p"),
                    *page(decoy),
                    {"expect": "session/list"}, {"reply": "session/list", "error": {"code": -32603, "message": "private"}},
                    *page(following="p"), *page(cursor="p", following="p"),
                    *page(target))
        read = self.runtime.directory.summary_exact
        expected = NativeThreadMetadata("target", "Alpha", "", 1735689600)
        for position in ("first", "later"):
            with self.subTest(position=position):
                self.assertEqual(await read("target"), expected)
        for failure in ("absent", "request error", "repeated cursor"):
            with self.subTest(failure=failure):
                with self.assertRaises(ThreadCatalogError) as caught:
                    await read("target")
                self.assertNotIn("private", str(caught.exception))
        self.assertEqual(await read("target"), expected)

    async def test_cold_resume_fails_closed_and_next_attempt_can_prove_cwd(self):
        await self.channel()
        self.store.assign_native_thread_id(self.binding.id, "target")
        decoy = {"sessionId": "target-2", "cwd": "/decoy"}
        target = {"sessionId": "target", "cwd": "/verified"}
        self.script(*page(decoy, following="p"), *page(decoy, cursor="p", following="p"),
                    *page(decoy, target), *page(dict(target, cwd="relative")), *page(),
                    *page(decoy, following="valid"), *page(target, cursor="valid"),
                    {"expect": "session/resume", "params": {"sessionId": "target", "cwd": "/verified"}},
                    {"reply": "session/resume", "result": {}})
        async with self.runtime.lock(self.binding.id):
            for item_budget in (10, 1, 10, 10):
                with self.subTest(item_budget=item_budget), patch.object(limits, "THREAD_CATALOG_MAX_ITEMS", item_budget):
                    with self.assertRaisesRegex(InputRejected, "无法核实工作目录"):
                        await self.runtime.attach_locked(self.binding.id, self.directory)
                    self.assertEqual(self.store.get(self.binding.id).native_thread_id, "target")
                    self.assertFalse(self.runtime.attached)
            attached = await self.runtime.attach_locked(self.binding.id, self.directory)
        self.assertEqual(str(attached.cwd), "/verified")
        # An attached session already has current-generation proof, even if the default differs.
        self.assertEqual(await self.runtime.resolve_binding_cwd(self.binding.id, default_cwd=self.directory), attached.cwd)

    async def test_first_lookup_of_a_process_may_outlast_the_codex_cwd_read(self):
        await self.channel()
        self.store.assign_native_thread_id(self.binding.id, "target")
        self.script(*page({"sessionId": "target", "cwd": "/verified"}),
                    {"expect": "session/resume", "params": {"sessionId": "target", "cwd": "/verified"}},
                    {"reply": "session/resume", "result": {}})
        async with self.runtime.lock(self.binding.id):
            with patch.object(limits, "PREPARED_CWD_READ_TIMEOUT_SECONDS", 0):
                attached = await self.runtime.attach_locked(self.binding.id, self.directory)
        self.assertEqual(str(attached.cwd), "/verified")

    async def test_unanswered_lookup_rejects_only_this_attempt(self):
        await self.channel()
        self.store.assign_native_thread_id(self.binding.id, "target")
        retry, answer = page({"sessionId": "target", "cwd": "/verified"})
        # The cancel notification for the expired lookup has no order relative to the next request.
        self.script(retry, {"receive": [{"cancel_request": "session/list"}, {"method": "session/list", "params": {}}]}, answer,
                    {"expect": "session/resume", "params": {"sessionId": "target", "cwd": "/verified"}},
                    {"reply": "session/resume", "result": {}})
        async with self.runtime.lock(self.binding.id):
            with patch("netizen_cli.runtime.agy.catalog._SESSION_LOOKUP_SECONDS", 0.5):
                with self.assertRaisesRegex(InputRejected, "无法核实工作目录"):
                    await self.runtime.attach_locked(self.binding.id, self.directory)
            self.assertFalse(self.runtime.attached)
            attached = await self.runtime.attach_locked(self.binding.id, self.directory)
        self.assertEqual(str(attached.cwd), "/verified")

    async def test_page_count_bounds_exact_workspace_read_for_fork_without_attaching(self):
        await self.channel()
        self.store.assign_native_thread_id(self.binding.id, "target")
        self.script(*page(following="unused"),
                    *page(following="p"), *page({"sessionId": "target", "cwd": "/proved"}, cursor="p"))
        read = self.runtime.resolve_binding_cwd
        with patch.object(limits, "THREAD_CATALOG_MAX_PAGES", 1):
            with self.assertRaisesRegex(InputRejected, "无法核实工作目录"):
                await read(self.binding.id, default_cwd=self.directory)
        self.assertEqual(str(await read(self.binding.id, default_cwd=self.directory)), "/proved")
        self.assertFalse(self.runtime.attached)
