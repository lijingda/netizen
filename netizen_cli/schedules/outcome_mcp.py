"""Thread-scoped scheduled topic self-assessment on the shared MCP transport."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from mcp.server import ServerRequestContext
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, PaginatedRequestParams, TextContent, Tool

from ..backends import BackendPolicy
from ..mcp_callers import CallerDecoder
from ..mcp_tools import McpToolNames
from ..runtime.codex_mcp import codex_caller
from ..mcp_transport import EmbeddedMcpRunner

logger = logging.getLogger(__name__)
TOOL = "report_run_outcome"
INSTRUCTIONS = (
    "Assess only the scheduled task that created this Feishu topic. Its first input contains <scheduled_plan>. "
    "Use the plan's completion criteria. For example, finding and reporting an anomaly can satisfy a plan "
    "to check for and report anomalies. Report your assessment, and call again if it changes during this "
    "Turn or a follow-up. Skip unrelated requests. Subagents must not call this tool. "
    "Reporting does not end the Turn or change result delivery."
)


def _result(value: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
                          structured_content=value, is_error="error" in value)


class OutcomeMcpRunner(EmbeddedMcpRunner):
    def __init__(self, policy: BackendPolicy = BackendPolicy("codex"), *, decode_caller: CallerDecoder = codex_caller) -> None:
        self._decode_caller = decode_caller
        self._opening_only = policy.declaration.opening_only_assessment
        tools = McpToolNames.from_policy(policy).outcomes
        self._guidance = (INSTRUCTIONS.replace("this Turn or a follow-up", "the execution opened by that scheduled input")
                          if self._opening_only else INSTRUCTIONS)
        super().__init__(name="Netizen scheduled task outcome", namespace_prefix="netizen_run_outcome",
                         env_prefix="NETIZEN_RUN_OUTCOME_TOKEN", instructions=self._guidance if tools else "", tool_names=tools)

    def _error(self, code: str, message: str) -> CallToolResult:
        if code in ("unavailable", "outcome_unknown"):
            window = "the opening execution" if self._opening_only else "this Turn or a later Turn"
            message += f" You can report again later in {window}. Repeating the same assessment is idempotent."
        else:
            message += " Do not retry in this session."
        return _result({"error": {"code": code, "message": message}})

    def thread_config(self) -> dict[str, object]:
        endpoint = self.endpoint
        return {f"mcp_servers.{endpoint.namespace}": {
            "url": endpoint.url, "bearer_token_env_var": self._env_key, "enabled": True,
            "enabled_tools": list(endpoint.tool_names), "default_tools_approval_mode": "approve",
        }}

    async def _list_tools(self, ctx: ServerRequestContext, params: PaginatedRequestParams | None) -> ListToolsResult:
        if not self._tool_names:
            return ListToolsResult(tools=[])
        return ListToolsResult(tools=[Tool(name=TOOL, description=self._guidance, input_schema={
            "type": "object", "properties": {"outcome": {"type": "string", "enum": ["succeeded", "failed"]}},
            "required": ["outcome"], "additionalProperties": False,
        })])

    async def _call_tool(self, ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
        if not self._tool_names:
            return self._error("backend_unsupported", "This tool is unavailable.")
        if not self._admission or self._callback is None:
            return self._error("unavailable", "Scheduled task assessment is unavailable.")
        args = params.arguments
        if (params.name != TOOL or not isinstance(args, dict) or set(args) != {"outcome"}
                or args["outcome"] not in ("succeeded", "failed")):
            return self._error("invalid_call_context", "Supply only the outcome, succeeded or failed.")
        try:
            caller = self._decode_caller(ctx.meta, "report_run_outcome")
            thread_id, turn_id = caller.session_id, caller.execution_id
            if not thread_id or not turn_id or caller.is_child is not False:
                return self._error("invalid_call_context", "Only the parent agent's current physical Turn may report.")
        except (ValueError, TypeError):
            return self._error("invalid_call_context", "The native caller metadata is malformed or conflicting.")
        task = asyncio.current_task()
        assert task is not None
        self._calls.add(task)
        try:
            async with asyncio.timeout(15):
                result = await self._callback(source_thread_id=thread_id, source_turn_id=turn_id, outcome=args["outcome"])
            return _result(result)
        except Exception as error:
            logger.warning("report_run_outcome outcome_unknown", extra={
                "thread_id": thread_id, "turn_id": turn_id, "error_type": type(error).__name__,
            })
            return self._error("outcome_unknown", "The assessment write could not be confirmed.")
        finally:
            self._calls.discard(task)
