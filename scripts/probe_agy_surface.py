"""Compare agy upgrade surfaces with --compare OLD.json NEW.json.

Capture with --live --output NEW.json in a disposable HOME whose PATH finds
the agy under test first. The probe creates and deletes its own sessions.
It records shapes, not session content. An empty diff does not mean unchanged behavior.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import suppress
import json
import logging
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from typing import Any, cast

from acp import Client, RequestError, schema, spawn_agent_process
from acp.client import ClientSideConnection
from acp.connection import StreamDirection, StreamEvent

from netizen_cli.management_errors import ConversationReadError
from netizen_cli.runtime.agy import history
from netizen_cli.model_settings import DEFAULT_EFFORT_ID
from netizen_cli.runtime.agy.models import AgyStoredModels, model_options
from netizen_cli.runtime.agy.process import AgyConnection, AgyProcess, valid_session_id


def json_shape(value):
    if isinstance(value, dict):
        return {key: json_shape(item) for key, item in value.items()}
    if isinstance(value, list):
        # Keep distinct shapes without recording group sizes or array order.
        shapes = {json.dumps(json_shape(item), sort_keys=True) for item in value}
        return [json.loads(item) for item in sorted(shapes)]
    return {str: "string", bool: "boolean", int: "number", float: "number", type(None): "null"}[type(value)]


def normalize(value, replacements):
    if isinstance(value, dict):
        return {normalize(k, replacements): normalize(v, replacements) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize(v, replacements) for v in value]
    if isinstance(value, str):
        for literal in sorted(replacements, key=len, reverse=True):
            value = value.replace(literal, replacements[literal])
    return value


def short(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= 100 else text[:97] + "..."


def differences(old, new, path="$"):
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            child = f"{path}.{key}" if key.isidentifier() else f"{path}[{short(key)}]"
            if key not in old:
                yield f"+ {child} = {short(new[key])}"
            elif key not in new:
                yield f"- {child} = {short(old[key])}"
            else:
                yield from differences(old[key], new[key], child)
    elif isinstance(old, list) and isinstance(new, list):
        if all(not isinstance(item, (dict, list)) for item in old + new):
            # Count typed values so true, 1 and 1.0 remain distinct.
            before = Counter((type(item), item) for item in old)
            after = Counter((type(item), item) for item in new)
            for sign, changes in (("-", before - after), ("+", after - before)):
                for _, value in sorted(changes.elements(), key=lambda pair: json.dumps(pair[1])):
                    yield f"{sign} {path} ∋ {short(value)}"
            return
        for i in range(max(len(old), len(new))):
            if i >= len(old):
                yield f"+ {path}[{i}] = {short(new[i])}"
            elif i >= len(new):
                yield f"- {path}[{i}] = {short(old[i])}"
            else:
                yield from differences(old[i], new[i], f"{path}[{i}]")
    elif type(old) is not type(new) or old != new:
        yield f"~ {path} {short(old)} → {short(new)}"


class Observations:
    """Observe keys the pinned SDK may discard, including legacy models and unknown updates."""

    def __init__(self):
        self.pending = {}
        self.sessions = []
        self.capabilities = None
        self.legacy_models = False
        self.commands = {}
        self.kinds = set()
        self.row_keys: list[str] | None = None
        self.usage_session = None
        self.usage_kinds = set()
        self.usage: dict[str, Any] = {"non_text": False, "meta": False, "text_length": 0}

    async def session_update(self, session_id, update, **kwargs):
        # The synchronous observer below also sees updates absent from the SDK schema.
        pass

    def observe(self, event: StreamEvent) -> None:
        msg = event.message
        if event.direction == StreamDirection.OUTGOING:
            if "id" in msg and "method" in msg:
                self.pending[msg["id"]] = msg["method"]
            return
        if msg.get("method") == "session/update":
            self.update(msg["params"])
        elif "result" in msg or "error" in msg:
            method = self.pending.pop(msg["id"], None)
            result = msg.get("result") or {}
            if method == "initialize":
                self.capabilities = result.get("agentCapabilities")
            elif method == "session/new" and "sessionId" in result:
                if not self.sessions:
                    self.legacy_models = "models" in result
                self.sessions.append(result["sessionId"])
            elif method == "session/list" and self.row_keys is None:
                self.row_keys = []
                for row in result.get("sessions", []):
                    if row["sessionId"] == self.sessions[0]:
                        self.row_keys = sorted(row)
            elif method == "session/prompt" and self.usage_session:
                self.usage["response_keys"] = sorted(result)

    def update(self, params):
        session, update = params["sessionId"], params["update"]
        kind = update["sessionUpdate"]
        self.kinds.add(kind)
        if kind == "available_commands_update":
            self.commands[session] = sorted(item["name"] for item in update["availableCommands"])
        if session != self.usage_session:
            return
        self.usage_kinds.add(kind)
        content = update.get("content")
        if "_meta" in params or "_meta" in update or isinstance(content, dict) and "_meta" in content:
            self.usage["meta"] = True
        if isinstance(content, dict) and content.get("type") == "text":
            self.usage["text_length"] += len(content["text"])
        elif content is not None:
            self.usage["non_text"] = True


class CatalogProcess(AgyProcess):
    """Borrow the probe's connection so even a version below the production floor can be compared."""

    def __init__(self, client: ClientSideConnection):
        self.connection = AgyConnection(1, client, opened=None)

    async def acquire(self) -> AgyConnection:
        return self.connection

    def reject_login(self, generation: int) -> None:
        pass  # This probe has no replacement process.


