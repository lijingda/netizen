"""Decode completed assistant answer items from the Codex Turn stream or terminal."""

from collections.abc import Iterable

from openai_codex.generated.v2_all import AgentMessageThreadItem, ThreadItem

from ...partial_answers import PartialAnswer
from .native_values import _is_async_delivery


def project_partial_answer(
    item: object, *, thread_id: str, turn_id: str,
) -> PartialAnswer | None:
    """Project only a completed typed assistant answer, without Activity truncation.

    Native async user messages without questions join partial answers; async
    questions keep their own card.
    """

    if type(item) is not AgentMessageThreadItem:
        return None
    if getattr(item.phase, "value", item.phase) != "partial_answer" and (
        not _is_async_delivery(item) or item.questions
    ):
        return None
    if not isinstance(item.text, str) or not item.text.strip():
        return None
    return PartialAnswer(thread_id, turn_id, item.id, item.text)


def partial_answers_from_items(
    items: Iterable[object], *, thread_id: str, turn_id: str,
) -> tuple[PartialAnswer, ...]:
    """Read completed exact-Turn items; callers establish terminal authority."""

    result: list[PartialAnswer] = []
    seen: set[str] = set()
    for item in items:
        if type(item) is not ThreadItem:
            continue
        answer = project_partial_answer(item.root, thread_id=thread_id, turn_id=turn_id)
        if answer is not None and answer.item_id not in seen:
            result.append(answer)
            seen.add(answer.item_id)
    return tuple(result)
