"""Translate typed ACP blocking requests and the corresponding one-shot answers."""

from acp import schema

from ...blocking_requests import Approval, Decision, PermissionOption, RequestForm


def approval(tool: schema.ToolCallUpdate, options: list[schema.PermissionOption]) -> Approval:
    return Approval(
        tool.title or tool.name or tool.tool_call_id, tool.kind or "",
        [c.model_dump(mode="json", by_alias=True, exclude_unset=True) for c in tool.content or ()],
        [p.model_dump(mode="json", by_alias=True, exclude_unset=True) for p in tool.locations or ()],
        tool.raw_input, tuple(PermissionOption(o.kind, o.option_id, o.name) for o in options),
    )


def permission_answer(decision: Decision) -> schema.RequestPermissionResponse:
    if decision.action == "selected" and decision.option_id is not None:
        return schema.RequestPermissionResponse(outcome=schema.AllowedOutcome(outcome="selected", option_id=decision.option_id))
    return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome(outcome="cancelled"))


def form(message: str, mode: schema.ElicitationFormSessionMode) -> RequestForm | None:
    return RequestForm.from_schema(message, mode.requested_schema.model_dump(by_alias=True, exclude_unset=True))


def form_answer(decision: Decision) -> schema.CreateElicitationResponse:
    if decision.action == "accept" and decision.answers is not None:
        return schema.AcceptElicitationResponse(action="accept", content={**decision.answers})
    if decision.action == "cancelled":
        return schema.CancelElicitationResponse(action="cancel")
    return schema.DeclineElicitationResponse(action="decline")