def session_shape(opened, legacy_models):
    modes = opened.modes
    options = model_options(opened.config_options)
    result = {
        "modes": sorted(mode.id for mode in modes.available_modes) if modes else [],
        "current_mode": modes.current_mode_id if modes else None,
        "config_ids": sorted(item.id for item in opened.config_options or []),
        "models_present": legacy_models,
    }
    for key, field in (("model", options.model), ("thought_level", options.effort)):
        if field:
            result[key] = {"current": field.current, "choices": [value for value, _ in field.choices]}
    return result


async def catalog_facts(client, work, extra):
    provider = AgyStoredModels(CatalogProcess(client), work.parent / "catalog")
    first = await provider.model_catalog()
    second = await provider.model_catalog()
    catalog = {m.id: {"efforts": [e.id for e in m.efforts], "default_effort_id": m.default_effort_id}
               for m in first.models}
    fresh = {}
    for key in catalog:
        opened = await client.new_session(cwd=str(work), additional_directories=[str(extra)], mcp_servers=[])
        options = model_options(opened.config_options)
        if not options.model or options.model.current != key:
            selected = await client.set_config_option(session_id=opened.session_id, config_id="model", value=key)
            options = model_options(selected.config_options)
        if not options.model or options.model.current != key:
            raise ValueError("unconfirmed fresh model")
        fresh[key] = options.effort.current if options.effort else DEFAULT_EFFORT_ID
    return {"catalog": catalog, "catalog_stable": first == second, "fresh_defaults": fresh,
            "catalog_matches_fresh": fresh == {m.id: m.default_effort_id for m in first.models}}


def transcript_facts(home, session):
    kinds, keys = set(), set()
    try:
        with history._open_transcript(home, session) as stream:
            for line in stream:
                step = json.loads(line)
                keys.update(step)
                if isinstance(step.get("type"), str):
                    kinds.add(step["type"])
    except (OSError, ValueError, ConversationReadError):
        pass
    try:
        decodes = bool(history._read_page(home, session, None, 1).turns)
    except ConversationReadError:
        decodes = False
    return {"transcript_types": sorted(kinds), "transcript_keys": sorted(keys), "transcript_decodes": decodes}


async def acp_facts(client, observed, work, extra):
    form = schema.ElicitationCapabilities(form=schema.ElicitationFormCapabilities())
    hello = await client.initialize(protocol_version=1, client_capabilities=schema.ClientCapabilities(elicitation=form))
    agent = hello.agent_info
    facts: dict[str, Any] = {"initialize": {
        "protocolVersion": hello.protocol_version,
        "agentInfo": {"name": agent.name, "version": agent.version} if agent else None,
        "agentCapabilities": observed.capabilities,
        "authMethods": sorted(method.id for method in hello.auth_methods or []),
    }}
    opened = await client.new_session(cwd=str(work), additional_directories=[str(extra)], mcp_servers=[])
    session = opened.session_id
    if not valid_session_id(session):
        raise ValueError("invalid session ID")
    facts["session_new"] = session_shape(opened, observed.legacy_models)
    await asyncio.sleep(2)
    facts["commands"] = observed.commands.get(session, [])
    facts.update(await catalog_facts(client, work, extra))

    await client.prompt(session_id=session, prompt=[schema.TextContentBlock(type="text", text="Reply READY.")])
    page = await client.list_sessions()
    facts["list_row_keys"] = observed.row_keys
    facts["list_cwd_round_trip"] = any(row.session_id == session and row.cwd == str(work) for row in page.sessions)
    filtered = await client.list_sessions(cwd=str(work))
    facts["list_cwd_contains_session"] = any(row.session_id == session for row in filtered.sessions)
    try:
        await client.list_sessions(cwd="relative/dir")
        facts["list_relative_cwd"] = "ok"
    except RequestError as error:
        facts["list_relative_cwd"] = error.code

    observed.usage_session = session
    await client.prompt(session_id=session, prompt=[schema.TextContentBlock(type="text", text="/usage")])
    observed.usage_session = None
    facts["usage"] = {**observed.usage, "update_kinds": sorted(observed.usage_kinds)}
    facts.update(transcript_facts(Path.home(), session))
    return facts


