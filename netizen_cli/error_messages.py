"""Bounded, credential-filtered explanations for user-visible failures.

Only explicit exception causes and public native error fields are projected.
RPC data, native additional details, traceback and arbitrary object reprs are
not user-facing error messages.
"""

from __future__ import annotations

from pydantic import ValidationError

from .error_text import CONNECTION_INTERRUPTED, exception_text
from .runtime.codex_errors import native_turn_failure as native_turn_failure, sdk_exception_detail


def _describe_one(error: BaseException, *, limit: int) -> str:
    if isinstance(error, ValidationError):
        # Pydantic's text and even error locations/types may contain input data
        # or custom-validator details; only the validation count is safe here.
        return (
            f"ValidationError：数据格式不符合预期（{error.error_count()} 处校验错误）"
        )
    native_detail = sdk_exception_detail(error, limit=limit)
    if native_detail is not None:
        return native_detail
    if isinstance(error, TimeoutError):
        fallback = "请求超时，未收到确认结果"
    elif isinstance(error, ConnectionError):
        fallback = CONNECTION_INTERRUPTED
    else:
        fallback = "未提供错误说明"
    return exception_text(error, limit=limit, fallback=fallback)


def describe_error(error: BaseException, *, limit: int = 500) -> str:
    """Keep operation context and its explicit underlying cause within a bound."""

    if limit < 1:
        return ""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(chain) < 8:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__
    outer = _describe_one(chain[0], limit=limit)
    if len(chain) == 1:
        return _bounded(outer, limit)
    underlying = _describe_one(chain[-1], limit=limit)
    if underlying == outer:
        return _bounded(underlying, limit)
    # Reserve space for the underlying reason, even when a wrapper is verbose.
    context = _bounded(outer, min(180, max(1, limit // 3)))
    return _bounded(f"{context}；原因：{underlying}", limit)


def _bounded(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"
