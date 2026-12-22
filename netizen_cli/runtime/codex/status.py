"""Assemble Codex management reads and project native observations for status displays."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, TypedDict

from ...backends import BackendPolicy, CapabilityItem
from ...bindings import ThreadBinding
from ...model_settings import ModelCatalogError, effort_label
from ...session_providers import ExactThreadRecords, SessionDirectory, StatusSource
from ...session_views import Availability, ContextUsageField, ModelStatusFields, SessionField
from ..contracts import BindingRuntimeSnapshot

if TYPE_CHECKING:
    from .runtime import CodexRuntime


logger = logging.getLogger("netizen_cli.channel_app")


class CodexReadProviders(TypedDict):
    directory: SessionDirectory
    status_source: StatusSource
    conversation_records: ExactThreadRecords


def codex_read_providers(runtime: CodexRuntime, policy: BackendPolicy) -> CodexReadProviders:
    return CodexReadProviders(
        directory=SessionDirectory.ordered_catalog(lambda **kw: runtime.thread_catalog_page(**kw), lambda thread: runtime.thread_summary(thread)),
        status_source=codex_status_source(runtime, policy),
        conversation_records=ExactThreadRecords(lambda thread, **kw: runtime.thread_conversation_exact(thread, **kw)),
    )


def codex_status_source(runtime: CodexRuntime, policy: BackendPolicy) -> StatusSource:
    def snapshot(binding_id: str) -> BindingRuntimeSnapshot:
        return runtime.binding_runtime_snapshot(
            binding_id, include_goal=policy.supports(CapabilityItem.GOAL), include_compaction=policy.supports(CapabilityItem.COMPACT),
            include_context=policy.supports(CapabilityItem.CONTEXT_USAGE),
            include_subscription=policy.supports(CapabilityItem.SUBSCRIPTION_STATUS) or policy.supports(CapabilityItem.RELEASE),
        )

    async def model_status(binding: ThreadBinding) -> ModelStatusFields:
        configured = binding.turn_settings

        def fields(model: str | None, effort: str | None, speed: str | None, configuration: str, source: str) -> ModelStatusFields:
            read_at = time.time()

            def observed(value: str | None, origin: str) -> SessionField:
                availability = Availability.UNOBSERVED if value is None else Availability.OBSERVED
                return SessionField(availability, origin, value, read_at)

            label = effort_label(effort) if effort is not None else None
            return ModelStatusFields(observed(model, source), observed(label, source), observed(speed, source),
                                     observed(configuration, "Binding settings"))

        if configured is None:
            return fields(None, None, None, "inherited", "Binding settings")

        try:
            catalog = await runtime.model_catalog()
        except Exception as error:
            logger.warning("native model catalog unavailable for /status Binding settings",
                           extra={"error_type": type(error).__name__})
            return fields(configured.model_id, configured.effort_id, configured.service_tier_id,
                          "catalog-unavailable", "Binding settings")

        try:
            settings = catalog.resolve(
                model_id=configured.model_id, effort_id=configured.effort_id, service_tier_id=configured.service_tier_id,
            )
        except ModelCatalogError:
            return fields(configured.model_id, configured.effort_id, configured.service_tier_id,
                          "selection-invalid", "Binding settings")
        return fields(settings.model, settings.effort_id, settings.service_tier_name,
                      "configured", "Codex model catalog")

    def context_usage(binding: ThreadBinding, active_turn: bool) -> ContextUsageField:
        source = "Codex token usage"
        if binding.native_thread_id is None:
            return ContextUsageField(Availability.NOT_APPLICABLE, source, time.time())
        usage = runtime.context_window_usage(binding.id)
        if usage is None:
            failed_at = runtime.context_window_read_failed_at(binding.id, binding.native_thread_id)
            if failed_at is not None:
                return ContextUsageField(Availability.UNAVAILABLE, source, failed_at)
            return ContextUsageField(Availability.UNOBSERVED, source, time.time())
        return ContextUsageField(Availability.OBSERVED, source, usage.observed_at, usage, active_turn)

    return StatusSource(snapshot, model_status, context_usage, lambda binding_id: runtime.thread_subscription_snapshot(binding_id),
                        background_work=lambda binding: runtime.background_terminal_count(binding))
