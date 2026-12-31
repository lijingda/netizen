"""Independent instance-wide turn file display setting in the instance YAML."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .config_file import ConfigFileEditor, ConfigSection


@dataclass(frozen=True, slots=True)
class TurnFilesSettings:
    enabled: bool = False

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("turnFiles.enabled must be a boolean")

    def to_dict(self) -> dict[str, bool]:
        return {"enabled": self.enabled}

    @classmethod
    def from_dict(cls, value: object) -> TurnFilesSettings:
        if not isinstance(value, dict) or set(value) != {"enabled"}:
            raise ValueError("turnFiles must contain only enabled")
        return cls(enabled=value["enabled"])


class TurnFilesConfigService(ConfigSection[TurnFilesSettings]):
    def __init__(
        self, settings: TurnFilesSettings = TurnFilesSettings(), *,
        config_editor: ConfigFileEditor | None = None,
    ) -> None:
        super().__init__(settings, section="turnFiles", editor=config_editor,
                         conflict_message="turn files settings changed")

    def view(self) -> dict[str, Any]:
        settings, revision = self.snapshot()
        return {"settings": settings.to_dict(), "revision": revision,
                "editable": self.editable}
