"""Host-side admission and receipt handling for an ordinary session write."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

from ..schedules.port import RunHandoff

if TYPE_CHECKING:
    from ..schedules.deferred import DeferredRunHandoff

from ..bindings import BindingStore, ThreadBinding
from ..schedules.models import ScheduleConflict
from .contracts import (
    ContextBoundaryCommitFailed, ContextCursorCommit, InputProof, InputProofHandler, InputRejected, InputResultUnknown,
    ScheduledInitialStartConflict, SteerRace, Submission, SubmissionAdmission, SubmitDisposition, ThreadActivityChanged, TurnStartFailed,
)
from .turn_start import StartedTurn


class InputWrite(Protocol):
    """One consumer per dispatch. The adapter resolves each write by the terminal."""

    async def wait_accepted(
        self, record: InputProofHandler | None = None, on_received: Callable[[], None] | None = None,
    ) -> Submission: ...


class PendingInput:
    """Own one dispatched write's cursor and Run handoff until native proof arrives."""

    def __init__(
        self, admission: OrdinaryAdmission, target: StartedTurn, *,
        cursor: ContextCursorCommit | None = None, initial_run_id: str | None = None,
        handoff: DeferredRunHandoff | None = None, scheduled_run_id: str | None = None,
    ) -> None:
        self._admission = admission
        self._target = target
        self._cursor = cursor
        self._initial_run_id = initial_run_id
        self._handoff = handoff
        self._run_id = initial_run_id or scheduled_run_id
        if initial_run_id is not None:
            assert handoff is not None
            handoff.register(initial_run_id, target)
        self._ready = asyncio.Event()
        self._result: Submission | BaseException | None = None
        self._record: InputProofHandler | None = None
        self._received = False
        self._on_received: Callable[[], None] | None = None
        self._claimed = False
        self._abandoned = False

    @property
    def received(self) -> bool:
        return self._received

    def mark_received(self) -> bool:
        """Report an early steer receipt for display only. Proof still requires resolve()."""
        if self._received or self._ready.is_set():
            return False
        self._received = True
        if self._on_received is not None:
            self._on_received()
        return True

    def resolve(self, proof: InputProof) -> None:
        if self._ready.is_set():
            raise asyncio.InvalidStateError("input already settled")
        if isinstance(proof, Submission) and self._target != StartedTurn(
            proof.binding_id, proof.thread_id, proof.turn_id,
        ):
            raise ValueError("input receipt belongs to another execution")
        if (self._initial_run_id is not None and isinstance(proof, Submission)
                and proof.disposition is not SubmitDisposition.STARTED):
            raise ValueError("scheduled input must open its execution")
        try:
            if isinstance(proof, Submission):
                self._admission.accept(proof, cursor=self._cursor, initial_run_id=self._initial_run_id)
            elif self._initial_run_id is not None:
                self._admission.record_initial_failure(self._initial_run_id, self._target.binding_id, proof)
            self._result = proof
        except BaseException as error:
            self._result = error
            self._record = None
            raise
        finally:
            if self._initial_run_id is not None:
                assert self._handoff is not None
                self._handoff.forget(self._initial_run_id, self._target)
            self._ready.set()
        self._record_proof()
        if self._abandoned:
            self._release_receipt()

    def _release_receipt(self) -> None:
        if isinstance(self._result, Submission) and self._result.release_receipt_attempt is not None:
            self._result.release_receipt_attempt()

    def abandon(self) -> None:
        """The submitter left before it could present the opening receipt."""
        self._abandoned = True
        self._release_receipt()

    def _record_proof(self) -> None:
        record, self._record = self._record, None
        if record is not None and isinstance(self._result, (Submission, InputRejected, InputResultUnknown)):
            try:
                record(self._result)
            except BaseException as error:
                self._release_receipt()
                self._result = error
                if self._abandoned:
                    logging.getLogger(__name__).exception("failed to record input proof after caller left")
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    raise

    async def wait_accepted(
        self, record: InputProofHandler | None = None, on_received: Callable[[], None] | None = None,
    ) -> Submission:
        if self._claimed:
            raise asyncio.InvalidStateError("input receipt already claimed")
        self._claimed = True
        self._record = record
        if self._ready.is_set():
            self._record_proof()
        elif on_received is not None:
            waiter = asyncio.current_task()

            def notify() -> None:
                if self._abandoned or (waiter is not None and waiter.cancelling()):
                    return
                try:
                    on_received()
                except (Exception, asyncio.CancelledError):
                    logging.getLogger(__name__).exception("failed to present early steer receipt")

            if self._received:
                notify()
            else:
                self._on_received = notify
        try:
            if self._handoff is None:
                await self._ready.wait()
            else:
                await self._handoff.wait_for_proof(self._ready, self._run_id)
        except asyncio.CancelledError:
            # The producer still owns the write and will record a later proof.
            self.abandon()
            raise
        finally:
            self._on_received = None
        if isinstance(self._result, Submission):
            return self._result
        assert self._result is not None
        raise self._result


