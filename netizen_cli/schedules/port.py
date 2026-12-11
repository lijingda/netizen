"""Native ports for the scheduler's opening write and exact execution read."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from .models import Run
from ..runtime.contracts import ScheduledTurnReadError

if TYPE_CHECKING:
    from ..bindings import BindingStore, ThreadBinding
    from ..domain import FeishuScope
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


class RunHandoff:
    """Manage the creation deadline, exact opening receipt and access to an occurrence."""

    @asynccontextmanager
    async def dispatch(self, run_id: str, seconds: float) -> AsyncIterator[None]:
        async with asyncio.timeout(seconds):
            yield

    def project_creations(self, dispatches: dict[str, tuple[str, asyncio.Task[None]]], alias: str) -> set[asyncio.Task[None]]:
        return {task for project, task in dispatches.values() if project == alias and not task.done()}

    def pending_route(self, bindings: BindingStore, scope: FeishuScope, root_message_id: str | None) -> Run | None:
        return bindings.schedules.pending_route(app_id=scope.app_id, chat_id=scope.chat_id,
                                               topic_id=scope.topic_id, root_message_id=root_message_id)

    def reservation(self, bindings: BindingStore, binding_id: str, execution_id: str | None) -> str | None:
        return bindings.scheduled_initial_reservation(binding_id)

    def mark_started(self, bindings: BindingStore, run_id: str, binding_id: str, execution_id: str) -> None:
        bindings.mark_scheduled_turn_started(run_id, binding_id, execution_id)

    def assessment_refusal(self, run: Run, execution_id: str, current: str | None) -> str | None:
        return None if current is not None else "Only the current physical Turn may report. Do not retry in this session."


@dataclass(frozen=True, slots=True)
class SchedulingPort:
    initial: ScheduledTopicPort | None = None
    reader: ScheduledTurnReader | None = None
    handoff: RunHandoff = RunHandoff()

    async def read_scheduled_turn(
        self, binding_id: str, turn_id: str, *, deadline: float | None = None,
    ) -> str:
        if self.reader is None:
            raise ScheduledTurnReadError("read_unavailable", "无法读取本次执行的原生状态。")
        return await self.reader.read_scheduled_turn(binding_id, turn_id, deadline=deadline)
