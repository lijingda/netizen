"""Shared privacy and size limits for user-visible exception text."""

from .turn_activity import sanitize_activity_operation_text


CONNECTION_INTERRUPTED = "与后端的连接中断，未收到确认结果"


def safe_error_text(value: str, *, limit: int) -> str:
    # A serialized payload or traceback is not a public explanation. Avoid
    # accidentally exposing one through Exception.__str__ or a native message.
    if value != "[敏感内容已隐藏]" and value.lstrip().startswith(("{", "[", "Traceback (")):
        return "错误详情不是可显示的文字说明"
    return sanitize_activity_operation_text(value, limit=limit) or "未提供错误说明"


def exception_text(error: BaseException, *, limit: int, fallback: str) -> str:
    if isinstance(error, OSError) and isinstance(error.strerror, str):
        message = error.strerror
    elif not error.args or (len(error.args) == 1 and isinstance(error.args[0], str)):
        message = str(error).strip()
    else:
        message = ""
    detail = safe_error_text(message, limit=limit) if message else fallback
    # Domain exceptions already carry actionable wording. RuntimeError is also
    # used to carry the native Turn's public explanation.
    if message and (
        type(error) is RuntimeError or type(error).__module__.startswith("netizen_cli.")
    ):
        return detail
    return f"{type(error).__name__}：{detail}"
