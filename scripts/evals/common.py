"""Shared checkout selection, isolation and result recording for real-model runs."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from importlib.metadata import version
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
TURN_SECONDS = 900
PROVIDER_LIMIT = re.compile(
    r"\b(quota|rate[- ]?limit\w*|usage limit|too many requests|resource exhausted|"
    r"capacity|overloaded|high demand|HTTP 429)\b|配额|额度已|限流|请求过于频繁|容量不足",
    re.IGNORECASE,
)


def require_response(*messages: str) -> None:
    # Some providers deliver their error as a successful assistant message.
    for message in messages:
        if PROVIDER_LIMIT.search(message.replace("_", " ")):
            raise RuntimeError(f"provider limit: {message[:300]}")


def positive(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def arguments(description: str, *, agy=False, items=False):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--root",
        type=Path,
        default=HERE.parents[1],
        metavar="SRC",
        help="checkout to evaluate (default: this checkout)",
    )
    parser.add_argument("--out", type=Path, metavar="FILE", help="write JSON results here")
    parser.add_argument("--model", help="native model ID")
    parser.add_argument("--effort", help="native reasoning effort ID")
    parser.add_argument("--repeats", type=positive, default=1)
    parser.add_argument("--jobs", type=positive, default=2 if agy else 3)
    parser.add_argument("--group", action="append", default=[], help="include a group (repeatable)")
    parser.add_argument("--list", action="store_true", help="list groups and scenarios without a model")
    if items:
        parser.add_argument("--phrase", choices=("a", "b"), default="a")
        parser.add_argument(
            "--skills",
            type=Path,
            metavar="DIR",
            help="mount built-in Skills and wrap messages (required for usage_question)",
        )
        parser.add_argument("--no-items", action="store_true", help="control without the work-item tools")
    parser.add_argument("scenarios", nargs="*", help="scenario names (default: all unless --group is given)")
    args = parser.parse_args()
    if not args.list:
        if not args.out:
            parser.error("--out is required")
        if not agy and not (args.model and args.effort):
            parser.error("--model and --effort are required for Codex")
        if agy and args.effort and not args.model:
            parser.error("--effort requires --model")
    args.root = args.root.expanduser().resolve()
    sys.path.insert(0, str(args.root))
    import netizen_cli

    if Path(netizen_cli.__file__).resolve().parent != args.root / "netizen_cli":
        parser.error("--root must be a Netizen checkout")
    if not items:
        args.skills = args.root / "skills"
    elif args.skills:
        args.skills = args.skills.expanduser().resolve()
    return args


def select(args, scenarios):
    groups = {}
    for name, spec in scenarios.items():
        groups.setdefault(spec.group, []).append(name)
    if "mention" in groups:
        groups["baseline"] = groups["mention"] + groups["skill"]
    if args.list:
        for group, names in groups.items():
            print(f"{group}: {' '.join(names)}")
        raise SystemExit(0)
    names = list(args.scenarios)
    for group in args.group:
        if group not in groups:
            raise SystemExit(f"unknown group {group!r}, see --list")
        names.extend(groups[group])
    for name in names:
        if name not in scenarios:
            raise SystemExit(f"unknown scenario {name!r}, see --list")
    return {name: scenarios[name] for name in names or scenarios}


@contextmanager
def workspace(*, agy=False):
    """Start with an empty home and Lark profile. agy shares its native data directory."""
    with tempfile.TemporaryDirectory(prefix="netizen-eval-") as directory:
        tmp = Path(directory).resolve()
        home = tmp / "home"
        home.mkdir()
        (tmp / "work").mkdir()
        root = tmp / "root"
        (root / "lark-app").mkdir(parents=True)
        (root / "lark-app" / "config.json").write_text("{}\n", encoding="utf-8")
        empty = tmp / "empty"
        empty.mkdir()
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "LANG",
                "LC_ALL",
                "TERM",
                "SHELL",
                "USER",
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "NO_PROXY",
                "SSL_CERT_FILE",
                "SSL_CERT_DIR",
            }
        }
        env.update(
            HOME=str(home),
            NETIZEN_ROOT=str(root),
            LARKSUITE_CLI_CONFIG_DIR=str(empty),
            PATH=str(HERE / "shim") + os.pathsep + os.environ.get("PATH", os.defpath),
        )
        if agy:
            (home / ".gemini").symlink_to(Path.home() / ".gemini")
        else:
            auth = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve() / "auth.json"
            if not auth.is_file():
                raise SystemExit("Codex file login required (auth.json under CODEX_HOME)")
            codex_home = home / ".codex"
            codex_home.mkdir()
            (codex_home / "auth.json").symlink_to(auth)
            env["CODEX_HOME"] = str(codex_home)
        with patch.dict(os.environ, env, clear=True):
            yield tmp


def metadata(args, *, agy_version=None):
    meta = dict(
        root=str(args.root),
        model=args.model,
        effort=args.effort,
        repeats=args.repeats,
        skills=str(args.skills) if args.skills else None,
    )
    if agy_version is not None:
        meta.update(
            backend="agy",
            agy_version=agy_version,
            model=args.model or "native default",
            effort=args.effort or "native default",
        )
    else:
        meta.update(backend="codex", sdk=version("openai-codex"))
    return meta


async def evaluate(args, tmp, selected, meta, run_one, **extra):
    """Checkpoint completed runs. Only successful model calls receive a verdict."""
    gate = asyncio.Semaphore(args.jobs)
    results = []
    meta["scenarios"] = list(selected)
    report = dict(meta=meta, results=results, **extra)

    def save():
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    async def job(name, spec, repeat):
        async with gate:
            record = dict(scenario=name, group=spec.group, repeat=repeat, prompts=[], finals=[])
            started = time.monotonic()
            try:
                await run_one(spec, tmp / "work" / f"{name}-{repeat}", record)
                record["passed"] = all(record["checks"].values())
            except Exception as error:
                record.update(passed=None, error=f"{type(error).__name__}: {str(error)[:400]}")
            record["seconds"] = round(time.monotonic() - started, 1)
            results.append(record)
            save()
            verdict = {True: "PASS", False: "FAIL", None: "ERROR"}[record["passed"]]
            missed = [k for k, ok in record.get("checks", {}).items() if not ok]
            print(repeat, name, verdict, record["seconds"], record.get("error") or missed or "", flush=True)

    save()
    await asyncio.gather(
        *(job(name, spec, repeat) for repeat in range(1, args.repeats + 1) for name, spec in selected.items())
    )
    errors = sum(r["passed"] is None for r in results)
    passed = sum(r["passed"] is True for r in results)
    print(f"{passed}/{len(results) - errors} passed, {errors} errors")
    return 1 if errors else 0


async def evaluate_input(spec, base, record, play):
    """Keep the same evidence and judge for both native backends."""
    from .scenarios import issue_coverage, skill_read_evidence

    run = spec.prepare(base)
    record.update(finals=run.finals, interim=run.interim, progress=[], partials=[])
    try:
        await play(run)
        record["checks"] = spec.judge(run)
        if spec.group == "progress":
            record["issues"] = issue_coverage(run.finals[-1])
    finally:
        record.update(
            skill_reads=sorted(run.reads),
            skill_read_evidence=skill_read_evidence(run.tools),
            tool_items=len(run.tools),
            tools=[t[:2000] for t in run.tools[:40]],
        )
        if run.result_bytes is not None:
            record["result_bytes"] = run.result_bytes
