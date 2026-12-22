"""Evaluate work-item tool selection, calls and state using ephemeral Codex threads."""

import asyncio
from contextlib import AsyncExitStack, closing
from functools import partial
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.evals import common, eval_codex


async def run_one(spec, base, record, *, args, tools, codex):
    from scripts.evals.items import README, Run

    run = Run(base)
    with closing(run.store):
        (run.cwd / "README.md").write_text(README, encoding="utf-8")
        if spec.agents:
            (run.cwd / "AGENTS.md").write_text(spec.agents, encoding="utf-8")
        config = tools.acme.thread_config if spec.acme else None
        thread = await eval_codex.start(codex, args, run.cwd, config=config)
        run.bind("caller", thread.id)
        spec.setup(run)
        tools.runs[thread.id] = run
        record.update(calls=run.calls, finals=run.finals)
        try:
            for prompt in spec.render(args.phrase, wrapped=bool(args.skills)):
                await eval_codex.turn(thread, args, prompt, record, schema=spec.schema)
                run.snapshots.append(run.state())
        finally:
            tools.runs.pop(thread.id)
        state = run.snapshots[-1]
        checks, efficient = spec.judge(run, state)
        # Token usage is cumulative for the thread.
        total = (record["usage"][-1] or {}).get("total") or {}
        record.update(
            checks=checks,
            efficient=efficient,
            tokens=total.get("total_tokens", 0),
            output_tokens=total.get("output_tokens", 0),
            errors=[call["error"] for call in run.calls if call["error"]],
            state={
                "items": state.items,
                "edges": sorted(state.edges),
                "labels": {k: sorted(v) for k, v in state.labels.items()},
            },
        )


async def main():
    args = common.arguments(__doc__, items=True)
    from scripts.evals.items import SCENARIOS
    from scripts.evals.item_tools import Tools

    if not args.skills and ("usage" in args.group or "usage_question" in args.scenarios):
        raise SystemExit("usage_question requires --skills DIR")
    scenarios = {
        name: spec for name, spec in SCENARIOS.items() if args.skills or args.list or spec.group != "usage"
    }
    selected = common.select(args, scenarios)
    meta = common.metadata(args)
    meta.update(phrase=args.phrase, items=not args.no_items)
    with common.workspace() as tmp:
        async with AsyncExitStack() as stack:
            tools = Tools()
            env, overrides = await tools.mount(stack, no_items=args.no_items)
            codex = await stack.enter_async_context(eval_codex.client(args, tmp, env=env, overrides=overrides))

            play = partial(run_one, args=args, tools=tools, codex=codex)
            return await common.evaluate(args, tmp, selected, meta, play, foreign=tools.foreign)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
