"""Tool names exposed by the selected backend, independent of MCP listeners."""

from dataclasses import dataclass

from .backends import BackendPolicy, CapabilityItem, OperationId
from .sessions.schema import TOOL_ARGUMENTS, TOOL_ITEMS
from .work_items.schema import TOOLS


@dataclass(frozen=True, slots=True)
class McpToolNames:
    sessions: tuple[str, ...]
    schedules: tuple[str, ...]
    outcomes: tuple[str, ...]
    items: tuple[str, ...]

    @classmethod
    def from_policy(cls, policy: BackendPolicy) -> "McpToolNames":
        return cls(
            tuple(name for name in TOOL_ARGUMENTS if policy.supports(*TOOL_ITEMS[name])),
            ("cron_manage",) if policy.declares(OperationId.SCHEDULE) else (),
            ("report_run_outcome",) if policy.supports(CapabilityItem.SCHEDULE_TOPIC) else (),
            tuple(TOOLS) if policy.declares(OperationId.WORK_ITEM_TOOLS) else (),
        )
