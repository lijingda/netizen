"""Native session-scoped MCP servers, caller identity and packaged Skills."""

from collections.abc import Callable
import logging
from pathlib import Path
from typing import TypedDict

from acp import schema
from acp.client import ClientSideConnection

from ...bindings import BindingStore
from ...builtin_skills import BuiltinSkillError
from ...mcp_callers import CallerIdentity, CallerUse
from ...mcp_transport import McpEndpoint


class _SessionParams(TypedDict):
    additional_directories: list[str]
    mcp_servers: list[schema.HttpMcpServer | schema.SseMcpServer | schema.AcpMcpServer | schema.McpServerStdio]


class AgySessionResources:
    def __init__(self, endpoints: tuple[McpEndpoint, ...] = (), *, outcome: tuple[str, McpEndpoint] | None = None) -> None:
        self._endpoints = endpoints
        self._outcome = outcome
        self._root: Path | None = None

    async def prepare_root(self, skills_directory: Path) -> None:
        # prepare_builtin_skills has validated the installed inner directory. A bare
        # source checkout's skills/ cannot be passed as a native workspace.
        if (not skills_directory.is_absolute() or not skills_directory.is_dir() or skills_directory.resolve() != skills_directory
                or skills_directory.parts[-3:] != ("skill-root", ".agents", "skills")):
            raise BuiltinSkillError("未找到随包安装的技能目录。")
        self._root = skills_directory.parents[1]

    def for_binding(self, bindings: BindingStore, binding_id: str) -> _SessionParams:
        extra: tuple[McpEndpoint, ...] = ()
        if self._outcome is not None:
            app_id, endpoint = self._outcome
            try:
                run = bindings.schedules.new_topic_run_for_binding(binding_id)
                if run is not None and run.app_id == app_id:
                    extra = (endpoint,)
            except Exception as error:
                logging.getLogger(__name__).warning("scheduled outcome mount unavailable (%s)", type(error).__name__)
        return self._parameters(self._endpoints + extra)

    def _parameters(self, endpoints: tuple[McpEndpoint, ...]) -> _SessionParams:
        if self._root is None:
            raise BuiltinSkillError("尚未准备随包安装的技能目录。")
        return _SessionParams(additional_directories=[str(self._root)], mcp_servers=[
            schema.HttpMcpServer(type="http", name=e.namespace, url=e.url,
                headers=[schema.HttpHeader(name="Authorization", value=f"Bearer {e.bearer_token}")])
            for e in endpoints
        ])

    async def fork(self, client: ClientSideConnection, session_id: str, cwd: Path) -> schema.ForkSessionResponse:
        # The new ordinary child has no scheduled Run of its own.
        return await client.fork_session(session_id=session_id, cwd=str(cwd), **self._parameters(self._endpoints))


def decode_caller(meta: object, use: CallerUse, current_execution: Callable[[str], str | None]) -> CallerIdentity:
    if not isinstance(meta, dict):
        raise ValueError("Missing agy caller metadata")
    session = meta.get("antigravity.google/conversation_id")
    if not isinstance(session, str) or not session.strip():
        raise ValueError("Missing agy conversation ID")
    child = "antigravity.google/parent_conversation_id" in meta
    if child:
        parent = meta["antigravity.google/parent_conversation_id"]
        if not isinstance(parent, str) or not parent.strip():
            raise ValueError("Invalid agy parent conversation ID")
    execution = current_execution(session) if not child and use in {"report_run_outcome", "suppress_reply"} else None
    return CallerIdentity(session, child, execution)
