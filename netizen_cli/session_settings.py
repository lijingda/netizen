"""Immutable session configuration intent shared by Bindings and plans."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from .backends import BackendUnsupported, OperationId
from .domain import MentionContextMode
from .model_settings import DEFAULT_EFFORT_ID, ModelCatalog
from .progress_card_settings import ProgressCardSettings
from .thread_binding import BindingTaskFeedback, BindingTurnSettings, ThreadBinding


class SessionSettingsError(ValueError):
    code = "invalid_session_settings"


@dataclass(frozen=True, slots=True)
class SessionFormView:
    """Authority for the model triple and progress fields on ordinary forms."""
    model_editable: bool = True
    progress_editable: bool = True
    inherited_source: str = field(kw_only=True)
    backend_name: str = field(kw_only=True)
    catch_up: bool = True
    speed: bool = True
    archive: bool = True
    archived_directory: bool = True

    @classmethod
    def from_operations(cls, allows: Callable[[OperationId], bool], *, inherited_source: str, backend_name: str,
                        catch_up: bool = True) -> SessionFormView:
        stored = allows(OperationId.STORED_MODEL)
        return cls(stored, allows(OperationId.REPLY_CARD), inherited_source=inherited_source,
                   backend_name=backend_name, catch_up=catch_up,
                   speed=allows(OperationId.SPEED), archive=allows(OperationId.ARCHIVE),
                   archived_directory=allows(OperationId.ARCHIVED))

    @property
    def model_fields_label(self) -> str:
        return "Model / Effort / Speed" if self.speed else "Model / Effort"

    @property
    def catalog_error(self) -> str:
        return f"{self.model_fields_label} 暂不可用。"

    def feedback_hint(self, context_allowed: bool) -> str:
        fields = "消息范围和执行中表情" if context_allowed and self.catch_up else "执行中表情"
        model = f"模型使用 {self.backend_name} 的默认设置"
        return f"{model}；可调整{fields}。"

    def defaults(self, catalog: ModelCatalog | None) -> SessionSettings:
        return SessionSettings.new_defaults(catalog if self.model_editable else None)

    def card_defaults(self, catalog: ModelCatalog | None) -> SessionSettings:
        """Keep Effort relative to the model the user will select on the card."""
        settings = self.defaults(catalog)
        if settings.turn_settings is None:
            return settings
        return replace(settings, turn_settings=replace(settings.turn_settings, effort_id=DEFAULT_EFFORT_ID))

    def validate(self, has_model: bool, feedback: BindingTaskFeedback, mode: MentionContextMode | None = None) -> None:
        if mode is MentionContextMode.CATCH_UP and not self.catch_up:
            raise BackendUnsupported("群聊消息补齐")
        if has_model and not self.model_editable:
            raise BackendUnsupported("模型、思考强度或速度设置")
        if not self.progress_editable and (feedback.progress_card_enabled or feedback.progress_card_settings is not None):
            raise BackendUnsupported("过程卡")


_FIELDS = frozenset({
    "turn_settings", "reaction_pulse_enabled", "progress_card_enabled", "process_enabled",
    "completion_mention_enabled", "message_context_mode", "progress_card_settings",
})
_TURN_FIELDS = frozenset({"model_id", "effort_id", "service_tier_id"})


@dataclass(frozen=True, slots=True)
class SessionSettings:
    turn_settings: BindingTurnSettings | None = None
    task_feedback: BindingTaskFeedback = BindingTaskFeedback()
    message_context_mode: MentionContextMode = MentionContextMode.CURRENT_ONLY

    def __post_init__(self) -> None:
        if self.turn_settings is not None and not isinstance(self.turn_settings, BindingTurnSettings):
            raise SessionSettingsError("turn_settings 必须是完整模型设置或 null。")
        if not isinstance(self.task_feedback, BindingTaskFeedback):
            raise SessionSettingsError("执行反馈必须是明确的布尔设置。")
        if not isinstance(self.message_context_mode, MentionContextMode):
            raise SessionSettingsError("消息上下文必须是 current-only 或 catch-up。")

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_settings": asdict(self.turn_settings) if self.turn_settings else None,
            "reaction_pulse_enabled": self.task_feedback.reaction_pulse_enabled,
            "progress_card_enabled": self.task_feedback.progress_card_enabled,
            "process_enabled": self.task_feedback.process_enabled,
            "completion_mention_enabled": self.task_feedback.completion_mention_enabled,
            "progress_card_settings": (
                self.task_feedback.progress_card_settings.to_dict()
                if self.task_feedback.progress_card_settings is not None else None
            ),
            "message_context_mode": self.message_context_mode.value,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> SessionSettings:
        if not isinstance(value, dict) or set(value) != _FIELDS:
            raise SessionSettingsError("会话设置必须包含全部七个配置字段，且不能包含其他字段。")
        raw_turn = value["turn_settings"]
        turn = None
        if raw_turn is not None:
            if not isinstance(raw_turn, dict) or set(raw_turn) != _TURN_FIELDS:
                raise SessionSettingsError("模型设置需要 model_id、effort_id、service_tier_id，或用 null 表示未指定模型。")
            try:
                turn = BindingTurnSettings(**raw_turn)
            except ValueError as error:
                raise SessionSettingsError("模型、思考强度和速度 ID 必须是非空字符串。") from error
        try:
            raw_progress = value["progress_card_settings"]
            progress_card_settings = ProgressCardSettings.from_dict(raw_progress) if raw_progress is not None else None
        except ValueError as error:
            raise SessionSettingsError(str(error)) from error
        try:
            feedback = BindingTaskFeedback(
                value["reaction_pulse_enabled"], value["progress_card_enabled"], value["completion_mention_enabled"],
                progress_card_settings, value["process_enabled"],
            )
        except ValueError as error:
            raise SessionSettingsError("执行中表情闪烁、回复消息类型、过程展示和结束时 @ 提醒必须使用布尔字段。") from error
        try:
            mode = MentionContextMode(value["message_context_mode"])
        except (ValueError, TypeError) as error:
            raise SessionSettingsError("消息上下文必须是 current-only 或 catch-up。") from error
        return cls(turn, feedback, mode)

    def merge(self, partial: dict[str, Any]) -> SessionSettings:
        if not isinstance(partial, dict) or set(partial) - _FIELDS:
            raise SessionSettingsError("会话设置更新必须是仅包含支持字段的对象。")
        return self.from_dict({**self.to_dict(), **partial})

    @classmethod
    def from_binding(cls, binding: ThreadBinding) -> SessionSettings:
        # All nested objects are immutable. Do not copy the Binding's context
        # anchor: each new session must establish its own message boundary.
        return cls(binding.turn_settings, binding.task_feedback, binding.message_context_mode)

    @classmethod
    def new_defaults(cls, catalog: ModelCatalog | None) -> SessionSettings:
        if catalog is None:
            return cls()
        model = catalog.default_model
        if model.default_effort_id is None:
            return cls()
        return cls(turn_settings=BindingTurnSettings(
            model.id, model.default_effort_id, model.default_service_tier_id,
        ))

    def validate_catalog(self, catalog: ModelCatalog) -> SessionSettings:
        turn = self.turn_settings
        if turn is None:
            return self
        resolved = catalog.resolve(
            model_id=turn.model_id, effort_id=turn.effort_id, service_tier_id=turn.service_tier_id,
        )
        return replace(self, turn_settings=replace(turn, effort_id=resolved.effort_id))
