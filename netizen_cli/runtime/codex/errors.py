"""Read only public Codex exception and TurnError fields for presentation."""

import re
from enum import Enum

from openai_codex.errors import JsonRpcError, TransportClosedError
from openai_codex.types import TurnError

from ...error_text import CONNECTION_INTERRUPTED, exception_text, safe_error_text


_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.:/-]{0,95}\Z")
_NATIVE_VARIANTS = (
    "http_connection_failed",
    "response_stream_connection_failed",
    "response_stream_disconnected",
    "response_too_many_failed_attempts",
    "active_turn_not_steerable",
)


def sdk_exception_detail(error: BaseException, *, limit: int) -> str | None:
    if isinstance(error, JsonRpcError):
        detail = safe_error_text(error.message, limit=limit)
        return f"{type(error).__name__}（code={error.code}）：{detail}"
    if isinstance(error, TransportClosedError):
        return exception_text(error, limit=limit, fallback=CONNECTION_INTERRUPTED)
    return None


def _native_code(info: object) -> str | None:
    root = getattr(info, "root", info)
    value = root.value if isinstance(root, Enum) else getattr(root, "type", root)
    if isinstance(value, str) and _CODE.fullmatch(value):
        return value
    for name in _NATIVE_VARIANTS:
        variant = getattr(root, name, None)
        if variant is not None:
            code = name.split("_")[0] + "".join(
                part.title() for part in name.split("_")[1:]
            )
            status = getattr(variant, "http_status_code", None)
            if type(status) is int and 100 <= status <= 599:
                return f"{code}, HTTP {status}"
            return code
    return None


def native_turn_failure(error: object) -> RuntimeError:
    """Project only the SDK TurnError's public explanation and typed error code."""

    if not isinstance(error, TurnError):
        return RuntimeError("Codex 本轮执行失败，未提供错误说明")
    message = safe_error_text(error.message, limit=400)
    code = _native_code(error.codex_error_info)
    if code is not None:
        return RuntimeError(f"Codex 错误码 {code}：{message}")
    return RuntimeError(message)
