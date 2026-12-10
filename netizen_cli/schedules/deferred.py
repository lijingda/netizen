"""Scheduled inputs whose opening execution is observable before native acceptance."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from ..bindings import BindingStore
from ..domain import FeishuScope
from ..runtime.turn_start import StartedTurn
from .models import Run, ScheduleConflict
from .port import RunHandoff


@dataclass(slots=True)
class _Dispatch:
    run_id: str
    budget: asyncio.Timeout
    created: bool = False


class DeferredRunHandoff(RunHandoff):
    def __init__(self, bindings: BindingStore) -> None:
        self._bindings = bindings
        self._openings: dict[str, tuple[str, StartedTurn]] = {}
        self._dispatches: dict[asyncio.Task, _Dispatch] = {}

    @asynccontextmanager
    async def dispatch(self, run_id: str, seconds: float) -> AsyncIterator[None]:
        task = asyncio.current_task()
        assert task is not None
        async with asyncio.timeout(seconds) as budget:
            self._dispatches[task] = _Dispatch(run_id, budget)
            try:
                yield
            finally:
                del self._dispatches[task]

    async def wait_for_proof(self, ready: asyncio.Event, run_id: str | None) -> None:
        task = asyncio.current_task()
        dispatch = self._dispatches.get(task) if task is not None else None
        if dispatch is None or dispatch.run_id != run_id:
            await ready.wait()
            return
        # The publication, Binding and native execution are already identified. Only the
        # actual write response can supply the receipt. Preserve the remaining delivery budget.
        loop = asyncio.get_running_loop()
        deadline = dispatch.budget.when()
        assert deadline is not None
        remaining = deadline - loop.time()
        dispatch.created = True
        if remaining <= 0:
            await ready.wait()  # Preserve cancellation by the already-due dispatch timer.
            return
        dispatch.budget.reschedule(None)
        try:
            await ready.wait()
        finally:
            dispatch.budget.reschedule(loop.time() + remaining)

    def project_creations(self, dispatches: dict[str, tuple[str, asyncio.Task[None]]], alias: str) -> set[asyncio.Task[None]]:
        pending = super().project_creations(dispatches, alias)
        return {task for task in pending if not ((entry := self._dispatches.get(task)) and entry.created)}

    def register(self, run_id: str, target: StartedTurn) -> None:
        # Take both durable identity reads under the store lock before publishing the live opening.
        with self._bindings._lock:
            run = self._bindings.schedules.get_run(run_id)
            if (run.phase != "starting_turn" or run.barrier != "held" or run.binding_id != target.binding_id
                    or run.target_kind != "new_topic" or self._bindings.get(target.binding_id).native_thread_id != target.thread_id
                    or target.binding_id in self._openings):
                raise ScheduleConflict("定时初轮交接不匹配。")
            self._openings[target.binding_id] = (run_id, target)

    def forget(self, run_id: str, target: StartedTurn) -> None:
        if self._openings.get(target.binding_id) == (run_id, target):
            del self._openings[target.binding_id]

    def _owns(self, run_id: str | None, binding_id: str, execution_id: str | None) -> bool:
        opening = self._openings.get(binding_id)
        return opening is not None and opening[0] == run_id and opening[1].turn_id == execution_id

    def pending_route(self, bindings: BindingStore, scope: FeishuScope, root_message_id: str | None) -> Run | None:
        run = super().pending_route(bindings, scope, root_message_id)
        # Registration lasts only while this exact opening still owns its pending write.
        if run and run.binding_id and (opening := self._openings.get(run.binding_id)) and opening[0] == run.id:
            return None
        return run

    def reservation(self, bindings: BindingStore, binding_id: str, execution_id: str | None) -> str | None:
        reservation = super().reservation(bindings, binding_id, execution_id)
        return None if self._owns(reservation, binding_id, execution_id) else reservation

    def assessment_refusal(self, run: Run, execution_id: str, current: str | None) -> str | None:
        refusal = super().assessment_refusal(run, execution_id, current)
        if refusal or run.initial_turn_id == execution_id:
            return refusal
        if run.binding_id and run.barrier != "released" and self._owns(run.id, run.binding_id, execution_id):
            return None
        return "Only the execution opened by this scheduled input may report."

    def mark_started(self, bindings: BindingStore, run_id: str, binding_id: str, execution_id: str) -> None:
        if not self._owns(run_id, binding_id, execution_id):
            raise ScheduleConflict("定时初轮交接不匹配。")

        def receipt(run: Run) -> dict[str, object]:
            changes = run.opening_receipt(binding_id, execution_id)
            if run.phase == "starting_turn" and run.barrier == "unknown":
                changes.update(barrier="held", error_code=None)
            return changes

        bindings.schedules.transition_run(run_id, receipt)
