"""Evaluate input wrappers, guidance, Skills and read_thread projections on Codex."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.evals import common


@asynccontextmanager
async def client(args, tmp, *, env=None, overrides=()):
    from openai_codex import AsyncCodex, CodexConfig
    from netizen_cli.runtime.codex.sdk_gap_adapter import AppServerSkillRoots

    config = CodexConfig(
        cwd=str(tmp),
        env=env,
        config_overrides=(
            "allow_login_shell=false",
            "features.apps=false",
            "features.plugins=false",
            "sandbox_workspace_write.network_access=false",
            'web_search="disabled"',
            *overrides,
        ),
    )
    async with AsyncCodex(config) as codex:
        if args.skills:
            await AppServerSkillRoots(codex).prepare_root(args.skills)
        yield codex


async def start(codex, args, cwd, *, config=None):
    from openai_codex import ApprovalMode, Sandbox

    return await codex.thread_start(
        cwd=str(cwd),
        ephemeral=True,
        sandbox=Sandbox.workspace_write,
        approval_mode=ApprovalMode.deny_all,
        model=args.model,
        config=config,
    )


async def turn(thread, args, prompt, record, *, schema=None):
    from openai_codex.types import ReasoningEffort
    from netizen_cli.runtime.codex.native_values import _final_agent_response

    record["prompts"].append(prompt)
    async with asyncio.timeout(common.TURN_SECONDS):
        handle = await thread.turn(
            prompt, model=args.model, effort=ReasoningEffort(args.effort), output_schema=schema
        )
        result = await handle.run()
    if result.status.value != "completed":
        raise RuntimeError(f"turn ended {result.status.value}: {result.error}")
    final = _final_agent_response(result.items) or ""
    record["finals"].append(final)
    record.setdefault("usage", []).append(result.usage.model_dump(mode="json") if result.usage else None)
    # A provider notice can also arrive in an async message before the final.
    for item in result.items:
        value = getattr(item, "root", item)
        if value.type == "agentMessage":
            common.require_response(value.text)
    return result


def observe(items, run, record):
    from netizen_cli.runtime.codex.native_values import _enum_value, _is_async_delivery

    progress, partials = [], []
    for item in items:
        value = getattr(item, "root", item)
        if value.type == "agentMessage":
            phase = _enum_value(value.phase)
            if phase != "final_answer" or _is_async_delivery(value):
                progress.append(value.text)
            if phase == "partial_answer" or (_is_async_delivery(value) and not value.questions):
                partials.append(value.text)
        elif value.type not in {"reasoning", "userMessage", "plan"}:
            run.tools.append(value.model_dump_json())
    run.interim.extend(progress)
    record["progress"].append(progress)
    record["partials"].append(partials)


async def main():
    args = common.arguments(__doc__)
    from scripts.evals.scenarios import SCENARIOS

    selected = common.select(args, SCENARIOS)
    with common.workspace() as tmp:
        async with client(args, tmp) as codex:

            async def run_one(spec, base, record):
                async def play(run):
                    thread = await start(codex, args, base)
                    for build in spec.turns:
                        result = await turn(thread, args, build(run), record)
                        observe(result.items, run, record)

                await common.evaluate_input(spec, base, record, play)

            return await common.evaluate(args, tmp, selected, common.metadata(args), run_one)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
