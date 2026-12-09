"""Stable, completed answer fragments kept only for the active reply lifetime."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PartialAnswer:
    thread_id: str
    turn_id: str
    item_id: str
    text: str

    def __post_init__(self) -> None:
        for value in (self.thread_id, self.turn_id, self.item_id):
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise ValueError("partial answer requires exact Thread, Turn and item IDs")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("partial answer text must not be empty")


def project_partial_answer(
    item: object, *, thread_id: str, turn_id: str,
) -> PartialAnswer | None:
    from .runtime.codex_partials import project_partial_answer as decode_item

    return decode_item(item, thread_id=thread_id, turn_id=turn_id)


def partial_answers_from_items(
    items: Iterable[object], *, thread_id: str, turn_id: str,
) -> tuple[PartialAnswer, ...]:
    from .runtime.codex_partials import partial_answers_from_items as decode_items

    return decode_items(items, thread_id=thread_id, turn_id=turn_id)
