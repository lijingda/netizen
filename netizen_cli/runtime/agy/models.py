"""Native configuration reported by ACP and Netizen's stored model choices."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from acp import RequestError, schema

from ...bindings import BindingTurnSettings
from ...model_settings import (
    DEFAULT_EFFORT_ID, STANDARD_SERVICE_TIER_ID, EffortOption, ModelCatalog, ModelCatalogError,
    ModelCatalogLoginRequired, ModelOption, TurnModelSettings, effort_label,
)
from ...error_text import safe_error_text
from ..contracts import InputRejected
from .process import LOGIN_REQUIRED, AgyConnection, AgyLoginRequired, AgyProcess, login_required

if TYPE_CHECKING:
    from .execution import SessionStream


# A cold read starts the process and pays its first session/new (measured 2.9-4.2 s on 1.5.27).
_CATALOG_READ_SECONDS = 15


@dataclass(frozen=True)
class ModelField:
    current: str
    choices: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class NativeModelOptions:
    model: ModelField | None = None
    effort: ModelField | None = None


def model_options(options: Sequence[schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean] | None) -> NativeModelOptions:
    fields = {}
    for option in options or ():
        if not isinstance(option, schema.SessionConfigOptionSelect) or option.id not in {"model", "thought_level"}:
            continue
        choices = tuple((value.value, value.name) for item in option.options
                        for value in (item.options if isinstance(item, schema.SessionConfigSelectGroup) else (item,)))
        fields[option.id] = ModelField(option.current_value, choices)
    return NativeModelOptions(fields.get("model"), fields.get("thought_level"))


class AgyStoredModels:
    def __init__(self, process: AgyProcess, cwd: Path) -> None:
        self._process = process
        self._cwd = cwd
        self._lock = asyncio.Lock()
        self._generation: int | None = None
        self._creation: asyncio.Task[schema.NewSessionResponse] | None = None

    async def _open(self, conn: AgyConnection) -> schema.NewSessionResponse:
        if conn.opened is not None:
            return conn.opened
        if self._creation is None or conn.generation != self._generation:
            self._cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._generation = conn.generation
            # Reuse even a late response. Cancelling this caller cannot undo session/new.
            self._creation = asyncio.create_task(conn.client.new_session(cwd=str(self._cwd), mcp_servers=[]))
            self._creation.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        try:
            return await asyncio.shield(self._creation)
        except RequestError:
            self._creation = None
            raise

    async def model_catalog(self) -> ModelCatalog:
        try:
            return await self._read_catalog()
        except (AgyLoginRequired, RequestError) as error:
            if isinstance(error, AgyLoginRequired) or login_required(error):
                raise ModelCatalogLoginRequired(LOGIN_REQUIRED) from None
            raise

    async def _read_catalog(self) -> ModelCatalog:
        async with asyncio.timeout(_CATALOG_READ_SECONDS), self._lock:
            conn = await self._process.acquire()
            opened = await self._open(conn)

            async def write(key: str, value: str) -> NativeModelOptions:
                result = await conn.client.set_config_option(session_id=opened.session_id, config_id=key, value=value)
                return model_options(result.config_options)

            initial = model_options(opened.config_options)
            if initial.model is None:
                raise ModelCatalogError("模型目录暂不可用。")
            start_model = initial.model.current
            start_effort = initial.effort.current if initial.effort else None
            options = await write("model", start_model)
            menu = options.model
            if menu is None or menu.current != start_model or menu.current not in dict(menu.choices):
                raise ModelCatalogError("模型目录暂不可用。")
            models = []
            for value, name in menu.choices:
                # agy carries effort across switches. Measure every model from session/new.
                if options.model is None or options.model.current != start_model:
                    options = await write("model", start_model)
                if options.model is None or options.model.current != start_model:
                    raise ModelCatalogError("模型目录暂不可用。")
                if start_effort is not None and (options.effort is None or options.effort.current != start_effort):
                    options = await write("thought_level", start_effort)
                    if (options.model is None or options.model.current != start_model
                            or options.effort is None or options.effort.current != start_effort):
                        raise ModelCatalogError("模型目录暂不可用。")
                if value != start_model:
                    options = await write("model", value)
                if options.model is None or options.model.current != value:
                    raise ModelCatalogError("模型目录暂不可用。")
                effort = options.effort
                levels: tuple[EffortOption, ...]
                if effort is None:
                    levels = (EffortOption(DEFAULT_EFFORT_ID, effort_label(DEFAULT_EFFORT_ID), None),)
                    default = DEFAULT_EFFORT_ID
                else:
                    if effort.current not in dict(effort.choices):
                        raise ModelCatalogError("思考强度目录暂不可用。")
                    levels = tuple(EffortOption(key, label, key) for key, label in effort.choices)
                    default = effort.current
                models.append(ModelOption(value, value, name, "", value == menu.current, default,
                                          STANDARD_SERVICE_TIER_ID, levels, ()))
            return ModelCatalog(tuple(models))

    async def resolve_model_settings(self, *, model_id: str, effort_id: str, service_tier_id: str) -> TurnModelSettings:
        return (await self.model_catalog()).resolve(model_id=model_id, effort_id=effort_id, service_tier_id=service_tier_id)


def require_opening_settings(options: NativeModelOptions, settings: BindingTurnSettings) -> None:
    if (options.model is None or options.model.current != settings.model_id
            or (settings.effort_id != DEFAULT_EFFORT_ID
                and (options.effort is None or options.effort.current != settings.effort_id))):
        raise InputRejected("无法确认模型设置，本条消息未发送。请重发或通过 /config 修改。")


async def apply_opening_settings(stream: SessionStream, settings: BindingTurnSettings, check: Callable[[], None]) -> None:
    async def write(key: str, value: str) -> NativeModelOptions:
        check()
        try:
            async with asyncio.timeout(5):
                result = await stream.connection.client.set_config_option(session_id=stream.session_id, config_id=key, value=value)
        except RequestError as error:
            if login_required(error):
                raise InputRejected(LOGIN_REQUIRED + "本条消息未发送。") from None
            detail = safe_error_text(str(error), limit=240)
            raise InputRejected(f"原生会话拒绝了模型设置：{detail}。请通过 /config 修改设置。") from None
        except asyncio.CancelledError:
            stream.model_options = NativeModelOptions()
            raise
        except Exception as error:
            stream.model_options = NativeModelOptions() if key == "model" else NativeModelOptions(stream.model_options.model)
            raise InputRejected("无法确认模型设置，本条消息未发送。请重发或通过 /config 修改。") from error
        stream.model_options = model_options(result.config_options)
        return stream.model_options

    options = stream.model_options
    if options.model is None or options.model.current != settings.model_id:
        options = await write("model", settings.model_id)
    if (options.model is not None and options.model.current == settings.model_id
            and settings.effort_id != DEFAULT_EFFORT_ID
            and (options.effort is None or options.effort.current != settings.effort_id)):
        options = await write("thought_level", settings.effort_id)
    require_opening_settings(options, settings)
