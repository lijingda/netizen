"""Feishu adapter for exact, pending native blocking requests."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from lark_channel import InboundMessage, SendOpts

from ..backends import CapabilityItem
from ..bindings import BindingNotFound
from ..blocking_requests import Approval, Decision, PendingRequest
from ..cards import CardActionError, scope_from_fetched_card
from ..cards.blocking_requests import read_decision, request_card, submitted_card
from .app_values import _CardReplyConversation, _CardReplyTarget, _message_id, _message_turn_owner_id
from .messages import chat_kind_from_mode
from .question_inputs import CardAnswerOrigin, card_answer_sender, card_operator_identity, fetch_exact_card
from .questions import QuestionChannel
from .topics import validate_topic_message


_EXPIRED = "这张卡片已失效，请查看会话里的最新消息。"


class BlockingRequestChannel(QuestionChannel):
    def _owns_request(self, item: PendingRequest) -> bool:
        if not self._policy.supports(CapabilityItem.BLOCKING_REQUESTS) or item.target.scope.app_id != self._app_id:
            return False
        try:
            binding = self._bindings.get(item.target.execution.binding_id)
        except BindingNotFound:
            return False
        return binding.scope_key == item.target.scope.key and binding.native_thread_id == item.target.execution.thread_id

    async def _post_blocking_request(self, item: PendingRequest, origin: object | None, repost: bool) -> None:
        if not self._owns_request(item):
            item.decision.set_result(Decision("cancelled"))
            return
        mention = None
        if self._management.question_mention_enabled:
            if isinstance(item.opener, InboundMessage) and item.opener.sender.open_id:
                mention = _message_turn_owner_id(item.opener, item.opener.sender.open_id)
            elif isinstance(item.opener, CardAnswerOrigin):
                mention = item.owner_id
        try:
            card = request_card(item, mention=mention, repost=repost)
        except (ValueError, TypeError, RecursionError):
            card = None
        if card is None:
            if repost:
                return
            if isinstance(item.request, Approval):
                reject = next((o for o in item.request.once if o.kind == "reject_once"), None)
                decision = Decision("selected", option_id=reject.id) if reject else Decision("cancelled")
            else:
                decision = Decision("decline")
            item.decision.set_result(decision)
            return
        scope = item.target.scope
        if origin is None:
            dest = await self._binding_destination(item.target.execution)
            if dest is None or dest.scope != scope:
                return
            anchor = dest.anchor
        else:
            anchor = _message_id(origin)
            if not anchor or self._scope(origin) != scope or getattr(origin, "app_id", self._app_id) != self._app_id:
                return
        rule, _ = self._group_access.snapshot()
        if not rule.allows(scope.chat_id, None):
            kind = chat_kind_from_mode(await self._channel.get_chat_mode(scope.chat_id))
            if not self._group_access.snapshot()[0].allows(scope.chat_id, kind):
                return
        if not item.waiting or not self._owns_request(item):
            return
        sent = await self._channel.send(scope.chat_id, card, SendOpts(
            receive_id_type="chat_id", reply_to=anchor, reply_in_thread=bool(scope.topic_id), reply_target_gone="fail"))
        location = validate_topic_message(sent, scope.chat_id)
        if location.thread_id != scope.topic_id or location.parent_id != anchor:
            raise ValueError("request card location was not confirmed")

    async def _handle_blocking_request(self, event: Any) -> None:
        mid, chat = getattr(event, "message_id", ""), getattr(event, "chat_id", "")
        if not mid or not chat:
            return
        topic = None
        try:
            value = event.action.value
            registry = self.blocking_requests
            item = registry.lookup(value.get("token")) if registry is not None else None
            if not self._policy.supports(CapabilityItem.BLOCKING_REQUESTS) or registry is None:
                raise CardActionError("当前实例不支持这类请求。")
            async with asyncio.timeout(30) as verification:
                fetched = await fetch_exact_card(self._channel, mid)
                if fetched is None:
                    raise CardActionError("无法核实卡片的位置，请从原卡片提交。")
                kind = chat_kind_from_mode(await self._channel.get_chat_mode(chat))
                try:
                    scope = scope_from_fetched_card(app_id=self._app_id, callback_chat_id=chat, fetched_message=fetched, chat_type=kind)
                except CardActionError as error:
                    raise CardActionError("无法核实卡片的位置，请从原卡片提交。") from error
                topic = scope.topic_id
                if item is None:
                    raise CardActionError(_EXPIRED)
                if kind not in {"group", "p2p"} or getattr(event, "app_id", self._app_id) != self._app_id:
                    raise CardActionError("请回到原会话，从请求卡片提交。")
                actor = card_operator_identity(event.operator)
            name = actor.get("display_name")
            if not name:
                # Attribution uses the time left after verifying the original card.
                try:
                    async with asyncio.timeout_at(verification.when()):
                        sender = await card_answer_sender(self._channel, chat, event.operator)
                        name = sender.get("display_name")
                except Exception:
                    pass
            if scope != item.target.scope:
                raise CardActionError("请回到原会话，从请求卡片提交。")
            if (registry.lookup(item.token) is not item or not self._owns_request(item)
                    or not self._group_access.snapshot()[0].allows(chat, kind)):
                raise CardActionError(_EXPIRED)
            binding = self._bindings.active_binding(scope.key)
            if binding is None or binding.id != item.target.execution.binding_id:
                raise CardActionError("请通过 /sessions 切回发出请求的会话，再提交卡片。")
            decision = read_decision(item.request, value, getattr(event.action, "form_value", None))
            receipt = submitted_card(item.request, decision, name if name and name.strip() != actor["open_id"] else None)
            item.decision.set_result(decision)
        except CardActionError as error:
            notice = str(error)
        except Exception as error:
            logging.getLogger(__name__).warning("request card callback unavailable (%s)", type(error).__name__)
            notice = "无法核实这次提交，请回到原卡片重试。"
        else:
            if await self._safe_update_card(mid, receipt):
                return
            notice = "已提交你的选择，原卡片未确认更新。后续进展请查看会话消息。"
        await self._reply_to_origin(_CardReplyTarget(mid, mid, chat, _CardReplyConversation(topic)), notice)

