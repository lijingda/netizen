"""Bind the instance's Codex runtime to the Channel operations it implements."""

from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import TypedDict, Unpack

from openai_codex import ExternalMessage, InvalidRequestError

from ..bindings import ThreadBinding
from ..delegation_envelope import SIDE_SOURCE_NOTICE, delegated_prompt
from ..error_messages import describe_error
from ..model_settings import ModelCatalog
from ..schedules.port import SchedulingPort
from ..sessions.errors import SessionToolError
from ..sessions.sources import SessionSource
from ..channel.modules import ChannelModules
from ..channel_app import ChannelApplication
from ..codex_runtime import CodexRuntime
from .codex_contracts import CompletionHandler
from .codex_replies import codex_completion_handler
from .contracts import Submission


def codex_external_message(source: SessionSource, prompt: str, *, tool_name: str) -> ExternalMessage:
    if isinstance(source, ThreadBinding):
        thread_id = source.native_thread_id
        assert thread_id is not None
    else:
        thread_id = source.thread_id
        prompt = SIDE_SOURCE_NOTICE + prompt
    return ExternalMessage(namespace="codex_tui", tool_name=tool_name, content=delegated_prompt(thread_id, prompt))


class _ExternalSettings(TypedDict, total=False):
    model: str | None
    title: str | None


class CodexCollaboration:
    def __init__(self, runtime: CodexRuntime) -> None:
        self._runtime = runtime

    async def model_catalog(self) -> ModelCatalog:
        return await self._runtime.model_catalog()

    async def native_thread_model(self, binding_id: str) -> str:
        return await self._runtime.native_thread_model(binding_id)

    def track_topic_creation(self, project_alias: str) -> AbstractAsyncContextManager[None]:
        return self._runtime.track_topic_creation(project_alias)

    def require_topic_creation_open(self, project_alias: str) -> None:
        self._runtime.require_topic_creation_open(project_alias)

    async def submit_external(
        self, *, binding: ThreadBinding, cwd: Path | None, source: SessionSource, prompt: str,
        tool_name: str, owner_id: str, origin: object, **settings: Unpack[_ExternalSettings],
    ) -> Submission:
        message = codex_external_message(source, prompt, tool_name=tool_name)
        try:
            return await self._runtime.submit_external(binding=binding, cwd=cwd, message=message,
                owner_id=owner_id, origin=origin, **settings)
        except InvalidRequestError as error:
            raise SessionToolError("input_rejected", describe_error(error), {"netizen": {"accepted": False}}) from error


def codex_channel_modules(runtime: CodexRuntime) -> ChannelModules:
    return ChannelModules(
        probes=lambda: runtime.available_capabilities,
        goals=runtime, sides=runtime, compaction=runtime,
        collaboration=CodexCollaboration(runtime), scheduling=SchedulingPort(initial=runtime, reader=runtime), quota=runtime,
        activity=runtime,
    )


def attach_codex_channel(runtime: CodexRuntime, application: ChannelApplication) -> CompletionHandler:
    completion = codex_completion_handler(
        application.handle_ordinary_completion, application.handle_codex_completion, application.handle_projection_failure,
    )
    runtime.set_completion_handler(completion)
    runtime.set_question_handler(application.handle_questions)
    runtime.set_input_received_handler(application.handle_input_received)
    return completion
