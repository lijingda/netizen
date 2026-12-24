"""Read the native account quota through the bounded ADR 0117 JSON command."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from ...account_rate_limits import (
    AccountRateLimitBucket, AccountRateLimitsSnapshot, AccountRateLimitsUnavailable, AccountRateLimitWindow,
)
from .catalog import native_timestamp

MAX_OUTPUT = 1024 * 1024
READ_TIMEOUT = 20.0


def _snapshot(data: bytearray) -> AccountRateLimitsSnapshot:
    try:
        envelope = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise AccountRateLimitsUnavailable() from None
    command = envelope.get("command") if isinstance(envelope, dict) else None
    payload = command.get("data") if isinstance(command, dict) else None
    groups = payload.get("groups") if isinstance(payload, dict) else None
    if not isinstance(groups, list):
        raise AccountRateLimitsUnavailable()
    buckets = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("name"), str) or not isinstance(group.get("buckets"), list):
            continue
        windows = {}
        for entry in group["buckets"]:
            if not isinstance(entry, dict) or entry.get("window") not in ("5h", "weekly"):
                continue
            fraction = entry.get("remaining_fraction")
            if not isinstance(fraction, (float, int)) or isinstance(fraction, bool) or not 0 <= fraction <= 1:
                continue
            reset = native_timestamp(entry.get("reset_time"))
            if "reset_time" in entry and reset is None:
                continue
            key = entry["window"]
            windows[key] = AccountRateLimitWindow(round((1 - fraction) * 100), 300 if key == "5h" else 10080, reset)
        if windows:
            buckets.append(AccountRateLimitBucket(None, group["name"], windows.get("5h"), windows.get("weekly")))
    if not buckets:
        raise AccountRateLimitsUnavailable()
    return AccountRateLimitsSnapshot(tuple(buckets))


async def _bounded_output(reader: socket.socket) -> bytearray:
    loop = asyncio.get_running_loop()
    data = bytearray()
    while len(data) < MAX_OUTPUT:
        chunk = await loop.sock_recv(reader, min(64 * 1024, MAX_OUTPUT - len(data)))
        if not chunk:
            return data
        data.extend(chunk)
    # A response exactly at the limit is valid if stdout closes here. Peek at
    # the next readable event without consuming a byte beyond the limit.
    ready = asyncio.Event()
    loop.add_reader(reader, ready.set)
    try:
        await ready.wait()
        if reader.recv(1, socket.MSG_PEEK):
            raise AccountRateLimitsUnavailable()
    finally:
        loop.remove_reader(reader)
    return data


class AgyQuota:
    def __init__(self, executable: str, environment: Callable[[], dict[str, str]], root: Path) -> None:
        self._executable = executable
        self._environment = environment
        self._root = root

    async def account_rate_limits(self) -> AccountRateLimitsSnapshot:
        null = asyncio.subprocess.DEVNULL
        child = None
        try:
            async with asyncio.timeout(READ_TIMEOUT):
                # Own the stdout endpoint so an oversized or stalled writer cannot
                # block wait() on an undrained asyncio subprocess pipe.
                reader, writer = socket.socketpair()
                with reader, writer:
                    reader.setblocking(False)
                    child = await asyncio.create_subprocess_exec(self._executable, "usage", "--json",
                        env=self._environment(), cwd=self._root, stdin=null, stderr=null, stdout=writer.fileno())
                    writer.close()
                    data = await _bounded_output(reader)
                    if await child.wait() != 0:
                        raise AccountRateLimitsUnavailable()
                    return _snapshot(data)
        except (OSError, TimeoutError):
            raise AccountRateLimitsUnavailable() from None
        finally:
            if child is not None and child.returncode is None:
                with suppress(ProcessLookupError):
                    child.kill()
                await child.wait()
