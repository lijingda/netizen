"""Translate typed ACP execution updates to the shared, bounded Activity window."""

from __future__ import annotations

from copy import deepcopy
from time import time

from acp import schema

from ...activity_accumulator import ActivityAccumulator
from ...bindings import BindingTaskFeedback
from ...process_activity import ProcessActivityWindow
from ...progress_card_settings import MAX_OPERATION_ROWS
from ...turn_activity import (
    ACTIVITY_PLAN_LIMIT, ACTIVITY_TEXT_HARD_LIMIT, TurnActivityEvent, TurnActivityKind, TurnActivityStatus,
    TurnPlanStepSnapshot, TurnPlanStepState, sanitize_activity_text,
)


ExecutionUpdate = (schema.AgentMessageChunk | schema.AgentThoughtChunk | schema.ToolCallStart
                   | schema.ToolCallProgress | schema.AgentPlanUpdate | schema.AgentPlanContentUpdate
                   | schema.AgentPlanRemovedUpdate)

_PLAN_STATES = {"pending": TurnPlanStepState.PENDING, "in_progress": TurnPlanStepState.IN_PROGRESS,
                "completed": TurnPlanStepState.COMPLETED}


class SegmentActivity:
    def __init__(self, feedback: BindingTaskFeedback, *, background: bool) -> None:
        self.feedback = feedback
        self.background = background
        self.window = ActivityAccumulator()
        if not feedback.progress_card_enabled:
            self.window.process_window = ProcessActivityWindow(time)
        self._chunks: list[str] = []
        self._preview = ""
        self._number = 0
        self._timestamp = 0
        self._text_open = False
        self._tools: dict[str, tuple[TurnActivityKind, TurnActivityStatus]] = {}
        # An active tool may outlive the bounded window of displayed operations.
        self.running_tools: set[str] = set()

    @property
    def answer(self) -> str | None:
        return "".join(self._chunks).strip() or None

    def _commentary(self, window: ActivityAccumulator) -> None:
        settings = self.feedback.progress_card_settings
        assert settings is not None
        text = sanitize_activity_text(self._preview.strip() if self.background else self.answer or "",
                                      limit=settings.commentary_max_chars)
        if text:
            # Process messages pin published rows. A longer runless preview replaces
            # its old row in the snapshot, without mutating a published row's text.
            key = f"text:{self._number}:{hash(text)}"
            window.observe((TurnActivityEvent(key, TurnActivityKind.COMMENTARY, TurnActivityStatus.COMPLETED,
                                              self._timestamp, text),), self.feedback)

    def snapshot_window(self) -> ActivityAccumulator:
        if self.background and self._text_open:
            window = deepcopy(self.window)
            self._commentary(window)
            return window
        return self.window

    def _end_text(self) -> None:
        if self._text_open:
            self._commentary(self.window)
            self._text_open = False

    def close(self, *, answer_as_result: bool) -> None:
        if not answer_as_result:
            self._end_text()
        self.window.close()

    def update(self, event: ExecutionUpdate) -> None:
        now = int(time() * 1000)
        if isinstance(event, schema.AgentMessageChunk) and isinstance(event.content, schema.TextContentBlock):
            if not event.content.text:
                return
            if not self._text_open:
                self._chunks = []
                self._preview = ""
                self._number += 1
                self._timestamp = now
                self._text_open = True
            self._chunks.append(event.content.text)
            if self.background:
                remaining = ACTIVITY_TEXT_HARD_LIMIT + 1 - len(self._preview)
                chunk = event.content.text if self._preview else event.content.text.lstrip()
                self._preview += chunk[:remaining]
            return

        self._end_text()
        if isinstance(event, (schema.ToolCallStart, schema.ToolCallProgress)):
            # ACP progress frames are patches. Keep only the last bounded, safe projection.
            kind, state = self._tools.pop(event.tool_call_id, (TurnActivityKind.TOOL, TurnActivityStatus.IN_PROGRESS))
            if event.kind:
                kind = {"execute": TurnActivityKind.COMMAND, "edit": TurnActivityKind.FILE_CHANGE}.get(
                    event.kind, TurnActivityKind.TOOL)
            if event.status:
                state = {"completed": TurnActivityStatus.COMPLETED, "failed": TurnActivityStatus.FAILED}.get(
                    event.status, TurnActivityStatus.IN_PROGRESS)
            self._tools[event.tool_call_id] = kind, state
            if self.background and (isinstance(event, schema.ToolCallStart) or event.status is not None):
                if state is TurnActivityStatus.IN_PROGRESS:
                    self.running_tools.add(event.tool_call_id)
                else:
                    self.running_tools.discard(event.tool_call_id)
            if len(self._tools) > MAX_OPERATION_ROWS:
                del self._tools[next(iter(self._tools))]
            self.window.observe((TurnActivityEvent("tool:" + event.tool_call_id, kind, state, now),), self.feedback)
        elif isinstance(event, (schema.AgentPlanUpdate, schema.AgentPlanContentUpdate, schema.AgentPlanRemovedUpdate)):
            entries = (event.entries if isinstance(event, schema.AgentPlanUpdate) else event.plan.entries
                       if isinstance(event, schema.AgentPlanContentUpdate) and isinstance(event.plan, schema.PlanUpdateItems)
                       else [])
            self.window.apply_plan(tuple(
                TurnPlanStepSnapshot(text, _PLAN_STATES[entry.status]) for entry in entries[:ACTIVITY_PLAN_LIMIT]
                if (text := sanitize_activity_text(entry.content))
            ), self.feedback)

