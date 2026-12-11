"""Interactive cards for a live approval or form. Native details are literal text."""
from __future__ import annotations

import json
from typing import Any

from lark_channel import OutboundCard

from ..blocking_requests import Approval, Decision, PendingRequest, RequestForm
from ..completion_mention import valid_completion_mention_user_id
from .callbacks import CardActionError, card_element_count, _builder, _callback_button, _plain, _plain_text
from .questions import numbered_suggestions, question_choices
from .reply import TURN_FILE_CARD_JSON_LIMIT_BYTES


KIND = "netizen_blocking_request"


def _fits(card: dict[str, Any]) -> bool:
    return len(json.dumps(card, ensure_ascii=False).encode("utf-8")) <= TURN_FILE_CARD_JSON_LIMIT_BYTES


def _approval_details(request: Approval) -> str:
    def text(value: object) -> str:
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    return "\n\n".join(f"{label}\n{text(value)}" for label, value in (
        ("操作", request.title), ("类型", request.operation), ("内容", request.content),
        ("涉及的位置", request.locations), ("原始参数", json.dumps(request.raw_input, ensure_ascii=False, indent=2)),
        ("选项", "\n".join(f"{i + 1}. {o.label}" for i, o in enumerate(request.once)))))


def request_card(item: PendingRequest, *, mention: str | None, repost: bool) -> OutboundCard | None:
    request = item.request
    payload = {"kind": KIND, "token": item.token}
    builder = _builder("请确认操作" if isinstance(request, Approval) else "请填写表单",
                       "请查看详情后作出选择" if isinstance(request, Approval) else "填好后一起提交")
    if user := valid_completion_mention_user_id(mention):
        builder.markdown(f"<at id={user}></at>")
    if repost:
        builder.raw(_plain("请先处理这张卡片，也可以发送 /stop 停止当前任务。"))
    if isinstance(request, Approval):
        options = request.once
        details = _approval_details(request)
        builder.raw(_plain(details))
        for i, option in enumerate(options):
            label = "允许这一次" if option.kind == "allow_once" else "拒绝这一次"
            builder.raw(_callback_button(label=f"{i + 1}. {label}",
                                         value={**payload, "choice": str(i)}))
        card = builder.to_dict()
        if not _fits(card):
            row = card["body"]["elements"][-len(options)-1]["text"]
            # Count characters removed from the literal body; measure the complete encoded card.
            low, high = 0, min(len(details), TURN_FILE_CARD_JSON_LIMIT_BYTES)
            def clipped(n: int) -> str:
                return f"{details[:n]}\n…（已省略 {len(details) - n} 个字符）"
            while low < high:
                mid = (low + high + 1) // 2
                row["content"] = clipped(mid)
                if _fits(card):
                    low = mid
                else:
                    high = mid - 1
            row["content"] = clipped(low)
    else:
        builder.raw(_plain(request.message))
        elements: list[dict[str, Any]] = []
        for i, field in enumerate(request.fields):
            elements.append(_plain(field.label))
            free = field.other_label is not None and not field.required
            labels = tuple(label for _, label in field.options)
            options_ui = question_choices(labels, free=free)
            if not field.other_required:
                elements.append(_plain("\n".join(numbered_suggestions(labels))))
            if free:
                elements.append({"tag": "input", "name": f"text{i}", "label": _plain_text(field.other_label or "自行填写"),
                                 "required": field.other_required, "input_type": "text", "width": "fill"})
            if not field.other_required:
                if len(options_ui) > 100:
                    return None
                elements.append({"tag": "select_static", "name": f"choice{i}", "options": options_ui,
                                 "required": field.required, "placeholder": _plain_text("请选择"), "width": "fill",
                                 **({"initial_option": "free"} if free else {})})
                if free:
                    elements.append(_plain("要使用建议，请清空输入框并切换到对应选项。"))
        submit = _callback_button(label="提交回答", value=payload, style="primary_filled")
        elements.append(dict(submit, name="submit_answers", form_action_type="submit"))
        builder.raw({"tag": "form", "name": KIND, "elements": elements})
        card = builder.to_dict()
        card["config"]["width_mode"] = "compact"
    return OutboundCard(card=card) if _fits(card) and card_element_count(card) <= 200 else None


def submitted_card(request: Approval | RequestForm, decision: Decision, actor_name: str | None) -> OutboundCard:
    def clip(text: str, limit: int) -> str:
        return text if len(text) <= limit else text[:limit - 1] + "…"

    if isinstance(request, Approval):
        option = next(option for option in request.once if option.id == decision.option_id)
        action = "允许这一次" if option.kind == "allow_once" else "拒绝这一次"
        rows = [clip(request.title, 160), f"{action}（{clip(option.label, 160)}）"]
    else:
        rows = [clip(request.message, 160)]
        answers = decision.answers or {}
        for field in request.fields:
            if field.name in answers:
                answer = dict(field.options)[answers[field.name]]
            elif field.name + "_other" in answers:
                answer = answers[field.name + "_other"]
            else:
                continue
            rows.append(f"{clip(field.label, 120)}：{clip(answer, 240)}")
    builder = _builder("已提交", f"提交人：{clip(actor_name, 128)}" if actor_name else "", template="green")
    builder.raw(_plain(clip("\n".join(rows), 1600)))
    builder.raw(_plain("后续进展请查看会话消息。"))
    card = builder.to_dict()
    card["config"]["width_mode"] = "compact"
    return OutboundCard(card=card)


def read_decision(request: Approval | RequestForm, value: dict[str, Any], form: Any) -> Decision:
    expected = {"kind", "token", "choice"} if isinstance(request, Approval) else {"kind", "token"}
    if set(value) != expected or value.get("kind") != KIND:
        raise CardActionError("卡片内容无效，请使用原卡片。")
    if isinstance(request, Approval):
        for i, option in enumerate(request.once):
            if value.get("choice") == str(i) and not form:
                return Decision("selected", option_id=option.id)
        raise CardActionError("选项无效，请在原卡片上重新选择。")
    if not isinstance(form, dict):
        raise CardActionError("无法读取表单，请重新填写。")
    answers: dict[str, str] = {}
    remaining = dict(form)
    for i, field in enumerate(request.fields):
        selected, text = remaining.pop(f"choice{i}", ""), remaining.pop(f"text{i}", "")
        if not isinstance(selected, str) or not isinstance(text, str):
            raise CardActionError("无法读取回答，请重新填写。")
        if field.other_required or selected == "free" or (not selected and text):
            if not field.other_label or field.required or (field.other_required and (selected or not text.strip())):
                raise CardActionError("请检查自行填写的回答。")
            if text.strip():
                answers[field.name + "_other"] = text
        elif text:
            raise CardActionError("建议选项和自行填写只能选一种。")
        elif selected:
            selections = {str(n): v for n, (v, _) in enumerate(field.options)}
            if selected not in selections:
                raise CardActionError("选项无效，请重新选择。")
            answers[field.name] = selections[selected]
        elif field.required:
            raise CardActionError("还有必填问题没有回答。")
    if remaining:
        raise CardActionError("表单中的问题不匹配，请使用原卡片。")
    return Decision("accept", answers=answers)

