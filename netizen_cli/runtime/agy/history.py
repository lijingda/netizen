"""Admin-only, read-only projection of the CLI transcript (ADR 0116 §8)."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
import json
import logging
import os
from pathlib import Path
import re
import stat
from typing import BinaryIO

from ...bindings import ThreadBinding
from ...management.blocking_io import BoundedBlockingIOExecutor
from ...management_errors import ConversationReadError
from ...prompt_projection import (
    ConversationInput,
    project_conversation_image_label,
    project_conversation_input,
    project_conversation_parts,
)
from ..contracts import ActiveTurnSnapshot, NativeConversationPage, NativeConversationTurn
from .catalog import native_timestamp
from .process import AgyProcess, valid_session_id


@contextmanager
def _open_transcript(home: Path, session_id: str) -> Iterator[BinaryIO]:
    with ExitStack() as stack:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY
        directory = os.open(home, directory_flags)
        stack.callback(os.close, directory)
        for name in (".gemini", "antigravity-cli", "brain", session_id, ".system_generated", "logs"):
            directory = os.open(name, directory_flags | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open("transcript.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stream = stack.enter_context(os.fdopen(fd, "rb"))
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ConversationReadError("unavailable")
        yield stream


@dataclass(frozen=True, slots=True)
class _Step:
    index: int
    kind: str
    timestamp: int
    content: str
    media_count: int
    has_tool_calls: bool
    canceled: bool


def _decode(line: bytes) -> _Step | None:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict):
        return None
    index, kind = row.get("step_index"), row.get("type")
    timestamp = native_timestamp(row.get("created_at"))
    if (type(index) is not int or index < 0 or not isinstance(row.get("source"), str)
            or not isinstance(kind, str) or timestamp is None):
        return None
    content = row.get("content")
    media = row.get("media")
    calls = row.get("tool_calls")
    return _Step(index, kind, timestamp, content if isinstance(content, str) else "",
                 len(media) if isinstance(media, list) else 0,
                 isinstance(calls, list) and bool(calls), row.get("status") == "CANCELED")


def _request(content: str) -> str | None:
    _, begin, tail = content.partition("<USER_REQUEST>")
    if not begin:
        return None
    # A pasted close and metadata opener can follow a trailer-shaped example.
    # Only the final matching close delimits the native request.
    closes = re.finditer(r"</USER_REQUEST>(?=\s*(?:<ADDITIONAL_METADATA>|$))", tail)
    end = max((match.start() for match in closes), default=None)
    if end is None:
        return None
    return tail[:end].removeprefix("\n").removesuffix("\n")


def _project_inputs(body: str, media_count: int) -> tuple[ConversationInput, ...]:
    # agy concatenates the text blocks from execution._blocks without separators.
    # Look one label past the media count so a partial match never consumes a prefix.
    if media_count:
        decoder = json.JSONDecoder()
        labels: list[str] = []
        start = 0
        while len(labels) <= media_count and body.startswith("{", start):
            try:
                _, end = decoder.raw_decode(body, start)
            except (ValueError, RecursionError):
                break
            label = body[start:end]
            if project_conversation_image_label(label) is None:
                break
            labels.append(label)
            start = end
        if len(labels) == media_count and not body[start:start + 1].isspace():
            parts: list[tuple[str, object]] = []
            for label in labels:
                parts.extend((("text", label), ("image", None)))
            if start < len(body):
                parts.append(("text", body[start:]))
            return tuple(value for value, _ in project_conversation_parts(parts))
    return (project_conversation_input(body),)


# Larger than a complete Admin response. Never skip an undecodable large record
# and silently attribute its subsequent answers to the preceding input.
_MAX_STEP_BYTES = 32 * 1024 * 1024


def _read_page(home: Path, session_id: str, cursor: str | None, limit: int) -> NativeConversationPage:
    window: deque[NativeConversationTurn] = deque(maxlen=limit)
    has_current_input = False
    turns_seen = 0
    malformed = 0
    complete_lines = 0
    cursor_found = False
    try:
        with _open_transcript(home, session_id) as stream:
            # Inspect only the bytes present when opened. A live writer cannot
            # keep a worker occupied by appending to the file as we read.
            remaining = os.fstat(stream.fileno()).st_size
            while remaining:
                line = stream.readline(min(remaining, _MAX_STEP_BYTES + 1))
                remaining -= len(line)
                if len(line) > _MAX_STEP_BYTES:
                    while remaining and not line.endswith(b"\n"):
                        line = stream.readline(min(remaining, 64 * 1024))
                        if not line:
                            break
                        remaining -= len(line)
                    if line.endswith(b"\n"):
                        raise ConversationReadError("unavailable")
                    break
                if not line.endswith(b"\n"):
                    break
                complete_lines += 1
                step = _decode(line)
                if step is None:
                    malformed += 1
                    # The undecodable step may have started another turn.
                    has_current_input = False
                    continue
                if step.kind == "USER_INPUT":
                    turn_id = str(step.index)
                    if cursor == turn_id:
                        # Cursor points to the oldest previously returned turn.
                        # At its boundary the preceding window is complete.
                        cursor_found = True
                        break
                    body = _request(step.content)
                    inputs = () if body is None else _project_inputs(body, step.media_count)
                    window.append(NativeConversationTurn(turn_id, None, inputs, started_at=step.timestamp))
                    turns_seen += 1
                    has_current_input = True
                elif not has_current_input:
                    continue
                elif step.kind == "PLANNER_RESPONSE":
                    if step.has_tool_calls:
                        window[-1] = replace(window[-1], answer=None)
                    elif step.content.strip():
                        window[-1] = replace(window[-1], answer=step.content)
                if step.canceled:
                    window[-1] = replace(window[-1], status="interrupted")
    except FileNotFoundError:
        raise ConversationReadError("unavailable", message="没有找到记录文件") from None
    except OSError:
        raise ConversationReadError("unavailable") from None
    if malformed:
        logging.getLogger(__name__).warning("Skipped %d malformed transcript steps", malformed)
    # If the cursor has disappeared, the rolling window naturally contains the latest page.
    if not window and complete_lines and not cursor_found:
        raise ConversationReadError("unavailable", message="记录格式无法识别")
    if has_current_input and not cursor_found:
        window[-1] = replace(window[-1], latest=True)
    next_cursor = window[0].turn_id if turns_seen > limit else None
    return NativeConversationPage(session_id, tuple(reversed(window)), next_cursor,
                                  cursor_reset=cursor is not None and not cursor_found)


@dataclass(frozen=True, slots=True)
class AgyConversationRecords:
    process: AgyProcess
    file_reads: BoundedBlockingIOExecutor
    active_turn: Callable[[str], ActiveTurnSnapshot | None]

    async def read_page(self, binding: ThreadBinding, *, thread_id: str, cursor: str | None, limit: int,
                        previous_page: NativeConversationPage | None, deadline: float) -> NativeConversationPage:
        home = self.process.native_home
        if home is None or binding.native_thread_id != thread_id or not valid_session_id(thread_id):
            raise ConversationReadError("unavailable")
        if not 1 <= limit <= 10:
            raise ValueError("conversation page size must be between 1 and 10")
        page = await self.file_reads.submit(_read_page, home, thread_id, cursor, limit, deadline=deadline)
        if page.turns and page.turns[0].latest and page.turns[0].status is None:
            active = self.active_turn(binding.id)
            if active is not None and active.thread_id == thread_id:
                page = replace(page, turns=(replace(page.turns[0], status="inProgress"), *page.turns[1:]))
        return page
