"""Decode native select options and write one exact attached session's configuration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from acp import RequestError, schema

from ...session_models import ModelField, ModelWriteRejected, ModelWriteUnknown, SessionModelOptions

if TYPE_CHECKING:
    from .execution import SessionStream


_RECOVERY = "请等原生会话更新模型配置后再核对。也可以在任务结束后发送 /release 再发送 /config。关闭连接会停止后台工作。"
_CONFIG_IDS = {"model": "model", "effort": "thought_level"}


def model_options(options: Sequence[schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean] | None) -> SessionModelOptions:
    fields = {}
    for option in options or ():
        if not isinstance(option, schema.SessionConfigOptionSelect) or option.id not in _CONFIG_IDS.values():
            continue
        choices: list[tuple[str, str]] = []
        for item in option.options:
            choices.extend((v.value, v.name) for v in (
                item.options if isinstance(item, schema.SessionConfigSelectGroup) else (item,)
            ))
        fields[option.id] = ModelField(option.current_value, tuple(choices))
    return SessionModelOptions(model=fields.get("model"), effort=fields.get("thought_level"))


class AgyModelWriter:
    def __init__(self, stream: SessionStream, require_current: Callable[[], None]) -> None:
        self._stream = stream
        self._require_current = require_current

    async def write(self, field: str, value: str) -> SessionModelOptions:
        try:
            self._require_current()
        except Exception as error:
            # A failed host precondition precedes the native write.
            raise ModelWriteRejected() from error
        stream = self._stream
        if field not in _CONFIG_IDS:
            raise ModelWriteRejected()
        try:
            result = await stream.connection.client.set_config_option(
                session_id=stream.session_id, config_id=_CONFIG_IDS[field], value=value)
        except RequestError as error:
            raise ModelWriteRejected() from error
        except (Exception, asyncio.CancelledError) as error:
            # A model change can also change the available effort choices.
            stream.model_options = (SessionModelOptions(unavailable_notice=_RECOVERY) if field == "model"
                                    else replace(stream.model_options, effort=None, unavailable_notice=_RECOVERY))
            if isinstance(error, asyncio.CancelledError):
                raise
            raise ModelWriteUnknown(_RECOVERY) from error
        stream.model_options = model_options(result.config_options)
        return stream.model_options
