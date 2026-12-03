#!/usr/bin/env python3
"""Check the bundled App Server's aggregate diff paths against exact-Turn Files."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
from typing import Any


CASES = ("git_root", "git_subdirectory", "no_git_ancestor")


def temporary_directory_without_git() -> tempfile.TemporaryDirectory:
    """Create a disposable cwd whose canonical ancestors have no .git marker."""
    candidates = (os.environ.get("TMPDIR"), "/tmp", "/var/tmp", "/dev/shm")
    for candidate in filter(None, candidates):
        try:
            parent = Path(candidate).resolve(strict=True)
            for ancestor in (parent, *parent.parents):
                try:
                    (ancestor / ".git").stat()
                except FileNotFoundError:
                    continue
                break
            else:
                return tempfile.TemporaryDirectory(prefix="netizen-turn-diff-", dir=parent)
        except (OSError, RuntimeError):
            continue
    raise FileNotFoundError(f"No writable temporary directory without a .git ancestor in {candidates}")


async def patch_case(name: str, root: Path) -> dict[str, Any]:
    from codex_cli_bin import bundled_codex_path
    from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox

    from netizen_cli.turn_files import completed_file_evidence, resolve_evidenced_files, summarize_file_evidence
    from netizen_cli.turn_patch_children import TaskPatchChildren
    from probe_sdk_cancellation import call_output, exec_reply
    from probe_sdk_native_boundaries import final_reply
    from probe_sdk_partial_answers import isolated_config, mock_provider

    with mock_provider([
        exec_reply("discover", 'text("patch-type=" + typeof tools.apply_patch)'),
        final_reply("ready", "Ready."),
    ]) as provider:
        project, env = isolated_config(root, provider)
        if name != "no_git_ancestor":
            subprocess.run(["git", "init", "--quiet", str(project)], check=True, timeout=10,
                           env={**env, "PATH": os.environ["PATH"]})
        cwd = project / "app" if name == "git_subdirectory" else project
        patch = "*** Begin Patch\n*** Add File: new.txt\n+one\n+two\n"
        expected_counts = {cwd / "new.txt": (2, 0)}
        if name == "git_subdirectory":
            cwd.mkdir()
            (cwd / "README.md").write_text("unchanged\n")
            readme = project / "README.md"
            readme.write_text("old\n")
            patch += f"*** Update File: {readme}\n@@\n-old\n+new\n"
            expected_counts[readme] = (1, 1)
        patch += "*** End Patch"
        provider.replies.extend([
            exec_reply("patch", f"text(await tools.apply_patch({json.dumps(patch)}))"),
            final_reply("patched", "Patched."),
        ])

        async with AsyncCodex(CodexConfig(cwd=str(cwd), env=env, codex_bin=str(bundled_codex_path()))) as codex:
            thread = await codex.thread_start(
                cwd=str(cwd), model="gpt-6.2-sol", sandbox=Sandbox.workspace_write,
                approval_mode=ApprovalMode.deny_all, config={"sandbox_workspace_write.writable_roots": [str(project)]},
            )
            discovery = await (await thread.turn("Check the code mode patch tool.")).run()
            assert discovery.status.value == "completed", discovery.status
            assert len(provider.requests) == 2, len(provider.requests)
            output = call_output(provider.requests[1], "discover")
            assert "patch-type=function" in output, output

            handle = await thread.turn("Apply the fixture patch.")
            diff = None
            async for event in handle.stream():
                if event.method == "turn/diff/updated":
                    assert (event.payload.thread_id, event.payload.turn_id) == (thread.id, handle.id)
                    diff = event.payload.diff
            snapshot = await thread.read(include_turns=True)
            turn, = (t for t in snapshot.thread.turns if t.id == handle.id)
            assert turn.status.value == "completed", turn.status
            assert diff, call_output(provider.requests[-1], "patch")

        headers = [line for line in diff.splitlines() if line.startswith("diff --git ")]
        paths = sorted(str(path.relative_to(project)) for path in expected_counts)
        assert sorted(headers) == [f"diff --git a/{path} b/{path}" for path in paths], headers
        evidence = completed_file_evidence(turn, children=TaskPatchChildren(), turn_diff=diff)
        summary = summarize_file_evidence(evidence, cwd)
        totals = (summary.additions, summary.deletions)
        assert totals == ((3, 1) if name == "git_subdirectory" else (2, 0)), summary
        files = resolve_evidenced_files(evidence, cwd, summary)
        counts = {f.resolved_path: (f.additions, f.deletions) for f in files}
        assert counts == expected_counts, counts
        assert (cwd / "new.txt").read_text() == "one\ntwo\n"
        if name == "git_subdirectory":
            assert (project / "README.md").read_text() == "new\n"
            assert (cwd / "README.md").read_text() == "unchanged\n"
        assert not provider.errors and not provider.replies, (provider.errors, provider.replies)
        return {"scenario": name, "passed": True, "headers": headers, "totals": totals,
                "files": {str(path): count for path, count in counts.items()}}


async def run_probe() -> dict[str, Any]:
    cases = []
    for name in CASES:
        try:
            temporary = (temporary_directory_without_git() if name == "no_git_ancestor"
                         else tempfile.TemporaryDirectory(prefix="netizen-turn-diff-"))
            with temporary as directory:
                async with asyncio.timeout(25):
                    cases.append(await patch_case(name, Path(directory).resolve()))
        except Exception:
            cases.append({"scenario": name, "passed": False, "error": traceback.format_exc()})
    return {"cases": cases, "passed": all(case["passed"] for case in cases)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Optional JSON evidence file")
    args = parser.parse_args()
    result = asyncio.run(run_probe())
    output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    print(output, end="")
    if not result["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    main()
