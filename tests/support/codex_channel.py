"""Construct the Codex-backed application used by Channel integration fixtures."""

from netizen_cli.channel_app import ChannelApplication
from netizen_cli.runtime.codex_channel import attach_codex_channel, codex_channel_modules
from netizen_cli.runtime.codex_ordinary import CodexOrdinarySessions


class CodexTestChannel(ChannelApplication):
    def __init__(self, *, runtime, ordinary=None, **kwargs):
        super().__init__(ordinary=ordinary if ordinary is not None else CodexOrdinarySessions(runtime),
                         modules=codex_channel_modules(runtime), **kwargs)
        self.handle_completion = attach_codex_channel(runtime, self)