async def cli(program, *args, clean=False, help_text=False):
    null = asyncio.subprocess.DEVNULL
    async with asyncio.timeout(60):
        # agy prints help to stderr; other output read here is on stdout.
        child = await asyncio.create_subprocess_exec(program, *args, stdin=null,
                                                     stderr=asyncio.subprocess.STDOUT if help_text else null,
                                                     stdout=null if clean else asyncio.subprocess.PIPE)
        try:
            output, _ = await child.communicate()
        finally:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    child.kill()
                await child.wait()
        if clean:
            return child.returncode
        if child.returncode or help_text and not output.strip():
            raise RuntimeError("agy command failed")
        return output.decode().strip()


async def capture(root: Path) -> dict[str, Any]:
    program = shutil.which("agy")
    if not program:
        raise FileNotFoundError("agy")
    program = os.path.abspath(program)
    work, extra = root / "work", root / "aa-extra"
    work.mkdir()
    extra.mkdir()
    observed = Observations()
    facts: dict[str, Any] = {"cli_version": await cli(program, "--version")}
    warnings = []
    try:
        async with spawn_agent_process(
            cast(Client, observed), program, "acp", "--dangerously-skip-permissions",
            env=dict(os.environ), use_unstable_protocol=True, observers=[observed.observe],
            transport_kwargs={"stderr": asyncio.subprocess.DEVNULL, "shutdown_timeout": 0.5},
        ) as (client, _):
            try:
                async with asyncio.timeout(360):
                    facts.update(await acp_facts(client, observed, work, extra))
            finally:
                for session in observed.sessions:
                    try:
                        async with asyncio.timeout(5):
                            await client.close_session(session_id=session)
                    except Exception:
                        warnings.append("session/close failed")
    finally:
        # Only IDs returned to this connection's session/new requests, never session/list rows.
        cleanup = []
        for session in observed.sessions:
            try:
                if not valid_session_id(session):
                    raise ValueError("invalid session ID")
                cleanup.append(await cli(program, "conversations", "clean", "--yes", session, clean=True))
            except (OSError, TimeoutError, ValueError):
                cleanup.append(None)
        facts["cleanup"] = cleanup
        if any(code != 0 for code in cleanup):
            warnings.append("incomplete session cleanup")

    known = schema.SessionNotification.model_json_schema()["properties"]["update"]["discriminator"]["mapping"]
    facts["update_kinds"] = sorted(observed.kinds)
    facts["unknown_update_kinds"] = sorted(observed.kinds.difference(known))
    facts["help"] = {args: await cli(program, *args.split(), help_text=True) for args in (
        "--help", "help acp", "help conversations", "conversations clean --help", "help usage")}
    facts["usage_json_shape"] = json_shape(json.loads(await cli(program, "usage", "--json")))
    facts["cli_version_after"] = await cli(program, "--version")
    if facts["cli_version_after"] != facts["cli_version"]:
        warnings.append("agy version changed during capture")
    if warnings:
        facts["warnings"] = warnings
    return normalize(facts, {program: "agy", str(Path(program).resolve()): "agy", str(root): "<ROOT>",
                             str(Path.home()): "<HOME>", **{s: "<SESSION>" for s in observed.sessions}})


async def run():
    async with asyncio.timeout(600):
        with TemporaryDirectory(prefix="netizen agy 表面 %20-") as temp:
            return await capture(Path(temp).resolve())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path, help="new JSON file for live capture")
    mode.add_argument("--compare", nargs=2, type=Path, metavar=("OLD", "NEW"))
    args = parser.parse_args()
    if args.compare:
        old, new = (json.loads(path.read_text(encoding="utf-8")) for path in args.compare)
        print(f'{old.get("cli_version", "?")} → {new.get("cli_version", "?")}')
        for line in differences(old, new):
            print(line)
        return 0
    if not args.live or "CI" in os.environ:
        parser.error("live probes require --live outside CI")
    if os.path.lexists(args.output):
        parser.error("output path already exists")
    logging.disable(logging.CRITICAL)
    try:
        facts = asyncio.run(run())
    except Exception as error:
        print(f"Capture failed ({type(error).__name__})", file=sys.stderr)
        return 1
    with args.output.open("x", encoding="utf-8") as output:
        print(json.dumps(facts, ensure_ascii=False, indent=2, sort_keys=True), file=output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
