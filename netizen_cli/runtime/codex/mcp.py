"""Decode the Codex App Server's per-call caller metadata."""

import json
from typing import Any

from ...mcp_callers import CallerIdentity, CallerUse


def native_thread_id(meta: dict[str, Any] | None, *, require_turn_thread: bool = False) -> str | None:
    """Read only native per-call metadata, never arguments or connection state."""
    if meta is None:
        return None
    if not isinstance(meta, dict):
        raise ValueError("Invalid native call metadata")
    thread_id = meta.get("threadId")
    other_id = _native_turn_metadata(meta).get("thread_id")
    if require_turn_thread and other_id is None:
        raise ValueError("Missing native turn metadata Thread ID")
    for value in (thread_id, other_id):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError("Invalid native Thread ID")
    if thread_id is not None and other_id is not None and thread_id != other_id:
        raise ValueError("Conflicting native Thread IDs")
    # The second metadata form is a cross-check, not an alternative source.
    return thread_id


def native_turn_id(meta: dict[str, Any] | None) -> str | None:
    """Read the physical Turn from native per-call metadata, with Thread cross-checks."""
    native_thread_id(meta)
    turn_id = _native_turn_metadata(meta).get("turn_id")
    if turn_id is not None and (not isinstance(turn_id, str) or not turn_id.strip()):
        raise ValueError("Invalid native Turn ID")
    return turn_id


def native_subagent_kind(meta: dict[str, Any] | None) -> str | None:
    """Read Codex's caller classification, never a model-supplied argument."""
    kind = _native_turn_metadata(meta).get("subagent_kind")
    if kind is not None and (not isinstance(kind, str) or not kind.strip()):
        raise ValueError("Invalid native subagent kind")
    return kind


def _native_turn_metadata(meta: dict[str, Any] | None) -> dict[str, Any]:
    if meta is None:
        return {}
    turn_metadata = meta.get("x-codex-turn-metadata")
    if isinstance(turn_metadata, str):
        turn_metadata = json.loads(turn_metadata)
    if turn_metadata is not None and not isinstance(turn_metadata, dict):
        raise ValueError("Invalid native turn metadata")
    return turn_metadata or {}


def codex_caller(meta: object, use: CallerUse) -> CallerIdentity:
    if meta is not None and not isinstance(meta, dict):
        raise ValueError("Invalid native call metadata")
    if use == "report_run_outcome" and not isinstance(meta, dict):
        raise ValueError("Missing native call metadata")
    session = native_thread_id(meta, require_turn_thread=use == "report_run_outcome")
    if use in {"session", "schedule"} or (use == "suppress_reply" and not session):
        return CallerIdentity(session)
    if use == "report_run_outcome":
        turn = native_turn_id(meta)
        child = bool(session and turn and native_subagent_kind(meta) is not None)
        return CallerIdentity(session, child, turn)
    child = native_subagent_kind(meta) is not None
    turn = native_turn_id(meta) if use == "suppress_reply" and not child else None
    return CallerIdentity(session, child, turn)
