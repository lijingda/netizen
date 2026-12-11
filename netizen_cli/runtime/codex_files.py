"""Decode exact Codex Turn items into filesystem-independent file evidence."""

import logging
from collections.abc import Iterator, Sequence
from itertools import chain

from openai_codex.generated.v2_all import FileChangeThreadItem

from ..file_evidence import FileEvidence, OutputPath, PatchCount
from ..turn_files import _aggregate_paths, _parse_diff_block
from ..turn_patch_children import TaskPatchChildren

# Retain the diagnostic category used for file-projection failures.
logger = logging.getLogger("netizen_cli.turn_files")


def project_file_evidence(
    items: Sequence[object], *, children: TaskPatchChildren = TaskPatchChildren(), turn_diff: str | None = None,
) -> FileEvidence:
    """Translate exact native facts without resolving a path or inspecting disk."""
    outputs = tuple(_item_paths(items))
    try:
        return _patch_evidence(items, children, turn_diff, outputs=outputs)
    except Exception:
        logger.exception("failed to prepare completed patch statistics")
        return FileEvidence(outputs=outputs, patch_counts_complete=False)


def completed_file_evidence(
    result: object | None = None, *, children: TaskPatchChildren, turn_diff: str | None = None,
    final_items: tuple[object, ...] | None = None,
) -> FileEvidence:
    """Files are best effort and can never prevent delivery of the conclusion."""
    try:
        items = final_items if final_items is not None else tuple(getattr(result, "items", ()))
        return project_file_evidence(items, children=children, turn_diff=turn_diff)
    except Exception:
        logger.exception("failed to project completed Turn file evidence")
        return FileEvidence()


def _patch_evidence(
    items: Sequence[object], children: TaskPatchChildren, turn_diff: str | None,
    *, outputs: tuple[OutputPath, ...] = (),
) -> FileEvidence:
    patches, complete = _patch_counts(items, children)
    return FileEvidence(patches, complete, tuple(_aggregate_paths(turn_diff or "")), outputs)


def _patch_counts(
    items: Sequence[object], children: TaskPatchChildren,
) -> tuple[tuple[PatchCount, ...], bool]:
    changes: list[PatchCount] = []
    complete = children.complete
    seen: set[tuple[str, str, str]] = set()
    batches = chain(
        (("", "", None, items),),
        ((child.thread_id, child.turn_id, child.cwd, child.items) for child in children.batches),
    )
    for thread_id, turn_id, cwd, batch_items in batches:
        # Final item views replace earlier lifecycle views of the same item.
        patches: dict[str, FileChangeThreadItem] = {}
        conflicting: set[str] = set()
        for wrapped in batch_items:
            item = getattr(wrapped, "root", wrapped)
            if type(item) is not FileChangeThreadItem:
                continue
            previous_item = patches.get(item.id)
            if (
                previous_item is not None
                and _enum_value(previous_item.status) == "completed"
                and _enum_value(item.status) == "completed"
                and previous_item != item
            ):
                conflicting.add(item.id)
            patches[item.id] = item
        for item in patches.values():
            identity = (thread_id, turn_id, item.id)
            if identity in seen:
                continue
            seen.add(identity)
            if _enum_value(item.status) != "completed":
                if _enum_value(item.status) == "inProgress":
                    complete = False
                continue
            for change in item.changes:
                kind = change.kind.root
                raw_path = getattr(kind, "move_path", None) or change.path
                value: tuple[int, int] | None | Exception = None
                if item.id not in conflicting:
                    try:
                        value = _file_change_counts(
                            change.diff, kind.type, getattr(kind, "move_path", None),
                        )
                    except Exception as error:
                        value = error.with_traceback(None)
                changes.append(PatchCount(
                    raw_path, cwd, value, kind.type == "delete" and item.id not in conflicting,
                ))
    return tuple(changes), complete


def _file_change_counts(
    diff: str, kind: str, move_path: str | None,
) -> tuple[int, int] | None:
    if "\0" in diff:
        return None
    if kind in {"add", "delete"}:
        # SDK add/delete contain whole text, not a unified diff. Count LF only;
        # a final newline terminates the last line rather than adding a line.
        line_count = diff.count("\n") + int(bool(diff) and not diff.endswith("\n"))
        return (line_count, 0) if kind == "add" else (0, line_count)
    if kind != "update":
        return None
    if move_path:
        suffix = f"\n\nMoved to: {move_path}"
        if diff.endswith(suffix):
            diff = diff[:-len(suffix)]
        if not diff:
            return (0, 0)
    # Generated update patches can have file headers or start directly with a
    # hunk. Reuse the validated hunk parser; paths come from the typed change.
    lines = [line.removesuffix("\r") for line in diff.split("\n")]
    if lines and not lines[-1]:
        lines.pop()
    if diff.startswith("@@ "):
        lines = ["--- a/file", "+++ b/file", *lines]
    if not diff.startswith("diff --git "):
        lines.insert(0, "diff --git a/file b/file")
    if sum(line.startswith("diff --git ") for line in lines) != 1:
        return None
    block = _parse_diff_block(lines)
    return block.counts if not block.binary else None


def _item_paths(items: Sequence[object]) -> Iterator[OutputPath]:
    for item in items:
        root = getattr(item, "root", item)
        item_type = getattr(root, "type", None)
        status = _enum_value(getattr(root, "status", None))
        if item_type == "fileChange" and status == "completed":
            for change in getattr(root, "changes", ()):
                kind = getattr(getattr(change, "kind", None), "root", None)
                change_type = getattr(kind, "type", None)
                if change_type not in {"add", "update", "delete"}:
                    continue
                raw_path = getattr(change, "path", None)
                if change_type == "update":
                    move_path = getattr(kind, "move_path", None)
                    if isinstance(move_path, str) and move_path:
                        raw_path = move_path
                if isinstance(raw_path, str) and raw_path:
                    yield OutputPath(
                        raw_path, deleted=change_type == "delete",
                    )
        elif item_type == "imageGeneration" and status == "completed":
            saved_path = _path_value(getattr(root, "saved_path", None))
            if saved_path is not None:
                yield OutputPath(saved_path, generated_image=True)


def _enum_value(value: object) -> object:
    return getattr(value, "value", value)


def _path_value(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    root = getattr(value, "root", None)
    return root if isinstance(root, str) and root else None
