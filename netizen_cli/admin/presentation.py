"""Pure Admin response projections over shared management facts."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime
from enum import Enum
from typing import Any
from zoneinfo import ZoneInfo

from ..backends import BackendPolicy, CapabilityItem
from ..feishu_links import chat_open_url
from ..feishu_links import topic_open_url as _topic_open_url  # noqa: F401 - re-exported for admin.web
from ..runtime.contracts import (
    ReleaseDisposition,
    StopDisposition,
)
from ..management import BindingStatusProjection, ChatLabel


def _chat_open_url(chat: ChatLabel) -> str:
    return chat_open_url(
        chat.chat_id,
        p2p_target_open_id=(chat.p2p_target_open_id if chat.chat_mode == "p2p" else None),
    )


def _chat_label_json(chat: ChatLabel) -> dict[str, object]:
    return {
        "chatId": chat.chat_id,
        "chatLabel": chat.display_name,
        "chatLabelResolved": chat.resolved,
        "chatMode": chat.chat_mode,
        "chatType": chat.chat_type,
        "chatOpenUrl": _chat_open_url(chat),
    }


def _schedule_plan_json(plan: dict[str, Any], chat: ChatLabel) -> dict[str, Any]:
    rule = plan.get("schedule")
    local_at = None
    local_end_at = None
    if rule and rule["kind"] == "once":
        local_at = datetime.fromisoformat(rule["at"]).astimezone(
            ZoneInfo(rule["timezone"]),
        ).replace(tzinfo=None).isoformat(timespec="minutes")
    if rule and rule.get("end_at"):
        local_end_at = datetime.fromisoformat(rule["end_at"]).astimezone(
            ZoneInfo(rule["timezone"]),
        ).replace(tzinfo=None).isoformat(timespec="minutes")
    return {**plan, "once_local_at": local_at, "end_local_at": local_end_at, "chat": {
        "chatId": chat.chat_id,
        "chatLabel": chat.display_name,
        "chatLabelResolved": chat.resolved,
        "chatMode": chat.chat_mode,
        "chatType": chat.chat_type,
        "chatOpenUrl": _chat_open_url(chat),
    }}


def _jsonable(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {
            key: _jsonable(item)
            for key, item in asdict(value).items()
        }
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    raise TypeError(f"unsupported JSON projection: {type(value).__name__}")


def _runtime_binding_json(status: BindingStatusProjection, policy: BackendPolicy) -> dict[str, object]:
    snapshot = status.snapshot
    turn = snapshot.turn
    goal = snapshot.goal
    lifecycle = snapshot.lifecycle
    subscription = snapshot.subscription if policy.supports(CapabilityItem.SUBSCRIPTION_STATUS) else None
    usage = snapshot.context_window_usage if policy.supports(CapabilityItem.CONTEXT_USAGE) else None
    return {
        "bindingId": snapshot.binding_id,
        "activityRevision": snapshot.activity_revision,
        "primaryStatus": status.primary_status,
        "primaryStatusResolution": status.primary_status_resolution.value,
        "subscriptionState": (
            status.subscription_state.value
            if policy.supports(CapabilityItem.SUBSCRIPTION_STATUS) and status.subscription_state is not None
            else None
        ),
        "turn": (
            {
                "threadId": turn.thread_id,
                "turnId": turn.turn_id,
                "state": turn.state.value,
            }
            if turn is not None
            else None
        ),
        "goal": (
            {
                "threadId": goal.thread_id,
                "logicalTurnId": goal.logical_turn_id,
                "state": goal.state.value,
            }
            if goal is not None
            else None
        ),
        "compacting": snapshot.compacting,
        "lifecycle": (
            {
                "threadId": lifecycle.thread_id,
                "state": lifecycle.state.value,
            }
            if lifecycle is not None
            else None
        ),
        "subscription": (
            {
                "threadId": subscription.thread_id,
                "state": subscription.state.value,
                "releaseInSeconds": subscription.release_in_seconds,
            }
            if subscription is not None
            else None
        ),
        "contextWindow": (
            {
                "usedTokens": usage.used_tokens,
                "contextWindowTokens": usage.context_window_tokens,
            }
            if usage is not None
            else None
        ),
    }


def _stop_disposition_message(disposition: StopDisposition) -> str:
    return disposition.unconfirmed_notice or {
        StopDisposition.NOT_RUNNING: "该会话当前没有运行任务。",
        StopDisposition.REQUESTED: (
            "已请求中断这一轮 Codex 任务；确认终态前仍会显示为停止中。"
        ),
        StopDisposition.STOPPING: (
            "该会话正在停止；已再次尝试完成中断与终端清理。"
        ),
        StopDisposition.COMPACTING: (
            "该会话正在压缩，当前没有已验证的安全取消能力。"
        ),
        StopDisposition.GOAL_REQUESTED: (
            "已请求暂停 Goal 并中断当前物理 Turn。"
        ),
        StopDisposition.GOAL_STOPPING: "该 Goal 正在暂停。",
        StopDisposition.EXTERNAL_GOAL: (
            "这是外部 active Goal，当前无法安全重挂并暂停。"
        ),
    }[disposition]


def _release_disposition_message(disposition: ReleaseDisposition) -> str:
    return {
        ReleaseDisposition.NOT_MATERIALIZED: (
            "该会话尚未开始，没有 Codex 会话订阅可释放。"
        ),
        ReleaseDisposition.NOT_SUBSCRIBED: (
            "本进程当前没有该 Thread 的订阅；会话与 Codex 历史均保留。"
        ),
        ReleaseDisposition.RELEASED: (
            "已取消本进程对该 Thread 的订阅；会话与 Codex 历史均保留，"
            "下次消息仍会 resume 同一 Thread。"
        ),
    }[disposition]


def _runtime_side_json(snapshot: Any) -> dict[str, object]:
    return {
        "sideId": snapshot.side_id,
        "parentBindingId": snapshot.parent_binding_id,
        "threadId": snapshot.thread_id,
        "state": snapshot.state.value,
        "sessionState": snapshot.state.value,
        "revision": snapshot.revision,
        "turnId": snapshot.turn_id,
        "turnState": (
            snapshot.turn_state.value if snapshot.turn_state is not None else None
        ),
    }


def _side_parent_json(item: Any) -> dict[str, object]:
    metadata = item.parent_metadata
    title = None
    if item.parent_binding is not None:
        if item.parent_binding.native_thread_id is None:
            title = "新会话"
        elif metadata is None:
            title = "会话信息暂不可用"
        else:
            title = (
                " ".join((metadata.name or "").split())
                or " ".join((metadata.preview or "").split())
                or "未命名会话"
            )[:120]
    return {
        "bindingId": item.record.side_topic.parent_binding_id,
        "title": title,
        "available": item.parent_binding is not None,
    }


def _project_result(request_id: str, project: Any) -> dict[str, object]:
    return {
        "requestId": request_id,
        "alias": project.alias,
        "cwd": str(project.cwd),
        "enabled": project.enabled,
        "revision": project.revision,
    }


def _binding_result(request_id: str, binding: Any) -> dict[str, object]:
    return {
        "requestId": request_id,
        "bindingId": binding.id,
        "scopeKey": binding.scope_key,
        "current": binding.active,
        "nativeThreadId": binding.native_thread_id,
    }
