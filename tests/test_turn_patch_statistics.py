from __future__ import annotations

import difflib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openai_codex.types import ThreadItem

from netizen_cli.turn_files import (
    TurnDiffFileStats, TurnDiffSummary, completed_file_evidence, project_file_evidence,
    resolve_evidenced_files, summarize_file_evidence, turn_patch_summary,
)
from netizen_cli.turn_patch_children import TaskPatchChildren, TurnPatchBatch
from scripts.probe_turn_diff_root import temporary_directory_without_git


def patch_item(
    item_id: str, path: str, diff: str, *, kind: str = "update",
    move_path: str | None = None, status: str = "completed",
) -> ThreadItem:
    change_kind = {"type": kind}
    if move_path is not None:
        change_kind["move_path"] = move_path
    return ThreadItem.model_validate({
        "type": "fileChange", "id": item_id, "status": status,
        "changes": [{"path": path, "diff": diff, "kind": change_kind}],
    })


def update(before: str, after: str) -> str:
    return "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile="a/file", tofile="b/file",
    ))


class TurnPatchStatisticsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        (self.root / ".git").mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_patch_summary_propagates_parser_failures(self) -> None:
        item = patch_item("write", "out", "@@ -1 +1 @@\n-old\n+new\n")
        with patch("netizen_cli.runtime.codex_files._parse_diff_block", side_effect=ValueError("broken diff")):
            with self.assertRaisesRegex(ValueError, "broken diff"):
                turn_patch_summary((item,), self.root)

    def test_unresolvable_root_patch_with_oversized_hunk_preserves_child_file(self) -> None:
        loop = self.root / "loop"
        loop.symlink_to(loop)
        invalid_paths = ["bad\0path"]
        try:
            loop.resolve()
        except (OSError, RuntimeError):
            # Some Python versions return the loop unchanged from non-strict resolve.
            invalid_paths.append(loop.name)

        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(sys.int_info.str_digits_check_threshold)
        digits = "9" * (sys.get_int_max_str_digits() + 1)
        report = self.root / "report.txt"
        report.write_text("result\n")
        child = patch_item("create", report.name, "result\n", kind="add")
        children = TaskPatchChildren((TurnPatchBatch("child", "child-turn", self.root, (child,)),))
        expected = TurnDiffSummary(files=(TurnDiffFileStats(str(report), 1, 0),))
        for path in invalid_paths:
            items = (patch_item("bad", path, f"@@ -1,{digits} +1 @@\n-old\n+new\n"),)
            with self.subTest(path=path, entry="Files"):
                evidence = completed_file_evidence(final_items=items, children=children)
                summary = summarize_file_evidence(evidence, self.root)
                files = resolve_evidenced_files(evidence, self.root, summary)
                self.assertEqual([(f.display_path, f.additions, f.deletions) for f in files],
                                 [("report.txt", 1, 0)])
            with self.subTest(path=path, entry="probe"):
                self.assertEqual(turn_patch_summary(items, self.root, children=children), expected)

    def test_file_evidence_resolves_changes_at_delivery(self) -> None:
        evidence = project_file_evidence((patch_item("write", "out", "one line", kind="add"),))
        first, second = self.root / "first", self.root / "second"
        first.write_text("first")
        second.write_text("second")
        output = self.root / "out"
        output.symlink_to(first)
        self.assertEqual(summarize_file_evidence(evidence, self.root).files[0].path, str(first))
        output.unlink()
        output.symlink_to(second)
        summary = summarize_file_evidence(evidence, self.root)
        files = resolve_evidenced_files(evidence, self.root, summary)
        self.assertEqual([(f.resolved_path, f.size, f.additions) for f in files], [(second, 6, 1)])
        second.unlink()
        self.assertEqual(resolve_evidenced_files(evidence, self.root, summary), ())

    def test_add_then_update_accumulates_instead_of_reconstructing_net_diff(self) -> None:
        before = "".join(f"line {i}\n" for i in range(337))
        after = "".join(f"line {i}\n" for i in range(310)) + "new\n" * 32
        summary = turn_patch_summary((
            patch_item("add", "file", before, kind="add"),
            patch_item("edit", "file", update(before, after)),
        ), self.root)
        self.assertEqual((summary.additions, summary.deletions), (369, 27))
        self.assertEqual((summary.files[0].additions, summary.files[0].deletions), (369, 27))

    def test_edit_then_revert_still_counts_both_successful_operations(self) -> None:
        summary = turn_patch_summary((
            patch_item("edit", "file", update("a\n", "b\n")),
            patch_item("revert", "file", update("b\n", "a\n")),
        ), self.root)
        self.assertEqual((summary.additions, summary.deletions), (2, 2))

    def test_raw_add_delete_count_lf_and_support_empty_files(self) -> None:
        for content, lines in (("", 0), ("x", 1), ("x\n", 1), ("\n", 1), ("x\ny", 2), ("x\u2028y\n", 1)):
            with self.subTest(content=content):
                summary = turn_patch_summary((
                    patch_item("add", "new", content, kind="add"),
                    patch_item("del", "old", content, kind="delete"),
                ), self.root)
                self.assertEqual((summary.additions, summary.deletions), (lines, lines))

    def test_deleted_root_and_child_files_keep_their_counted_rows(self) -> None:
        (self.root / "report.txt").write_text("result\n")
        items = (
            patch_item("add", "report.txt", "result\n", kind="add"),
            patch_item("del", ".git/cache.json", "one\ntwo\n", kind="delete"),
        )
        children = TaskPatchChildren((TurnPatchBatch("child", "turn", self.root, (
            patch_item("del", ".git/summary.md", "summary\n", kind="delete"),
        )),))
        summary = turn_patch_summary(items, self.root, children=children)
        files = resolve_evidenced_files(project_file_evidence(items), self.root, summary)

        self.assertEqual((summary.additions, summary.deletions), (1, 3))
        self.assertEqual([
            (item.display_path, item.additions, item.deletions, item.deleted, item.available)
            for item in files
        ], [
            ("report.txt", 1, 0, False, True),
            (".git/cache.json", 0, 2, True, False),
            (".git/summary.md", 0, 1, True, False),
        ])

    def test_valid_hunks_headers_no_newline_marker_and_header_like_content(self) -> None:
        hunk = "@@ -1 +1 @@\n---old\n+++new\n\\ No newline at end of file\n"
        for body in (hunk, "--- a/file\n+++ b/file\n" + hunk, "diff --git a/file b/file\n--- a/file\n+++ b/file\n" + hunk):
            with self.subTest(body=body):
                summary = turn_patch_summary((patch_item("patch", "file", body),), self.root)
                self.assertEqual((summary.additions, summary.deletions), (1, 1))

    def test_update_counts_every_valid_hunk(self) -> None:
        body = (
            "--- a/file\n+++ b/file\n"
            "@@ -1,2 +1,3 @@\n-old-a\n-old-b\n+new-a\n+new-b\n+new-c\n"
            "@@ -10,2 +11 @@\n shared\n-removed\n"
        )
        summary = turn_patch_summary((patch_item("patch", "file", body),), self.root)
        self.assertEqual((summary.additions, summary.deletions), (3, 3))
        self.assertEqual((summary.files[0].additions, summary.files[0].deletions), (3, 3))

    def test_sdk_move_suffix_is_metadata_and_destination_is_used(self) -> None:
        target = str(self.root / "renamed file")
        for body, expected in ((update("old\n", "new\n"), (1, 1)), ("", (0, 0))):
            summary = turn_patch_summary((patch_item(
                "move", "old", body + f"\n\nMoved to: {target}", move_path=target,
            ),), self.root)
            self.assertEqual((summary.additions, summary.deletions), expected)
            self.assertEqual(summary.files[0].path, target)

    def test_update_counts_lf_without_treating_unicode_separators_as_lines(self) -> None:
        for newline in ("\n", "\r\n"):
            body = newline.join(("@@ -1 +1 @@", "-old", "+new\u2028text", ""))
            summary = turn_patch_summary((patch_item("p", "file", body),), self.root)
            self.assertEqual((summary.additions, summary.deletions), (1, 1))

    def test_duplicate_completed_items_and_lifecycle_views_are_not_added_twice(self) -> None:
        success = patch_item("same", "file", "a\n", kind="add")
        summary = turn_patch_summary((
            patch_item("same", "file", "a\n", kind="add", status="inProgress"),
            success, success,
            patch_item("failed", "file", "bad\n", kind="add", status="failed"),
            patch_item("declined", "file", "bad\n", kind="add", status="declined"),
        ), self.root)
        self.assertEqual((summary.additions, summary.deletions), (1, 0))

    def test_child_item_ids_are_namespaced_and_paths_merge_across_projects(self) -> None:
        outside = self.root / "other-project"
        outside.mkdir()
        destination = outside / "file"
        destination.write_text("child\nparent\n")
        child = TurnPatchBatch("child", "turn", outside, (
            patch_item("same", "file", "child\n", kind="add"),
        ))
        summary = turn_patch_summary((
            patch_item("same", "../other-project/file", "@@ -1 +1,2 @@\n child\n+parent\n"),
        ), self.root / "root-project", children=TaskPatchChildren((child, child)))
        self.assertEqual((summary.additions, summary.deletions), (2, 0))
        self.assertEqual(len(summary.files), 1)
        self.assertEqual(summary.files[0].path, str(destination))
        files = resolve_evidenced_files(project_file_evidence(()), self.root, summary)
        self.assertEqual((files[0].additions, files[0].deletions), (2, 0))

    def test_conflicting_completed_identity_keeps_only_unambiguous_numbers(self) -> None:
        summary = turn_patch_summary((
            patch_item("conflict", "bad", "one\n", kind="add"),
            patch_item("conflict", "bad", "one\ntwo\n", kind="add"),
            patch_item("known", "good", "known\n", kind="add"),
        ), self.root)
        self.assertIsNone(summary.additions)
        self.assertIsNone(summary.files[0].additions)
        self.assertEqual(summary.files[1].additions, 1)

    def test_missing_child_omits_total_but_preserves_known_file_statistics(self) -> None:
        summary = turn_patch_summary((
            patch_item("own", "file", "known\n", kind="add"),
        ), self.root, children=TaskPatchChildren(complete=False))
        self.assertIsNone(summary.additions)
        self.assertIsNone(summary.deletions)
        self.assertEqual((summary.files[0].additions, summary.files[0].deletions), (1, 0))

    def test_invalid_patch_only_invalidates_affected_path_and_total(self) -> None:
        for body in (
            "@@ -1 +1,2 @@\n-old\n+truncated\n",
            "--- a/file\n+++ b/file\n",
            "--- a/file\n+++ b/file\n-old\n+new\n@@ -1 +1 @@\n-old\n+new\n",
            "--- a/file\n+++ b/file\n@@ malformed @@\n-old\n+new\n",
            "-truncated\n+prelude\ndiff --git a/file b/file\n" + update("old\n", "new\n"),
        ):
            with self.subTest(body=body):
                summary = turn_patch_summary((
                    patch_item("good", "good", "known\n", kind="add"),
                    patch_item("prior", "bad", "known\n", kind="add"),
                    patch_item("bad", "bad", body),
                ), self.root)
                self.assertIsNone(summary.additions)
                self.assertIsNone(summary.deletions)
                self.assertEqual((summary.files[0].additions, summary.files[0].deletions), (1, 0))
                self.assertIsNone(summary.files[1].additions)
                self.assertIsNone(summary.files[1].deletions)

    def test_binary_and_unknown_update_do_not_fabricate_zero(self) -> None:
        for body in ("", "Binary files a/file and b/file differ\n", "GIT binary patch\n", "x\0y"):
            with self.subTest(body=body):
                summary = turn_patch_summary((patch_item("patch", "file", body),), self.root)
                self.assertIsNone(summary.additions)
                self.assertIsNone(summary.files[0].additions)

    def test_aggregate_only_supplements_paths_never_duplicates_patch_counts(self) -> None:
        aggregate = "diff --git a/file b/file\n" + update("a\n", "b\n")
        summary = turn_patch_summary((
            patch_item("own", "file", "cumulative\n" * 5, kind="add"),
        ), self.root, turn_diff=aggregate)
        self.assertEqual((summary.additions, summary.deletions), (5, 0))
        summary = turn_patch_summary((), self.root, turn_diff=aggregate)
        self.assertIsNone(summary.additions)
        self.assertEqual(summary.files[0].path, str(self.root / "file"))

    def test_aggregate_from_nested_cwd_does_not_send_same_named_file(self) -> None:
        cwd = self.root / "app"
        cwd.mkdir()
        root_file = self.root / "README.md"
        decoy = cwd / "README.md"
        local = cwd / "new.txt"
        root_file.write_text("new\n")
        decoy.write_text("unchanged\n")
        local.write_text("one\ntwo\n")
        aggregate = "diff --git a/README.md b/README.md\ndiff --git a/app/new.txt b/app/new.txt\n"
        root_patch = patch_item("edit", str(root_file), update("old\n", "new\n"))
        # The fileChange uses the Turn cwd. Only the aggregate uses the repo root.
        local_patch = patch_item("add", "new.txt", local.read_text(), kind="add")
        for items, totals in (((root_patch, local_patch), (3, 1)), ((root_patch,), (None, None))):
            with self.subTest(aggregate_only=local_patch not in items):
                evidence = project_file_evidence(items, turn_diff=aggregate)
                summary = summarize_file_evidence(evidence, cwd)
                self.assertEqual((summary.additions, summary.deletions), totals)
                files = resolve_evidenced_files(evidence, cwd, summary, home_directory=self.root)
                self.assertEqual({f.resolved_path: f.display_path for f in files},
                                 {root_file: "~/README.md", local: "new.txt"})

    def test_worktree_git_file_takes_precedence_and_absolute_diff_path_stays_external(self) -> None:
        cwd = self.root / "worktree"
        cwd.mkdir()
        (cwd / ".git").write_text("gitdir: elsewhere\n")
        external = self.root / "outside.txt"
        aggregate = f"diff --git a/file b/file\ndiff --git a/{external} b/{external}\n"
        summary = turn_patch_summary((), cwd, turn_diff=aggregate)
        self.assertEqual({f.path for f in summary.files}, {str(cwd / "file"), str(external)})

    def test_diff_root_uses_lexical_ancestors_of_symlinked_cwd(self) -> None:
        physical = self.root / "other" / "app"
        physical.mkdir(parents=True)
        (physical.parent / ".git").mkdir()
        cwd = self.root / "linked-app"
        cwd.symlink_to(physical, target_is_directory=True)
        summary = turn_patch_summary((), cwd, turn_diff="diff --git a/file b/file\n")
        self.assertEqual(summary.files[0].path, str(self.root / "file"))

    def test_aggregate_without_git_ancestor_is_relative_to_cwd(self) -> None:
        try:
            temp = temporary_directory_without_git()
        except FileNotFoundError as error:
            self.skipTest(str(error))
        with temp as directory:
            cwd = Path(directory)
            summary = turn_patch_summary((), cwd, turn_diff="diff --git a/file b/file\n")
            self.assertEqual(summary.files[0].path, str(cwd / "file"))

    def test_images_keep_send_capability_without_per_file_numbers(self) -> None:
        image = self.root / "image.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nimage")
        summary = turn_patch_summary((patch_item("p", image.name, "\0", kind="add"),), self.root)
        files = resolve_evidenced_files(project_file_evidence(()), self.root, summary)
        self.assertEqual(files[0].media_kind, "image")
        self.assertIsNone(files[0].additions)

    def test_aggregate_deleted_path_without_a_patch_also_marks_total_unknown(self) -> None:
        aggregate = (
            "diff --git a/gone b/gone\n"
            "deleted file mode 100644\n--- a/gone\n+++ /dev/null\n"
            "@@ -1 +0,0 @@\n-old\n"
        )
        own = patch_item("own", "known", "new\n", kind="add")
        summary = turn_patch_summary((own,), self.root, turn_diff=aggregate)
        self.assertIsNone(summary.additions)
        self.assertEqual([(Path(f.path).name, f.additions) for f in summary.files], [("known", 1)])
        summary = turn_patch_summary((
            own, patch_item("delete", "gone", "old\n", kind="delete"),
        ), self.root, turn_diff=aggregate)
        self.assertEqual((summary.additions, summary.deletions), (1, 1))

    def test_child_patch_cannot_cover_a_missing_root_patch_to_the_same_path(self) -> None:
        child = TurnPatchBatch("child", "turn", self.root, (
            patch_item("patch", "file", "child\n", kind="add"),
        ))
        aggregate = "diff --git a/file b/file\n" + update("child\n", "parent\n")
        summary = turn_patch_summary((), self.root, children=TaskPatchChildren((child,)), turn_diff=aggregate)
        self.assertIsNone(summary.additions)
        self.assertIsNone(summary.files[0].additions)


if __name__ == "__main__":
    unittest.main()
