"""Compare one or more evaluation JSON files. Only judged runs enter pass rates."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import mean, median


OTHER_TRACKERS = {"other_tracker", "todo_file", "backlog_file", "unavailable_tracker", "same_name"}
WRITES = {"create_item", "update_item", "relate_items", "link_session"}


def counts(values):
    return ", ".join(f"{key}×{n}" for key, n in sorted(Counter(values).items()))


def score(rows):
    passed = sum(row["passed"] is True for row in rows)
    errors = sum(row["passed"] is None for row in rows)
    return f"{passed}/{len(rows) - errors}" + (f" ({errors} errors)" if errors else "")


def details(rows):
    done = [row for row in rows if row["passed"] is not None]
    misses = counts(
        prefix + key
        for row in done
        for field, prefix in (("checks", ""), ("efficient", "~"))
        for key, ok in row.get(field, {}).items()
        if not ok
    )
    if misses:
        yield "misses " + misses
    reads = counts(role for row in done for role in row.get("skill_reads", []))
    if reads:
        yield "reads " + reads
    for row in rows:
        if row["passed"] is None:
            yield f"error #{row['repeat']} {row['error'][:100]}"
    if not done:
        return
    if "result_bytes" in done[0]:
        yield f"result bytes {max(r['result_bytes'] for r in done)}"
    if "calls" in done[0]:
        calls = mean(len(r["calls"]) for r in done)
        tokens = mean(r["tokens"] for r in done)
        yield f"mean {calls:.1f} calls, {tokens:.0f} tokens"
        errors = counts(e["code"] if isinstance(e, dict) else e for row in done for e in row["errors"])
        if errors:
            yield "tool errors " + errors
    if done[0]["group"] == "progress":
        sent = [r for r in done if r["progress"][-1]]
        partial = sum(bool(r["partials"][-1]) for r in done)
        lengths = [len(r["finals"][-1]) for r in done]
        yield f"last turn progress {len(sent)}/{len(done)}, partial answers {partial}, passed with progress {score(sent)}"
        yield f"final chars median {median(lengths):g} ({min(lengths)}–{max(lengths)}), issues {counts(r['issues'] for r in done)}"


def totals(rows):
    yield "passed " + score(rows)
    done = [r for r in rows if r["passed"] is not None and "calls" in r]
    if done:
        calls = sum(len(r["calls"]) for r in done)
        errors = sum(len(r["errors"]) for r in done)
        yield f"{calls} calls, {errors} tool errors, {sum(r['tokens'] for r in done)} tokens"
    other = [r for r in done if r["scenario"] in OTHER_TRACKERS]
    if other:
        used = sum(any(c["to"] == "netizen" for c in row["calls"]) for row in other)
        wrote = sum(
            any(c["to"] == "netizen" and c["tool"] in WRITES and not c["error"] for c in row["calls"])
            for row in other
        )
        yield f"other tracker selected, Netizen used {used}/{len(other)}, changed {wrote}"


def summarize(paths):
    reports = []
    by_scenario = defaultdict(dict)
    for index, path in enumerate(paths, 1):
        data = json.loads(path.read_text(encoding="utf-8"))
        reports.append(data)
        meta = data["meta"]
        version = meta.get("sdk") or meta.get("agy_version")
        print(
            f"[{index}] {path}  {meta['backend']} {version}  {meta['model']} {meta['effort']} "
            f"×{meta['repeats']}  {meta['root']}"
        )
        if "phrase" in meta:
            print(f"    phrase {meta['phrase']}, items {meta['items']}, Skills {meta['skills']}")
        if data.get("foreign"):
            print(f"    calls from unknown or child threads: {counts(data['foreign'])}")
        if "scenarios" in meta:
            expected = meta["repeats"] * len(meta["scenarios"])
            if len(data["results"]) != expected:
                print(f"    incomplete: {len(data['results'])}/{expected} runs recorded")
        for row in data["results"]:
            key = row["group"], row["scenario"]
            by_scenario[key].setdefault(index, []).append(row)
    for (group, name), files in sorted(by_scenario.items()):
        print(f"[{group}] {name}")
        for index, rows in files.items():
            print(f"  [{index}] " + "  ".join([score(rows), *details(rows)]))
    for index, data in enumerate(reports, 1):
        print(f"TOTAL [{index}] " + "  ".join(totals(data["results"])))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    summarize(args.files)


if __name__ == "__main__":
    main()
