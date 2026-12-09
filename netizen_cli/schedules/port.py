"""Native ports for the scheduler's opening write and exact execution read."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from ..runtime.contracts import ScheduledTurnReadError

if TYPE_CHECKING:
    from ..bindings import ThreadBinding
    from ..runtime.admission import InputWrite


class ScheduledTopicPort(Protocol):
    async def submit_initial(
        self,
        *,
        run_id: str,
        binding: ThreadBinding,
        cwd: Path,
        input: str,
        owner_id: str,
        origin: object,
        skill_names: tuple[str, ...] = (),
    ) -> InputWrite: ...


class ScheduledTurnReader(Protocol):
    async def read_scheduled_turn(
        self, binding_id: str, turn_id: str, *, deadline: float | None = None,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class SchedulingPort:
    initial: ScheduledTopicPort | None = None
    reader: ScheduledTurnReader | None = None

    async def read_scheduled_turn(
        self, binding_id: str, turn_id: str, *, deadline: float | None = None,
    ) -> str:
        if self.reader is None:
            raise ScheduledTurnReadError("read_unavailable", "无法读取本次执行的原生状态。")
        return await self.reader.read_scheduled_turn(binding_id, turn_id, deadline=deadline)
