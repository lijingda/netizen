"""Explicit Codex inputs for tests of shared operations and scheduled forms."""

from functools import partial

from netizen_cli.backends import BackendPolicy, CapabilityItem
from netizen_cli.cards import scheduled
from netizen_cli.session_settings import SessionFormView


CODEX_POLICY = BackendPolicy("codex")
CODEX_FORM = SessionFormView.from_operations(
    CODEX_POLICY.allows,
    inherited_source=CODEX_POLICY.inherited_model_label,
    backend_name=CODEX_POLICY.display_name,
    catch_up=CODEX_POLICY.supports(CapabilityItem.CATCH_UP),
)

decode_schedule_action = partial(scheduled.decode_schedule_action, form_view=CODEX_FORM)
schedule_form_card = partial(scheduled.schedule_form_card, form_view=CODEX_FORM)