_REVISION_RACES = (
    "准备本条消息期间会话配置已变化，本条消息未执行，请重新发送。",
    "准备本条消息期间上下文边界已变化，本条消息未执行，请重新发送。",
    "准备本条消息期间任务反馈配置已变化，本条消息未执行，请重新发送。",
)


def revisions(record: ThreadBinding | SubmissionAdmission) -> tuple[int, int, int]:
    return (record.settings_revision, record.context_revision, record.feedback_revision)


def require_unchanged_revisions(expected: tuple[int, int, int], actual: tuple[int, int, int]) -> None:
    for before, after, message in zip(expected, actual, _REVISION_RACES):
        if before != after:
            raise SteerRace(message)


def _fail_initial(bindings: BindingStore, run_id: str, binding_id: str, *, begun: bool, rejected: bool) -> None:
    store = bindings.schedules
    run = store.get_run(run_id)
    if run.binding_id != binding_id or run.barrier == "released":
        return
    if run.phase == "binding_ready":
        store.release(run_id, error_code="initial_start_rejected")
    elif begun and run.phase == "starting_turn":
        if rejected:
            store.release(run_id, error_code="input_rejected")
        else:
            store.set_run(run_id, barrier="unknown", error_code="initial_start_unknown")


def record_run_proof(bindings: BindingStore, run_id: str, binding_id: str, proof: InputProof, *, initial: bool,
                     handoff: RunHandoff = RunHandoff()) -> None:
    """Apply the proof of this write to its captured Run. A join never owns the opening receipt."""
    run = bindings.schedules.get_run(run_id)
    if run.binding_id != binding_id or run.target_kind != ("new_topic" if initial else "binding"):
        raise ScheduleConflict("定时输入与执行目标不匹配。")
    if isinstance(proof, Submission):
        if proof.binding_id != binding_id:
            raise ScheduleConflict("定时输入回执与会话不匹配。")
        if initial:
            if proof.disposition is not SubmitDisposition.STARTED:
                raise ValueError("scheduled input must open its execution")
            handoff.mark_started(bindings, run_id, binding_id, proof.turn_id)
        else:
            bindings.schedules.finish_binding_submission(run_id, proof.turn_id, proof.disposition.value)
    elif initial:
        _fail_initial(bindings, run_id, binding_id, begun=True, rejected=isinstance(proof, InputRejected))
    else:
        bindings.schedules.release(run_id, error_code="input_rejected" if isinstance(proof, InputRejected) else "input_unknown")


