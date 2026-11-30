"""Keyset positions bound to a query and a bounded result projection."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
from collections.abc import Sequence
from typing import Any

from .errors import WorkItemError

MAX_RESULT_BYTES = 16_000
_KEY = secrets.token_bytes(32)


def canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def text_content(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def result_size(value: dict[str, Any]) -> int:
    # Include JSON escaping and the MCP text copy when choosing page membership.
    wire = {"content": [{"type": "text", "text": text_content(value)}],
            "structuredContent": value, "isError": "error" in value}
    return len(canonical(wire))


class PageCursor:
    def __init__(self, filters: object):
        self._filters = hashlib.sha256(canonical(filters)).digest()

    def encode(self, key: tuple[object, ...]) -> str:
        payload = canonical(key)
        signature = hmac.digest(_KEY, self._filters + payload, "sha256")
        return base64.urlsafe_b64encode(signature + payload).decode("ascii")

    def decode(self, cursor: str | None) -> tuple[Any, ...] | None:
        if cursor is None:
            return None
        try:
            if not isinstance(cursor, str) or len(cursor) > 2048:
                raise ValueError
            raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
            if base64.urlsafe_b64encode(raw).decode("ascii") != cursor:
                raise ValueError
            signature, payload = raw[:32], raw[32:]
            if not hmac.compare_digest(signature, hmac.digest(_KEY, self._filters + payload, "sha256")):
                raise ValueError
            return tuple(json.loads(payload))
        except (ValueError, binascii.Error):
            raise WorkItemError("invalid_cursor", "Use the cursor from this query with the same filters.") from None


def add_page(result: dict[str, Any], rows: Sequence[tuple[dict[str, Any], tuple[object, ...]]],
             entries: str, next_key: str, cursor: PageCursor, limit: int, budget: int | None) -> None:
    selected: list[dict[str, Any]] = []
    result.update({entries: selected, next_key: None})
    for index, (item, key) in enumerate(rows[:limit]):
        previous = result[next_key]
        selected.append(item)
        result[next_key] = cursor.encode(key) if index + 1 < len(rows) else None
        if budget is not None and result_size(result) > budget:
            selected.pop()
            result[next_key] = previous
            if not selected:
                raise WorkItemError("response_too_large", "An entry exceeds the tool response limit.")
            break

