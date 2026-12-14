#!/usr/bin/env python3
"""Check work-item and session tool switches in an isolated App Server with a loopback model.

Check all work-item calls before restart, off/on restarts and the suppression-only
session namespace. ServiceCore startup tests cover omitted workItems in instance YAML.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import subprocess
import sys
import tempfile
import threading
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import yaml
from openai_codex import AsyncCodex, CodexConfig

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import probe_scheduled_outcome_mount as mount
from scripts.probe_sdk_partial_answers import isolated_config
from netizen_cli.admin.port_config import ConfigFileEditor, ConfigFileSnapshot
from netizen_cli.backends import BackendPolicy
from netizen_cli.bindings import BindingStore
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.mcp_transport import native_subagent_kind, native_thread_id, native_turn_id
from netizen_cli.schedules.mcp import ScheduleMcpRunner
from netizen_cli.sessions.policy import SessionAccessPolicy, SessionPolicyService
from netizen_cli.sessions.schema import TOOL_ARGUMENTS
from netizen_cli.work_items.mcp import WorkItemMcpRunner
from netizen_cli.sessions.mcp import SessionMcpRunner
from netizen_cli.work_items.service import WorkItemService
from netizen_cli.work_items.settings import WorkItemConfigService, WorkItemSettings
from netizen_cli.runtime.codex.mcp import codex_caller

CODEX_POLICY = BackendPolicy("codex")

# This expectation is independent of the product's tool registry.
ITEM_TOOLS = {"create_item", "update_item", "view_item", "list_items", "list_labels", "link_session", "relate_items"}
CASES = ("mount", "links", "labels", "fork", "subagent", "switch", "restart", "session-off")
APP = "cli_probe"


def require(name, condition):
    if not condition:
        raise AssertionError(name)


class ItemRouter(mount.Router):
    def __init__(self):
        super().__init__()
        self.requests = {}
        self.outputs = {}

    def __call__(self, body, idx):
        schema = body.get("text", {}).get("format", {}).get("schema", {})
        if schema.get("properties", {}).get("outcome", {}).get("enum") == ["allow", "deny"]:
            self.log.append({"idx": idx, "label": None, "reply": "review-denied"})
            return mount._final(json.dumps({"outcome": "deny", "risk_level": "high",
                "user_authorization": "low", "rationale": "The probe declines the control write."}), idx)
        response = super().__call__(body, idx)
        self.log[-1]["catalog"] = mount.advertised_tools(body["tools"])
        last = body["input"][-1]
        if last["type"] == "function_call_output":
            self.outputs[last["call_id"]] = last["output"]
        return response

    def tool_call(self, entry, tools):
        label, idx = entry["label"], entry["idx"]
        name, arguments = self.requests[label]
        if label == "session-off":
            namespace, = [ns for ns, tool in tools if ns.startswith("mcp__netizen_sessions_") and tool == "suppress_reply"]
            entry["reply"] = "unlisted-session-call"
            entry["call_id"] = f"session-off-{idx}"
            return mount._call(idx, entry["call_id"], namespace, name, arguments)
        namespaces = [ns for ns, tool in tools if ns.startswith("mcp__netizen_items_") and tool == name]
        if not namespaces and label == "off-restart":
            entry["reply"] = "no-item-tool"
            return mount._final("NO ITEM TOOL", idx)
        namespace, = namespaces
        entry["reply"] = "item_call"
        entry["call_id"] = f"item-{label}-{idx}"
        return mount._call(idx, entry["call_id"], namespace, name, arguments)

    def verify_delivery(self, label, expected):
        call_id, = [e["call_id"] for e in mount.entries_for(self, label) if e["reply"] == "item_call"]
        # The model receives the MCP text content beneath a native timing header.
        output = self.outputs[call_id]
        payload, = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
        require(f"{label} result reached the model", payload == expected)


def verify_catalog(entries, namespace, session, schedule, check=require, *, item_fact=None, sessions_enabled=True,
                   session_fact=None):
    require("mock provider observed a catalog", entries)
    expected = {(namespace, name) for name in ITEM_TOOLS} if namespace else set()
    for entry in entries:
        tools = entry["catalog"]
        actual = {(ns, name) for ns, name in tools if name in ITEM_TOOLS or ns.startswith("mcp__netizen_items")}
        check(item_fact or ("seven tools only in the current netizen_items namespace" if namespace else "item tools gone"),
                actual == expected and (not namespace or namespace.startswith("mcp__netizen_items_")))
        if sessions_enabled:
            check(session_fact or "all session tools stay", {(session, name) for name in TOOL_ARGUMENTS} <= tools)
        else:
            sessions = {(ns, name) for ns, name in tools if ns.startswith("mcp__netizen_sessions_")}
            check("session switch off exposes only suppress_reply", sessions == {(session, "suppress_reply")})
        check("schedule tool stays", (schedule, "cron_manage") in tools)
        check("user tool with the same name stays", ("mcp__user_existing", "cron_manage") in tools)


@dataclass
class Call:
    name: str
    thread: str
    turn: str
    subagent: str | None
    result: dict


def exact_call(calls, name, thread, turn):
    require("exactly one fresh MCP call", len(calls) == 1)
    call, = calls
    require("authenticated caller and physical Turn", (call.name, call.thread, call.turn, call.subagent)
            == (name, thread, turn, None))
    return call.result


def rows(store, table):
    return [tuple(r) for r in store._connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def item_data(store):
    return {table: rows(store, table) for table in (
        "work_items", "work_item_sessions", "work_item_labels", "work_item_relations", "sqlite_sequence")}


def bind(store, thread, chat):
    binding = store.create_channel_binding(scope=FeishuScope(APP, chat, ScopeKind.GROUP),
                                          project_alias="project", creator_id="user")
    store.assign_native_thread_id(binding.id, thread)
    return binding.id


async def observed_turn(thread, label, action="call"):
    reviews = []
    async with asyncio.timeout(90):
        handle = await thread.turn(f"PROBE[{label}:{action}]")
        async for event in handle.stream():
            if event.method.startswith("item/autoApprovalReview/"):
                payload = event.payload.model_dump(mode="json", by_alias=True)
                require("review belongs to the observed Turn", (payload["threadId"], payload["turnId"])
                        == (thread.id, handle.id))
                reviews.append((event.method, payload))
            if event.method == "turn/completed":
                terminal = event.payload.turn
                require("completed exact Turn", terminal.id == handle.id and terminal.status.value == "completed")
                return handle.id, reviews
    raise AssertionError(f"no terminal for {label}")


class ObservedRunner(WorkItemMcpRunner):
    def __init__(self, session_tools):
        super().__init__(CODEX_POLICY, decode_caller=codex_caller, session_tools=session_tools)
        self.calls = []

    async def _call_tool(self, ctx, params):
        result = await super()._call_tool(ctx, params)
        self.calls.append(Call(params.name, native_thread_id(ctx.meta), native_turn_id(ctx.meta),
                               native_subagent_kind(ctx.meta), result.structured_content))
        return result


@asynccontextmanager
async def boot(root, cwd, env, session, schedule):
    with closing(BindingStore(root / "channel.sqlite3")) as store:
        store.bootstrap_project(alias="project", cwd=str(cwd))
        file = ConfigFileSnapshot.read(root / "instance.yaml")
        config = yaml.safe_load(file.content)
        editor = ConfigFileEditor(file)
        saved = WorkItemSettings.from_mapping(config["workItems"])
        settings = WorkItemConfigService(saved, editor=editor, tools_loaded=saved.enabled)
        access = SessionPolicyService(SessionAccessPolicy.from_mapping(config.get("sessionTools", {})), config_editor=editor)
        runner = ObservedRunner(session.endpoint.tool_names) if saved.enabled else None
        async with AsyncExitStack() as stack:
            overrides = (*session.config_overrides, *schedule.config_overrides)
            tokens = {**session.app_server_env, **schedule.app_server_env}
            if runner:
                stack.push_async_callback(runner.close)
                await runner.bind()
                service = WorkItemService(store, APP, settings, access, CODEX_POLICY,
                                          SimpleNamespace(side_snapshot_for_thread=lambda _thread: None))
                runner.attach(service.call)
                runner.open_admission()
                overrides += runner.config_overrides
                tokens.update(runner.app_server_env)
            async with AsyncCodex(CodexConfig(cwd=str(cwd), env={**env, **tokens},
                                              config_overrides=overrides)) as codex:
                yield codex, runner, settings, store, access


async def probe(case):
    from codex_cli_bin import bundled_codex_path

    selected = set(CASES) if case == "all" else {case}
    facts = {}

    def check(name, condition):
        require(name, condition)
        facts[name] = {"name": name, "passed": True}

    router = ItemRouter()

    async def call(thread, runner, label, tool, arguments):
        router.requests[label] = (tool, arguments)
        before = len(runner.calls)
        turn, reviews = await observed_turn(thread, label)
        require(f"{label} received no approval review", not reviews)
        result = exact_call(runner.calls[before:], tool, thread.id, turn)
        if "error" not in result:
            router.verify_delivery(label, result)
        return result

    with tempfile.TemporaryDirectory(prefix="netizen-items-") as tmp:
        root = Path(tmp)
        async with AsyncExitStack() as stack:
            server = mount.RoutingServer(router)
            stack.callback(server.server_close)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            stack.callback(worker.join, 3)
            stack.callback(server.shutdown)
            cwd, env = isolated_config(root, server)
            # Only loopback requests may connect, including any auxiliary native model.
            for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                env[key] = "http://127.0.0.1:1"
            session = SessionMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
            schedule = ScheduleMcpRunner(CODEX_POLICY, decode_caller=codex_caller)
            for runner in (session, schedule):
                stack.push_async_callback(runner.close)
                await runner.bind()
            ses_ns, sched_ns = "mcp__" + session.namespace, "mcp__" + schedule.namespace
            cfg = Path(env["CODEX_HOME"]) / "config.toml"
            user_entry = schedule.config_overrides[0].split("=", 1)[1]
            # user_existing keeps its original listener across schedule runner changes.
            env.update(schedule.app_server_env)
            cfg.write_text(f"mcp_servers.user_existing={user_entry}\n" + cfg.read_text())
            original = cfg.read_bytes()
            yml = root / "instance.yaml"
            other_yaml = b"channel:\n  securityMode: audit\nprojects:\n  project: /probe\n"
            enabled_yaml = other_yaml + b"workItems:\n  enabled: true\n"
            disabled_yaml = other_yaml + b"workItems:\n  enabled: false\n"
            yml.write_bytes(enabled_yaml)

            def start(session_runner=session, schedule_runner=schedule):
                return boot(root, cwd, env, session_runner, schedule_runner)

            create = {"requestId": "r1", "title": "Probe item", "labels": ["Probe"]}
            async with start() as (codex, first, settings, store, _):
                a = await codex.thread_start(cwd=str(cwd))
                ba = bind(store, a.id, "chat-a")
                ns = "mcp__" + first.namespace
                # Request a catalog even if the product forgot to advertise a tool.
                await observed_turn(a, "catalog", "final")
                verify_catalog(mount.entries_for(router, "catalog"), ns, ses_ns, sched_ns, check)
                router.requests["create"] = ("create_item", create)
                turn, reviews = await observed_turn(a, "create")
                check("create under default auto_review starts no review", not reviews)
                result = exact_call(first.calls, "create_item", a.id, turn)
                router.verify_delivery("create", result)
                check("create succeeds as the calling Thread", result.get("currentSessionLinked") is True
                      and result["item"]["itemId"] == "T-1")
                check("SQLite links the item to the calling Binding",
                      [r[:2] for r in rows(store, "work_item_sessions")] == [(1, ba)])

                if "mount" in selected:
                    # Same endpoint and real tool. This Thread prompts for create_item.
                    control_thread = await codex.thread_start(cwd=str(cwd), config={
                        f"mcp_servers.{first.namespace}.tools.create_item.approval_mode": "prompt"})
                    bind(store, control_thread.id, "control")
                    before_calls = len(first.calls)
                    snapshot = item_data(store)
                    router.requests["control"] = ("create_item", {**create, "requestId": "control"})
                    _, reviews = await observed_turn(control_thread, "control")
                    phases = [(method.rsplit("/", 1)[-1], event["review"]["status"]) for method, event in reviews]
                    check("prompt control observes a review for create_item", len(reviews) == 2 and
                          all(e["action"]["type"] == "mcpToolCall" and e["action"]["toolName"] == "create_item"
                              and e["action"]["server"] == first.namespace for _, e in reviews)
                          and phases[0] == ("started", "inProgress") and phases[1][0] == "completed"
                          and reviews[0][1]["reviewId"] == reviews[1][1]["reviewId"])
                    check("mock reviewer explicitly declined control write",
                          any(e["reply"] == "review-denied" for e in router.log))
                    check("unapproved control call wrote nothing", phases[1][1] == "denied"
                          and len(first.calls) == before_calls and item_data(store) == snapshot)

                if "links" in selected or "restart" in selected:
                    b = await codex.thread_start(cwd=str(cwd))
                    bb = bind(store, b.id, "chat-b")
                    linked = await call(a, first, "link-b", "link_session",
                                        {"itemId": "T-1", "action": "link", "threadId": b.id})
                    check("A links B", linked.get("targetSessionLinked") is True and
                          {r[:2] for r in rows(store, "work_item_sessions")} == {(1, ba), (1, bb)})
                    found = await call(b, first, "b-find", "list_items", {"currentSession": True})
                    check("B finds the item using currentSession", [i["itemId"] for i in found["items"]] == ["T-1"])
                    view = await call(b, first, "b-view", "view_item", {"itemId": "T-1"})
                    check("B sees A's native Thread ID", a.id in [s["id"] for s in view["sessions"]])

                if "labels" in selected:
                    labels = await call(a, first, "labels", "list_labels", {})
                    check("list_labels returns the label set on create",
                          labels["labels"] == [{"label": "Probe", "itemCount": 1}])
                    check("linked todo item has its state-specific nextStep", result["item"]["status"] == "todo"
                          and "set in_progress first" in result["nextStep"] and "set needs_user" in result["nextStep"])

                if "fork" in selected:
                    fork = await codex.thread_fork(a.id, ephemeral=False, include_turns=False)
                    check("persistent fork has its own identity", fork.id and fork.id != a.id)
                    snapshot = item_data(store)
                    # Give the unregistered fork a valid target. Substituting the
                    # argument for authenticated caller metadata would unlink A.
                    unbound = await call(fork, first, "unbound", "link_session",
                                         {"itemId": "T-1", "action": "unlink", "threadId": a.id})
                    check("unregistered Thread rejected despite registered target argument",
                          unbound.get("error", {}).get("code") == "invalid_call_context" and item_data(store) == snapshot)
                    bind(store, fork.id, "fork")
                    found = await call(fork, first, "fork", "list_items", {"currentSession": True})
                    check("registered fork inherits no links", found["total"] == 0 and found["items"] == [])

                if "subagent" in selected:
                    for label in ("delegated-fresh", "delegated-full"):
                        parent = await codex.thread_start(cwd=str(cwd))
                        bind(store, parent.id, label)
                        before = len(first.calls)
                        snapshot = item_data(store)
                        router.requests[label + "-child"] = ("create_item", {**create, "requestId": label})
                        result = await mount.run_turn(parent, f"PROBE[{label}:spawn]", timeout=90)
                        async with asyncio.timeout(20):
                            while not any(e.get("reply") == "final" for e in mount.entries_for(router, label + "-child")):
                                await asyncio.sleep(0.05)
                        child, = first.calls[before:]
                        check(f"{label} native subagent rejected", child.name == "create_item" and child.thread
                              and child.thread != parent.id and child.turn and child.turn != result["turn_id"]
                              and child.subagent == "thread_spawn" and child.result["error"]["code"] == "invalid_call_context"
                              and "Subagents" in child.result["error"]["message"])
                        check(f"{label} wrote nothing", item_data(store) == snapshot)

                if "switch" in selected or "restart" in selected:
                    settings.update(WorkItemSettings(False), expected_revision=settings.revision)
                    view = settings.view()
                    check("saved off while active and loaded", not view["enabled"] and view["active"] and view["toolsLoaded"])
                    calls = {
                        "create_item": {**create, "requestId": "off"},
                        "update_item": {"itemId": "T-2", "expectedRevision": 1, "title": "After save"},
                        "relate_items": {"itemId": "T-2", "type": "related_to", "targetItemId": "T-1", "action": "set"},
                        "view_item": {"itemId": "T-2"},
                        "list_items": {},
                        "list_labels": {},
                        "link_session": {"itemId": "T-2", "action": "unlink"},
                    }
                    require("cover all item tools", calls.keys() == ITEM_TOOLS)
                    for name, args in calls.items():
                        label = "off-live-" + name.replace("_", "-")
                        result = await call(a, first, label, name, args)
                        check(f"{name} still callable until restart", "error" not in result)
                        verify_catalog(mount.entries_for(router, label), ns, ses_ns, sched_ns, check,
                                       item_fact="all item tools remain mounted until restart")
                    snapshot = item_data(store)
                    check("switch off preserves unrelated YAML bytes", yml.read_bytes() == disabled_yaml)

            if "restart" in selected:
                async with start() as (codex, _, settings, store, _):
                    a = await codex.thread_resume(a.id, include_turns=False)
                    router.requests["off-restart"] = ("create_item", {**create, "requestId": "off-restart"})
                    await observed_turn(a, "off-restart")
                    check("resumed Thread cannot call create after off restart",
                          [e["reply"] for e in mount.entries_for(router, "off-restart")] == ["no-item-tool"])
                    verify_catalog(mount.entries_for(router, "off-restart"), None, ses_ns, sched_ns, check)
                    check("saved switch off and data intact after restart", not settings.current.enabled
                          and item_data(store) == snapshot)
                    settings.update(WorkItemSettings(True), expected_revision=settings.revision)
                    check("switch on preserves unrelated YAML bytes", yml.read_bytes() == enabled_yaml)
                async with start() as (codex, second, settings, store, _):
                    a = await codex.thread_resume(a.id, include_turns=False)
                    found = await call(a, second, "on-restart", "list_items", {"currentSession": True})
                    new_ns = "mcp__" + second.namespace
                    verify_catalog(mount.entries_for(router, "on-restart"), new_ns, ses_ns, sched_ns)
                    check("tools return under a new namespace", settings.current.enabled and new_ns != ns)
                    check("all work-item data intact after re-enabling", item_data(store) == snapshot)
                    check("both session links intact after re-enabling", {r[:2] for r in rows(store, "work_item_sessions")} == {(1, ba), (1, bb)}
                          and [i["itemId"] for i in found["items"]] == ["T-1"])

            expected_yaml = disabled_yaml if case == "switch" else enabled_yaml
            if "session-off" in selected:
                async with start() as (codex, items, _, _, access):
                    thread = await codex.thread_start(cwd=str(cwd))
                    original_id = thread.id
                    item_ns = "mcp__" + items.namespace
                    await observed_turn(thread, "session-on", "final")
                    verify_catalog(mount.entries_for(router, "session-on"), item_ns, ses_ns, sched_ns, check)
                    access.update(replace(access.current, enabled=False), expected_revision=access.revision)
                    check("session switch saved off while active", access.active and not access.current.enabled)
                    await observed_turn(thread, "session-saved", "final")
                    verify_catalog(mount.entries_for(router, "session-saved"), item_ns, ses_ns, sched_ns, check,
                                   session_fact="all session tools remain mounted until restart")
                saved = SessionAccessPolicy.from_mapping(yaml.safe_load(yml.read_bytes())["sessionTools"])
                expected_yaml += yaml.safe_dump({"sessionTools": access.current.to_dict()}, sort_keys=False).encode()
                limited = SessionMcpRunner(CODEX_POLICY, decode_caller=codex_caller, enabled=saved.enabled)
                stack.push_async_callback(limited.close)
                await limited.bind()
                restarted_schedule = ScheduleMcpRunner(CODEX_POLICY, decode_caller=codex_caller, session_tools=limited.endpoint.tool_names)
                stack.push_async_callback(restarted_schedule.close)
                await restarted_schedule.bind()
                dispatched = []

                async def record(*args, **kwargs):
                    dispatched.append(args)
                    return {}

                limited.attach(record)
                limited.open_admission()
                async with start(limited, restarted_schedule) as (codex, items, _, _, access):
                    thread = await codex.thread_resume(original_id, include_turns=False)
                    check("same Thread resumed after session switch off", thread.id == original_id and not access.active)
                    router.requests["session-off"] = ("create_thread", {"prompt": "unlisted tool"})
                    await observed_turn(thread, "session-off")
                    entries = mount.entries_for(router, "session-off")
                    verify_catalog(entries, "mcp__" + items.namespace, "mcp__" + limited.namespace,
                                   "mcp__" + restarted_schedule.namespace, check, sessions_enabled=False)
                    output = router.outputs[entries[0]["call_id"]]
                    check("resumed Thread cannot call create_thread", not dispatched and "create_thread" in output
                          and "unsupported call" in output)

            check("user MCP config unchanged byte for byte", cfg.read_bytes() == original)
            check("other instance YAML unchanged byte for byte", yml.read_bytes() == expected_yaml)
        check("mock provider served requests without errors", bool(router.log) and not server.errors)
        version = subprocess.check_output([str(bundled_codex_path()), "--version"], env=env, text=True).strip()

    return {"openai_codex": importlib.metadata.version("openai-codex"), "bundled_app_server": version,
            "cases": list(facts.values()), "requests": len(router.log)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=("all", *CASES), default="all")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    evidence = json.dumps(asyncio.run(probe(args.case)), indent=2) + "\n"
    if args.output:
        args.output.write_text(evidence, encoding="utf-8")
    print(evidence, end="")


if __name__ == "__main__":
    main()
