from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ..admin.port_config import ConfigFileEditor, ConfigSection


@dataclass(frozen=True, slots=True)
class WorkItemSettings:
    enabled: bool = False

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("workItems.enabled must be a boolean")

    @classmethod
    def from_mapping(cls, value: object) -> WorkItemSettings:
        if not isinstance(value, Mapping) or value.keys() - {"enabled"}:
            raise ValueError("workItems must contain only enabled")
        return cls(value.get("enabled", False))

    def to_dict(self) -> dict[str, bool]:
        return {"enabled": self.enabled}


class WorkItemConfigService(ConfigSection[WorkItemSettings]):
    def __init__(self, value: WorkItemSettings, *, editor: ConfigFileEditor | None, tools_loaded: bool):
        if tools_loaded and not value.enabled:
            raise ValueError("Work-item tools cannot be loaded when disabled at startup")
        super().__init__(value, section="workItems", editor=editor,
                         conflict_message="Work item settings changed; refresh before saving.")
        self._active = value.enabled
        self._tools_loaded = tools_loaded

    @property
    def active(self) -> bool:
        return self._active

    @property
    def tools_loaded(self) -> bool:
        return self._tools_loaded

    def view(self) -> dict[str, object]:
        value, revision = self.snapshot()
        return {"enabled": value.enabled, "active": self.active, "toolsLoaded": self.tools_loaded, "revision": revision}

