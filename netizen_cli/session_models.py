"""Model options and exact writes on an already materialized native session."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass
import hashlib
import json
from typing import Literal, Protocol

from .session_settings import SessionSettingsError
from .thread_binding import ThreadBinding


@dataclass(frozen=True, slots=True)
class ModelField:
    current: str
    choices: tuple[tuple[str, str], ...]  # (native value, display label)


@dataclass(frozen=True, slots=True)
class SessionModelOptions:
    model: ModelField | None = None
    effort: ModelField | None = None
    speed: ModelField | None = None
    unavailable_notice: str | None = None

    def fields(self, *, speed: bool) -> dict[str, ModelField]:
        return {name: field for name, field in (
            ("model", self.model), ("effort", self.effort), ("speed", self.speed if speed else None),
        ) if field is not None}


class SessionModelChanged(SessionSettingsError):
    code = "session_model_changed"


class SessionModelUnavailable(RuntimeError):
    """The backend could not open the materialized session's model editor."""


def require_model_thread(binding: ThreadBinding, thread_id: str | None) -> None:
    if not thread_id or binding.native_thread_id != thread_id:
        raise SessionModelChanged("目标原生会话已变化，请重新打开配置。")


class ModelWriteRejected(Exception):
    """The provider has positive evidence that this write had no effect."""


class ModelWriteUnknown(Exception):
    """A provider-supplied recovery notice for an ambiguous write."""


class ModelWriter(Protocol):
    async def write(self, field: str, value: str) -> SessionModelOptions:
        """Confirm the write and return the updated options, or raise on rejection/unknown effect.

        An unknown write invalidates the affected cached options until native evidence is available.
        """
        ...


class MaterializedModelSettings(Protocol):
    async def load_options(self, binding: ThreadBinding) -> SessionModelOptions:
        """Open the editor for this exact session, resuming it if needed."""
        ...

    def options(self, binding: ThreadBinding) -> SessionModelOptions:
        """Latest native configuration for this exact session, from the adapter's cache."""
        ...

    def edit(self, binding: ThreadBinding) -> AbstractAsyncContextManager[ModelWriter]:
        """Hold exact session admission through the writes, refusing unknown or unavailable sessions."""
        ...


@dataclass(frozen=True, slots=True)
class SessionModelView:
    stamp: str
    fields: dict[str, ModelField]
    unavailable_notice: str | None = None

    @classmethod
    def capture(cls, binding: ThreadBinding, options: SessionModelOptions, *, speed: bool) -> SessionModelView:
        fields = options.fields(speed=speed)
        identity = (binding.id, binding.native_thread_id, binding.settings_revision,
                    binding.context_revision, binding.feedback_revision)
        encoded = json.dumps([identity, {k: asdict(v) for k, v in fields.items()}]).encode()
        return cls(hashlib.sha256(encoded).hexdigest(), fields, options.unavailable_notice)


@dataclass(frozen=True, slots=True)
class ModelWriteReceipt:
    applied: tuple[tuple[str, str], ...]  # (field, selected display value)
    failed: str | None = None
    outcome: Literal["confirmed", "rejected", "unknown"] = "confirmed"
    recovery: str | None = None

    @property
    def confirmed(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.applied)

    @property
    def message(self) -> str:
        labels = {"model": "模型", "effort": "思考强度", "speed": "速度"}
        parts = [f"{labels[name]}已改为 {value}。" for name, value in self.applied]
        if self.failed:
            label = labels[self.failed]
            if self.outcome == "rejected":
                parts.append(f"{label}未修改：原生会话拒绝了这个值。")
            else:
                parts.append(f"{label}的写入结果未知。" + (self.recovery or "请重新打开配置核对当前值。"))
        return "".join(parts) or "没有改动。"


def model_values(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict) or raw.keys() - {"model", "effort", "speed"} or any(
        not isinstance(value, str) or not value for value in raw.values()
    ):
        raise SessionSettingsError("原生模型配置字段无效，请重新打开配置。")
    return dict(raw)


async def apply_model_fields(
    writer: ModelWriter, current: SessionModelView, stamp: str, values: Mapping[str, str],
) -> ModelWriteReceipt:
    if stamp != current.stamp:
        raise SessionModelChanged("原生模型配置已变化，请重新打开配置。")
    if values.keys() - current.fields.keys():
        raise SessionSettingsError("原生模型配置字段不匹配，请重新打开配置。")
    for name, value in values.items():
        field = current.fields[name]
        if value != field.current and value not in dict(field.choices):
            raise SessionSettingsError("原生模型配置选项无效，请重新打开配置。")
    applied: list[tuple[str, str]] = []
    latest = current.fields
    for name, field in current.fields.items():
        requested = values.get(name)
        if requested is None or requested == field.current:
            continue
        effective = latest.get(name)
        if effective is not None and effective.current == requested:
            continue
        try:
            updated = await writer.write(name, requested)
        except ModelWriteRejected:
            return ModelWriteReceipt(tuple(applied), name, "rejected")
        except ModelWriteUnknown as error:
            return ModelWriteReceipt(tuple(applied), name, "unknown", str(error))
        except Exception:
            return ModelWriteReceipt(tuple(applied), name, "unknown")
        applied.append((name, dict(field.choices).get(requested) or requested))
        latest = updated.fields(speed="speed" in current.fields)
    return ModelWriteReceipt(tuple(applied))
