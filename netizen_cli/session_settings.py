"""Immutable session configuration intent shared by Bindings and plans."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any

from .backends import BackendUnsupported, OperationId
from .domain import MentionContextMode
from .progress_card_settings import ProgressCardSettings

if TYPE_CHECKING:
    from .bindings import ThreadBinding
    from .model_settings import ModelCatalog


class SessionSettingsError(ValueError):
    code = "invalid_session_settings"


@dataclass(frozen=True, slots=True)
class BindingTurnSettings:
    """Catalog selection to apply to every new Turn started by Netizen."""

    model_id: str
    effort_id: str
    service_tier_id: str

    def __post_init__(self) -> None:
        values = (self.model_id, self.effort_id, self.service_tier_id)
        if not all(isinstance(value, str) and value for value in values):
            raise ValueError("Binding Turn settings IDs must not be empty")


@dataclass(frozen=True, slots=True)
class BindingTaskFeedback:
    """Binding feedback intent; absent card settings use the instance default."""

    reaction_pulse_enabled: bool = False
    progress_card_enabled: bool = False
    completion_mention_enabled: bool = True
    progress_card_settings: ProgressCardSettings | None = None
    process_enabled: bool = True

    @property
    def reply_type_label(self) -> str:
        return "卡片" if self.progress_card_enabled else "普通消息"

    @property
    def process_label(self) -> str:
        return "开启" if self.process_enabled else "关闭"

    def capture(self, defaults: Callable[[], ProgressCardSettings]) -> BindingTaskFeedback:
        settings = self.progress_card_settings or defaults()
        if not self.process_enabled and settings.shows_content:
            settings = settings.without_content()
        if settings is self.progress_card_settings:
            return self
        return replace(self, progress_card_settings=settings)

    def __post_init__(self) -> None:
        values = (self.reaction_pulse_enabled, self.progress_card_enabled,
                  self.completion_mention_enabled, self.process_enabled)
        if not all(type(value) is bool for value in values):
            raise ValueError("Binding task feedback values must be booleans")
        if self.progress_card_settings is not None and not isinstance(self.progress_card_settings, ProgressCardSettings):
            raise ValueError("Binding progress card settings must be ProgressCardSettings or None")


@dataclass(frozen=True, slots=True)
class SessionFormView:
    """Authority for the model triple and progress fields on ordinary forms."""
    model_editable: bool = True
    progress_editable: bool = True
    inherited_source: str = "继承 Codex"
    backend_name: str = "Codex"

    @classmethod
    def from_operations(cls, allows: Callable[[OperationId], bool], *, inherited_source: str, backend_name: str) -> SessionFormView:
        return cls(allows(OperationId.MODEL), allows(OperationId.REPLY_CARD), inherited_source, backend_name)

    def defaults(self, catalog: ModelCatalog | None) -> SessionSettings:
        settings = SessionSettings.new_defaults(catalog if self.model_editable else None)
        return replace(settings, task_feedback=replace(settings.task_feedback, progress_card_enabled=self.progress_editable))

    def validate(self, has_model: bool, feedback: BindingTaskFeedback) -> None:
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
                raise SessionSettingsError("模型设置需要 model_id、effort_id、service_tier_id，或用 null 继承 Codex。")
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
        feedback = BindingTaskFeedback(progress_card_enabled=True)
        if catalog is None:
            return cls(task_feedback=feedback)
        model = catalog.default_model
        return cls(turn_settings=BindingTurnSettings(
            model.id, model.default_effort_id, model.default_service_tier_id,
        ), task_feedback=feedback)

    def validate_catalog(self, catalog: ModelCatalog) -> None:
        if self.turn_settings is not None:
            catalog.resolve(
                model_id=self.turn_settings.model_id,
                effort_id=self.turn_settings.effort_id,
                service_tier_id=self.turn_settings.service_tier_id,
            )
