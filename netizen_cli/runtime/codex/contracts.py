"""Codex runtime outcomes and completion callback."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..contracts import (
    CompactionOutcome, GoalOutcome, SideLifecycleOutcome, SideTurnOutcome,
    ThreadActivityDiscardedOutcome, TurnObservationUnavailableOutcome, TurnOutcome,
)


RuntimeOutcome = (
    TurnOutcome
    | TurnObservationUnavailableOutcome
    | ThreadActivityDiscardedOutcome
    | CompactionOutcome
    | GoalOutcome
    | SideTurnOutcome
    | SideLifecycleOutcome
)


CompletionHandler = Callable[[RuntimeOutcome], Awaitable[None]]
