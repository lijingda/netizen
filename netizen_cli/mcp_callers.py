"""Caller facts captured from trusted metadata on one MCP call."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class CallerIdentity:
    """An absent role or execution fact cannot authorize a tool that requires it."""

    session_id: str | None
    is_child: bool | None = None
    execution_id: str | None = None

    def __post_init__(self) -> None:
        for value in (self.session_id, self.execution_id):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError("Invalid native caller identity")


CallerUse = Literal["session", "schedule", "work_item", "suppress_reply", "report_run_outcome"]
CallerDecoder = Callable[[object, CallerUse], CallerIdentity]
