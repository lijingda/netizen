"""Ordinary Binding identity and immutable per-Binding settings."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from .domain import MentionContextMode, MessageContextAnchor
from .progress_card_settings import ProgressCardSettings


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
class ThreadBinding:
    id: str
    scope_key: str
    project_alias: str
    native_thread_id: str | None
    turn_settings: BindingTurnSettings | None
    settings_revision: int
    creator_id: str
    active: bool
    created_at: str
    activated_at: str | None
    message_context_mode: MentionContextMode = MentionContextMode.CURRENT_ONLY
    context_anchor: MessageContextAnchor | None = None
    context_revision: int = 1
    task_feedback: BindingTaskFeedback = BindingTaskFeedback()
    feedback_revision: int = 1
    working_cwd: str | None = None
    worktree_id: str | None = None

    @property
    def short_id(self) -> str:
        return self.id[:8]
