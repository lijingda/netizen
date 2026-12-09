"""Bind the instance's Codex runtime to the Channel operations it implements."""

from ..channel.modules import ChannelModules
from ..channel_app import ChannelApplication
from ..codex_runtime import CodexRuntime
from .codex_contracts import CompletionHandler
from .codex_replies import codex_completion_handler


def codex_channel_modules(runtime: CodexRuntime) -> ChannelModules:
    return ChannelModules(
        probes=lambda: runtime.available_capabilities,
        goals=runtime, sides=runtime, models=runtime, compaction=runtime, context=runtime,
        collaboration=runtime, scheduled_topic=runtime, quota=runtime, summaries=runtime,
        subscriptions=runtime, activity=runtime,
    )


def attach_codex_channel(runtime: CodexRuntime, application: ChannelApplication) -> CompletionHandler:
    completion = codex_completion_handler(
        application.handle_ordinary_completion, application.handle_codex_completion, application.handle_projection_failure,
    )
    runtime.set_completion_handler(completion)
    runtime.set_question_handler(application.handle_questions)
    runtime.set_input_received_handler(application.handle_input_received)
    return completion
