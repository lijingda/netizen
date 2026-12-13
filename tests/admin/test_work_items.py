from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlencode

import yaml

from netizen_cli.admin.auth import AdminAuth
from netizen_cli.admin.file_previews import PreviewUnavailable, render_markdown
from netizen_cli.admin.port_config import ConfigFileEditor, ConfigFileSnapshot
from netizen_cli.admin.transport import Request
from netizen_cli.admin.users import AdminUsers
from netizen_cli.admin.web import AdminWebApplication
from netizen_cli.bindings import BindingNotFound, BindingQueryBusy, BindingQueryTimeout
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.mcp_callers import CallerIdentity
from netizen_cli.runtime.contracts import NativeThreadMetadata
from netizen_cli.session_providers import SessionDirectory, StatusSource
from netizen_cli.sessions.policy import SessionAccessRule, SessionPolicyService
from netizen_cli.work_items.errors import WorkItemError
from netizen_cli.work_items.models import RelationType, Status
from netizen_cli.work_items.schema import CreateItem, InitialRelation
from netizen_cli.work_items.service import WorkItemService
from netizen_cli.work_items.settings import WorkItemConfigService, WorkItemSettings
from tests.support.channel_fixtures import side_channel_fixture


class WorkItemAdminTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = await self.enterAsyncContext(side_channel_fixture())
        self.management = self.env.management
        self.path = self.env.project_root / "config.yaml"
        self.path.write_text("instance: {other: keep}\n")
        self.config = WorkItemConfigService(WorkItemSettings(True), tools_loaded=False,
                                           editor=ConfigFileEditor(ConfigFileSnapshot.read(self.path)))
        self.service = WorkItemService(self.env.store, "cli_test", self.config, SessionPolicyService(),
                                       self.management.policy, self.env.runtime)
        self.management.work_items = self.service
        users = AdminUsers(self.env.project_root, "cli_test")
        member = users.add_initial("ou_admin")
        auth = AdminAuth(users)
        self.web = AdminWebApplication(management=self.management, auth=auth)
        self.addCleanup(self.web.close_auth)
        self.web.configure_authorities(("127.0.0.1:8787",))
        self.web.open_admission()
        self.token = auth.issue_session(member.identity, source_ip="127.0.0.1",
                                        expected_add_revision=member.add_revision).token
        self.binding = self.binding_for("one")
        self.storage = self.env.store.work_items
        self.base = "/api/v1/work-items"

    def binding_for(self, name):
        binding = self.env.store.create_channel_binding(
            scope=FeishuScope("cli_test", "oc_" + name, ScopeKind.GROUP), creator_id="ou_fixture", project_alias="test")
        self.env.runtime.materialize(binding.id, "thread-" + name, cwd=self.env.project)
        return self.env.store.get(binding.id)

    def create(self, name, status=Status.TODO, relations=(), description="", labels=()):
        result = self.storage.create("cli_test", self.binding.id, self.binding.native_thread_id,
            CreateItem(requestId=name, title=name, description=description, status=status, relations=list(relations),
                       labels=list(labels)))
        return result["item"]["itemId"]

    async def request(self, suffix="", method="GET", body=None, auth=True):
        response = await self.web.handle(Request(
            method=method.encode(), target=(self.base + suffix).encode(), http_version=b"1.1",
            raw_headers=((b"Host", b"127.0.0.1:8787"), (b"Origin", b"http://127.0.0.1:8787"),
                         (b"Content-Type", b"application/json"),
                         (b"Cookie", ("netizen_admin_session=" + (self.token if auth else "invalid")).encode())),
            body=json.dumps(body).encode() if body is not None else b"", request_id="item-test",
            peer=("127.0.0.1", 12345), sockname=("127.0.0.1", 8787)))
        return response.status, json.loads(response.body)

    async def grant(self):
        status, view = await self.request("/settings")
        self.assertEqual(status, 200, view)
        return {k: view["actions"]["save"][k] for k in ("csrfToken", "actionToken", "target")}

    async def test_authenticated_read_only_surface_and_config_conflicts(self):
        for suffix, method in [("", "GET"), ("/detail?itemId=T-1", "GET"), ("/settings", "GET"), ("/settings", "POST")]:
            self.assertEqual((await self.request(suffix, method, auth=False))[0], 401)
        item = self.create("example")
        _, view = await self.request("/settings")
        self.assertTrue(view["editable"] and view["enabled"] and view["active"])
        self.assertFalse(view["toolsLoaded"])
        self.assertEqual(view["statuses"], [dict(value=s.value, label=s.label, ended=s.ended, order=s.order) for s in Status])
        self.assertEqual(view["dependencyFilters"], [{"value": "met", "label": "已满足"},
                                                    {"value": "unmet", "label": "有未完成"}])
        self.assertEqual(view["relationTypes"], [dict(value=r.value, forwardLabel=r.forward_label,
            reverseLabel=r.reverse_label, directed=r.directed, acyclic=r.acyclic) for r in RelationType])
        for suffix in ["", "/detail?itemId=" + item]:
            code, result = await self.request(suffix)
            self.assertEqual(code, 200, result)
            self.assertNotIn("actionToken", json.dumps(result))
        for suffix in ["", "/detail", "/create", "/update", "/delete", "/link", "/relate"]:
            self.assertEqual((await self.request(suffix, "POST", {}))[0], 404)

        old, fresh = await self.grant(), await self.grant()
        async def save(grant, enabled):
            return await self.request("/settings", "POST", {**grant, "enabled": enabled})
        self.assertEqual((await self.request("/settings", "POST", {"enabled": False}))[0], 400)
        self.assertEqual((await save({**fresh, "csrfToken": "incorrect"}, False))[0], 403)
        self.assertEqual((await save(await self.grant(), 1))[0], 400)
        code, after = await save(fresh, False)
        self.assertEqual(code, 200, after)
        self.assertEqual((after["enabled"], after["active"], after["toolsLoaded"]), (False, True, False))
        self.assertNotEqual(after["revision"], view["revision"])
        self.assertEqual(yaml.safe_load(self.path.read_bytes()), {"instance": {"other": "keep"}, "workItems": {"enabled": False}})
        for grant in (old, fresh):
            self.assertEqual((await save(grant, True))[0], 409)
        for suffix in ("", "/detail?itemId=" + item):
            self.assertEqual((await self.request(suffix))[0], 200)
        self.assertEqual((await save(await self.grant(), True))[0], 200)
        self.assertEqual((await self.request("/detail?itemId=" + item))[0], 200)
        with patch("netizen_cli.admin.port_config.os.replace", side_effect=OSError):
            self.assertEqual((await save(await self.grant(), False))[0], 503)
        self.assertTrue(self.config.current.enabled)
        grant = await self.grant()
        conflict = b"instance: {other: manual}\n"
        self.path.write_bytes(conflict)
        code, error = await save(grant, False)
        self.assertEqual((code, error["code"]), (409, "configuration_changed"))
        self.assertEqual(self.path.read_bytes(), conflict)
        self.assertTrue(self.config.current.enabled)
        self.service.config = WorkItemConfigService(WorkItemSettings(True), editor=None, tools_loaded=True)
        _, readonly = await self.request("/settings")
        self.assertFalse(readonly["editable"])
        self.assertFalse(readonly["actions"])

    async def test_saving_on_does_not_open_item_content_before_restart(self):
        self.service.config = WorkItemConfigService(WorkItemSettings(), tools_loaded=False,
            editor=ConfigFileEditor(ConfigFileSnapshot.read(self.path)))
        item = self.create("retained")
        code, view = await self.request("/settings", "POST", {**await self.grant(), "enabled": True})
        self.assertEqual(code, 200)
        self.assertEqual((view["enabled"], view["active"], view["toolsLoaded"]), (True, False, False))
        for suffix in ("", "/detail?itemId=" + item, "/labels"):
            code, error = await self.request(suffix)
            self.assertEqual((code, error["code"]), (409, "work_items_disabled"))

    async def test_strict_queries_and_bounded_read_errors(self):
        for suffix in ["?extra=x", "/settings?x=1", "?pageSize=10", "?partOf=T-01", "?status=bad",
                       "?cursor=", "?cursor=bad", "?partOf=T-9223372036854775808", "?status=todo&status=",
                       "/detail", "/detail?itemId=01", "/detail?itemId=T-1&extra=z",
                       "/detail?itemId=T-1&relationCursor=bad", "/detail?itemId=T-1&sessionCursor=bad"]:
            with self.subTest(suffix=suffix):
                self.assertEqual((await self.request(suffix))[0], 400)
        for key in ["partOf", "keyword", "cursor", "pageSize"]:
            self.assertEqual((await self.request("?" + key + "=1&" + key + "=2"))[0], 400)
        for key in ["itemId", "relationCursor", "sessionCursor"]:
            self.assertEqual((await self.request("/detail?itemId=T-1&" + key + "=T-2&" + key + "=T-3"))[0], 400)
        self.assertEqual((await self.request("/detail?itemId=T-1"))[0], 404)
        for error, code in [(BindingQueryBusy(), 429), (BindingQueryTimeout(), 504)]:
            with patch.object(self.storage, "_read", side_effect=error):
                for suffix in ("", "/detail?itemId=T-1"):
                    status, result = await self.request(suffix)
                    self.assertEqual(status, code)
                    self.assertNotIn("items", result)

    async def test_real_filtered_pages_totals_and_cursors(self):
        parent = self.create("parent", Status.DONE)
        edge = InitialRelation(type=RelationType.PART_OF, targetItemId=parent)
        expected = {self.create(f"member {i}", Status.TODO if i % 2 else Status.NEEDS_USER, [edge]) for i in range(23)}
        self.create("other")
        query = "?status=todo&status=needs_user&keyword=member&partOf=" + parent
        _, first = await self.request(query)
        _, second = await self.request(query + "&" + urlencode({"cursor": first["nextCursor"]}))
        self.assertEqual((first["total"], second["total"], len(first["items"]), len(second["items"])), (23, 23, 20, 3))
        self.assertEqual({r["itemId"] for r in first["items"] + second["items"]}, expected)
        self.assertIsNone(second["nextCursor"])
        self.assertEqual((await self.request("?keyword=other&" + urlencode({"cursor": first["nextCursor"]})))[0], 400)
        self.assertEqual((await self.request("?pageSize=50"))[1]["total"], 24)
        self.assertEqual((await self.request("?status=done"))[1]["items"][0]["itemId"], parent)
        _, detail = await self.request("/detail?itemId=" + parent)
        _, more = await self.request("/detail?itemId=" + parent + "&" + urlencode({"relationCursor": detail["nextRelationCursor"]}))
        self.assertEqual([len(r["relations"]) for r in (detail, more)], [20, 3])

    async def test_dependencies_filter_query(self):
        prerequisite = self.create("prerequisite")
        dependent = self.create("dependent", relations=[
            InitialRelation(type=RelationType.DEPENDS_ON, targetItemId=prerequisite)])
        for mode, expected in (("met", prerequisite), ("unmet", dependent)):
            status, result = await self.request("?dependencies=" + mode)
            self.assertEqual((status, result["total"]), (200, 1))
            self.assertEqual([r["itemId"] for r in result["items"]], [expected])
        for value in ("unknown", "", "met&dependencies=unmet", "met&dependencies=met"):
            status, error = await self.request("?dependencies=" + value)
            self.assertEqual((status, error["code"]), (400, "invalid_dependencies"))

    async def test_label_filters_catalog_and_invalid_arguments(self):
        self.assertEqual((await self.request("/labels", auth=False))[0], 401)
        self.assertEqual((await self.request("/labels", method="POST", body={}))[0], 404)
        first = self.create("local", labels=[" Straße　 : Ａ", "Checked"])
        self.create("finished", Status.DONE, labels=["STRASSE：a", "Zulu"])
        q = urlencode([("label", "strasse：a"), ("label", "ｃｈｅｃｋｅｄ")])
        status, page = await self.request("?"+q)
        self.assertEqual((status, page["total"], page["items"][0]["labels"]), (200, 1, ["Checked", "Straße:A"]))
        self.assertEqual((await self.request("/detail?itemId="+first))[1]["item"]["labels"], ["Checked", "Straße:A"])
        self.assertEqual((await self.request("?label=unused"))[1]["total"], 0)
        status, catalog = await self.request("/labels?"+urlencode(dict(keyword="  ASSE ： ")))
        self.assertEqual((status, catalog["labels"], catalog["nextCursor"]), (200, [{"label":"Straße:A","itemCount":2}], None))
        _, start = await self.request("/labels?limit=1")
        self.assertEqual(start["labels"], [{"label":"Checked","itemCount":1}])
        cursor = urlencode(dict(cursor=start["nextCursor"]))
        self.assertEqual((await self.request("/labels?"+cursor))[1]["labels"][-1]["label"], "Zulu")
        self.assertEqual((await self.request("/labels?keyword=other&"+cursor))[0], 400)
        for invalid in ("", "　", "z"*41, "\n", "bad\x00", "x\u2028", "x\u2029"):
            for prefix in ("?label=", "/labels?keyword="):
                suffix = urlencode(dict(value=invalid)).partition("=")[2]
                self.assertEqual((await self.request(prefix+suffix))[0], 400)
        for suffix in ("?"+urlencode([("label","x")]*11), "/labels?extra=1",
                       "/labels?limit=0", "/labels?limit=true", "/labels?limit=51", "/labels?limit=1&limit=2",
                       "/labels?keyword=x&keyword=y", "/labels?cursor=bad", "/labels?cursor=x&cursor=y"):
            self.assertEqual((await self.request(suffix))[0], 400, suffix)
        self.config.update(WorkItemSettings(False), expected_revision=self.config.revision)
        for suffix in ("?label=visible", "/labels"):
            self.assertEqual((await self.request(suffix))[0], 200)

    async def test_storage_tool_and_admin_share_label_normalization(self):
        config = WorkItemConfigService(WorkItemSettings(True), editor=None, tools_loaded=True)
        tools = WorkItemService(self.env.store, "cli_test", config, SessionPolicyService(),
                                self.management.policy, self.env.runtime)
        caller = CallerIdentity(self.binding.native_thread_id, is_child=False)
        for raw, spelling, equivalent in [
            ("　展示　：　 Ａ   Ｂ ", "展示:A B", "展示 : a b"),
            ("Straße", "Straße", "ＳＴＲＡＳＳＥ"),
            ("　" + "ß" * 40 + "　", "ß" * 40, "ß" * 40),
        ]:
            made = await tools.call("create_item", dict(title=spelling, requestId=spelling, labels=[raw]), caller)
            self.assertEqual(made["item"]["labels"], [spelling])
            wanted = [{"label": spelling, "itemCount": 1}]
            for value in (raw, equivalent):
                self.assertEqual((await self.storage.list_labels("cli_test", keyword=value))["labels"], wanted)
                self.assertEqual((await tools.call("list_labels", {"keyword":value}, caller))["labels"], wanted)
                status, catalog = await self.request("/labels?" + urlencode(dict(keyword=value)))
                self.assertEqual((status, catalog["labels"]), (200, wanted))
                status, items = await self.request("?" + urlencode(dict(label=value)))
                self.assertEqual((status, items["total"], items["items"][0]["labels"]), (200, 1, [spelling]))
        for raw in [*(chr(c) for c in (*range(32), *range(127, 160), 0xd800, 0xdfff, 0x2028, 0x2029)),
                    "　", "Ｆ" * 41, "ﬃ" * 14]:
            with self.subTest(value=ascii(raw)):
                with self.assertRaises(WorkItemError):
                    await self.storage.list_labels("cli_test", keyword=raw)
                with self.assertRaises(WorkItemError):
                    await tools.call("list_labels", {"keyword":raw}, caller)
                if not 0xd800 <= ord(raw[0]) <= 0xdfff:
                    self.assertEqual((await self.request("/labels?" + urlencode(dict(keyword=raw))))[0], 400)

    async def test_item_word_search_and_character_limit_match_tool(self):
        config = WorkItemConfigService(WorkItemSettings(True), editor=None, tools_loaded=True)
        tools = WorkItemService(self.env.store, "cli_test", config, SessionPolicyService(),
                                self.management.policy, self.env.runtime)
        caller = CallerIdentity(self.binding.native_thread_id, is_child=False)
        letters = " ".join(chr(0x4e00 + index) for index in range(100))
        longest = letters + " "
        self.assertEqual(len(longest), 200)
        target = self.create("README 补充常见问题", description="100% extra_detail " + letters)
        other = self.create("README")
        for keyword, wanted in [
            ("常见问题\u3000readme", [target]), ("%\u2003_ " + target, [target]),
            (target.lower() + " %", []), ("unused word", []), (longest, [target]),
            ("", [other, target]), ("\u3000\t  ", [other, target]), ("README README", [other, target]),
        ]:
            with self.subTest(keyword=keyword):
                status, admin = await self.request("?" + urlencode(dict(keyword=keyword)))
                self.assertEqual(status, 200)
                agent = await tools.call("list_items", {"keyword":keyword}, caller)
                for result in (admin, agent):
                    self.assertEqual(result["total"], len(wanted))
                    self.assertEqual([row["itemId"] for row in result["items"]], wanted)
        for oversized in (longest + " ", "常" * 201):
            with self.assertRaises(WorkItemError) as invalid:
                await tools.call("list_items", {"keyword":oversized}, caller)
            self.assertEqual(invalid.exception.code, "invalid_arguments")
            status, error = await self.request("?" + urlencode(dict(keyword=oversized)))
            self.assertEqual(status, 400)
            self.assertIn("200", error["message"])
            self.assertIn("字符", error["message"])
        self.assertEqual((await self.request("?keyword=&keyword=x"))[0], 400)
        code, detail = await self.request("/detail?itemId=" + target)
        self.assertEqual(code, 200)
        self.assertNotIn("nextStep", detail)
        self.assertNotIn("nextStep", detail["item"])

    async def test_detail_description_html_and_local_fallback(self):
        parent = self.create("parent")
        _, empty = await self.request("/detail?itemId=" + parent)
        self.assertEqual((empty["item"]["description"], empty["item"]["descriptionHtml"]), ("", ""))
        source = ("one\ntwo  \nthree\n\n- four\n\n```\nfive\n```\n\n|key|value|\n|---|---|\n|a|b|\n\n"
                  "<b>six</b> [unsafe](javascript:void) [web](https://example.org) "
                  "![image](https://example.org/image.png) [local](./local.md)")
        item = self.create("child", relations=[InitialRelation(type=RelationType.PART_OF, targetItemId=parent)],
                           description=source)
        status, result = await self.request("/detail?itemId=" + item)
        self.assertEqual(status, 200)
        html = result["item"]["descriptionHtml"]
        self.assertEqual(html, render_markdown(source, preserve_line_breaks=True))
        for fragment in ("one<br />\ntwo<br />\nthree", "<ul>", "<pre><code>", "<table>", "&lt;b&gt;six",
                         'href="https://example.org"'):
            self.assertIn(fragment, html)
        for fragment in ("<img", 'href="javascript:', 'href="./local.md"', "data-file-browser-path"):
            self.assertNotIn(fragment, html)
        self.assertEqual(result["item"]["description"], source)
        with patch("netizen_cli.admin.web.render_markdown", side_effect=PreviewUnavailable("limit")):
            status, fallback = await self.request("/detail?itemId=" + item)
        self.assertEqual(status, 200)
        self.assertEqual(fallback["item"], {**result["item"], "descriptionHtml": None})
        self.assertEqual(fallback["relations"], result["relations"])
        self.assertEqual(fallback["sessions"], result["sessions"])

    async def test_admin_error_messages_and_item_id_guidance(self):
        for suffix in ("?partOf=T-001", "/detail?itemId=T-0"):
            status, data = await self.request(suffix)
            self.assertEqual((status, data["code"]), (400, "invalid_input"))
            self.assertRegex(data["message"], r"正整数.*T-[1-9][0-9]*")
        for code, expected_status, wording in [
            ("work_items_disabled", 409, "关闭"), ("item_not_found", 404, "未找到"),
            ("invalid_cursor", 400, "分页"), ("unavailable", 503, "不可用"),
            ("unexpected_code", 503, "事项"),
        ]:
            with self.subTest(code=code), patch.object(
                self.service, "list_items", side_effect=WorkItemError(code, "Do not retry.")
            ):
                status, data = await self.request()
                self.assertEqual((status, data["code"]), (expected_status, code))
                self.assertIn(wording, data["message"])
                self.assertNotIn("Do not retry.", data["message"])

    async def test_detail_pages_only_read_requested_sessions(self):
        item = self.create("parent")
        edge = InitialRelation(type=RelationType.PART_OF, targetItemId=item)
        for i in range(21):
            self.create(f"child {i}", relations=[edge])
            binding = self.binding_for(str(i))
            self.storage.link_session("cli_test", self.binding.id, item, binding.id, link=True,
                                      read_send=SessionAccessRule("all"))
        uri = "/detail?itemId=" + item
        with patch.object(self.env.runtime, "thread_summary", wraps=self.env.runtime.thread_summary) as summaries, patch.object(
            self.management, "binding_statuses_exact", wraps=self.management.binding_statuses_exact
        ) as statuses:
            status, first = await self.request(uri)
            self.assertEqual((status, summaries.await_count, statuses.await_count), (200, 20, 20))
            for section, key, expected in (("relations", "Relation", 0), ("sessions", "Session", 2)):
                summaries.reset_mock()
                statuses.reset_mock()
                status, page = await self.request(uri + "&" + urlencode({
                    "section": section, key.lower() + "Cursor": first["next" + key + "Cursor"],
                }))
                self.assertEqual(status, 200, page)
                self.assertEqual((summaries.await_count, statuses.await_count), (expected, expected))
                self.assertEqual(set(page), {section, "next" + key + "Cursor", "requestId"})
                self.assertEqual(len(page[section]), 1 if section == "relations" else 2)

    async def test_session_enrichment_is_independent_and_read_only(self):
        item = self.create("many sessions")
        bindings = [self.binding] + [self.binding_for(str(i)) for i in range(20)]
        for binding in bindings[1:]:
            self.storage.link_session("cli_test", self.binding.id, item, binding.id, link=True, read_send=SessionAccessRule("all"))
        initial = await self.service.view_item(item)
        ids = [row["netizen"]["bindingId"] for row in initial["sessions"]]
        self.assertEqual(len(ids), 20)
        slow, failed, unknown, deleted, normal, unnamed, undated = ids[:7]
        thread_ids = {b.native_thread_id: b.id for b in bindings}
        never = asyncio.Event()
        self.addCleanup(never.set)
        async def summary(thread):
            key = thread_ids[thread]
            if key == slow:
                await never.wait()
            if key == failed:
                raise RuntimeError("summary unavailable")
            if key == deleted:
                self.env.store.delete_binding(key)
            return NativeThreadMetadata(thread, None if key == unnamed else "test " + key,
                                        "", None if key in (unnamed, undated) else 123, 456)

        async def goal(binding):
            if binding.id == unknown:
                await never.wait()
            return None

        # Only these three native reads are available to the management port during enrichment.
        port = Mock(spec_set=["goal_snapshot_exact", "runtime_snapshot_exact"])
        summaries = AsyncMock(side_effect=summary)
        port.goal_snapshot_exact = AsyncMock(side_effect=goal)
        self.env.runtime.compacting.add(failed)
        port.runtime_snapshot_exact = self.env.runtime.binding_runtime_snapshot
        loop = asyncio.get_running_loop()
        with (patch.object(self.management, "_runtime", port),
              patch.object(self.management, "directory", SessionDirectory(summary_exact=summaries)),
              patch.object(self.management, "status_source", StatusSource(port.runtime_snapshot_exact))):
            end = loop.time() + 0.8
            async with asyncio.timeout_at(end + 1):
                result = await self.management.work_item_detail(item, relation_cursor=None, session_cursor=None, deadline=end)
            never.set()
            await asyncio.sleep(0)
            self.assertEqual(summaries.await_count, 20)
            self.assertEqual({call.args[0] for call in summaries.await_args_list}, {r["id"] for r in initial["sessions"]})
        by_id = {r["netizen"]["bindingId"]: r for r in result["sessions"]}
        self.assertEqual(set(ids), set(by_id))
        for key, expected in [(slow, (None, None, "idle")), (failed, (None, None, "compacting")),
                              (unknown, ("test " + unknown, 123, None)), (deleted, (None, None, None)),
                              (normal, ("test " + normal, 123, "idle")), (unnamed, (None, None, "idle")),
                              (undated, ("test " + undated, None, "idle"))]:
            self.assertIs(by_id[key]["summaryAvailable"], key not in (slow, failed, deleted))
            self.assertEqual(tuple(by_id[key][k] for k in ("displayName", "lastActivity", "runtimeStatus")), expected)
        self.assertEqual(result["item"], initial["item"])
        self.assertTrue(all(r["netizen"]["topicUrl"] for r in result["sessions"]))
        second = await self.service.view_item(item, session_cursor=result["nextSessionCursor"])
        self.assertEqual(len(second["sessions"]), 1)

    async def test_status_failure_logs_only_unexpected_binding_and_type(self):
        item = self.create("status diagnostics")
        deleted = self.binding_for("deleted")
        self.storage.link_session("cli_test", self.binding.id, item, deleted.id, link=True, read_send=SessionAccessRule("all"))
        for binding in (self.binding, deleted):
            thread = binding.native_thread_id
            self.env.runtime.thread_metadata_values[thread] = NativeThreadMetadata(thread, "Example", "", 123, 456)

        async def status_read(*, binding_ids, deadline):
            if binding_ids == (deleted.id,):
                raise BindingNotFound(deleted.id)
            raise RuntimeError("private diagnostic detail")

        with self.assertLogs("netizen_cli.management.service", level="WARNING") as messages, patch.object(
            self.management, "binding_statuses_exact", side_effect=status_read
        ):
            result = await self.management.work_item_detail(
                item, relation_cursor=None, session_cursor=None, deadline=asyncio.get_running_loop().time() + 2,
            )
        self.assertEqual([row["runtimeStatus"] for row in result["sessions"]], [None, None])
        warning, = messages.records
        self.assertEqual((warning.binding_id, warning.error_type), (self.binding.id, "RuntimeError"))
        self.assertIsNone(warning.exc_info)
        self.assertNotIn("private diagnostic detail", str(warning.__dict__))
