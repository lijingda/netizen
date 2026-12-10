"""Ownership for a producer that can prove the exit of its execution host."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ..ordinary_sessions import ExecutionHostGone
from ..schedules.deferred import DeferredRunHandoff
from .admission import OrdinaryAdmission, PendingInput
from .contracts import ContextCursorCommit, InputProof, InputResultUnknown
from .turn_start import StartedTurn


@dataclass(eq=False, slots=True)
class HostedExecution:
    target: StartedTurn
    origin: object | None
    writes: set[PendingInput] = field(default_factory=set)
    waiters: set[asyncio.Future[None]] = field(default_factory=set)


class HostedExecutions:
    """One live generation. Its callbacks retain the exact execution they observed."""

    def __init__(self, admission: OrdinaryAdmission,
                 display_unknown: Callable[[StartedTurn, object | None], Awaitable[None]], *,
                 handoff: DeferredRunHandoff | None = None) -> None:
        self._handoff = handoff
        self._admission = admission
        self._display_unknown = display_unknown
        self._generation: object | None = None
        self._active: dict[str, HostedExecution] = {}

    def start_generation(self) -> object:
        if self._generation is not None:
            raise RuntimeError("previous execution host is still owned")
        self._generation = object()
        return self._generation

    def open(self, generation: object, target: StartedTurn, *, origin: object | None) -> HostedExecution:
        if generation is not self._generation or generation is None or target.binding_id in self._active:
            raise RuntimeError("execution host or Binding is unavailable")
        execution = HostedExecution(target, origin)
        self._active[target.binding_id] = execution
        self._admission.advance(target.binding_id)
        return execution

    def current(self, binding_id: str) -> HostedExecution | None:
        return self._active.get(binding_id)

    def owns(self, execution: HostedExecution) -> bool:
        return self.current(execution.target.binding_id) is execution

    def input(self, execution: HostedExecution, *, cursor: ContextCursorCommit | None = None,
              initial_run_id: str | None = None, scheduled_run_id: str | None = None) -> PendingInput:
        if not self.owns(execution) or execution.origin is None:
            raise RuntimeError("input requires its current input-owned execution")
        write = PendingInput(self._admission, execution.target, cursor=cursor, initial_run_id=initial_run_id,
                             handoff=self._handoff, scheduled_run_id=scheduled_run_id)
        execution.writes.add(write)
        return write

    def resolve(self, execution: HostedExecution, write: PendingInput, proof: InputProof) -> bool:
        if not self.owns(execution) or write not in execution.writes:
            return False
        try:
            write.resolve(proof)
        finally:
            execution.writes.remove(write)
        return True

    def wait_for_end(self, execution: HostedExecution) -> asyncio.Future[None]:
        if not self.owns(execution):
            raise RuntimeError("execution is no longer current")
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        execution.waiters.add(waiter)
        waiter.add_done_callback(execution.waiters.discard)
        return waiter

    def finish(self, execution: HostedExecution) -> bool:
        if not self.owns(execution):
            return False
        if execution.writes:
            raise RuntimeError("execution ended without settling its inputs")
        del self._active[execution.target.binding_id]
        self._admission.advance(execution.target.binding_id)
        for waiter in execution.waiters:
            if not waiter.done():
                waiter.set_result(None)
        return True

    async def host_gone(self, fact: ExecutionHostGone) -> None:
        if self._generation is None or fact.generation is not self._generation:
            return
        executions = tuple(self._active.values())
        self._generation = None
        # Revoke every owner and waiter before display I/O can yield to a successor.
        self._discard(executions, "执行进程已退出，无法确认本条消息是否已被处理。")
        await asyncio.gather(*(self._end_display(execution) for execution in executions))

    def discard(self, execution: HostedExecution, notice: str) -> None:
        """Close this exact observation without interpreting a missing prompt response."""
        if self.owns(execution):
            self._discard((execution,), notice)

    def _discard(self, executions: tuple[HostedExecution, ...], notice: str) -> None:
        for execution in executions:
            del self._active[execution.target.binding_id]
            self._admission.advance(execution.target.binding_id)
            for waiter in execution.waiters:
                waiter.cancel()
        for execution in executions:
            for write in execution.writes:
                try:
                    write.resolve(InputResultUnknown(notice))
                except Exception:
                    logging.getLogger(__name__).exception("could not persist unknown input proof")
            execution.writes.clear()
            if execution.origin is not None:
                try:
                    self._admission.mark_execution_unknown(execution.target)
                except Exception:
                    logging.getLogger(__name__).exception("could not mark scheduled execution unavailable")

    async def _end_display(self, execution: HostedExecution) -> None:
        try:
            await self._display_unknown(execution.target, execution.origin)
        except Exception:
            logging.getLogger(__name__).exception("could not display unknown execution outcome")
