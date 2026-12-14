from __future__ import annotations

import itertools
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import yaml
from jsonschema import Draft202012Validator
from mcp.types import CallToolRequestParams

import netizen_cli.schedules.mcp as schedules_mcp
import netizen_cli.sessions.mcp as sessions_mcp
import netizen_cli.work_items.mcp as items_mcp
from netizen_cli.admin.port_config import ConfigConflict, ConfigFileEditor, ConfigFileSnapshot
from netizen_cli.backends import BackendPolicy, OPERATIONS, OperationId, Provider
from netizen_cli.bindings import BindingStore, SideTopicState
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.runtime.contracts import SideSessionSnapshot, SideSessionState
from netizen_cli.schedules.outcome_mcp import OutcomeMcpRunner
from tests.support.codex_contract import assert_reference
from netizen_cli.sessions.policy import SessionAccessPolicy, SessionAccessRule, SessionPolicyService
from netizen_cli.work_items.errors import WorkItemError
from netizen_cli.work_items.mcp import WorkItemMcpRunner
from netizen_cli.work_items.schema import TOOLS, CreateItem
from netizen_cli.mcp_callers import CallerIdentity
from netizen_cli.work_items.service import WorkItemService
from netizen_cli.work_items.settings import WorkItemConfigService, WorkItemSettings
from netizen_cli.runtime.codex.mcp import codex_caller
from tests.support.codex_policy import CODEX_POLICY


class ItemMcpTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "config.yaml"
        self.path.write_text("unrelated: [1, 2]\n")
        self.editor = ConfigFileEditor(ConfigFileSnapshot.read(self.path))
        ids = iter(f"binding-{i:03}" for i in range(100))
        self.owner = BindingStore(self.root / "test.sqlite3", id_factory=ids.__next__)
        self.addCleanup(self.owner.close)
        self.owner.bootstrap_project(alias="p", cwd="/p")
        self.config = WorkItemConfigService(WorkItemSettings(True), editor=self.editor, tools_loaded=True)
        self.policy = SessionPolicyService(config_editor=self.editor)
        self.sides = {}
        self.supported = True
        self.backend = BackendPolicy("codex", lambda p: self.supported and p is Provider.HOST)
        self.service = WorkItemService(
            self.owner,
            "app",
            self.config,
            self.policy,
            self.backend,
            SimpleNamespace(side_snapshot_for_thread=self.sides.get),
        )
        self.source = self.binding("app", "private", "caller")
        self.other = self.binding("another", "public", "foreign")
        self.runner = WorkItemMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
        self.runner.attach(self.service.call)
        self.runner._admission = True
        self.args = {
            "list_labels": {},
            "list_items": {},
            "view_item": {"itemId": "T-1"},
            "create_item": {"title": "tracked", "requestId": "r1"},
            "update_item": {"itemId": "T-1", "expectedRevision": 1, "title": "tracked"},
            "link_session": {"itemId": "T-1", "action": "link"},
            "relate_items": {"itemId": "T-1", "type": "related_to", "targetItemId": "T-2", "action": "set"},
        }

    def binding(self, app, chat, thread):
        b = self.owner.create_channel_binding(
            scope=FeishuScope(app, chat, ScopeKind.GROUP), project_alias="p", creator_id="user"
        )
        self.owner.assign_native_thread_id(b.id, thread)
        return self.owner.get(b.id)

    def side(self, thread, closed=False):
        route = self.owner.create_side_topic(
            app_id="app",
            chat_id="private",
            source_message_id=thread,
            parent_binding_id=self.source.id,
            creator_id="user",
            requires_mention=False,
        )
        self.owner.set_side_topic_root(route.id, "root-" + thread)
        self.owner.open_side_topic(route.id, "topic-" + thread)
        if closed:
            self.owner.transition_side_topic(route.id, SideTopicState.CLOSED)
        self.sides[thread] = SideSessionSnapshot(
            side_id=route.id,
            parent_binding_id=self.source.id,
            parent_thread_id="caller",
            thread_id=thread,
            project_alias="p",
            cwd=self.root,
            creator_id="user",
            state=SideSessionState.OPEN,
            topic_id="topic-" + thread,
            root_message_id="root-" + thread,
            turn_id=None,
            turn_state=None,
            last_activity=0,
        )

    async def call(self, name, args=None, *, meta=None):
        result = await self.runner._call_tool(
            SimpleNamespace(meta={"threadId": "caller"} if meta is None else meta),
            CallToolRequestParams(name=name, arguments=self.args[name] if args is None else args),
        )
        self.assertLessEqual(len(result.content[0].text.encode()), 16000)
        return result.structured_content

    async def test_decoded_native_caller_contract(self):
        sessions = sessions_mcp.SessionMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
        schedules = schedules_mcp.ScheduleMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
        outcomes = OutcomeMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
        effects = []

        async def capture(*args, **kwargs):
            effects.append([args, kwargs])
            return {"accepted": True}

        async def call(runner, tool, arguments, meta):
            effects.clear()
            reply = await runner._call_tool(SimpleNamespace(meta=meta), CallToolRequestParams(name=tool, arguments=arguments))
            record = {"error": reply.is_error, "result": reply.structured_content}
            if runner is not self.runner:  # The work-item runner uses its real service.
                record["dispatch"] = effects.copy()
            return record

        for runner in (sessions, schedules, outcomes):
            runner.attach(capture)
            runner._admission = True  # Exercise the tool handlers without binding an HTTP listener.
        inner = {"thread_id": "caller", "turn_id": "physical"}
        rows = {}
        for label, meta in (
            ("none", {}), ("threadOnly", {"threadId": "caller"}),
            ("turnMetadataOnly", {"x-codex-turn-metadata": inner}),
            ("parent", {"threadId": "caller", "x-codex-turn-metadata": inner}),
            ("encoded", {"threadId": "caller", "x-codex-turn-metadata": json.dumps(inner)}),
            ("child", {"threadId": "caller", "x-codex-turn-metadata": {**inner, "subagent_kind": "worker"}}),
            ("conflict", {"threadId": "other", "x-codex-turn-metadata": inner}),
        ):
            row = rows[label] = {}
            for runner, tool, arguments in (
                (sessions, "list_worktrees", {}), (sessions, "suppress_reply", {}),
                (schedules, "cron_manage", {"mode": "list"}),
                (outcomes, "report_run_outcome", {"outcome": "succeeded"}),
                (self.runner, "list_items", {}),
            ):
                row[tool] = await call(runner, tool, arguments, meta)
        self.side("side")
        rows["side"] = {name: await self.call(name, meta={"threadId": "side"}) for name in ("list_items", "create_item")}
        rows["advertised"] = [[tool.name for tool in (await runner._list_tools(None, None)).tools]
                              for runner in (sessions, schedules, outcomes, self.runner)]
        assert_reference(self, "mcp_callers", rows)
        # A second valid invocation differs only in its physical Turn. A comparison
        # which drops correlation, or a runner which caches the caller, would match.
        other = await call(sessions, "suppress_reply", {}, {"threadId": "caller",
                           "x-codex-turn-metadata": {**inner, "turn_id": "next-physical"}})
        self.assertFalse(other["error"])
        with self.assertRaises(self.failureException):
            assert_reference(self, "mcp_callers", rows | {"parent": rows["parent"] | {"suppress_reply": other}})

    async def test_codex_metadata_validation_is_specific_to_each_tool(self):
        from unittest.mock import AsyncMock
        session = sessions_mcp.SessionMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
        cron = schedules_mcp.ScheduleMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
        outcome = OutcomeMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
        for runner in (session, cron, outcome):
            runner.attach(AsyncMock(return_value={"accepted": True}))
            runner._admission = True
        for runner, name, arguments, invalid, rejected in (
            (session, "list_worktrees", {}, {"turn_id": 1, "subagent_kind": []}, False),
            (cron, "cron_manage", {"mode": "list"}, {"turn_id": 1, "subagent_kind": []}, False),
            (self.runner, "list_items", {}, {"turn_id": 1}, False),
            (self.runner, "list_items", {}, {"subagent_kind": []}, True),
            (session, "suppress_reply", {}, {"turn_id": 1}, True),
            (outcome, "report_run_outcome", {"outcome": "failed"}, {"turn_id": 1}, True),
        ):
            with self.subTest(tool=name, fields=invalid):
                meta = {"threadId": "caller", "x-codex-turn-metadata": {"thread_id": "caller", **invalid}}
                result = await runner._call_tool(SimpleNamespace(meta=meta), CallToolRequestParams(name=name, arguments=arguments))
                self.assertEqual(result.is_error, rejected)
                if rejected:
                    self.assertEqual(result.structured_content["error"]["code"], "invalid_call_context")

    async def test_backend_decoded_identity_preserves_child_and_side_boundaries(self):
        self.side("side")
        def decode(meta, use):
            self.assertEqual(use, "work_item")
            return CallerIdentity(meta["source"], is_child=meta.get("child", False))

        self.runner = WorkItemMcpRunner(CODEX_POLICY, decode_caller=decode)
        self.runner.attach(self.service.call)
        self.runner._admission = True
        for name, child in itertools.product(("list_items", "create_item"), (True, None)):
            result = await self.call(name, meta={"source": "caller", "child": child})
            self.assertEqual(result["error"]["code"], "invalid_call_context")
        result = await self.call("create_item", meta={"source": "side", "threadId": "caller"})
        self.assertEqual(result["error"]["code"], "invalid_call_context")
        self.assertEqual((await self.call("list_items", meta={"source": "side"}))["total"], 0)
        self.assertNotIn("error", await self.call("create_item", meta={"source": "caller"}))

    async def test_caller_and_backend_matrix(self):
        self.assertEqual(set(TOOLS), set(self.args))
        self.assertEqual(set(OPERATIONS), set(OperationId))
        op = OPERATIONS[OperationId.WORK_ITEM_TOOLS]
        self.assertEqual(
            (op.provider, op.commands, op.routes, op.cards), (Provider.HOST, (), (), ())
        )
        await self.call("create_item")
        await self.call("create_item", {"title": "other", "requestId": "r2"})
        self.side("open")
        self.side("closed", closed=True)
        for name in self.args:
            for meta in (
                {},
                {"threadId": "missing"},
                {"threadId": "closed"},
                {"threadId": "foreign"},
                {"threadId": "caller", "x-codex-turn-metadata": {"subagent_kind": "worker"}},
                {"threadId": "caller", "x-codex-turn-metadata": {"thread_id": "different"}},
            ):
                with self.subTest(name=name, meta=meta):
                    self.assertEqual(
                        (await self.call(name, meta=meta))["error"]["code"], "invalid_call_context"
                    )
            side = await self.call(name, meta={"threadId": "open"})
            if name in {"view_item", "list_items", "list_labels"}:
                self.assertNotIn("error", side)
                if name == "view_item":
                    self.assertIsNone(side["currentSessionLinked"])
            else:
                self.assertEqual(side["error"]["code"], "invalid_call_context")
            self.assertNotIn("error", await self.call(name))
            self.supported = False
            self.assertEqual((await self.call(name))["error"]["code"], "backend_unsupported")
            self.supported = True
        self.assertEqual(
            (await self.call("list_items", {"currentSession": True}, meta={"threadId": "open"}))["error"][
                "code"
            ],
            "invalid_call_context",
        )
        self.assertNotIn("error", await self.service.view_item("T-1"))
        for action in ("link", "unlink"):
            result = await self.call("link_session", dict(itemId="T-1", action=action, threadId="foreign"))
            self.assertEqual(result["error"]["code"], "target_not_registered")

    async def test_access_matrix_and_pagination(self):
        await self.call("create_item")
        for i in range(25):
            thread = f"secret-{i}"
            self.binding("app", "private", thread)
            await self.call("link_session", dict(itemId="T-1", action="link", threadId=thread))
        self.binding("app", "public", "visible")
        rules = [
            SessionAccessRule(),
            SessionAccessRule("disabled"),
            SessionAccessRule("only", ("public",)),
            SessionAccessRule("exclude", ("public",)),
        ]
        for read, discovery in itertools.product(rules, repeat=2):
            self.policy.update(SessionAccessPolicy(discovery, read), expected_revision=self.policy.revision)
            for action in ("unlink", "link"):
                result = await self.call(
                    "link_session", dict(itemId="T-1", action=action, threadId="visible")
                )
                self.assertEqual("error" not in result, read.allows("public"))
                if read.allows("public"):
                    self.assertEqual(result["targetSessionLinked"], action == "link")
                own = await self.call("link_session", dict(itemId="T-1", action=action, threadId="caller"))
                self.assertEqual(own["currentSessionLinked"], action == "link")
            # Keep the visible link present regardless of the active write rule.
            self.owner.work_items.link_session(
                "app",
                self.source.id,
                "T-1",
                self.owner.find_by_native_thread_id("visible").id,
                link=True,
                read_send=SessionAccessRule(),
            )
            ids, cursor = [], None
            for _ in range(3):
                args = {"itemId": "T-1", **({"sessionCursor": cursor} if cursor else {})}
                page = await self.call("view_item", args)
                self.assertEqual(
                    page["hiddenSessions"], not all(discovery.allows(c) for c in ("public", "private"))
                )
                self.assertNotIn("linkedSessionCount", json.dumps(page))
                if not discovery.allows("private"):
                    self.assertNotIn("secret-", json.dumps(page))
                    self.assertNotIn("private", json.dumps(page))
                    self.assertEqual(page["nextSessionCursor"], None)
                ids.extend(s["id"] for s in page["sessions"])
                cursor = page["nextSessionCursor"]
                if cursor is None:
                    break
            expected = ["caller", *(f"secret-{i}" for i in range(25))] if discovery.allows("private") else []
            if discovery.allows("public"):
                expected.append("visible")
            self.assertEqual(ids, expected)
        self.assertNotIn("linkedSessionCount", json.dumps(await self.call("list_items")))

    async def test_dependencies_combine_with_session_status_keyword_and_parent(self):
        self.binding("app", "another-chat", "second")

        async def create(title, *, relations=(), status="todo", thread="caller"):
            args = dict(title=title, requestId=title, relations=list(relations), status=status)
            result = await self.call("create_item", args, meta={"threadId": thread})
            return result["item"]["itemId"]

        parent = {"type": "part_of", "targetItemId": await create("parent")}
        prerequisite = {"type": "depends_on", "targetItemId": await create("prerequisite")}
        both = [parent, prerequisite]
        expected = [await create(f"match {i}", relations=both) for i in range(5)]
        met = await create("match ready", relations=[parent])
        await create("other keyword", relations=both)
        await create("match elsewhere", relations=[prerequisite])
        await create("match ended", relations=both, status="done")
        await create("match unlinked", relations=both, thread="second")
        query = dict(currentSession=True, keyword="match", partOf=parent["targetItemId"],
                     statuses=["todo"], dependencies="unmet", limit=2)
        seen = []
        for size in (2, 2, 1):
            page = await self.call("list_items", query)
            self.assertEqual((page["total"], len(page["items"])), (5, size))
            seen.extend(r["itemId"] for r in page["items"])
            query["cursor"] = page["nextCursor"]
        self.assertIsNone(query.pop("cursor"))
        self.assertCountEqual(seen, expected)
        ready = await self.call("list_items", {**query, "dependencies": "met"})
        self.assertEqual([r["itemId"] for r in ready["items"]], [met])
        empty = await self.call("list_items", {**query, "keyword": "ready"})
        self.assertEqual(empty["total"], 0)
        self.assertIn("hint", empty)

        foreign_ids = set()
        for title in ("foreign prerequisite", "foreign dependent"):
            relations = [{"type": "depends_on", "targetItemId": target} for target in foreign_ids]
            args = CreateItem.model_validate(dict(title=title, requestId=title, relations=relations))
            foreign = self.owner.work_items.create("another", self.other.id, "foreign", args)
            foreign_ids.add(foreign["item"]["itemId"])
        for mode in ("met", "unmet"):
            page = await self.call("list_items", {"dependencies": mode})
            self.assertTrue(foreign_ids.isdisjoint(r["itemId"] for r in page["items"]))
            self.assertTrue(all(r["status"] == "todo" for r in page["items"]))
        for invalid in (None, "unknown"):
            result = await self.call("list_items", {"dependencies": invalid})
            self.assertEqual(result["error"]["code"], "invalid_arguments")

    async def test_switch_matrix_and_deletion(self):
        await self.call("create_item")
        original = self.config.revision
        with self.assertRaises(ValueError):
            WorkItemConfigService(WorkItemSettings(False), editor=self.editor, tools_loaded=True)
        for active, loaded in ((False, False), (True, False), (True, True)):
            config = WorkItemConfigService(WorkItemSettings(active), editor=self.editor, tools_loaded=loaded)
            service = WorkItemService(self.owner, "app", config, self.policy, self.backend,
                                      SimpleNamespace(side_snapshot_for_thread=self.sides.get))
            for enabled in (False, True):
                config.update(WorkItemSettings(enabled), expected_revision=config.revision)
                if loaded:
                    self.assertEqual((await service.call("list_items", {}, CallerIdentity("caller", is_child=False)))["total"], 1)
                    self.assertEqual((await service.call("list_labels", {}, CallerIdentity("caller", is_child=False)))["labels"], [])
                else:
                    for name in ("list_items", "list_labels"):
                        with self.assertRaises(WorkItemError) as caught:
                            await service.call(name, {}, CallerIdentity("caller", is_child=False))
                        self.assertEqual(caught.exception.code, "unavailable" if active else "work_items_disabled")
                if active:
                    self.assertEqual((await service.list_items())["total"], 1)
                else:
                    with self.assertRaises(WorkItemError) as caught:
                        await service.list_items()
                    self.assertEqual(caught.exception.code, "work_items_disabled")
                self.assertEqual(
                    config.view(), {"enabled": enabled, "active": active, "toolsLoaded": loaded, "revision": config.revision}
                )
                self.assertEqual(
                    yaml.safe_load(self.path.read_text()),
                    {"unrelated": [1, 2], "workItems": {"enabled": enabled}},
                )
        for enabled in (False, True, False):
            self.config.update(WorkItemSettings(enabled), expected_revision=self.config.revision)
            for name in self.args:
                result = await self.call(name, {}, meta={})
                self.assertEqual(result["error"]["code"], "invalid_call_context")
        with self.assertRaises(ConfigConflict):
            self.config.update(WorkItemSettings(), expected_revision=original)
        self.owner.delete_binding(self.source.id)
        self.assertEqual(
            self.owner._connection.execute("SELECT count(*) FROM work_item_sessions").fetchone()[0], 0
        )
        self.assertEqual(self.owner._connection.execute("SELECT count(*) FROM work_items").fetchone()[0], 1)
        self.assertFalse(WorkItemSettings().enabled)
        self.assertFalse(WorkItemSettings.from_mapping({}).enabled)
        for invalid in (None, {"enabled": None}, {"x": True}, {"enabled": 1}, {"enabled": "false"}):
            with self.assertRaises(ValueError):
                WorkItemSettings.from_mapping(invalid)

    async def test_next_steps_follow_status_and_callers_own_link(self):
        self.binding("app", "second-chat", "other-thread")
        self.side("side")
        for status in ("todo", "in_progress", "needs_user", "done", "cancelled"):
            create = dict(title=status, requestId=status, status=status)
            made = await self.call("create_item", create)
            item_id = made["item"]["itemId"]
            for linked in (True, False):
                with self.subTest(status=status, linked=linked):
                    action = "link" if linked else "unlink"
                    own_link = await self.call("link_session", dict(itemId=item_id, action=action))
                    other_link = await self.call("link_session", dict(itemId=item_id, threadId="other-thread",
                                                                     action="unlink" if linked else "link"))
                    self.assertIs(other_link["targetSessionLinked"], not linked)
                    alternate = "in_progress" if status != "in_progress" else "todo"
                    moved = await self.call("update_item", dict(itemId=item_id,
                        expectedRevision=own_link["item"]["revision"], status=alternate))
                    moved_replay = await self.call("create_item", create)
                    self.assertEqual(moved_replay["item"]["status"], alternate)
                    self.assertEqual(moved_replay["nextStep"], moved["nextStep"])
                    change = dict(itemId=item_id, expectedRevision=moved["item"]["revision"], status=status)
                    updated = await self.call("update_item", change)
                    conflict = (await self.call("update_item", change))["error"]
                    self.assertEqual(conflict["code"], "revision_conflict")
                    replay = await self.call("create_item", create)
                    self.assertTrue(replay["replayed"])
                    view = await self.call("view_item", {"itemId":item_id})
                    results = [own_link, other_link, updated, conflict, replay, view]
                    if linked:
                        results.append(made)
                    for result in results:
                        self.assertIs(result["currentSessionLinked"], linked)
                        self.assertNotIn("nextStep", result["item"])
                        if status in ("done", "cancelled"):
                            self.assertNotIn("nextStep", result)
                            continue
                        hint = result.get("nextStep", "")
                        actions = {"todo":["in_progress", "needs_user"], "in_progress":["needs_user"],
                                   "needs_user":["in_progress", "done"]}[status] if linked else ["link", "session"]
                        for term in actions:
                            self.assertIn(term, hint.lower())
                        self.assertEqual(hint, view["nextStep"])
                    side = await self.call("view_item", {"itemId":item_id}, meta={"threadId":"side"})
                    for read in (side, await self.service.view_item(item_id)):
                        self.assertNotIn("nextStep", read)
                        self.assertNotIn("nextStep", read["item"])
                    listing = await self.call("list_items", {"statuses":[status]})
                    self.assertNotIn("nextStep", listing)
                    self.assertNotIn("nextStep", listing["items"][0])

    async def test_request_identity_filtered_hint_and_read_snapshot(self):
        await self.call("create_item")
        self.binding("app", "private", "second")
        conflict = await self.call("create_item", meta={"threadId": "second"})
        self.assertEqual(conflict["error"]["code"], "request_conflict")
        self.assertNotIn("nextStep", conflict["error"])
        result = await self.call("update_item", dict(itemId="T-1", expectedRevision=1, status="done"))
        self.assertEqual(result["item"]["revision"], 2)
        empty = await self.call("list_items", {"currentSession": True})
        self.assertIn("currentSession", empty["hint"])
        self.assertEqual(empty["total"], 0)
        self.assertEqual(
            (await self.call("list_items", {"currentSession": True, "statuses": ["done"]}))["total"], 1
        )

        args = CreateItem.model_validate(self.args["create_item"])
        foreign = self.owner.work_items.create("another", self.other.id, "foreign", args)
        self.assertFalse(foreign["replayed"])

        # Commit on the writer after the count SELECT has pinned the WAL reader's snapshot.
        reader = self.owner._query_connection
        inserted = []

        def on_read(statement):
            if statement.startswith("SELECT i.*,") and not inserted:
                inserted.append(
                    self.owner.work_items.create(
                        "app",
                        self.source.id,
                        "caller",
                        CreateItem.model_validate(
                            {"title": "new during page read", "requestId": "during-read"}
                        ),
                    )
                )

        reader.set_trace_callback(on_read)
        try:
            page = await self.service.list_items()
        finally:
            reader.set_trace_callback(None)
        self.assertEqual(len(inserted), 1)
        self.assertEqual((page["total"], len(page["items"])), (1, 1))
        self.assertEqual((await self.service.list_items())["total"], 2)

    async def test_validation_errors_and_unknown_outcomes(self):
        for value in ("12", "#12", "t-12", "T-0", "T-01", "T-9223372036854775808", "T-１", "T-1\n"):
            result = await self.call("view_item", {"itemId": value})
            self.assertEqual(result["error"]["code"], "invalid_arguments")
        for name, args in (
            ("create_item", {"requestId": "r", "title": " \n "}),
            (
                "create_item",
                {"title": "x", "requestId": "z", "relations": [{"private_key": "private_value"}]},
            ),
            ("update_item", {"itemId": "T-1", "expectedRevision": True}),
            ("list_items", {"statuses": ["private_value"]}),
            ("view_item", {"itemId": "T-1", "private_key": "private_value"}),
        ):
            err = await self.call(name, args)
            self.assertEqual(err["error"]["code"], "invalid_arguments")
            self.assertNotIn("private", json.dumps(err))
        for name, method, hint in (
            ("create_item", "create", "requestId"),
            ("update_item", "update", "Read"),
            ("link_session", "link_session", "Repeat"),
            ("relate_items", "relate_items", "Repeat"),
        ):
            with (
                patch.object(self.owner.work_items, method, side_effect=RuntimeError("private_value")),
                self.assertLogs() as logs,
            ):
                err = await self.call(name)
                self.assertEqual(err["error"]["code"], "outcome_unknown")
                self.assertIn(hint, err["error"]["message"])
                self.assertNotIn("private", str(logs.output))

    async def test_stored_text_validation_rejects_before_writing(self):
        await self.call("create_item")
        allowed = {"description": "line\nreturn\rtab\tparagraph\u2029", "requestId": "key\u2028"}
        created = await self.call("create_item", {"title": "parent", **allowed})
        self.assertEqual(created["item"]["description"], allowed["description"])
        edge = {"type": "related_to", "targetItemId": "T-1"}
        relation = {"itemId": "T-2", "action": "set", **edge}
        update = {"itemId": "T-2", "expectedRevision": 1}
        new = {"title": "valid", "requestId": "new-request"}

        def rows():
            return [list(self.owner._connection.execute("SELECT * FROM " + table))
                    for table in ("work_items", "work_item_relations", "work_item_sessions")]

        before = rows()
        for char in ("\x00", "\x1f", "\x7f", "\u0085", "\ud800", "\udfff", "\n", "\r", "\t", "\u2028", "\u2029"):
            text = char + "value"
            cases = [
                ("create_item", {**new, "title": text}),
                ("update_item", {**update, "title": text}),
                ("create_item", {**new, "relations": [{**edge, "note": text}]}),
                ("relate_items", {**relation, "note": text}),
            ]
            if char not in "\u2028\u2029":
                cases.append(("create_item", {**new, "requestId": text}))
                if char not in "\n\r\t":
                    cases.extend([("create_item", {**new, "description": text}),
                                  ("update_item", {**update, "description": text})])
            for name, args in cases:
                with self.subTest(codepoint=ord(char), name=name, fields=tuple(args)):
                    result = await self.call(name, args)
                    self.assertEqual(result["error"]["code"], "invalid_arguments")
                    self.assertEqual(rows(), before)

    async def test_label_arguments_results_and_catalog_scope(self):
        args = self.args["create_item"]
        other = CreateItem(**args, labels=["STRASSE:X Y", "foreign"])
        self.owner.work_items.create("another", self.other.id, "foreign", other)
        spelling = "Straße:X Y"
        raw = "　Straße　： Ｘ  Ｙ "
        made = await self.call("create_item", {**args, "labels":[raw, "A"]})
        self.assertEqual(made["item"]["labels"], ["A", spelling])
        item_id = made["item"]["itemId"]
        change = dict(itemId=item_id, expectedRevision=1)
        self.assertEqual((await self.call("list_items", {"labels":["ａ", "STRASSE : X Y"]}))["items"][0]["labels"],
                         ["A", spelling])
        result = await self.call("update_item", {**change, "removeLabels":["a"], "addLabels":["z"]})
        self.assertEqual(result["item"]["labels"], [spelling, "z"])
        replay = await self.call("create_item", {**args, "labels":["a", "strasse:x y", raw]})
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["item"], result["item"])
        self.assertEqual((await self.call("view_item", {"itemId":item_id}))["item"]["labels"], [spelling, "z"])
        self.assertEqual((await self.call("list_labels", {"keyword":"  ＳＳＥ ： x"})),
                         {"labels":[{"label":spelling, "itemCount":1}], "nextCursor":None})
        first = await self.call("list_labels", {"limit":1})
        self.assertEqual(first["labels"], [{"label":spelling, "itemCount":1}])
        self.assertIsInstance(first["nextCursor"], str)
        self.assertEqual(await self.call("list_labels", {"cursor":first["nextCursor"]}),
                         {"labels":[{"label":"z", "itemCount":1}], "nextCursor":None})
        for name, base, field in [("create_item", args, "labels"), ("list_items", {}, "labels"),
                                  ("update_item", change, "addLabels"), ("update_item", change, "removeLabels")]:
            for invalid in (None, {}, "a", [1], [" "], ["x"*41], ["ş\n"], ["x"]*11):
                self.assertEqual((await self.call(name, {**base, field:invalid}))["error"]["code"], "invalid_arguments")
        for invalid in ({"unknown":"x"}, {"keyword":""}, {"keyword":None}, {"keyword":"x"*41}, {"keyword":"a\u2028b"},
                        {"limit":0}, {"limit":51}, {"limit":True}, {"cursor":None}):
            self.assertEqual((await self.call("list_labels", invalid))["error"]["code"], "invalid_arguments")
        for invalid in ({"cursor":"bad"}, {"cursor":first["nextCursor"], "keyword":"z"}):
            self.assertEqual((await self.call("list_labels", invalid))["error"]["code"], "invalid_cursor")
        for invalid in ({"addLabels":["Ａ"], "removeLabels":["a"]}, {"addLabels":[], "removeLabels":[]}):
            self.assertEqual((await self.call("update_item", {**change, **invalid}))["error"]["code"], "invalid_arguments")

    def test_agents_see_the_first_line_and_every_limit(self):
        # Codex 0.177.3 may show only the first line of a server's instructions, cut to 250 characters.
        for module in (items_mcp, sessions_mcp, schedules_mcp):
            with self.subTest(module=module.__name__):
                self.assertLessEqual(len(module.INSTRUCTIONS.strip().splitlines()[0]), 250)

        # It shows parameter descriptions but not schema limits. Agents copy these values, so they need no limit.
        copied = {"cursor", "relationCursor", "sessionCursor", "threadId", "expectedRevision"}
        checked = set()

        def limits(schema):
            for part in (schema, *schema.get("anyOf", ())):
                yield from (part[key] for key in ("maxLength", "maximum", "maxItems") if key in part)

        for name, model in TOOLS.items():
            for field, schema in model.model_json_schema()["properties"].items():
                if field in {"labels", "addLabels", "removeLabels"} or (name == "list_labels" and field == "keyword"):
                    self.assertIn("40", re.findall(r"\d+", schema["description"]))
                for limit in () if field in copied else limits(schema):
                    with self.subTest(tool=name, field=field):
                        self.assertIn(str(limit), re.findall(r"\d+", schema.get("description", "").replace(",", "")))
                        checked.add(field)
        self.assertEqual(checked, {"description", "limit", "note", "relations", "requestId", "labels", "addLabels", "removeLabels", "keyword"})

    async def test_authenticated_loopback_byte_budget(self):
        await self.runner.bind()
        self.addAsyncCleanup(self.runner.close)
        self.runner.open_admission()
        title, description, note = "界" * 120, "事" * 1000, "说" * 120
        async with httpx.AsyncClient(
            trust_env=False,
            headers={
                "authorization": "Bearer " + next(iter(self.runner.app_server_env.values())),
                "accept": "application/json, text/event-stream",
                "mcp-protocol-version": "2025-06-18",
            },
        ) as client:

            async def rpc(method, params, **kwargs):
                return await client.post(
                    self.runner.url,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    **kwargs,
                )

            self.assertEqual(
                (await rpc("tools/list", {}, headers={"authorization": "Bearer wrong"})).status_code, 401
            )
            tools = (await rpc("tools/list", {})).json()["result"]["tools"]
            self.assertEqual(
                {t["name"] for t in tools if t["annotations"]["readOnlyHint"]}, {"view_item", "list_items", "list_labels"}
            )
            schema = next(t["inputSchema"] for t in tools if t["name"] == "list_items")
            validator = Draft202012Validator(schema)
            self.assertTrue(validator.is_valid({}))
            for value in ("met", "unmet", None, "unknown"):
                self.assertEqual(validator.is_valid({"dependencies": value}), value in ("met", "unmet"))
            for name, fields in [("create_item", ["labels"]), ("update_item", ["addLabels", "removeLabels"]),
                                 ("list_items", ["labels"])]:
                properties = next(t["inputSchema"]["properties"] for t in tools if t["name"] == name)
                for field in fields:
                    label_schema = Draft202012Validator(properties[field])
                    self.assertTrue(label_schema.is_valid(["x"] * 10))
                    for invalid in (["x"] * 11, [1], "x", None):
                        self.assertFalse(label_schema.is_valid(invalid))
            catalog_schema = next(t["inputSchema"] for t in tools if t["name"] == "list_labels")
            self.assertEqual(set(catalog_schema["properties"]), {"keyword", "cursor", "limit"})

            async def call(name, args, *, error=False):
                wire = (
                    await rpc("tools/call", dict(name=name, arguments=args, _meta={"threadId": "caller"}))
                ).json()["result"]
                self.assertEqual(wire["isError"], error, wire["content"])
                self.assertLessEqual(
                    len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode()), 16000
                )
                payload = json.loads(wire["content"][0]["text"])
                self.assertEqual(wire["structuredContent"], payload)
                return payload

            all_labels = []
            for i in range(42):
                labels = [f"{i:02}{j}" + "界"*37 for j in range(10)]
                all_labels.extend(labels)
                relations = [dict(type="part_of", targetItemId="T-1", note=note)] if i else []
                result = await call(
                    "create_item",
                    dict(requestId=str(i), title=title, description=description, relations=relations, labels=labels),
                )
                self.assertEqual(result["item"]["description"], description)
                self.assertEqual(result["item"]["labels"], labels)
            catalog, cursor = [], None
            for _ in range(len(all_labels)):
                page = await call("list_labels", {"limit":50, **({"cursor":cursor} if cursor else {})})
                catalog.extend(page["labels"])
                cursor = page["nextCursor"]
                if cursor is None:
                    break
            self.assertEqual(catalog, [dict(label=label, itemCount=1) for label in all_labels])
            seen, cursor = [], None
            for _ in range(42):
                page = await call("list_items", {"limit": 50, **({"cursor": cursor} if cursor else {})})
                seen.extend(i["itemId"] for i in page["items"])
                cursor = page["nextCursor"]
                if not cursor:
                    break
            self.assertEqual(seen, [f"T-{i}" for i in range(42, 0, -1)])
            seen, cursor = [], None
            for _ in range(42):
                page = await call(
                    "view_item", {"itemId": "T-1", **({"relationCursor": cursor} if cursor else {})}
                )
                seen.extend(r["itemId"] for r in page["relations"])
                cursor = page["nextRelationCursor"]
                if not cursor:
                    break
            self.assertEqual(seen, [f"T-{i}" for i in range(2, 43)])
            # Move the page boundary across long relations while retaining the caller hint.
            revision = 1
            for length in range(1, 1001, 23):
                changed = await call("update_item", dict(itemId="T-1", expectedRevision=revision,
                                                         description="事" * length))
                revision = changed["item"]["revision"]
                page = await call("view_item", {"itemId":"T-1"})
                self.assertTrue(page.get("nextStep"))
                self.assertTrue(page["relations"] and page["nextRelationCursor"])
            for char in ("🙂", '"', "\\"):
                with self.subTest(char=char):
                    text = {"title": char * 120, "description": char * 1000,
                            "labels": [str(i) + char * 39 for i in range(10)]}
                    parent = await call("create_item", {**text, "requestId": char * 200})
                    edge = {"type": "part_of", "targetItemId": parent["item"]["itemId"], "note": char * 120}
                    child = await call("create_item", {**text, "requestId": char * 199, "relations": [edge]})
                    conflict = await call("update_item", dict(itemId=child["item"]["itemId"], expectedRevision=2,
                                                               title="stale"), error=True)
                    self.assertEqual(conflict["error"]["nextStep"], child["nextStep"])
                    page = await call("view_item", {"itemId": child["item"]["itemId"]})
                    self.assertEqual(page["item"]["description"], text["description"])
                    self.assertEqual(page["item"]["title"], text["title"])
                    self.assertEqual(page["relations"][0]["title"], text["title"])
                    self.assertEqual(page["relations"][0]["note"], edge["note"])
                    self.assertEqual([s["id"] for s in page["sessions"]], ["caller"])
