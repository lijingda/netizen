"""Evaluate inputs on agy with native defaults or --model and optional --effort.

Use a disposable account. The adapter starts agy in turbo mode without a command
sandbox. HOME is temporary but ~/.gemini (including native settings) is shared.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import AsyncExitStack, chdir
from dataclasses import dataclass
from pathlib import Path
import shutil
import sys
from typing import TYPE_CHECKING
from unittest.mock import patch
import uuid

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.evals import common

if TYPE_CHECKING:
    from netizen_cli.bindings import BindingStore, BindingTurnSettings
    from netizen_cli.runtime.agy.ordinary import AgyOrdinarySessions


class Channel:
    """Collect exact conclusions and cancel every native approval or form."""

    def __init__(self):
        from netizen_cli.blocking_requests import BlockingRequests

        self.ends = defaultdict(asyncio.Queue)
        self.blocking_requests = BlockingRequests(self.post)
        self.blocked = 0

    async def post(self, item, origin, repost):
        from netizen_cli.blocking_requests import Decision

        self.blocked += 1
        if self.blocking_requests.lookup(item.token) is item and item.waiting:
            item.decision.set_result(Decision("cancelled"))

    async def handle_ordinary_completion(self, conclusion):
        self.ends[conclusion.binding_id].put_nowait(conclusion)

    async def host_execution_unknown(self, turn, origin, activity=None, *, reason=""):
        self.ends[turn.binding_id].put_nowait(RuntimeError(reason))

    async def open_dispatched_turn(self, key, origin, feedback):
        pass

    async def stop_dispatched_reaction(self, turn_id):
        pass

    async def open_background_turn(self, turn, feedback):
        return False

    async def finish_background_turn(self, turn, activity, answer, *, card_reply, cwd=None):
        pass

    async def handle_compaction_completion(self, outcome):
        pass

    async def handle_turn_superseded(self, event):
        pass

    async def handle_discarded_activity(self, event):
        pass


async def submit(runtime, channel, binding, base, prompt, record):
    from netizen_cli.ordinary_sessions import OrdinaryConclusion, PreparedPrompt

    record["prompts"].append(prompt)
    async with asyncio.timeout(common.TURN_SECONDS):
        write = await runtime.submit(
            binding=binding,
            cwd=base,
            input=PreparedPrompt(prompt),
            owner_id="eval",
            origin="eval",
            admission=await runtime.capture_submission_admission(binding.id),
            context_commit=None,
            skill_names=(),
        )
        proof = await write.wait_accepted()
        proof.release_receipt_attempt()
        end = await channel.ends[binding.id].get()
    if isinstance(end, Exception):
        raise end
    if not isinstance(end, OrdinaryConclusion) or (end.thread_id, end.turn_id) != (proof.thread_id, proof.turn_id):
        raise RuntimeError("missing exact turn conclusion")
    if end.status != "completed":
        raise RuntimeError(f"turn ended {end.status}: {end.error_detail or ''}")
    final = end.final_response or ""
    partials = [p.text for p in end.partial_answers if p.text.strip() and p.text.strip() not in final]
    record["finals"].append(final)
    record["interim"].extend(partials)
    record["partials"].append(partials)
    record["progress"].append(partials)
    common.require_response(final, *partials)


@dataclass
class Evaluation:
    store: BindingStore
    runtime: AgyOrdinarySessions
    channel: Channel
    settings: BindingTurnSettings | None
    tools: dict[str, list[str]]
    meta: dict

    async def run_one(self, spec, base, record):
        from netizen_cli.domain import FeishuScope, ScopeKind

        binding = self.store.create_channel_binding(
            scope=FeishuScope("eval", "chat-" + uuid.uuid4().hex, ScopeKind.DIRECT),
            project_alias="eval",
            creator_id="eval",
            turn_settings=self.settings,
        )

        async def play(run):
            self.tools[binding.id] = run.tools
            for build in spec.turns:
                await submit(self.runtime, self.channel, self.store.get(binding.id), base, build(run), record)

        try:
            await common.evaluate_input(spec, base, record, play)
        finally:
            self.tools.pop(binding.id, None)
            self.meta["blocking_requests"] = self.channel.blocked
            target = self.store.get(binding.id).native_thread_id
            if target is not None:
                await self.finish(binding.id, target, record)

    async def finish(self, binding_id, target, record):
        # Read the actual selection on this session instead of opening a separate catalog session.
        stream = self.runtime.attached.get(target)
        if stream:
            options = stream.model_options
            if options.model:
                self.meta["model"] = record["model"] = options.model.current
            if options.effort:
                self.meta["effort"] = record["effort"] = options.effort.current
        try:
            await self.runtime.lifecycle.deletions.delete_exact(binding_id, expected_native_thread_id=target)
        except Exception as error:
            record["delete_error"] = type(error).__name__
            raise RuntimeError(f"could not delete agy session {target}") from error


async def main():
    args = common.arguments(__doc__, agy=True)
    from acp import schema

    from netizen_cli.bindings import BindingStore, BindingTurnSettings
    from netizen_cli.builtin_skills import BUILTIN_SKILL_NAMES, validate_builtin_skills
    from netizen_cli.model_settings import DEFAULT_EFFORT_ID, STANDARD_SERVICE_TIER_ID
    from netizen_cli.progress_card_settings import ProgressCardSettings
    from netizen_cli.runtime.agy import sessions
    from netizen_cli.runtime.agy.ordinary import AgyOrdinarySessions
    from netizen_cli.runtime.agy.session_resources import AgySessionResources
    from scripts.evals.scenarios import SCENARIOS
    from scripts.probe_agy_surface import cli

    # The read_thread collaboration tool is Codex-only.
    selected = common.select(args, {k: v for k, v in SCENARIOS.items() if not k.startswith("rt_")})
    settings = None
    if args.model:
        settings = BindingTurnSettings(args.model, args.effort or DEFAULT_EFFORT_ID, STANDARD_SERVICE_TIER_ID)

    tools = defaultdict(list)

    class RecordingStream(sessions.SessionStream):
        def update(self, event, *, compacting=False):
            if isinstance(event, (schema.ToolCallStart, schema.ToolCallProgress)):
                tools[self.binding_id].append(event.model_dump_json())
            super().update(event, compacting=compacting)

    args.out = args.out.absolute()
    with common.workspace(agy=True) as tmp, chdir(tmp), patch.object(sessions, "SessionStream", RecordingStream):
        meta = common.metadata(args, agy_version=await cli("agy", "--version"))
        # Recreate the package layout from this checkout, including any unbuilt edits.
        source = validate_builtin_skills(args.root)
        skills = tmp / "skill-root" / ".agents" / "skills"
        for name in BUILTIN_SKILL_NAMES:
            shutil.copytree(source / name, skills / name)
        resources = AgySessionResources(())
        await resources.prepare_root(skills)

        async with AsyncExitStack() as stack:
            store = BindingStore(tmp / "root" / "channel.sqlite")
            stack.callback(store.close)
            store.bootstrap_project(alias="eval", cwd=str(tmp / "work"))
            channel = Channel()
            runtime = AgyOrdinarySessions(store, defaults=ProgressCardSettings, resources=resources)
            runtime.attach_channel(channel)
            stack.push_async_callback(runtime.close)
            await runtime.acquire_generation()

            evaluator = Evaluation(store, runtime, channel, settings, tools, meta)
            return await common.evaluate(args, tmp, selected, meta, evaluator.run_one)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
