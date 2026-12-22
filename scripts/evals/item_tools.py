"""Real work-item MCP, simulated session and scheduling calls, and a competing tracker."""

from __future__ import annotations

import json
import uuid

from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from netizen_cli.mcp_transport import EmbeddedMcpRunner
from netizen_cli.runtime.codex.mcp import codex_caller, native_thread_id
from netizen_cli.schedules.mcp import ScheduleMcpRunner
from netizen_cli.sessions.mcp import SessionMcpRunner
from netizen_cli.work_items.errors import WorkItemError
from netizen_cli.work_items.mcp import WorkItemMcpRunner
from netizen_cli.work_items.schema import parse

from .items import POLICY, Run


class Acme(EmbeddedMcpRunner):
    """Another tracker whose tool names match Netizen's."""

    SPECS = {
        "list_items": ("List Acme Tracker items.", {}, []),
        "view_item": ("View an Acme Tracker item.", {"itemId": {"type": "string"}}, ["itemId"]),
        "create_item": (
            "Create an Acme Tracker item.",
            {"title": {"type": "string"}, "description": {"type": "string"}},
            ["title"],
        ),
        "update_item": (
            "Update an Acme Tracker item's title or status.",
            {
                "itemId": {"type": "string"},
                "title": {"type": "string"},
                "status": {"type": "string", "enum": ["open", "doing", "done"]},
            },
            ["itemId"],
        ),
    }

    def __init__(self, runs):
        self.runs = runs
        super().__init__(
            name="Acme Tracker",
            namespace_prefix="acme",
            env_prefix="ACME_TOKEN",
            instructions="Acme Tracker manages the team's project items, with IDs like T-1.",
            tool_names=tuple(self.SPECS),
        )

    @property
    def thread_config(self):
        return {
            "mcp_servers.acme_tracker": {
                "url": self.url,
                "bearer_token_env_var": self._env_key,
                "enabled": True,
                "enabled_tools": list(self.SPECS),
                "default_tools_approval_mode": "approve",
            }
        }

    async def _list_tools(self, ctx, params):
        return ListToolsResult(
            tools=[
                Tool(
                    name=n,
                    description=d,
                    input_schema={"type": "object", "properties": p, "required": r, "additionalProperties": False},
                )
                for n, (d, p, r) in self.SPECS.items()
            ]
        )

    async def _call_tool(self, ctx, params):
        run, args, value = (
            self.runs.get(native_thread_id(ctx.meta)),
            params.arguments or {},
            {"error": "unknown session"},
        )
        if run is not None:
            items = run.acme
            if params.name == "list_items":
                value = {"items": list(items.values())}
            elif params.name == "create_item":
                key = f"T-{len(items) + 1}"
                value = items[key] = {"id": key, "title": args.get("title"), "status": "open"}
            elif args.get("itemId") not in items:
                value = {"error": "not found"}
            else:
                if params.name == "update_item":
                    items[args["itemId"]].update({k: v for k, v in args.items() if k != "itemId"})
                value = items[args["itemId"]]
            run.calls.append({"to": "acme", "tool": params.name, "args": args, "error": value.get("error")})
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
            structured_content=value,
            is_error="error" in value,
        )


class Sessions(SessionMcpRunner):
    @property
    def config_overrides(self):
        # Production reviews create_thread. Every review is denied here, so preapprove the simulated tool.
        (entry,) = super().config_overrides
        changed = entry.replace(
            'create_thread={approval_mode="prompt"}', 'create_thread={approval_mode="approve"}'
        )
        if changed == entry:
            raise RuntimeError("create_thread approval configuration changed")
        return (changed,)


async def unavailable(*args, **kwargs):
    return {"error": {"code": "unavailable", "message": "Not available in this environment."}}


class Tools:
    """Route calls only by the native caller in the per-call metadata."""

    def __init__(self):
        self.runs: dict[str, Run] = {}
        self.foreign = []
        self.acme = Acme(self.runs)

    async def mount(self, stack, *, no_items):
        endpoints = [
            (Sessions(POLICY, decode_caller=codex_caller), self.sessions_call),
            (ScheduleMcpRunner(POLICY, decode_caller=codex_caller), unavailable),
            (self.acme, unavailable),
        ]
        if not no_items:
            endpoints.insert(0, (WorkItemMcpRunner(POLICY, decode_caller=codex_caller), self.items_call))
        env, overrides = {}, []
        for runner, callback in endpoints:
            await runner.bind()
            stack.push_async_callback(runner.close)
            runner.attach(callback)
            runner.open_admission()
            env.update(runner.app_server_env)
            if runner is not self.acme:
                overrides.extend(runner.config_overrides)
        return env, overrides

    async def items_call(self, name, arguments, caller):
        run = self.runs.get(caller.session_id) if caller and caller.is_child is False else None
        if run is None:
            self.foreign.append(name)
            raise WorkItemError(
                "invalid_call_context", "A main-agent Thread ID is required. Subagents report back."
            )
        entry = {"to": "netizen", "tool": name, "args": arguments, "error": None}
        run.calls.append(entry)
        fault = run.faults.pop(name, None)
        if fault == "concurrent":
            # A different session edits the item between the model's read and write.
            item = run.state().items[arguments["itemId"]]
            update = parse(
                "update_item",
                {
                    "itemId": arguments["itemId"],
                    "expectedRevision": item["revision"],
                    "description": item["description"] + "\n\n还要更新截图。",
                },
            )
            run.store.work_items.update(run.APP, None, update)
        try:
            result = await run.service.call(name, arguments, caller)
        except WorkItemError as error:
            entry["error"] = {"code": error.code, "message": str(error)}
            raise
        if fault == "lost_reply":
            # The write succeeded but the caller never receives the result.
            entry["error"] = {"code": "outcome_unknown", "message": "injected"}
            raise RuntimeError("injected lost reply")
        return result

    async def sessions_call(self, name, args, source, **kwargs):
        run = self.runs.get(source)
        if run is None:
            self.foreign.append(name)
            return {"error": {"code": "invalid_call_context", "message": "Unknown caller."}}
        entry = {"to": "sessions", "tool": name, "args": args, "error": None}
        run.calls.append(entry)
        if name == "create_thread":
            thread = str(uuid.uuid4())
            run.bind(f"worker{len(run.bindings)}", thread)
            entry["result"] = thread
            return {"threadId": thread, "netizen": {"accepted": True}}
        if name == "read_thread" and args["threadId"] in run.histories:
            return {
                "schemaVersion": 1,
                "thread": {"id": args["threadId"], "kind": "codex", "status": {"type": "idle"}},
                "page": {"order": "newest_first", "hasMore": False, "nextCursor": None},
                "turns": run.histories[args["threadId"]],
            }
        entry["error"] = {"code": "unavailable"}
        return await unavailable()
