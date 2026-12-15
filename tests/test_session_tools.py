from __future__ import annotations

from netizen_cli.prompt_projection import CONTEXT_PREVIEW_LABEL

import asyncio
import copy
import hashlib
import json
import tempfile
import tomllib
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from jsonschema import Draft202012Validator
from mcp.types import CallToolRequestParams

from netizen_cli.admin.port_config import ConfigFileSnapshot
from netizen_cli.backends import BackendPolicy
from netizen_cli.bindings import BindingStore, SideTopicState
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.prompt_projection import (
    CardAnswerProjection, CurrentMessageProjection, ScheduledInputProjection, render_plain_prompt,
)
from netizen_cli.runtime.contracts import NativeThreadCatalogPage, NativeThreadMetadata, SideSessionSnapshot, SideSessionState
from netizen_cli.delegation_envelope import delegated_prompt
from netizen_cli.sessions.errors import SessionToolError
from netizen_cli.sessions.mcp import INSTRUCTIONS, SUPPRESS_REPLY_INSTRUCTIONS, SessionMcpRunner
from netizen_cli.sessions.policy import SessionAccessPolicy, SessionAccessRule, SessionPolicyService
from netizen_cli.sessions.presentation import fit_result, result_bytes, turn_summary
from netizen_cli.sessions.schema import TOOL_ARGUMENTS, validate_arguments
from netizen_cli.sessions.service import SessionService
from netizen_cli.worktrees.errors import WorktreeError
from netizen_cli.runtime.codex.mcp import codex_caller
from tests.support.codex_policy import CODEX_POLICY


class Policy:
    active = True
    enabled = True
    revision = "one"
    discovery = None
    read_send = None

    def snapshot(self):
        def rule(chats):
            return SessionAccessRule() if chats is None else SessionAccessRule("only", tuple(chats))
        return SessionAccessPolicy(rule(self.discovery), rule(self.read_send), enabled=self.enabled), self.revision


class Catalog:
    def __init__(self):
        self.items = {}
        self.archived = set()
        self.reads = []
        self.history_reads = []
        self.catalog_reads = []
        self.read_hook = None
        self.sides = {}

    def side_snapshot_for_thread(self, thread_id):
        return self.sides.get(thread_id)

    async def list_turns(self, thread_id, *, cursor=None, limit=1, items_view="full"):
        self.history_reads.append(("turns", thread_id, cursor, limit, items_view))
        turns = list(reversed(copy.deepcopy(self.items[thread_id]["turns"])))
        start = int(cursor.removeprefix("native-page:")) if cursor else 0
        data = turns[start:start + limit]
        if items_view == "summary":
            for item in data:
                item["items"] = []
        return SimpleNamespace(data=data, next_cursor=f"native-page:{start + limit}" if start + limit < len(turns) else None)

    async def list_items(self, thread_id, turn_id, *, limit=20):
        self.history_reads.append(("items", thread_id, turn_id, limit))
        turn = next(turn for turn in self.items[thread_id]["turns"] if turn["id"] == turn_id)
        return SimpleNamespace(data=[SimpleNamespace(item=copy.deepcopy(item)) for item in reversed(turn["items"][-limit:])])

    async def thread_catalog_page(self, *, archived, cursor, limit, sort_key, sort_direction, deadline):
        self.catalog_reads.append((archived, cursor, limit))
        items = sorted((
            NativeThreadMetadata(thread_id, item.get("name"), item["preview"], item["updatedAt"])
            for thread_id, item in self.items.items() if (thread_id in self.archived) == archived
        ), key=lambda item: (item.updated_at, item.thread_id), reverse=True)
        start = int(cursor.removeprefix("catalog:")) if cursor else 0
        return NativeThreadCatalogPage(tuple(items[start:start + limit]), f"catalog:{start + limit}" if start + limit < len(items) else None)

    def handle(self, codex, thread_id):
        async def read(*, include_turns):
            self.reads.append((thread_id, include_turns))
            if self.read_hook:
                await self.read_hook(thread_id)
            thread = copy.deepcopy(self.items[thread_id])
            if not include_turns:
                thread["turns"] = []
            return SimpleNamespace(thread=thread)
        return SimpleNamespace(read=read)


def thread(thread_id, title="A task", *, updated=10, status="idle", turns=None):
    return {"id": thread_id, "name": title, "preview": "PRIVATE BODY", "cwd": "/project",
            "projectId": "native-project", "createdAt": 1, "updatedAt": updated,
            "status": {"type": status}, "turns": turns or []}


def turn(turn_id, text, *, status="completed"):
    return {"id": turn_id, "status": status, "items": [
        {"id": "answer-" + turn_id, "type": "agentMessage", "text": text, "phase": "final_answer"},
    ]}


def feishu_prompt(request, **background):
    current = CurrentMessageProjection("message", "text", "full_text",
                                       {"open_id": "ou_a", "display_name": "Alice"}, request)
    return render_plain_prompt(current, background)


class SessionToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = BindingStore()
        self.store.register_project(alias="p", cwd=self.directory.name)
        self.catalog = Catalog()
        self.policy = Policy()
        self.calls = []
        async def create(**kwargs):
            self.calls.append(("create", kwargs))
            return {"threadId": "created", "netizen": {"accepted": True}}
        async def send(**kwargs):
            self.calls.append(("send", kwargs))
            return {"threadId": kwargs["target_thread_id"], "netizen": {"accepted": True}}
        self.service = SessionService(
            bindings=self.store, runtime=self.catalog, codex=object(), app_id="app",
            policy=self.policy, create_thread=create, send_message=send, history=self.catalog,
            backend_policy=CODEX_POLICY,
        )
        self.source = self.binding("chat-a", "source")
        self.target = self.binding("chat-b", "target")
        self.patch = patch("netizen_cli.runtime.codex.session_reads.AsyncThread", self.catalog.handle)
        self.patch.start()

    def test_construction_requires_one_read_source(self):
        common = dict(bindings=self.store, runtime=self.catalog, app_id="app", policy=self.policy,
                      create_thread=AsyncMock(), send_message=AsyncMock())
        for invalid in ({}, {"history": self.catalog}, {"reads": object(), "codex": object()},
                        {"reads": object(), "history": self.catalog}):
            with self.subTest(arguments=tuple(invalid)), self.assertRaises(TypeError):
                SessionService(**common, **invalid, backend_policy=CODEX_POLICY)

    async def asyncTearDown(self):
        self.patch.stop()
        self.store.close()
        self.directory.cleanup()

    def binding(self, chat_id, thread_id=None, *, app_id="app", title="A task", updated=10):
        binding = self.store.create_channel_binding(scope=FeishuScope(app_id, chat_id, ScopeKind.GROUP),
                                                    project_alias="p", creator_id="person")
        if thread_id:
            self.store.assign_native_thread_id(binding.id, thread_id)
            self.catalog.items[thread_id] = thread(thread_id, title, updated=updated)
        return self.store.get(binding.id)

    async def call(self, name, data=None, source="source"):
        return await self.service.call(name, data or {}, source)

    def side(self, thread_id="side", *, app_id="app", route_state=SideTopicState.OPEN):
        route = self.store.create_side_topic(
            app_id=app_id, chat_id="chat-a", source_message_id=f"request-{thread_id}",
            parent_binding_id=self.source.id, creator_id="person", requires_mention=False,
        )
        self.store.set_side_topic_root(route.id, f"root-{thread_id}")
        if route_state is not SideTopicState.CREATING:
            self.store.open_side_topic(route.id, f"topic-{thread_id}")
            if route_state is not SideTopicState.OPEN:
                self.store.transition_side_topic(route.id, route_state)
        snapshot = SideSessionSnapshot(
            side_id=route.id, parent_binding_id=self.source.id, parent_thread_id="source",
            thread_id=thread_id, project_alias="p", cwd=Path(self.directory.name),
            creator_id="person", state=SideSessionState.OPEN, topic_id=f"topic-{thread_id}",
            root_message_id=f"root-{thread_id}", turn_id=None, turn_state=None, last_activity=0,
        )
        self.catalog.sides[thread_id] = snapshot
        return snapshot

    async def test_channel_group_rejection_does_not_affect_read_wait_discovery(self):
        rejection = SessionToolError("group_not_enabled", "Group is not enabled", {"netizen": {"accepted": False}})
        self.service._create = AsyncMock(side_effect=rejection)
        self.service._send = AsyncMock(side_effect=rejection)
        for name, args in (("create_thread", {"prompt": "create"}),
                           ("send_message_to_thread", {"threadId": "target", "prompt": "send"})):
            result = await self.call(name, args)
            self.assertEqual(result["error"]["code"], "group_not_enabled")
            self.assertFalse(result["netizen"]["accepted"])
        self.service._create.reset_mock()
        self.service._send.reset_mock()
        for name, args in (("list_threads", {}), ("read_thread", {"threadId": "target"}),
                           ("wait_threads", {"targets": [{"threadId": "target"}], "timeoutMs": 0})):
            result = await self.call(name, args)
            self.assertNotIn("error", result)
        self.service._create.assert_not_called()
        self.service._send.assert_not_called()

    async def test_discovery_uses_native_cwd_and_reports_unknown_without_project_fallback(self):
        self.catalog.items["target"]["cwd"] = "/managed/worktree"
        listing = await self.call("list_threads")
        self.assertEqual(next(item for item in listing["threads"] if item["id"] == "target")["cwd"], "/managed/worktree")
        async def unavailable(identifier):
            if identifier == "target":
                raise OSError("native unavailable")
        self.catalog.read_hook = unavailable
        listing = await self.call("list_threads")
        target = next(item for item in listing["threads"] if item["id"] == "target")
        self.assertIsNone(target["cwd"])
        self.assertTrue(target["netizen"]["cwdUnavailable"])

    async def test_lazy_discovery_uses_explicit_working_cwd_without_native_creation(self):
        lazy = self.store.create_channel_binding(scope=FeishuScope("app", "lazy", ScopeKind.GROUP),
                                                project_alias="p", creator_id="person", working_cwd="/selected/worktree")
        listing = await self.call("list_threads")
        item = next(item for item in listing["threads"] if item["netizen"]["bindingId"] == lazy.id)
        self.assertEqual(item["cwd"], "/selected/worktree")
        self.assertIsNone(item["id"])
        self.assertEqual(self.calls, [])

    def worktree_service(self):
        calls = []
        async def query(**kwargs):
            calls.append(("list", kwargs))
            return {"worktrees": [{"id": "managed", "cwd": "/managed/tree"}], "nextCursor": None}
        async def create(*, project_alias, **kwargs):
            calls.append(("create", {"project_alias": project_alias, **kwargs}))
            return {"worktree": {"id": "new-managed", "cwd": "/managed/new", "creationState": "ready"}}
        async def cwd(binding_id, **kwargs):
            self.assertEqual(binding_id, self.source.id)
            return Path("/actual/source")
        self.catalog.resolve_binding_cwd = cwd
        self.service._worktrees = SimpleNamespace(query=query, create=create)
        return calls

    async def test_worktree_tools_use_source_project_and_actual_cwd_without_creating_session(self):
        calls = self.worktree_service()
        listed = await self.call("list_worktrees", {"limit": 4, "cursor": "page"})
        self.assertEqual(listed["worktrees"][0]["id"], "managed")
        result = await self.call("create_worktree", {"ref": "refs/heads/main", "allowAsync": True})
        self.assertEqual(result["worktree"]["id"], "new-managed")
        self.assertEqual(calls, [
            ("list", {"project_alias": "p", "cursor": "page", "limit": 4}),
            ("create", {"project_alias": "p", "expected_project_revision": self.store.get_project("p").revision,
                        "ref": "refs/heads/main", "source_cwd": Path("/actual/source"),
                        "origin_binding_id": self.source.id, "agent_default": True}),
        ])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.catalog.items["source"]["cwd"], "/project")

    async def test_suppression_routes_exact_caller_turn_without_cross_session_access(self):
        async def suppress(**kwargs):
            self.calls.append(("suppress", kwargs))
            return {"suppressed": True, "scope": "current_physical_turn"}
        self.service._suppress_reply = suppress
        self.policy.discovery = self.policy.read_send = set()
        # Channel owns ordinary/Goal/Side presentation identity, so the service
        # must not substitute an ordinary Binding or parent identity here.
        with patch.object(self.policy, "snapshot", side_effect=AssertionError("unrelated access policy")):
            for source in ("source", "side-source"):
                result = await self.service.call("suppress_reply", {}, source, source_turn_id="physical-turn")
                self.assertEqual(result, {"suppressed": True, "scope": "current_physical_turn"})
        self.assertEqual(self.calls, [
            ("suppress", {"source_thread_id": source, "source_turn_id": "physical-turn"})
            for source in ("source", "side-source")
        ])
        self.assertEqual(self.catalog.reads, [])

    async def test_suppression_rejects_missing_identity_and_target_arguments_before_dispatch(self):
        async def suppress(**kwargs):
            self.calls.append(kwargs)
            return {"suppressed": True}
        self.service._suppress_reply = suppress
        for source, turn_id in ((None, "turn"), ("", "turn"), ("source", None), ("source", " "), ("source", 1)):
            with self.subTest(source=source, turn=turn_id):
                result = await self.service.call("suppress_reply", {}, source, source_turn_id=turn_id)
                self.assertEqual(result["error"]["code"], "invalid_call_context")
        for arguments in ({"threadId": "parent"}, {"turnId": "different"}, {"reason": "done"}):
            result = await self.service.call("suppress_reply", arguments, "source", source_turn_id="turn")
            self.assertEqual(result["error"]["code"], "invalid_arguments")
        self.assertEqual(self.calls, [])

    async def test_suppression_retains_channel_rejection_and_does_not_claim_completion(self):
        result = await self.service.call("suppress_reply", {}, "source", source_turn_id="turn")
        self.assertEqual(result["error"]["code"], "unavailable")
        async def reject(**kwargs):
            raise SessionToolError("invalid_call_context", "No independently owned reply for this Turn.")
        self.service._suppress_reply = reject
        result = await self.service.call("suppress_reply", {}, "subagent", source_turn_id="turn")
        self.assertEqual(result["error"]["code"], "invalid_call_context")
        async def fail(**kwargs):
            raise OSError("sensitive error details")
        self.service._suppress_reply = fail
        with self.assertLogs("netizen_cli.sessions.service", level="WARNING"):
            result = await self.service.call("suppress_reply", {}, "source", source_turn_id="turn")
        self.assertEqual(result["error"]["code"], "outcome_unknown")
        self.assertNotIn("suppressed", result)
        self.assertNotIn("sensitive", json.dumps(result))

    async def test_worktree_discovery_and_creation_keep_independent_access(self):
        calls = self.worktree_service()
        self.policy.discovery = set()
        self.policy.read_send = {"chat-a"}
        self.assertEqual((await self.call("list_worktrees"))["error"]["code"], "access_denied")
        self.assertNotIn("error", await self.call("create_worktree"))
        self.policy.discovery = {"chat-a"}
        self.policy.read_send = set()
        self.assertNotIn("error", await self.call("list_worktrees"))
        self.assertEqual((await self.call("create_worktree"))["error"]["code"], "access_denied")
        self.assertEqual([name for name, _ in calls], ["create", "list"])

    async def test_removed_branch_tool_is_rejected_before_backend_dispatch(self):
        calls = self.worktree_service()
        result = await self.call("list_worktree_branches")
        self.assertEqual(result["error"]["code"], "unknown_tool")
        self.assertEqual(calls, [])
        self.assertEqual(self.calls, [])

    async def test_worktree_creation_does_not_fall_back_when_native_cwd_unavailable(self):
        calls = self.worktree_service()
        async def failed(*args, **kwargs):
            raise OSError("unavailable cwd")
        self.catalog.resolve_binding_cwd = failed
        result = await self.call("create_worktree")
        self.assertEqual(result["error"]["code"], "unavailable")
        self.assertEqual(calls, [])

    async def test_worktree_known_partial_failure_preserves_receipt_and_unknown_is_not_retried(self):
        self.worktree_service()
        calls = []
        async def known(*args, **kwargs):
            calls.append(kwargs)
            raise WorktreeError("creation_failed", "Checkout failed; inspect retained registration.",
                                details={"worktree": {"id": "registered", "creationState": "failed"}})
        self.service._worktrees.create = known
        result = await self.call("create_worktree")
        self.assertEqual(result["error"]["code"], "creation_failed")
        self.assertEqual(result["worktree"]["id"], "registered")
        self.assertEqual(len(calls), 1)
        async def unknown(*args, **kwargs):
            calls.append(kwargs)
            raise OSError("sensitive git output")
        self.service._worktrees.create = unknown
        result = await self.call("create_worktree")
        self.assertEqual(result["error"]["code"], "outcome_unknown")
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertEqual(len(calls), 2)

    async def test_worktree_results_never_shorten_usable_paths_or_skip_pages(self):
        self.worktree_service()
        async def huge(**kwargs):
            return {"worktrees": [{"id": "id", "cwd": "/" + "x" * 9000}], "nextCursor": "next"}
        self.service._worktrees.query = huge
        result = await self.call("list_worktrees")
        self.assertEqual(result["error"]["code"], "response_too_large")
        self.assertNotIn("nextCursor", result)
        self.assertNotIn("worktrees", result)
        async def huge_create(*args, **kwargs):
            return {"worktree": {"id": "created", "cwd": "/" + "x" * 9000, "creationState": "ready"}}
        self.service._worktrees.create = huge_create
        result = await self.call("create_worktree")
        self.assertEqual(result["worktree"], {"id": "created", "creationState": "ready"})
        self.assertLessEqual(result_bytes(result), 8000)

    async def test_topic_metadata_reuses_native_feishu_thread_link(self):
        binding = self.store.create_channel_binding(scope=FeishuScope("app", "chat-topic", ScopeKind.TOPIC, "omt_topic"),
                                                    project_alias="p", creator_id="person")
        self.store.assign_native_thread_id(binding.id, "topic-native")
        self.catalog.items["topic-native"] = thread("topic-native")
        result = await self.call("read_thread", {"threadId": "topic-native"})
        self.assertIn("/client/thread/open?", result["netizen"]["topicUrl"])
        self.assertIn("open_thread_id=omt_topic", result["netizen"]["topicUrl"])
        self.assertNotIn("messageId", result["netizen"]["topicUrl"])

    async def test_unregistered_and_other_app_sources_and_targets_are_rejected(self):
        external = self.binding("chat-c", "other-app", app_id="another")
        for source in (None, "unregistered", external.native_thread_id):
            result = await self.call("list_threads", source=source)
            self.assertEqual(result["error"]["code"], "invalid_call_context")
        for target in ("unregistered", external.native_thread_id, self.target.id):
            result = await self.call("read_thread", {"threadId": target})
            self.assertEqual(result["error"]["code"], "target_not_registered")
        self.assertEqual(self.catalog.reads, [])

    async def test_side_can_use_five_collaboration_tools_without_entering_directories(self):
        side = self.side()
        archived_side = self.side("archived-side")
        self.catalog.items[side.thread_id] = thread(side.thread_id)
        self.catalog.items[archived_side.thread_id] = thread(archived_side.thread_id)
        self.binding("chat-c", "archived-target")
        self.catalog.archived.update({"archived-target", archived_side.thread_id})
        active = await self.call("list_threads", source=side.thread_id)
        self.assertEqual({item["id"] for item in active["threads"]}, {"source", "target"})
        archived = await self.call("list_archived_threads", source=side.thread_id)
        self.assertEqual([item["id"] for item in archived["threads"]], ["archived-target"])
        self.catalog.items["target"]["turns"] = [turn("completed", "ordinary result")]
        read = await self.call("read_thread", {"threadId": "target"}, source=side.thread_id)
        self.assertEqual(read["thread"]["id"], "target")
        waited = await self.call("wait_threads", {
            "targets": [{"threadId": "target"}], "timeoutMs": 0,
        }, source=side.thread_id)
        self.assertEqual(waited["wake"], {"threadId": "target", "reason": "turnCompleted", "turnId": "completed"})
        sent = await self.call("send_message_to_thread", {
            "threadId": "target", "prompt": "continue", "model": "model-a",
        }, source=side.thread_id)
        self.assertTrue(sent["netizen"]["accepted"])
        self.assertEqual(self.calls, [("send", {
            "source_thread_id": side.thread_id, "target_thread_id": "target",
            "prompt": "continue", "model": "model-a",
        })])

    async def test_side_cannot_create_threads_or_use_worktree_tools(self):
        side = self.side()
        worktree_calls = self.worktree_service()
        for name, data in (("create_thread", {"prompt": "new task"}),
                           ("list_worktrees", {}), ("create_worktree", {})):
            with self.subTest(tool=name):
                result = await self.call(name, data, source=side.thread_id)
                self.assertEqual(result["error"]["code"], "invalid_call_context")
        self.assertEqual(worktree_calls, [])
        self.assertEqual(self.calls, [])

    async def test_side_targets_are_rejected_with_explicit_side_explanation(self):
        source_side = self.side()
        target_side = self.side("target-side")
        for source in ("source", source_side.thread_id):
            for name, data in (
                ("read_thread", {"threadId": target_side.thread_id}),
                ("wait_threads", {"targets": [{"threadId": target_side.thread_id}], "timeoutMs": 0}),
                ("send_message_to_thread", {"threadId": target_side.thread_id, "prompt": "continue"}),
            ):
                with self.subTest(source=source, tool=name):
                    result = await self.call(name, data, source=source)
                    self.assertEqual(result["error"]["code"], "target_not_registered")
                    self.assertIn("Side", result["error"]["message"])
        self.assertEqual(self.catalog.reads, [])
        self.assertEqual(self.catalog.history_reads, [])
        self.assertEqual(self.calls, [])

    async def test_side_source_requires_matching_open_runtime_and_instance_route(self):
        side = self.side()
        invalid_sources = [
            self.side("wrong-app", app_id="another"),
            replace(side, thread_id="no-route", side_id="missing"),
            replace(side, thread_id="closing", state=SideSessionState.CLOSING),
            replace(side, thread_id="no-topic", topic_id=None),
            replace(side, thread_id="wrong-topic", topic_id="other-topic"),
            replace(side, thread_id="wrong-root", root_message_id="other-root"),
        ]
        invalid_sources.extend(
            self.side(f"route-{state.value}", route_state=state)
            for state in SideTopicState if state is not SideTopicState.OPEN
        )
        for invalid in invalid_sources:
            self.catalog.sides[invalid.thread_id] = invalid
        missing_runtime = self.side("missing-runtime")
        del self.catalog.sides[missing_runtime.thread_id]
        for source in [item.thread_id for item in invalid_sources] + [missing_runtime.thread_id]:
            for name, data in (("list_threads", {}),
                               ("send_message_to_thread", {"threadId": "target", "prompt": "continue"})):
                with self.subTest(source=source, tool=name):
                    result = await self.call(name, data, source=source)
                    self.assertEqual(result["error"]["code"], "invalid_call_context")
        self.assertEqual(self.catalog.catalog_reads, [])
        self.assertEqual(self.calls, [])

    async def test_side_source_survives_parent_switch_and_deletion_with_ordinary_target_rules(self):
        side = self.side()
        replacement = self.binding("chat-a", "replacement")
        parent_read = await self.call("read_thread", {"threadId": "source"}, source=side.thread_id)
        self.assertFalse(parent_read["netizen"]["isCurrent"])
        denied = await self.call("send_message_to_thread", {
            "threadId": "source", "prompt": "continue",
        }, source=side.thread_id)
        self.assertEqual(denied["error"]["code"], "target_not_current")
        self.assertFalse(denied["netizen"]["accepted"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.active_binding(self.source.scope_key).id, replacement.id)
        for parent_removed in (False, True):
            with self.subTest(parent_removed=parent_removed):
                if parent_removed:
                    self.store.delete_binding(self.source.id)
                    missing = await self.call("send_message_to_thread", {
                        "threadId": "source", "prompt": "continue",
                    }, source=side.thread_id)
                    self.assertEqual(missing["error"]["code"], "target_not_registered")
                sent = await self.call("send_message_to_thread", {
                    "threadId": "target", "prompt": "continue",
                }, source=side.thread_id)
                self.assertTrue(sent["netizen"]["accepted"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual({call[1]["source_thread_id"] for call in self.calls}, {side.thread_id})
        self.assertEqual({call[1]["target_thread_id"] for call in self.calls}, {"target"})

    async def test_discovery_and_read_send_are_independent(self):
        for source in ("source", self.side().thread_id):
            with self.subTest(source=source):
                self.policy.discovery = {"chat-b"}
                self.policy.read_send = set()
                listing = await self.call("list_threads", source=source)
                self.assertEqual([item["id"] for item in listing["threads"]], ["target"])
                self.assertNotIn("summary", listing["threads"][0])
                self.assertNotIn("PRIVATE BODY", json.dumps(listing))
                for name, data in (
                    ("read_thread", {"threadId": "target"}),
                    ("wait_threads", {"targets": [{"threadId": "target"}], "timeoutMs": 0}),
                    ("send_message_to_thread", {"threadId": "target", "prompt": "continue"}),
                ):
                    denied = await self.call(name, data, source=source)
                    self.assertEqual(denied["error"]["code"], "access_denied")
                self.policy.discovery = set()
                self.policy.read_send = {"chat-b"}
                self.assertEqual((await self.call("list_threads", source=source))["threads"], [])
                read = await self.call("read_thread", {"threadId": "target"}, source=source)
                self.assertEqual(read["thread"]["id"], "target")
                waited = await self.call("wait_threads", {
                    "targets": [{"threadId": "target"}], "timeoutMs": 0,
                }, source=source)
                self.assertEqual(waited["polls"][0]["thread"]["id"], "target")
                sent = await self.call("send_message_to_thread", {
                    "threadId": "target", "prompt": "continue",
                }, source=source)
                self.assertTrue(sent["netizen"]["accepted"])
                self.assertEqual(self.calls[-1][1]["source_thread_id"], source)
                self.assertNotIn("authorize", self.calls[-1][1])

    async def test_discovery_keeps_admitted_rules_and_cursor_during_policy_change(self):
        self.policy.discovery = {"chat-b"}
        self.policy.read_send = {"chat-b"}
        self.binding("chat-b", "third", updated=20)
        original = self.catalog.thread_catalog_page
        async def revoke(**kwargs):
            self.policy.discovery = set()
            self.policy.read_send = set()
            self.policy.revision = "two"
            return await original(**kwargs)
        self.catalog.thread_catalog_page = revoke
        admitted = await self.call("list_threads", {"limit": 1})
        self.assertEqual([item["id"] for item in admitted["threads"]], ["third"])
        self.assertEqual(admitted["threads"][0]["summary"], "PRIVATE BODY")
        self.assertIsNotNone(admitted["nextCursor"])
        self.assertEqual((await self.call("list_threads"))["threads"], [])
        stale = await self.call("list_threads", {"cursor": admitted["nextCursor"]})
        self.assertEqual(stale["error"]["code"], "invalid_cursor")

    async def test_discovery_does_not_gain_preview_permission_mid_call(self):
        self.policy.discovery = {"chat-b"}
        self.policy.read_send = set()
        original = self.catalog.thread_catalog_page
        async def grant(**kwargs):
            self.policy.read_send = {"chat-b"}
            self.policy.revision = "two"
            return await original(**kwargs)
        self.catalog.thread_catalog_page = grant
        admitted = await self.call("list_threads")
        self.assertNotIn("summary", admitted["threads"][0])
        self.assertEqual((await self.call("list_threads"))["threads"][0]["summary"], "PRIVATE BODY")

    async def test_global_search_pagination_filters_before_limiting(self):
        self.policy.discovery = {"selected"}
        expected = set()
        for index in range(112):
            identifier = f"thread-{index}"
            self.binding("selected", identifier, title=f"searchable {index}", updated=100 + index)
            expected.add(identifier)
        self.catalog.items["external"] = thread("external", "searchable external", updated=9999)
        for name in ("list_threads", "list_archived_threads"):
            with self.subTest(name=name):
                self.catalog.archived = expected.copy() if name == "list_archived_threads" else set()
                found, cursor = set(), None
                while True:
                    args = {"searchTerm": "searchable", "limit": 100, **({"cursor": cursor} if cursor else {})}
                    value = await self.call(name, args)
                    self.assertNotIn("error", value)
                    self.assertLessEqual(result_bytes(value), 8000)
                    ids = {item["id"] for item in value["threads"]}
                    self.assertEqual(len(ids), len(value["threads"]))
                    self.assertFalse(found & ids)
                    found.update(ids)
                    cursor = value["nextCursor"]
                    if not cursor:
                        break
                self.assertEqual(found, expected)
        self.catalog.archived.clear()
        self.assertTrue(all(not include_turns for _, include_turns in self.catalog.reads))

    async def test_discovery_cursor_tracks_both_ranges_across_switch_and_identical_saves(self):
        path = Path(self.directory.name) / "instance.yaml"
        path.write_text("{}\n")
        policy = SessionPolicyService(config_snapshot=ConfigFileSnapshot.read(path))
        service = SessionService(bindings=self.store, runtime=self.catalog, codex=object(), app_id="app",
                                 policy=policy, history=self.catalog, backend_policy=CODEX_POLICY)
        self.binding("chat-b", "third", updated=20)
        for name in ("list_threads", "list_archived_threads"):
            with self.subTest(name=name):
                self.catalog.archived = set(self.catalog.items) if name == "list_archived_threads" else set()
                policy.update(SessionAccessPolicy(), expected_revision=policy.revision)
                first = await service.call(name, {"limit": 1}, "source")
                cursor = first["nextCursor"]
                self.assertIsNotNone(cursor)
                off = SessionAccessPolicy(enabled=False)
                for _ in range(2):
                    revision = policy.revision
                    policy.update(off, expected_revision=revision)
                    self.assertNotEqual(policy.revision, revision)
                    continued = await service.call(name, {"cursor": cursor, "limit": 1}, "source")
                    self.assertEqual([item["id"] for item in continued["threads"]], ["target"])
                for field in ("discovery", "read_send"):
                    changed = replace(off, **{field: SessionAccessRule("only", ("chat-b",))})
                    policy.update(changed, expected_revision=policy.revision)
                    stale = await service.call(name, {"cursor": cursor}, "source")
                    self.assertEqual(stale["error"]["code"], "invalid_cursor")

    async def test_discovery_reads_one_directory_page_and_never_all_candidates(self):
        for index in range(250):
            self.catalog.items[f"external-{index}"] = thread(f"external-{index}", updated=-index)
        with patch.object(self.store, "query_bindings", side_effect=AssertionError("full local inventory")):
            page = await self.call("list_threads", {"limit": 1})
        self.assertEqual(len(page["threads"]), 1)
        self.assertEqual(self.catalog.catalog_reads, [(False, None, 100)])
        self.assertIsNotNone(page["nextCursor"])

    async def test_sparse_discovery_search_scans_following_native_pages(self):
        self.policy.discovery = {"chat-b"}
        self.catalog.items["target"]["name"] = "needle"
        self.catalog.items["target"]["updatedAt"] = 1
        for index in range(105):
            self.catalog.items[f"external-{index}"] = thread(f"external-{index}", updated=100 + index)
        result = await self.call("list_threads", {"searchTerm": "needle"})
        self.assertEqual([item["id"] for item in result["threads"]], ["target"])
        self.assertEqual(self.catalog.catalog_reads, [(False, None, 100), (False, "catalog:100", 100)])

    async def test_discovery_budget_checkpoint_and_lazy_phase_never_skip_targets(self):
        expected = {"source", "target"}
        for index in range(7):
            self.binding("chat-b", f"large-{index}", title="中" * 2000, updated=20 + index)
            expected.add(f"large-{index}")
        lazy = self.binding("chat-lazy")
        found, lazy_ids, cursor = [], [], None
        for _ in range(20):
            result = await self.call("list_threads", {"limit": 100, **({"cursor": cursor} if cursor else {})})
            self.assertNotIn("error", result)
            self.assertLessEqual(result_bytes(result), 8000)
            found.extend(item["id"] for item in result["threads"] if item["id"] is not None)
            lazy_ids.extend(item["netizen"]["bindingId"] for item in result["threads"] if item["id"] is None)
            cursor = result["nextCursor"]
            if cursor is None:
                break
        self.assertIsNone(cursor)
        self.assertEqual(set(found), expected)
        self.assertEqual(len(found), len(expected))
        self.assertEqual(lazy_ids, [lazy.id])

    async def test_discovery_pages_fit_after_native_cwd_enrichment(self):
        chat = "oc_" + "a" * 32
        self.policy.discovery = self.policy.read_send = {chat}
        expected = [f"00000000-0000-0000-0000-{index:012d}" for index in range(24)]
        for index, thread_id in enumerate(expected):
            self.binding(chat, thread_id, title="Task", updated=100 - index)
            self.catalog.items[thread_id].update(preview=feishu_prompt("ask"), projectId=None)

        for name in ("list_threads", "list_archived_threads"):
            archived = name == "list_archived_threads"
            self.catalog.archived = set(expected) if archived else set()
            for args, cwd, first_count in (({}, "/workspace" * 35, 9),
                                           ({"limit": 100}, "/workspace" * 20, 12 if archived else 11)):
                with self.subTest(name=name, args=args):
                    for thread_id in expected:
                        self.catalog.items[thread_id]["cwd"] = cwd
                    found, cursor = [], None
                    for _ in range(len(expected)):
                        page = await self.call(name, {**args, **({"cursor": cursor} if cursor else {})})
                        self.assertNotIn("error", page)
                        self.assertLessEqual(result_bytes(page), 8000)
                        if not found:
                            self.assertEqual(len(page["threads"]), first_count)
                        for row in page["threads"]:
                            self.assertEqual(row["cwd"], cwd)
                            found.append(row["id"])
                        cursor = page["nextCursor"]
                        if cursor is None:
                            break
                    self.assertIsNone(cursor)
                    self.assertEqual(found, expected)

    async def test_missing_native_catalog_entry_is_not_reintroduced_by_discovery(self):
        del self.catalog.items["target"]
        result = await self.call("list_threads")
        self.assertEqual([item["id"] for item in result["threads"]], ["source"])

    async def test_archived_pending_and_background_are_not_activated(self):
        pending = self.binding("chat-pending")
        self.catalog.archived.add("target")
        listing = await self.call("list_archived_threads")
        self.assertEqual([item["id"] for item in listing["threads"]], ["target"])
        active = await self.call("list_threads")
        lazy = next(item for item in active["threads"] if item["netizen"]["bindingId"] == pending.id)
        self.assertIsNone(lazy["id"])
        self.assertEqual(lazy["status"], "pending")
        self.assertNotIn("target", [item["id"] for item in active["threads"]])
        replacement = self.binding("chat-b", "replacement")
        read = await self.call("read_thread", {"threadId": "target"})
        self.assertFalse(read["netizen"]["isCurrent"])
        sent = await self.call("send_message_to_thread", {"threadId": "target", "prompt": "continue"})
        self.assertEqual(sent["error"]["code"], "target_not_current")
        self.assertFalse(sent["netizen"]["accepted"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.active_binding(self.target.scope_key).id, replacement.id)
        self.assertIsNone(self.store.get(pending.id).native_thread_id)

    async def test_read_pages_history_and_limits_tool_outputs(self):
        turns = [turn(f"turn-{index}", f"answer {index}") for index in range(3)]
        turns[-1]["items"].insert(0, {"id": "command", "type": "commandExecution", "command": "pwd", "aggregatedOutput": "secret output", "status": "completed"})
        self.catalog.items["target"]["turns"] = turns
        first = await self.call("read_thread", {"threadId": "target"})
        self.assertEqual(first["turns"][0]["id"], "turn-2")
        self.assertEqual(first["page"]["nextCursor"], "native-page:1")
        self.assertNotIn("secret output", json.dumps(first))
        second = await self.call("read_thread", {"threadId": "target", "cursor": first["page"]["nextCursor"], "turnLimit": 2})
        self.assertEqual([item["id"] for item in second["turns"]], ["turn-1", "turn-0"])
        self.assertFalse(second["page"]["hasMore"])
        output = await self.call("read_thread", {"threadId": "target", "includeOutputs": True, "maxOutputCharsPerItem": 3})
        self.assertEqual(output["turns"][0]["items"][0]["output"], {"text": "sec", "truncated": True, "originalChars": 13})
        self.assertTrue(all(not full for _, full in self.catalog.reads))
        self.assertEqual(self.catalog.history_reads[:2], [
            ("turns", "target", None, 1, "full"),
            ("turns", "target", "native-page:1", 2, "full"),
        ])

    async def read_user_message(self, *parts):
        content = [{"type": "text", "text": part} if isinstance(part, str) else part for part in parts]
        latest = turn("latest", "answer")
        latest["items"].insert(0, {"id": "request", "type": "userMessage", "content": content})
        self.catalog.items["target"]["turns"] = [latest]
        result = await self.call("read_thread", {"threadId": "target"})
        self.assertLessEqual(result_bytes(result), 8000)
        self.assertNotIn("truncated", result)
        return result["turns"][0]["items"][0]["content"]

    async def test_read_projects_request_source_and_only_attachment_names(self):
        from netizen_cli.attachments import PreparedAttachments, StoredAttachment
        from netizen_cli.file_inputs import FileReference, render_file_attachments
        from netizen_cli.user_questions import BindingQuestionTarget

        batch = PreparedAttachments("batch", (StoredAttachment("a.txt", Path("/private/a.txt"), 7),), "owner")
        files = render_file_attachments(batch, (FileReference("current_message", "message", "key", "a.txt"),))
        card = CardAnswerProjection("anchor", "card", BindingQuestionTarget("binding"),
                                    {"open_id": "ou_b", "display_name": "Bob"}, "pick B")
        scheduled = ScheduledInputProjection("anchor", "run checks", {"plan_id": "plan"})
        cases = (
            (feishu_prompt("ask"), "ask", {"source": "飞书消息", "sender": "Alice"}),
            (feishu_prompt("review") + "\n\n" + files, "review",
             {"source": "飞书消息", "sender": "Alice", "attachments": ["a.txt"]}),
            (render_plain_prompt(card, {"supplemental_messages": [{"text": "private"}]}), "pick B",
             {"source": "卡片回答", "sender": "Bob", "supplementalMessages": 1}),
            (render_plain_prompt(scheduled), "run checks", {"source": "定时任务"}),
        )
        for prompt, request, metadata in cases:
            with self.subTest(request=request):
                self.assertEqual(await self.read_user_message(prompt), [
                    {"type": "text", "text": request, "netizenInput": metadata},
                ])

    async def test_read_keeps_only_the_explicit_quote_and_counts_catch_up(self):
        prompt = feishu_prompt(
            "translate this", participants={"p1": {"display_name": "Bob"}, "p2": {"display_name": "Chen"}},
            supplemental_messages=[{"sender": "p1", "text": "private" * 2000}, {"sender": "p2", "text": "old"}],
            quoted_message={"sender": "p2", "text": "文" * 501},
        )
        self.assertEqual(await self.read_user_message(prompt), [{
            "type": "text", "text": "translate this",
            "netizenInput": {"source": "飞书消息", "sender": "Alice", "supplementalMessages": 2,
                             "quotedMessage": {"sender": "Chen", "text": "文" * 499 + "…"}},
        }])

    async def test_read_resolves_legacy_inline_quote_senders(self):
        for envelope in ({"kind": "feishu_quoted_prompt", "version": 4},
                         {"kind": "feishu_message_context_prompt", "version": 2, "supplemental_messages": []}):
            with self.subTest(version=envelope["version"]):
                prompt = json.dumps({
                    **envelope, "current_message": {"sender": {"display_name": "Alice"}, "request_text": "check"},
                    "quoted_message": {"sender": {"display_name": "Bob"}, "text": "old code"},
                })
                self.assertEqual(await self.read_user_message(prompt), [{
                    "type": "text", "text": "check", "netizenInput": {
                        "source": "飞书消息", "sender": "Alice",
                        "quotedMessage": {"sender": "Bob", "text": "old code"},
                    },
                }])

    async def test_read_unreadable_quote_keeps_its_count_and_never_takes_another_parts_quote(self):
        first = feishu_prompt("one", quoted_message={"text": "bad"}).replace('"bad"', r'"\ud800"')
        second = feishu_prompt("two", quoted_message={"text": "valid"})
        entries = await self.read_user_message(first, second)
        common = {"source": "飞书消息", "sender": "Alice"}
        self.assertEqual([entry["netizenInput"] for entry in entries], [
            {**common, "quotedMessages": 1}, {**common, "quotedMessage": {"text": "valid"}},
        ])

    async def test_read_falls_back_to_bounded_raw_text_for_unknown_or_broken_inputs(self):
        wrapped = feishu_prompt("ask", quoted_message={"text": "past"})
        for raw in ("native" * 500, wrapped[:-1], wrapped.replace('"ask"', r'"\ud800"')):
            with self.subTest(prefix=raw[:30]):
                self.catalog.items["target"]["preview"] = raw
                expected = raw if len(raw) <= 2000 else raw[:1999] + "…"
                self.assertEqual(await self.read_user_message(raw), [{"type": "text", "text": expected}])
                result = await self.call("read_thread", {"threadId": "target"})
                # A clipped or unreadable context envelope previews as a label, never as JSON.
                preview = CONTEXT_PREVIEW_LABEL if raw.startswith("<feishu_message_context>") else expected
                self.assertEqual(result["thread"]["preview"], preview)

    async def test_read_and_both_lists_project_before_applying_their_preview_limits(self):
        request = "x" * 2100
        wrapped = feishu_prompt(request, supplemental_messages=[{"text": "private" * 500}])
        self.catalog.items["target"]["preview"] = wrapped
        self.assertEqual(await self.read_user_message(wrapped), [{
            "type": "text", "text": request[:1999] + "…", "netizenInput": {
                "source": "飞书消息", "sender": "Alice", "supplementalMessages": 1,
            },
        }])
        result = await self.call("read_thread", {"threadId": "target"})
        self.assertEqual(result["thread"]["preview"], request[:1999] + "…")
        for name in ("list_threads", "list_archived_threads"):
            with self.subTest(name=name):
                if name == "list_archived_threads":
                    self.catalog.archived.add("target")
                result = await self.call(name)
                row = next(item for item in result["threads"] if item["id"] == "target")
                self.assertEqual(row["summary"], request[:299] + "…")

    async def test_read_large_image_preserves_the_request_within_the_byte_budget(self):
        from netizen_cli.image_inputs import ImageReference, PreparedImage, compose_multimodal_input

        image = PreparedImage(ImageReference("current_message", "message", "key"), "image/png", 9000,
                              "data:image/png;base64," + "A" * 12000)
        prompt = compose_multimodal_input(feishu_prompt("explain"), images=(image,))
        label = prompt.images[0].label
        entries = await self.read_user_message(
            label, {"type": "image", "url": image.data_url}, prompt.text,
            {"type": "localImage", "path": "/private/image.png"}, {"type": "skill", "name": "private"},
        )
        self.assertEqual(len(entries), 4)
        self.assertEqual(entries[1], {"type": "text", "text": "explain",
                                      "netizenInput": {"source": "飞书消息", "sender": "Alice"}})
        for placeholder in (entries[0], *entries[2:]):
            self.assertEqual(set(placeholder), {"type", "text"})
            self.assertEqual(placeholder["type"], "text")
            self.assertTrue(placeholder["text"])
        for hidden in (label, "feishu_image_input", "data:image", "private"):
            self.assertNotIn(hidden, json.dumps(entries))

    async def test_history_budget_retains_page_membership_and_native_cursor(self):
        self.catalog.items["target"]["turns"] = [turn(str(index), "中" * 20000) for index in range(12)]
        result = await self.call("read_thread", {"threadId": "target", "turnLimit": 10})
        self.assertEqual([item["id"] for item in result["turns"]], [str(index) for index in reversed(range(2, 12))])
        self.assertEqual(result["page"]["nextCursor"], "native-page:10")
        self.assertLessEqual(result_bytes(result), 8000)
        last = await self.call("read_thread", {"threadId": "target", "cursor": result["page"]["nextCursor"], "turnLimit": 10})
        self.assertEqual([item["id"] for item in last["turns"]], ["1", "0"])

    async def test_wait_reads_latest_turn_and_bounded_items_for_both_history_modes(self):
        for mode in ("paginated", "legacy"):
            with self.subTest(mode=mode):
                self.catalog.items["target"].update(historyMode=mode, turns=[turn(str(index), f"answer {index}") for index in range(100)])
                self.catalog.history_reads.clear()
                result = await self.call("wait_threads", {"targets": [{"threadId": "target"}], "timeoutMs": 0})
                self.assertEqual(result["wake"]["turnId"], "99")
                self.assertEqual(result["polls"][0]["latestAssistantMessage"]["text"], "answer 99")
                expected = [("turns", "target", None, 1, "full" if mode == "legacy" else "summary")]
                if mode != "legacy":
                    expected.append(("items", "target", "99", 20))
                self.assertEqual(self.catalog.history_reads, expected)
        self.assertTrue(all(not full for _, full in self.catalog.reads))

    async def test_failed_history_page_never_falls_back_to_full_thread(self):
        with patch.object(self.catalog, "list_turns", side_effect=TimeoutError):
            result = await self.call("read_thread", {"threadId": "target"})
            self.assertEqual(result["error"]["code"], "unavailable")
        self.catalog.items["target"]["turns"] = [turn("latest", "answer")]
        with patch.object(self.catalog, "list_items", side_effect=TimeoutError):
            result = await self.call("wait_threads", {"targets": [{"threadId": "target"}], "timeoutMs": 0})
            self.assertIsNone(result["wake"])
            self.assertEqual(result["errors"][0]["code"], "unavailable")
        self.assertTrue(all(not full for _, full in self.catalog.reads))

    async def test_permission_change_during_native_read_applies_to_next_call(self):
        async def revoke(_thread_id):
            self.policy.read_send = set()
        self.catalog.read_hook = revoke
        result = await self.call("read_thread", {"threadId": "target"})
        self.assertEqual(result["thread"]["preview"], "PRIVATE BODY")
        denied = await self.call("read_thread", {"threadId": "target"})
        self.assertEqual(denied["error"]["code"], "access_denied")
        self.assertEqual(self.catalog.reads, [("target", False)])

    async def test_read_still_revalidates_removed_target_after_native_read(self):
        async def remove(_thread_id):
            self.store.delete_binding(self.target.id)
        self.catalog.read_hook = remove
        result = await self.call("read_thread", {"threadId": "target"})
        self.assertEqual(result["error"]["code"], "target_not_registered")
        self.assertNotIn("PRIVATE BODY", json.dumps(result))

    async def test_wait_snapshots_changes_and_self_duplicate_validation(self):
        self.catalog.items["target"]["turns"] = [turn("turn-1", "the result")]
        first = await self.call("wait_threads", {"targets": [{"threadId": "target"}], "timeoutMs": 0})
        self.assertEqual(first["wake"]["reason"], "turnCompleted")
        poll = first["polls"][0]
        self.assertEqual(poll["latestAssistantMessage"]["text"], "the result")
        second = await self.call("wait_threads", {"targets": [{"threadId": "target", "afterCursor": poll["cursor"]}], "timeoutMs": 0})
        self.assertTrue(second["timedOut"])
        self.assertFalse(second["polls"][0]["changed"])
        self.assertIsNone(second["polls"][0]["latestAssistantMessage"])
        for targets in ([{"threadId": "source"}], [{"threadId": "target"}, {"threadId": "target"}]):
            self.assertEqual((await self.call("wait_threads", {"targets": targets}))["error"]["code"], "invalid_targets")
        bad = await self.call("wait_threads", {"targets": [{"threadId": "target", "afterCursor": "turn-1"}], "timeoutMs": 0})
        self.assertEqual(bad["errors"][0]["code"], "invalid_cursor")

    async def test_wait_observes_completion_without_delivering_input(self):
        self.catalog.items["target"]["status"] = {"type": "active", "activeFlags": []}
        count = 0
        async def complete(identifier):
            nonlocal count
            count += 1
            if count == 2:
                self.catalog.items[identifier]["status"] = {"type": "idle"}
                self.catalog.items[identifier]["turns"] = [turn("completed-turn", "finished")]
        self.catalog.read_hook = complete
        result = await self.call("wait_threads", {"targets": [{"threadId": "target"}], "timeoutMs": 5000})
        self.assertEqual(result["wake"], {"threadId": "target", "reason": "turnCompleted", "turnId": "completed-turn"})
        self.assertEqual(self.calls, [])
        self.assertEqual(count, 2)

    async def test_wait_timeout_preserves_latest_poll_and_revalidates_target(self):
        for remove_at_deadline in (False, True):
            with self.subTest(remove_at_deadline=remove_at_deadline):
                self.catalog.items["target"].update(
                    status={"type": "active", "activeFlags": []},
                    turns=[turn("running", "still working", status="inProgress")],
                )
                now = 0.0
                reads = 0

                async def observe(identifier):
                    nonlocal reads
                    # Give an expired read deadline a chance to cancel the read.
                    await asyncio.sleep(0)
                    reads += 1
                    self.catalog.items[identifier]["updatedAt"] = reads

                async def advance(delay):
                    nonlocal now
                    now += delay
                    if remove_at_deadline and now >= 2.5:
                        self.store.delete_binding(self.target.id)

                self.catalog.read_hook = observe
                # Advance only this service's clock; SDK reads and asyncio's own
                # scheduler retain their real clock and cancellation semantics.
                clock = SimpleNamespace(time=lambda: now)
                wait_asyncio = SimpleNamespace(
                    get_running_loop=lambda: clock,
                    timeout_at=lambda deadline: asyncio.timeout(max(0, deadline - now)),
                    sleep=advance,
                )
                with patch("netizen_cli.sessions.service.asyncio", wait_asyncio):
                    result = await self.call("wait_threads", {
                        "targets": [{"threadId": "target"}], "timeoutMs": 2500,
                    })

                self.assertTrue(result["timedOut"])
                self.assertIsNone(result["wake"])
                self.assertEqual(reads, 3)
                if remove_at_deadline:
                    self.assertEqual(result["polls"], [])
                    self.assertEqual(result["errors"][0]["code"], "target_not_registered")
                else:
                    self.assertNotIn("errors", result)
                    poll, = result["polls"]
                    self.assertEqual(poll["thread"]["status"]["type"], "active")
                    self.assertEqual(poll["latestTurn"]["status"], "inProgress")
                    self.assertEqual(poll["revision"], 3)
                    self.assertEqual(json.loads(poll["cursor"])["updatedAt"], 3)
                    self.assertEqual(poll["latestAssistantMessage"]["text"], "still working")
                self.assertEqual(self.calls, [])

    async def test_wait_keeps_admitted_targets_when_policy_changes_mid_call(self):
        self.catalog.items["target"]["status"] = {"type": "active", "activeFlags": []}
        other = self.binding("chat-c", "third")
        async def revoke(identifier):
            if identifier == other.native_thread_id:
                self.policy.read_send = {"chat-c"}
        self.catalog.read_hook = revoke
        result = await self.call("wait_threads", {"targets": [{"threadId": "target"}, {"threadId": "third"}], "timeoutMs": 0})
        self.assertEqual([poll["thread"]["id"] for poll in result["polls"]], ["target", "third"])
        self.assertNotIn("errors", result)
        denied = await self.call("wait_threads", {"targets": [{"threadId": "target"}], "timeoutMs": 0})
        self.assertEqual(denied["error"]["code"], "access_denied")
        self.assertEqual(self.calls, [])

    async def test_wait_drops_target_removed_while_reading_another_target(self):
        self.catalog.items["target"]["status"] = {"type": "active", "activeFlags": []}
        self.binding("chat-c", "third")
        async def remove(identifier):
            if identifier == "third":
                self.store.delete_binding(self.target.id)
        self.catalog.read_hook = remove
        result = await self.call("wait_threads", {"targets": [{"threadId": "target"}, {"threadId": "third"}], "timeoutMs": 0})
        self.assertEqual([poll["thread"]["id"] for poll in result["polls"]], ["third"])
        self.assertEqual(result["errors"][0]["code"], "target_not_registered")

    async def test_create_permission_and_partial_error_receipt(self):
        # A saved switch change leaves this process's tools and live range checks intact.
        self.policy.enabled = False
        self.policy.discovery = set()
        result = await self.call("create_thread", {"prompt": "investigate", "model": "model-a"})
        self.assertEqual(result["threadId"], "created")
        self.assertEqual(self.calls[-1][1]["model"], "model-a")
        self.assertNotIn("authorize", self.calls[-1][1])
        self.policy.read_send = set()
        result = await self.call("create_thread", {"prompt": "investigate"})
        self.assertEqual(result["error"]["code"], "access_denied")
        self.assertEqual(len(self.calls), 1)
        self.policy.read_send = None
        async def failed(**kwargs):
            raise SessionToolError("input_unknown", "Inspect the created topic.", {"threadId": "already-created", "netizen": {"accepted": None}})
        self.service._create = failed
        partial = await self.call("create_thread", {"prompt": "investigate"})
        self.assertEqual(partial["threadId"], "already-created")
        self.assertIsNone(partial["netizen"]["accepted"])

    async def test_mutation_admission_is_not_revoked_while_callback_runs(self):
        for tool, arguments, callback_name in (
            ("create_thread", {"prompt": "investigate"}, "_create"),
            ("send_message_to_thread", {"threadId": "target", "prompt": "continue"}, "_send"),
        ):
            with self.subTest(tool=tool):
                self.policy.read_send = None
                calls = []
                async def admitted(**kwargs):
                    calls.append(kwargs)
                    self.policy.read_send = set()
                    await asyncio.sleep(0)
                    return {"threadId": "created" if tool == "create_thread" else "target", "netizen": {"accepted": True}}
                setattr(self.service, callback_name, admitted)
                self.assertTrue((await self.call(tool, arguments))["netizen"]["accepted"])
                self.assertEqual((await self.call(tool, arguments))["error"]["code"], "access_denied")
                self.assertEqual(len(calls), 1)

    async def test_default_history_retains_only_recognized_netizen_delegation(self):
        envelope = json.dumps({"sourceThreadId": "source", "sourceBindingId": self.source.id,
                               "message": "核对迁移安全性 <input>"}, ensure_ascii=False)
        messages = [
            {"id": name, "type": "functionCallOutput", "name": name,
             "namespace": "netizen_sessions", "output": envelope}
            for name in ("create_thread", "send_message_to_thread")
        ]
        unrelated = [
            {**messages[0], "id": "other-namespace", "namespace": "another_server"},
            {**messages[0], "id": "other-tool", "name": "read_thread"},
            {**messages[0], "id": "plain-output", "output": "not an envelope"},
            {**messages[0], "id": "missing-source", "output": json.dumps({"message": "private output"})},
            {**messages[0], "id": "wrong-shape", "output": json.dumps({"sourceThreadId": ["source"], "sourceBindingId": self.source.id, "message": "private output"})},
        ]
        self.catalog.items["target"]["turns"] = [{"id": "turn", "status": "completed", "items": messages + unrelated}]
        default = await self.call("read_thread", {"threadId": "target"})
        items = default["turns"][0]["items"]
        for item in items[:2]:
            self.assertEqual(item["codexDelegation"], {"sourceThreadId": "source", "input": "核对迁移安全性 <input>"})
            self.assertEqual(item["type"], "functionCallOutput")
            self.assertNotIn("output", item)
        for item in items[2:]:
            self.assertNotIn("codexDelegation", item)
            self.assertNotIn("output", item)
        expanded = await self.call("read_thread", {"threadId": "target", "includeOutputs": True})
        self.assertEqual(expanded["turns"][0]["items"][0]["output"]["text"], envelope)
        self.assertEqual(expanded["turns"][0]["items"][2]["output"]["text"], envelope)

    async def test_delegation_summary_obeys_output_budget_without_shortening_source_id(self):
        source_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        self.catalog.items["target"]["turns"] = [{"id": "turn", "status": "completed", "items": [{
            "id": "delegation", "type": "functionCallOutput", "name": "create_thread", "namespace": "codex_tui",
            "output": delegated_prompt(source_id, "中" * 10000),
        }]}]
        result = await self.call("read_thread", {"threadId": "target"})
        summary = result["turns"][0]["items"][0]["codexDelegation"]
        self.assertEqual(summary["sourceThreadId"], source_id)
        self.assertTrue(summary["input"].endswith("…"))
        self.assertLessEqual(len(summary["input"]), 2000)
        self.assertLessEqual(result_bytes(result), 8000)

    async def test_native_delegation_history_preserves_source_and_escaped_prompt(self):
        envelope = ("<codex_delegation>\n  <source_thread_id>source</source_thread_id>\n"
                    "  <input>核对 &lt;input&gt; &amp;amp;\n&lt;/input&gt;</input>\n</codex_delegation>")
        messages = [
            {"id": namespace + name, "type": "functionCallOutput", "name": name,
             "namespace": namespace, "output": envelope}
            for namespace in ("codex_tui", "codex_app")
            for name in ("create_thread", "send_message_to_thread")
        ]
        unrelated = [
            {**messages[0], "id": "other-namespace", "namespace": "another_server"},
            {**messages[0], "id": "other-tool", "name": "read_thread"},
            {**messages[0], "id": "plain-output", "output": "not an envelope"},
            {**messages[0], "id": "missing-source", "output": "<codex_delegation>\n  <input>x</input>\n</codex_delegation>"},
            {**messages[0], "id": "empty-source", "output": delegated_prompt("", "private")},
            {**messages[0], "id": "blank-source", "output": delegated_prompt(" \t ", "private")},
            {**messages[0], "id": "missing-suffix", "output": envelope[:-1]},
        ]
        self.catalog.items["target"]["turns"] = [{"id": "turn", "status": "completed", "items": messages + unrelated}]
        history = await self.call("read_thread", {"threadId": "target"})
        items = history["turns"][0]["items"]
        for item in items[:4]:
            self.assertEqual(item["codexDelegation"], {"sourceThreadId": "source", "input": "核对 <input> &amp;\n</input>"})
            self.assertEqual(item["type"], "functionCallOutput")
            self.assertNotIn("output", item)
        for item in items[4:]:
            self.assertNotIn("codexDelegation", item)
            self.assertNotIn("output", item)
        expanded = await self.call("read_thread", {"threadId": "target", "includeOutputs": True})
        self.assertEqual(expanded["turns"][0]["items"][0]["output"]["text"], envelope)

    async def test_output_budget_retains_native_identity_answer_and_cursor(self):
        self.catalog.items["target"]["turns"] = [turn("old", "old answer"), turn("new", "中文" * 20000)]
        value = await self.call("read_thread", {"threadId": "target", "turnLimit": 2})
        self.assertLessEqual(result_bytes(value), 8000)
        self.assertEqual(value["thread"]["id"], "target")
        self.assertIsNone(value["page"]["nextCursor"])
        self.assertEqual([item["id"] for item in value["turns"]], ["new", "old"])
        self.assertEqual(value["turns"][0]["items"][0]["id"], "answer-new")
        self.assertTrue(value["truncated"])


    async def test_history_projection_does_not_include_opaque_command_actions(self):
        self.catalog.items["target"]["turns"] = [{"id": "turn", "status": "completed", "items": [
            {"id": "command", "type": "commandExecution", "command": "pwd", "status": "completed",
             "commandActions": [{"type": "unknown", "command": "x"}] * 1000},
        ]}]
        result = await self.call("read_thread", {"threadId": "target"})
        self.assertNotIn("commandActions", json.dumps(result))
        self.assertLessEqual(result_bytes(result), 8000)

    async def test_budget_preserves_latest_answer_before_trailing_tool(self):
        self.catalog.items["target"]["turns"] = [{"id": "turn", "status": "completed", "items": [
            {"id": "answer", "type": "agentMessage", "text": "A" * 10000, "phase": "commentary"},
            {"id": "command", "type": "commandExecution", "command": "pwd", "status": "completed"},
        ]}]
        result = await self.call("read_thread", {"threadId": "target"})
        self.assertEqual(result["turns"][0]["items"][0]["id"], "answer")
        self.assertGreater(len(result["turns"][0]["items"][0]["text"]), 6000)
        self.assertEqual(result["turns"][0]["items"][0]["phase"], "commentary")
        self.assertEqual(len(result["turns"][0]["items"]), 1)
        self.assertLessEqual(result_bytes(result), 8000)

    async def test_oversized_result_preserves_accepted_mutation_receipt(self):
        result = fit_result({"threadId": "exact-thread", "turnId": "exact-turn", "netizen": {"accepted": True, "bindingId": "exact-binding"},
                             "diagnostics": {str(index): True for index in range(10000)}})
        self.assertLessEqual(result_bytes(result), 8000)
        self.assertEqual(result["threadId"], "exact-thread")
        self.assertEqual(result["turnId"], "exact-turn")
        self.assertTrue(result["netizen"]["accepted"])
        self.assertTrue(result["truncated"])

    async def test_oversized_read_without_answer_retains_active_turn_and_metadata(self):
        sender = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        receiver = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        self.catalog.items["target"]["status"] = {"type": "active", "activeFlags": ["waitingOnApproval"]}
        self.catalog.items["target"]["turns"] = [{"id": "turn", "status": "inProgress", "items": [
            {"id": "call", "type": "collabAgentToolCall", "senderThreadId": sender,
             "receiverThreadIds": [receiver] * 1500, "tool": "spawn", "status": "inProgress"},
        ]}]
        result = await self.call("read_thread", {"threadId": "target"})
        self.assertEqual(result["thread"], {
            "id": "target", "status": {"type": "active", "activeFlags": ["waitingOnApproval"]},
        })
        self.assertEqual(result["turns"], [{
            "id": "turn", "status": "inProgress", "error": None, "items": [], "truncated": True,
        }])
        self.assertEqual(result["netizen"]["bindingId"], self.target.id)
        self.assertEqual(result["netizen"]["chatId"], "chat-b")
        self.assertTrue(result["netizen"]["isCurrent"])
        self.assertLessEqual(result_bytes(result), 8000)


class ReadResultProjectionTests(unittest.TestCase):
    @staticmethod
    def read_result(turns):
        return {
            "schemaVersion": 1,
            "thread": {"id": "thread", "kind": "codex", "title": "Title", "preview": "Question",
                       "status": {"type": "active", "activeFlags": []}, "cwd": "/project",
                       "createdAt": 1, "updatedAt": 2},
            "page": {"order": "newest_first", "limit": len(turns), "hasMore": True,
                     "nextCursor": "opaque:游标"},
            "turns": turns,
            "netizen": {"bindingId": "binding", "chatId": "chat", "topicId": "topic",
                        "topicUrl": "https://example.invalid/topic", "projectAlias": "project",
                        "isCurrent": True, "materialized": True},
        }

    def test_read_at_or_below_budget_keeps_the_entire_projection(self):
        for size in (7999, 8000):
            with self.subTest(size=size):
                value = self.read_result([{
                    **turn("new", ""), "startedAt": 1, "completedAt": 2, "durationMs": 1,
                    "error": None, "itemsTruncated": True,
                }])
                value["turns"][0]["items"].insert(0, {
                    "id": "question", "type": "userMessage", "content": [{"type": "text", "text": "Question"}],
                })
                value["turns"][0]["items"][-1]["text"] = "x" * (size - result_bytes(value))
                original = copy.deepcopy(value)
                self.assertEqual(result_bytes(value), size)
                self.assertEqual(fit_result(value), original)
                self.assertEqual(value, original)

    def test_oversized_read_keeps_each_turns_last_message_and_original_page(self):
        newest = turn("new", "earlier answer", status="inProgress")
        newest.update(startedAt=10, completedAt=None, durationMs=None, error=None)
        newest["items"].extend([
            {"id": "progress", "type": "agentMessage", "text": "Still checking", "phase": "commentary"},
            {"id": "tool", "type": "mcpToolCall", "arguments": {"data": ""}},
        ])
        older = turn("old", "old answer", status="failed")
        older["error"] = {"message": "Failed", "additionalDetails": "Internal detail"}
        value = self.read_result([newest, older])
        newest["items"][-1]["arguments"]["data"] = "x" * (8001 - result_bytes(value))
        original = copy.deepcopy(value)
        self.assertEqual(result_bytes(value), 8001)
        result = fit_result(value)
        self.assertEqual(result, {
            "schemaVersion": 1, "thread": {"id": "thread", "status": value["thread"]["status"]},
            "page": value["page"], "netizen": value["netizen"], "truncated": True,
            "turns": [
                {"id": "new", "status": "inProgress", "error": None,
                 "items": [newest["items"][1]], "truncated": True},
                {"id": "old", "status": "failed", "error": {"message": "Failed"},
                 "items": older["items"], "truncated": True},
            ],
        })
        self.assertEqual(value, original)
        self.assertLessEqual(result_bytes(result), 8000)

    def test_oversized_read_fills_byte_budget_without_damaging_unicode_or_identifiers(self):
        for text in ("a" * 9000, "中" * 4000, '"\\\n😀' * 3000):
            with self.subTest(prefix=repr(text[:4])):
                value = self.read_result([turn("new", text)])
                original = copy.deepcopy(value)
                result = fit_result(value)
                answer = result["turns"][0]["items"][0]
                retained = answer["text"]
                self.assertTrue(text.startswith(retained))
                self.assertGreater(len(retained), 2000)
                self.assertEqual(answer["id"], "answer-new")
                self.assertEqual(answer["phase"], "final_answer")
                self.assertTrue(answer["truncated"])
                self.assertEqual(result["page"], value["page"])
                self.assertEqual(result["netizen"], value["netizen"])
                self.assertLessEqual(result_bytes(result), 8000)
                # The next full Unicode character would exceed the byte budget.
                longer = copy.deepcopy(result)
                longer["turns"][0]["items"][0]["text"] += text[len(retained)]
                self.assertGreater(result_bytes(longer), 8000)
                self.assertEqual(value, original)

    def test_oversized_read_metadata_keeps_the_existing_bounded_error(self):
        value = self.read_result([turn("new", "answer")])
        value["netizen"]["topicUrl"] += "x" * 9000
        original = copy.deepcopy(value)
        result = fit_result(value)
        self.assertEqual(result["error"]["code"], "response_too_large")
        self.assertEqual(result["thread"]["id"], "thread")
        self.assertEqual(result["page"], value["page"])
        self.assertEqual(result["netizen"]["bindingId"], "binding")
        self.assertTrue(result["truncated"])
        self.assertLessEqual(result_bytes(result), 8000)
        self.assertEqual(value, original)


class SessionProjectionTests(unittest.TestCase):
    def test_eight_long_wait_answers_keep_metadata_and_phase_exact(self):
        from netizen_cli.sessions.service import _poll

        polls = []
        for index in range(8):
            poll, _ = _poll({
                "id": f"thread-{index}", "updatedAt": 10,
                "status": {"type": "active", "activeFlags": []},
                "turns": [turn(f"turn-{index}", "长回答" * 9000, status="inProgress")],
            }, None)
            poll["latestAssistantMessage"]["phase"] = "commentary"
            poll["netizen"] = {"bindingId": f"binding-{index}", "chatId": f"chat-{index}",
                               "topicId": f"topic-{index}", "isCurrent": True,
                               "projectAlias": "project-项目", "materialized": True,
                               "topicUrl": f"https://example.invalid/topic/{index}"}
            polls.append(poll)
        value = {"timedOut": True, "wake": None, "polls": polls}
        original = copy.deepcopy(value)
        result = fit_result(value)
        self.assertLessEqual(result_bytes(result), 8000)
        self.assertEqual(len(result["polls"]), 8)
        for before, after in zip(polls, result["polls"], strict=True):
            self.assertEqual(after["netizen"], before["netizen"])
            self.assertEqual(after["cursor"], before["cursor"])
            self.assertEqual(after["thread"], before["thread"])
            self.assertEqual(after["latestAssistantMessage"]["phase"], "commentary")
        self.assertEqual(value, original)

    def test_text_field_names_outside_known_projections_are_not_shortened(self):
        opaque = {"text": "keep exactly", "message": "keep exactly", "summary": "keep exactly"}
        value = {"threads": [{"id": "thread", "title": "title" * 5000,
                              "arguments": opaque, "phase": "future-phase", "newMetadata": "preserve me"}],
                 "nextCursor": "opaque-next"}
        result = fit_result(value)
        self.assertLessEqual(result_bytes(result), 8000)
        self.assertEqual(result["threads"][0]["arguments"], opaque)
        self.assertEqual(result["threads"][0]["newMetadata"], "preserve me")
        self.assertEqual(result["threads"][0]["phase"], "future-phase")
        self.assertEqual(result["nextCursor"], "opaque-next")

    def test_list_retains_existing_entries_cursor_and_text_limits(self):
        value = {"schemaVersion": 4, "threads": [
            {"id": "first", "title": "x" * 9000, "summary": "Summary", "status": "idle"},
            {"id": "second", "title": "Title", "summary": "Summary", "status": "active"},
        ], "nextCursor": "opaque-next"}
        expected = copy.deepcopy(value)
        expected["truncated"] = True
        expected["threads"][0]["title"] = "x" * 1999 + "…"
        original = copy.deepcopy(value)
        result = fit_result(value)
        self.assertEqual(result, expected)
        self.assertEqual(value, original)
        self.assertLessEqual(result_bytes(result), 8000)

    def test_wait_retains_existing_snapshots_and_text_limits(self):
        value = {"timedOut": False, "wake": {"threadId": "target", "reason": "turnCompleted"},
                 "polls": [{
                     "schemaVersion": 1, "thread": {"id": "target", "status": {"type": "idle"}},
                     "cursor": "wait-cursor", "revision": 10, "changed": True,
                     "latestTurn": {"id": "turn", "status": "completed", "error": None, "durationMs": 25},
                     "latestAssistantMessageId": "answer",
                     "latestAssistantMessage": {"id": "answer", "turnId": "turn",
                                                "phase": "final_answer", "text": "中" * 9000},
                     "latestToolMarkerId": "tool",
                     "latestToolMarker": {"id": "tool", "turnId": "turn", "type": "commandExecution",
                                          "name": "commandExecution", "status": "completed"},
                     "netizen": {"bindingId": "binding", "isCurrent": True},
                 }]}
        expected = copy.deepcopy(value)
        expected["truncated"] = True
        expected["polls"][0]["latestAssistantMessage"]["text"] = "中" * 1999 + "…"
        original = copy.deepcopy(value)
        result = fit_result(value)
        self.assertEqual(result, expected)
        self.assertEqual(value, original)
        self.assertLessEqual(result_bytes(result), 8000)

    def test_large_history_page_has_bounded_serialization_work(self):
        items = [{
            "id": f"command-{index}", "type": "commandExecution", "command": "run",
            "status": "completed", "aggregatedOutput": "中" * 20000,
        } for index in range(19)] + [{
            "id": "answer", "type": "agentMessage", "text": "答" * 20000, "phase": "final_answer",
        }]
        value = {
            "thread": {"id": "thread", "status": {"type": "idle"}},
            "page": {"nextCursor": "opaque-next", "hasMore": True},
            "turns": [turn_summary({"id": f"turn-{index}", "status": "completed", "items": items}, True, 20000)
                      for index in range(10)],
        }
        input_bytes = result_bytes(value)
        serialized_bytes = 0

        def measured_size(node):
            nonlocal serialized_bytes
            size = result_bytes(node)
            serialized_bytes += size
            return size

        with patch("netizen_cli.sessions.presentation.result_bytes", side_effect=measured_size):
            result = fit_result(value)
        # Bound actual encoding work rather than wall-clock time: this must not
        # repeatedly encode every remaining large payload after each removal.
        self.assertLess(serialized_bytes, input_bytes * 6)
        self.assertLessEqual(result_bytes(result), 8000)
        self.assertEqual([turn["id"] for turn in result["turns"]], [f"turn-{index}" for index in range(10)])
        self.assertEqual(result["page"], value["page"])
        self.assertTrue(all([item["id"] for item in turn["items"]] == ["answer"] for turn in result["turns"]))


class SessionMcpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runner = SessionMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
        self.calls = []
        async def callback(name, arguments, source):
            self.calls.append((name, arguments, source))
            await asyncio.sleep(0)
            return {"threadId": source}
        self.runner.attach(callback)
        self.runner._admission = True

    async def call(self, name, arguments, meta):
        return await self.runner._call_tool(SimpleNamespace(meta=meta), CallToolRequestParams(name=name, arguments=arguments))

    async def test_session_switch_intersects_supported_tools_and_keeps_original_instructions(self):
        self.assertEqual(hashlib.sha256(INSTRUCTIONS.encode()).hexdigest(),
                         "1db6c4219aa82698ecab72267a904f4803915dc4c3114ac9ee13c1f243003cf8")
        self.assertEqual(SUPPRESS_REPLY_INSTRUCTIONS, INSTRUCTIONS.splitlines(keepends=True)[-1])
        prompts = {"create_thread", "send_message_to_thread", "create_worktree"}
        for backend, enabled, expected in (
            ("codex", True, set(TOOL_ARGUMENTS)),
            ("codex", False, {"suppress_reply"}),
            ("agy", True, {"list_worktrees", "create_worktree"}),
            ("agy", False, set()),
        ):
            with self.subTest(backend=backend, enabled=enabled):
                decode = Mock()
                runner = SessionMcpRunner(BackendPolicy(backend), enabled=enabled, decode_caller=decode)
                names = [tool.name for tool in (await runner._list_tools(None, None)).tools]
                self.assertCountEqual(names, expected)
                runner._url = "http://127.0.0.1:12345/mcp"
                config = tomllib.loads(runner.config_overrides[0])["mcp_servers"][runner.namespace]
                self.assertEqual(config["enabled_tools"], names)
                self.assertEqual(config["tools"], {n: {"approval_mode": "prompt"} for n in expected & prompts})
                if backend == "codex":
                    self.assertEqual(runner._mcp.instructions, INSTRUCTIONS if enabled else SUPPRESS_REPLY_INSTRUCTIONS)
                elif enabled:
                    self.assertIn(", ".join(names), runner._mcp.instructions)
                    self.assertNotIn("create_thread", runner._mcp.instructions)
                else:
                    self.assertEqual(runner._mcp.instructions, "")
                if "create_thread" not in expected:
                    callback = AsyncMock()
                    runner.attach(callback)
                    runner._admission = True
                    result = await runner._call_tool(SimpleNamespace(meta={"threadId": "source"}),
                        CallToolRequestParams(name="create_thread", arguments={"prompt": "test"}))
                    self.assertEqual(result.structured_content["error"]["code"], "backend_unsupported")
                    decode.assert_not_called()
                    callback.assert_not_called()

    async def test_schemas_limits_names_and_utf8_validation(self):
        listed = await self.runner._list_tools(None, None)
        self.assertEqual({tool.name for tool in listed.tools}, set(TOOL_ARGUMENTS))
        for tool in listed.tools:
            Draft202012Validator.check_schema(tool.input_schema)
            self.assertFalse(tool.input_schema["additionalProperties"])
        for data in ({"prompt": "中" * 334}, {"prompt": " "}, {"prompt": "ok", "sourceThreadId": "spoof"}, {"prompt": "ok", "title": "x" * 121}):
            value = await self.call("create_thread", data, {"threadId": "source"})
            self.assertTrue(value.is_error)
        self.assertEqual(self.calls, [])
        self.assertEqual(validate_arguments("create_thread", {"prompt": "ok", "title": "x" * 120},
            CODEX_POLICY)["title"], "x" * 120)
        self.assertEqual(validate_arguments("create_thread", {"prompt": "ok", "title": "  title\n name "},
            CODEX_POLICY)["title"], "title name")
        with self.assertRaises(SessionToolError):
            validate_arguments("send_message_to_thread", {"prompt": "ok", "threadId": "target", "title": "extra"},
                CODEX_POLICY)

    async def test_list_limits_match_published_schema_and_reject_before_dispatch(self):
        listed = {tool.name: tool for tool in (await self.runner._list_tools(None, None)).tools}
        for name in ("list_threads", "list_archived_threads"):
            schema = listed[name].input_schema
            limit = schema["properties"]["limit"]
            self.assertEqual((limit["minimum"], limit["maximum"], limit["default"]), (1, 100, 10))
            for arguments, expected in (({}, 10), ({"limit": 1}, 1), ({"limit": 100}, 100)):
                with self.subTest(name=name, arguments=arguments):
                    Draft202012Validator(schema).validate(arguments)
                    result = await self.call(name, arguments, {"threadId": "source"})
                    self.assertFalse(result.is_error)
                    self.assertEqual(self.calls[-1], (name, {"limit": expected}, "source"))
            accepted_calls = list(self.calls)
            for value, detail in ((0, "at least 1"), (101, "at most 100"), (True, "integer"),
                                  (1.5, "integer"), ("100", "integer"), (None, "integer")):
                with self.subTest(name=name, value=value):
                    result = await self.call(name, {"limit": value}, {"threadId": "source"})
                    self.assertTrue(result.is_error)
                    data = result.structured_content
                    self.assertEqual(data["error"]["code"], "invalid_arguments")
                    self.assertEqual(data["fields"], ["limit"])
                    self.assertIn("limit:", data["error"]["message"])
                    self.assertIn(detail, data["error"]["message"])
                    self.assertNotIn("prompt", data["error"]["message"])
            self.assertEqual(self.calls, accepted_calls)

    async def test_argument_errors_explain_constraints_without_echoing_inputs(self):
        private = "PRIVATE_INPUT_MARKER"
        cases = (
            ("list_threads", {"cursor": private * 200}, ["cursor"], ("cursor:", "2048", "characters")),
            ("list_archived_threads", {"searchTerm": private * 20}, ["searchTerm"], ("searchTerm:", "200", "characters")),
            ("read_thread", {"threadId": private, "turnLimit": 11, "includeOutputs": private},
             ["includeOutputs", "turnLimit"], ("turnLimit:", "10", "includeOutputs:", "boolean")),
            ("wait_threads", {"targets": [{"threadId": private}], "timeoutMs": -1}, ["timeoutMs"], ("timeoutMs:", "at least 0")),
            ("wait_threads", {"targets": [{}]}, ["targets"], ("targets[0].threadId:", "required")),
            ("wait_threads", {"targets": [private]}, ["targets"], ("targets[0]:", "object")),
            ("wait_threads", {"targets": []}, ["targets"], ("targets:", "at least 1", "items")),
            ("wait_threads", {"targets": [{"threadId": private}] * 9}, ["targets"], ("targets:", "at most 8", "items")),
            ("create_worktree", {"allowAsync": False}, ["allowAsync"], ("allowAsync:", "true")),
            ("list_worktrees", {"limit": 51}, ["limit"], ("limit:", "at most 50")),
        )
        for name, arguments, fields, details in cases:
            with self.subTest(name=name, fields=fields):
                result = await self.call(name, arguments, {"threadId": "source"})
                self.assertTrue(result.is_error)
                data = result.structured_content
                self.assertEqual(data["error"]["code"], "invalid_arguments")
                self.assertEqual(data["fields"], fields)
                for detail in details:
                    self.assertIn(detail, data["error"]["message"])
                self.assertNotIn(private, json.dumps(data))
                self.assertNotIn("prompt", data["error"]["message"])
        self.assertEqual(self.calls, [])

    async def test_prompt_validation_feedback_uses_byte_limit_and_never_echoes_prompt(self):
        for name in ("create_thread", "send_message_to_thread"):
            target = {"threadId": "target"} if name == "send_message_to_thread" else {}
            for prompt in ("", " \n ", "中" * 334, "PRIVATE_PROMPT" * 100):
                with self.subTest(name=name, size=len(prompt)):
                    result = await self.call(name, {**target, "prompt": prompt}, {"threadId": "source"})
                    self.assertTrue(result.is_error)
                    data = result.structured_content
                    self.assertEqual(data["fields"], ["prompt"])
                    self.assertIn("prompt:", data["error"]["message"])
                    self.assertIn("1,000 UTF-8 bytes", data["error"]["message"])
                    self.assertIn("non-whitespace", data["error"]["message"])
                    self.assertNotIn("PRIVATE_PROMPT", json.dumps(data))
                    self.assertNotIn("中", json.dumps(data, ensure_ascii=False))
            self.assertEqual(validate_arguments(name, {**target, "prompt": "中" * 333}, CODEX_POLICY)["prompt"], "中" * 333)
        self.assertEqual(self.calls, [])

    async def test_argument_errors_hide_unknown_field_names_and_malformed_objects(self):
        private = "PRIVATE_UNKNOWN_FIELD"
        for name, arguments in (
            ("list_threads", {private: "PRIVATE_VALUE"}),
            ("wait_threads", {"targets": [{"threadId": "target", private: "PRIVATE_VALUE"}]}),
        ):
            with self.subTest(name=name):
                result = await self.call(name, arguments, {"threadId": "source"})
                self.assertTrue(result.is_error)
                data = result.structured_content
                self.assertIn("Unexpected argument", data["error"]["message"])
                self.assertNotIn("PRIVATE", json.dumps(data))
        for arguments in ("PRIVATE_VALUE", ["PRIVATE_VALUE"], 42):
            with self.assertRaises(SessionToolError) as caught:
                validate_arguments("list_threads", arguments, CODEX_POLICY)
            data = caught.exception.result()
            self.assertEqual(data["error"]["code"], "invalid_arguments")
            self.assertEqual(data["fields"], [])
            self.assertIn("object", data["error"]["message"])
            self.assertNotIn("PRIVATE", json.dumps(data))
        self.assertEqual(self.calls, [])

    async def test_trusted_metadata_is_per_call_and_required(self):
        for meta in (None, {}, {"x-codex-turn-metadata": '{"thread_id":"spoof"}'}, {"threadId": "a", "x-codex-turn-metadata": '{"thread_id":"b"}'}):
            self.assertTrue((await self.call("list_threads", {}, meta)).is_error)
        values = await asyncio.gather(*(self.call("list_threads", {}, {"threadId": identifier}) for identifier in ("a", "b")))
        self.assertEqual({value.structured_content["threadId"] for value in values}, {"a", "b"})
        self.assertEqual(self.runner._calls, set())

    async def test_suppression_forwards_native_physical_turn_per_call(self):
        async def suppress(name, arguments, source, *, source_turn_id):
            self.calls.append((name, arguments, source, source_turn_id))
            await asyncio.sleep(0)
            return {"suppressed": True, "scope": "current_physical_turn"}
        self.runner._callback = suppress
        values = await asyncio.gather(*(self.call("suppress_reply", {}, {
            "threadId": source,
            "x-codex-turn-metadata": encode({"thread_id": source, "turn_id": turn_id}),
        }) for source, turn_id, encode in (("a", "turn-a", json.dumps), ("b", "turn-b", lambda value: value))))
        self.assertTrue(all(not value.is_error and value.structured_content["suppressed"] for value in values))
        self.assertEqual(set((source, turn_id) for _, _, source, turn_id in self.calls), {("a", "turn-a"), ("b", "turn-b")})
        self.assertTrue(all(name == "suppress_reply" and arguments == {} for name, arguments, _, _ in self.calls))
        self.assertEqual(self.runner._calls, set())

    async def test_suppression_requires_valid_native_thread_and_turn_metadata(self):
        invalid = [
            None, {}, [],
            {"threadId": "source"},
            {"threadId": "source", "turnId": "untrusted-alternative"},
            {"x-codex-turn-metadata": {"thread_id": "source", "turn_id": "turn"}},
            {"threadId": "source", "x-codex-turn-metadata": {"thread_id": "other", "turn_id": "turn"}},
        ]
        invalid.extend({"threadId": "source", "x-codex-turn-metadata": value}
                       for value in ("{", "[]", [], 1, True, {"turn_id": None}, {"turn_id": 1}, {"turn_id": " "}))
        invalid.extend({"threadId": "source", "x-codex-turn-metadata": {"turn_id": "turn", "subagent_kind": kind}}
                       for kind in ("", " ", False, 1, [], {}))
        for meta in invalid:
            with self.subTest(meta=meta):
                result = await self.call("suppress_reply", {}, meta)
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content["error"]["code"], "invalid_call_context")
        self.assertEqual(self.calls, [])

    async def test_subagent_suppression_is_rejected_before_callback(self):
        for encode in (json.dumps, lambda value: value):
            for kind in ("thread_spawn", "review", "compact", "other"):
                with self.subTest(kind=kind, encode=encode):
                    result = await self.call("suppress_reply", {}, {
                        "threadId": "child",
                        "x-codex-turn-metadata": encode({
                            "thread_id": "child", "turn_id": "child-turn", "subagent_kind": kind,
                        }),
                    })
                    self.assertTrue(result.is_error)
                    self.assertEqual(result.structured_content["error"]["code"], "invalid_call_context")
                    self.assertIn("Subagents must not call", result.structured_content["error"]["message"])
        self.assertEqual(self.calls, [])
        # The restriction belongs only to suppress_reply, not all session tools.
        result = await self.call("list_threads", {}, {
            "threadId": "child", "x-codex-turn-metadata": {"subagent_kind": "thread_spawn"},
        })
        self.assertFalse(result.is_error)
        self.assertEqual(self.calls, [("list_threads", {"limit": 10}, "child")])

    async def test_suppression_has_no_arguments_and_mutates_only_presentation(self):
        listed = {tool.name: tool for tool in (await self.runner._list_tools(None, None)).tools}
        self.assertEqual(listed["suppress_reply"].input_schema["properties"], {})
        self.assertFalse(listed["suppress_reply"].annotations.read_only_hint)
        self.assertEqual(validate_arguments("suppress_reply", {}, CODEX_POLICY), {})
        for field in ("threadId", "turnId", "source_thread_id", "source_turn_id", "reason"):
            with self.subTest(field=field), self.assertRaises(SessionToolError):
                validate_arguments("suppress_reply", {field: "other"}, CODEX_POLICY)
        self.runner._url = "http://127.0.0.1:12345/mcp"
        config = tomllib.loads(self.runner.config_overrides[0])["mcp_servers"][self.runner.namespace]
        self.assertEqual(config["default_tools_approval_mode"], "approve")
        self.assertNotIn("suppress_reply", config["tools"])

    async def test_suppression_callback_exception_never_claims_success(self):
        async def fail(*args, **kwargs):
            raise OSError("sensitive output")
        self.runner._callback = fail
        with self.assertLogs("netizen_cli.sessions.mcp", level="WARNING"):
            result = await self.call("suppress_reply", {}, {
                "threadId": "source", "x-codex-turn-metadata": {"turn_id": "turn"},
            })
        self.assertTrue(result.is_error)
        self.assertEqual(result.structured_content["error"]["code"], "outcome_unknown")
        self.assertNotIn("suppressed", result.structured_content)
        self.assertNotIn("sensitive", json.dumps(result.structured_content))
        self.assertEqual(self.runner._calls, set())

    async def test_config_preserves_native_approval_and_wait_timeout(self):
        self.runner._url = "http://127.0.0.1:12345/mcp"
        override, = self.runner.config_overrides
        config = tomllib.loads(override)["mcp_servers"][self.runner.namespace]
        self.assertEqual(config["default_tools_approval_mode"], "approve")
        self.assertEqual(config["tools"]["send_message_to_thread"]["approval_mode"], "prompt")
        self.assertEqual(config["tools"]["create_thread"]["approval_mode"], "prompt")
        self.assertEqual(config["tools"]["create_worktree"]["approval_mode"], "prompt")
        self.assertGreater(config["tool_timeout_sec"], 120)
        self.assertEqual(set(config["enabled_tools"]), set(TOOL_ARGUMENTS))
        self.assertNotIn("list_worktree_branches", config["enabled_tools"])

    async def test_removed_branch_tool_is_not_advertised_and_calls_fail_explicitly(self):
        listed = await self.runner._list_tools(None, None)
        self.assertNotIn("list_worktree_branches", {tool.name for tool in listed.tools})
        result = await self.call("list_worktree_branches", {}, {"threadId": "source"})
        self.assertTrue(result.is_error)
        self.assertEqual(result.structured_content["error"]["code"], "unknown_tool")
        self.assertEqual(self.calls, [])

    async def test_worktree_schemas_cannot_override_caller_path_project_or_delete(self):
        self.assertEqual(set(TOOL_ARGUMENTS["create_thread"].model_fields), {"prompt", "title", "model"})
        self.assertNotIn("delete_worktree", TOOL_ARGUMENTS)
        for tool, data in (("create_thread", {"prompt": "p", "cwd": "/other"}),
                           ("create_worktree", {"cwd": "/other"}),
                           ("create_worktree", {"projectAlias": "other"}),
                           ("create_worktree", {"branch": "new"}),
                           ("create_worktree", {"allowAsync": False}),
                           ("create_worktree", {"allowAsync": 1}),
                           ("list_worktrees", {"sourceThreadId": "other"})):
            with self.subTest(tool=tool, data=data), self.assertRaises(SessionToolError):
                validate_arguments(tool, data, CODEX_POLICY)
        self.assertEqual(validate_arguments("create_worktree", {}, CODEX_POLICY), {"allowAsync": True})
        listed = {tool.name: tool for tool in (await self.runner._list_tools(None, None)).tools}
        self.assertFalse(listed["create_worktree"].annotations.read_only_hint)
        self.assertTrue(listed["list_worktrees"].annotations.read_only_hint)

    async def test_error_remains_a_tool_failure(self):
        async def fail(*args):
            return {"error": {"code": "target_not_current", "message": "Background"}, "threadId": "exact-target", "netizen": {"accepted": False}}
        self.runner._callback = fail
        result = await self.call("send_message_to_thread", {"threadId": "exact-target", "prompt": "continue"}, {"threadId": "source"})
        self.assertTrue(result.is_error)
        self.assertEqual(json.loads(result.content[0].text), result.structured_content)
        self.assertEqual(result.structured_content["threadId"], "exact-target")
