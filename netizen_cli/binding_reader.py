"""Single bounded query executor and connection lifecycle for BindingStore."""
from __future__ import annotations

import asyncio
import concurrent.futures
import math
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from typing import Any, TypeVar

from .binding_records import BindingQueryBusy, BindingQueryClosed, BindingQueryTimeout
from .schedules.store import register_query_functions


# Includes the running query and all submitted queries waiting for the reader.
_ADMIN_QUERY_CAPACITY = 32


_QueryResult = TypeVar("_QueryResult")


def _consume_query_exception(future: asyncio.Future[_QueryResult]) -> None:
    # A timed-out/cancelled caller may no longer be awaiting this result.
    if not future.cancelled():
        future.exception()


class BindingReader:
    _connection: sqlite3.Connection
    _connection_target: str
    _connection_uri: bool
    _lock: threading.RLock

    def _initialize_query_executor(self) -> None:
        self._query_state_lock = threading.Lock()
        self._query_futures: set[concurrent.futures.Future[Any]] = set()
        self._query_closing = False
        self._closed = False
        self._query_connection: sqlite3.Connection | None = None
        self._query_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="netizen-binding-query",
        )

    def _open_query_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self._connection_target,
            uri=self._connection_uri,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 0")
            connection.execute("PRAGMA query_only = ON")
            register_query_functions(connection)
        except BaseException:
            connection.close()
            raise
        return connection

    async def _read_rows(
        self,
        statement: str,
        parameters: Sequence[object] = (),
        *,
        deadline_seconds: float,
    ) -> list[sqlite3.Row]:
        def operation(connection: sqlite3.Connection) -> list[sqlite3.Row]:
            return connection.execute(statement, tuple(parameters)).fetchall()

        result = await self._submit_query(
            operation,
            deadline_seconds=deadline_seconds,
        )
        return result

    async def _submit_query(
        self,
        operation: Callable[[sqlite3.Connection], "_QueryResult"],
        *,
        deadline_seconds: float,
    ) -> "_QueryResult":
        if not math.isfinite(deadline_seconds) or deadline_seconds <= 0:
            raise ValueError("query deadline must be positive and finite")
        deadline = time.monotonic() + deadline_seconds
        with self._query_state_lock:
            if self._query_closing:
                raise BindingQueryClosed("Binding Store query reader is closed")
            if len(self._query_futures) >= _ADMIN_QUERY_CAPACITY:
                raise BindingQueryBusy("Admin query capacity is full")
            future = self._query_executor.submit(
                self._execute_query,
                operation,
                deadline,
            )
            self._query_futures.add(future)
        future.add_done_callback(self._query_finished)
        wrapped = asyncio.wrap_future(future)
        wrapped.add_done_callback(_consume_query_exception)
        # wait() never cancels the worker future. Keep counting queued work even
        # after its caller leaves: cancelling it would leave executor queue items
        # behind while returning capacity early, allowing an unbounded backlog.
        remaining = deadline - time.monotonic()
        if remaining > 0:
            done, _ = await asyncio.wait((wrapped,), timeout=remaining)
            if done:
                return wrapped.result()
        if future.done():
            return future.result()
        raise BindingQueryTimeout("Binding Store query exceeded its deadline")

    def _execute_query(
        self,
        operation: Callable[[sqlite3.Connection], "_QueryResult"],
        deadline: float,
    ) -> "_QueryResult":
        expired = False

        def progress() -> int:
            nonlocal expired
            expired = time.monotonic() >= deadline
            return int(expired)

        connection = self._query_connection or self._connection
        lock = self._lock if self._query_connection is None else nullcontext()
        with lock:
            if time.monotonic() >= deadline:
                raise BindingQueryTimeout("Binding Store query exceeded its deadline")
            connection.set_progress_handler(progress, 100)
            try:
                result = operation(connection)
                # Short statements may not reach the progress callback interval.
                if time.monotonic() >= deadline:
                    raise BindingQueryTimeout("Binding Store query exceeded its deadline")
                return result
            except sqlite3.OperationalError as error:
                message = str(error).lower()
                if expired or "interrupted" in message:
                    raise BindingQueryTimeout(
                        "Binding Store query exceeded its deadline"
                    ) from error
                if "locked" in message or "busy" in message:
                    raise BindingQueryBusy("Binding Store query reader is busy") from error
                raise
            finally:
                connection.set_progress_handler(None, 0)

    def _query_finished(
        self,
        future: concurrent.futures.Future[Any],
    ) -> None:
        with self._query_state_lock:
            self._query_futures.discard(future)

    async def drain_queries(self) -> None:
        """Wait for every already-submitted Admin read, including cancelled callers."""

        while True:
            with self._query_state_lock:
                futures = tuple(self._query_futures)
            if not futures:
                return
            wrapped = [asyncio.wrap_future(future) for future in futures]
            for waiter in wrapped:
                waiter.add_done_callback(_consume_query_exception)
            await asyncio.wait(wrapped)

    async def aclose(self) -> None:
        """Close query admission, drain it, then close both owned connections."""

        with self._query_state_lock:
            if self._closed:
                return
            self._query_closing = True
        await self.drain_queries()
        if self._query_connection is not None:
            await asyncio.wrap_future(
                self._query_executor.submit(self._query_connection.close)
            )
            self._query_connection = None
        await asyncio.to_thread(
            self._query_executor.shutdown,
            wait=True,
            cancel_futures=False,
        )
        with self._lock:
            self._connection.close()
        with self._query_state_lock:
            self._closed = True

    def close(self) -> None:
        """Synchronous compatibility close; async services should await ``aclose``."""

        with self._query_state_lock:
            if self._closed:
                return
            self._query_closing = True
            futures = tuple(self._query_futures)
        try:
            for future in futures:
                try:
                    future.result()
                except Exception:
                    pass
        finally:
            if self._query_connection is not None:
                self._query_executor.submit(self._query_connection.close).result()
                self._query_connection = None
            self._query_executor.shutdown(wait=True, cancel_futures=False)
            with self._lock:
                self._connection.close()
            with self._query_state_lock:
                self._closed = True
