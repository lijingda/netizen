"""Display existing session identities without changing control references."""

from __future__ import annotations

from ..backends import BackendDeclaration, CapabilityItem


def session_identity_lines(
    *, short_id: str, native_thread_id: str | None, backend: BackendDeclaration,
) -> tuple[str, str]:
    native = (
        native_thread_id
        if native_thread_id is not None
        else "尚未生成，首条消息后创建"
    )
    tools = "（跨会话工具）" if CapabilityItem.COLLABORATION_READ in backend.items else ""
    return (
        f"Netizen 会话编号（/resume）：{short_id}",
        f"{backend.native_session_label} ID{tools}：{native}",
    )