class OrdinaryAdmission:
    """Synchronous host checks/effects under the caller's existing Binding lock."""

    def __init__(self, bindings: BindingStore, close: Callable[[], None], backend_label: str, *, handoff: RunHandoff = RunHandoff()) -> None:
        self.handoff = handoff
        self._bindings = bindings
        self._close = close
        self._backend_label = backend_label
        self._revisions: dict[str, int] = {}

    def revision(self, binding_id: str) -> int:
        return self._revisions.get(binding_id, 0)

    def advance(self, binding_id: str) -> None:
        self._revisions[binding_id] = self.revision(binding_id) + 1

    def register_target(self, binding_id: str, session_id: str) -> None:
        try:
            self._bindings.assign_native_thread_id(binding_id, session_id)
        except Exception:
            self._close()
            raise

    def require_version(self, binding_id: str, admission: SubmissionAdmission) -> None:
        if admission.binding_id != binding_id:
            raise ValueError("submission admission belongs to another Binding")
        if admission.revision != self.revision(binding_id):
            raise SteerRace("准备本条消息期间当前任务状态已变化，本条消息未执行，请重新发送。")
        binding = self._bindings.get(binding_id)
        if admission.settings_revision != binding.settings_revision:
            raise SteerRace(_REVISION_RACES[0])
        if admission.context_revision != binding.context_revision:
            raise SteerRace(_REVISION_RACES[1])

    def require_identity(self, captured: object, current: object, *, identity_race: str | None = None) -> None:
        if captured != current:
            if identity_race is not None:
                raise SteerRace(identity_race)
            self._close()
            raise RuntimeError("submission admission state changed without a revision; service admission is closed")

    def stop_target_matches(
        self, binding_id: str, *, captured: object, current: object, revision: int | None = None,
    ) -> bool:
        """A gone start has ended. A stale displayed revision or target rejects the control."""
        if revision is None:
            return captured == current
        if revision != self.revision(binding_id):
            raise ThreadActivityChanged("会话运行状态已经变化，本次操作未执行；请刷新 /sessions。")
        if captured != current:
            raise ThreadActivityChanged("会话当前的任务已经变化，本次操作未执行；请刷新 /sessions。")
        return True

    def require_scheduled_access(self, binding_id: str, *, joining_execution: str | None = None) -> None:
        if self.handoff.reservation(self._bindings, binding_id, joining_execution) is not None:
            raise ScheduledInitialStartConflict("定时任务正在启动，请稍后重发。")

    def mark_execution_unknown(self, target: StartedTurn) -> None:
        """A dead host cannot supply the terminal for an accepted scheduled opening."""
        run = self._bindings.schedules.new_topic_run_for_binding(target.binding_id)
        if run is None or run.barrier != "held" or run.initial_turn_id != target.turn_id:
            return
        binding = self._bindings.find_by_native_thread_id(target.thread_id)
        if binding is not None and binding.id == target.binding_id:
            self._bindings.schedules.set_run(run.id, barrier="unknown", error_code="read_unavailable")

    def record_initial_failure(self, run_id: str, binding_id: str, proof: InputRejected | InputResultUnknown) -> None:
        record_run_proof(self._bindings, run_id, binding_id, proof, initial=True)

    def fail_initial(self, run_id: str, binding_id: str, *, begun: bool, rejected: bool) -> None:
        _fail_initial(self._bindings, run_id, binding_id, begun=begun, rejected=rejected)

    def accept(
        self, receipt: Submission, *, cursor: ContextCursorCommit | None = None, initial_run_id: str | None = None,
    ) -> Submission:
        """Commit native positive proof before the adapter can deliver a terminal."""
        try:
            if initial_run_id is not None:
                try:
                    record_run_proof(self._bindings, initial_run_id, receipt.binding_id, receipt, initial=True, handoff=self.handoff)
                except BaseException as error:
                    raise TurnStartFailed(
                        f"{self._backend_label} 已接受本次定时任务，但首次 Turn 引用未能持久化；"
                        "服务已停止接收新任务，请重启后对账。"
                    ) from error
            if cursor is not None:
                try:
                    self._bindings.commit_context_anchor(
                        binding_id=receipt.binding_id, expected_context_revision=cursor.expected_context_revision,
                        anchor=cursor.anchor,
                    )
                except BaseException as error:
                    raise ContextBoundaryCommitFailed(
                        f"任务已被 {self._backend_label} 接受，但 @ 上下文边界未能持久化；"
                        "服务已停止接收新任务，请重启后对账。"
                    ) from error
        except BaseException:
            self._close()
            if receipt.release_receipt_attempt is not None:
                receipt.release_receipt_attempt()
            raise
        return receipt
