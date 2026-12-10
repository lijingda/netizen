"""In-memory answers to requests which suspend one native execution."""
from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal

from .domain import FeishuScope
from .runtime.turn_start import StartedTurn


@dataclass(frozen=True, slots=True)
class RequestTarget:
    scope: FeishuScope
    execution: StartedTurn
    generation: object
    ended: asyncio.Future[None] = field(compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class PermissionOption:
    kind: str
    id: str
    label: str


@dataclass(frozen=True, slots=True)
class Approval:
    title: str
    operation: str
    content: object
    locations: object
    raw_input: object
    options: tuple[PermissionOption, ...]

    @property
    def once(self) -> tuple[PermissionOption, ...]:
        return tuple(o for o in self.options if o.kind in {"allow_once", "reject_once"})


@dataclass(frozen=True, slots=True)
class FormField:
    name: str
    label: str
    options: tuple[tuple[str, str], ...]
    other_label: str | None
    required: bool
    other_required: bool


def _field_label(spec: dict[str, Any], fallback: str) -> str:
    return "\n".join(s for s in (spec.get("title") or fallback, spec.get("description")) if s)


@dataclass(frozen=True, slots=True)
class RequestForm:
    message: str
    fields: tuple[FormField, ...]

    @classmethod
    def from_schema(cls, message: str, schema: Mapping[str, Any]) -> RequestForm | None:
        """Accept only string choices and their optional free-text companions."""
        if schema.get("type") != "object" or set(schema) - {"type", "properties", "required", "additionalProperties", "$schema"}:
            return None
        props, required = schema.get("properties"), schema.get("required", [])
        if (not isinstance(props, dict) or not props or not isinstance(required, list)
                or any(not isinstance(k, str) or k not in props for k in required)
                or not isinstance(schema.get("additionalProperties", False), bool)):
            return None
        if any(not isinstance(p, dict) or p.get("type") != "string"
               or any(not isinstance(p[k], str) for k in ("title", "description") if k in p) for p in props.values()):
            return None
        fields = []
        for name, prop in props.items():
            if not isinstance(name, str) or not name:
                return None
            if name.endswith("_other"):
                if (name[:-6] not in props or name[:-6].endswith("_other") or set(prop) - {"type", "title", "description"}
                        or name[:-6] in required and name in required):
                    return None
                continue
            choices = prop.get("oneOf")
            if not isinstance(choices, list) or not choices or set(prop) - {"type", "title", "description", "oneOf"}:
                return None
            options = []
            for choice in choices:
                if not isinstance(choice, dict) or set(choice) - {"const", "title"}:
                    return None
                value = choice.get("const")
                label = choice.get("title", value)
                if not isinstance(value, str) or not isinstance(label, str):
                    return None
                options.append((value, label))
            if len({v for v, _ in options}) != len(options):
                return None
            other = props.get(name + "_other")
            if other is not None and not isinstance(other, dict):
                return None
            fields.append(FormField(name, _field_label(prop, name), tuple(options),
                                    None if other is None else _field_label(other, "自行填写"),
                                    name in required, name + "_other" in required))
        return cls(message, tuple(fields)) if fields else None


@dataclass(frozen=True, slots=True)
class Decision:
    action: Literal["selected", "accept", "decline", "cancelled"]
    option_id: str | None = None
    answers: dict[str, str] | None = None


@dataclass(eq=False, slots=True)
class PendingRequest:
    token: str
    target: RequestTarget
    request: Approval | RequestForm
    owner_id: str | None
    opener: object | None
    decision: asyncio.Future[Decision]
    handler: asyncio.Task[Any]

    @property
    def waiting(self) -> bool:
        return not (self.target.ended.done() or self.decision.done() or self.handler.cancelling())


class BlockingRequests:
    """Selected factory gives this port to the producer only when declared."""

    def __init__(self, post: Callable[[PendingRequest, object | None, bool], Awaitable[None]]) -> None:
        self._post = post
        self._pending: dict[str, PendingRequest] = {}
        self._closed = False

    def lookup(self, token: object) -> PendingRequest | None:
        item = self._pending.get(token) if isinstance(token, str) else None
        return item if item and item.waiting else None

    def pending_targets(self, lifetime: asyncio.Future[None]) -> tuple[RequestTarget, ...]:
        """A native session can still be waiting on a request from an earlier display."""
        return tuple(dict.fromkeys(item.target for item in self._pending.values()
                                   if item.target.ended is lifetime and item.waiting))

    async def ask(self, target: RequestTarget, request: Approval | RequestForm | None, *,
                  origin: object | None, owner_id: str | None = None) -> Decision:
        if self._closed or target.ended.done():
            return Decision("cancelled")
        if request is None:
            return Decision("decline")
        if isinstance(request, Approval) and (not request.once or len({o.id for o in request.options}) != len(request.options)):
            return Decision("cancelled")
        task = asyncio.current_task()
        assert task is not None
        decision: asyncio.Future[Decision] = asyncio.get_running_loop().create_future()
        # A re-post must describe the same native request even if the producer reuses its input objects.
        item = PendingRequest(secrets.token_urlsafe(32), target, deepcopy(request), owner_id, origin, decision, task)
        self._pending[item.token] = item
        post = asyncio.create_task(self._publish(item, origin, False))
        try:
            await asyncio.wait((decision, target.ended), return_when=asyncio.FIRST_COMPLETED)
            return decision.result() if decision.done() else Decision("cancelled")
        finally:
            del self._pending[item.token]
            post.cancel()
            decision.cancel()

    async def _publish(self, item: PendingRequest, origin: object | None, repost: bool) -> None:
        if item.waiting:
            try:
                async with asyncio.timeout(15):
                    await self._post(item, origin, repost)
            except Exception as error:
                # The native request is still pending. Raw approval data stays out of logs.
                logging.getLogger(__name__).warning("request card unavailable (%s)", type(error).__name__)

    async def repost(self, target: RequestTarget, rejected_origin: object) -> None:
        for item in tuple(self._pending.values()):
            if item.target == target:
                await self._publish(item, rejected_origin, True)

    def cancel(self, target: RequestTarget) -> None:
        """The adapter settles requests when it stops, closes or deletes this exact session execution."""
        for item in self._pending.values():
            if item.target == target and item.waiting:
                item.decision.set_result(Decision("cancelled"))

    def close(self) -> None:
        self._closed = True
        for item in self._pending.values():
            if item.waiting:
                item.decision.set_result(Decision("cancelled"))

