"""ACP v1 catalogue pages and bounded exact-row lookups."""

from __future__ import annotations

import asyncio
from datetime import datetime
from itertools import islice
from pathlib import Path

from acp import RequestError, schema
from acp.client import ClientSideConnection

from ...session_providers import DirectoryPage, SessionDirectory
from ...session_views import SessionQuery
from .. import limits
from ..contracts import InputRejected, NativeThreadCatalogPage, NativeThreadMetadata, ThreadCatalogError
from .process import LOGIN_REQUIRED, AgyProcess, login_required

# The first session/list of each agy process waits for the network: 2.6-5.6 s measured on 1.6.5.
_SESSION_LOOKUP_SECONDS = 15


def native_timestamp(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return int(parsed.timestamp()) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _metadata(row: schema.SessionInfo) -> NativeThreadMetadata:
    return NativeThreadMetadata(row.session_id, row.title, "", native_timestamp(row.updated_at))


def session_directory(process: AgyProcess) -> SessionDirectory:
    async def read(query: SessionQuery, *, cursor: str | None, deadline: float) -> NativeThreadCatalogPage:
        try:
            async with asyncio.timeout_at(deadline):
                client = (await process.acquire()).client
                page = await client.list_sessions(cursor=cursor)
        except TimeoutError:
            raise
        except Exception:
            raise ThreadCatalogError("暂时无法读取会话列表。") from None
        return NativeThreadCatalogPage(tuple(_metadata(row) for row in page.sessions), page.next_cursor)

    async def summary_exact(thread_id: str) -> NativeThreadMetadata:
        try:
            client = (await process.acquire()).client
            row = await find_session_row(client, thread_id)
            if row is not None:
                return _metadata(row)
        except TimeoutError:
            raise
        except Exception:
            raise ThreadCatalogError("暂时无法读取会话摘要。") from None
        raise ThreadCatalogError("会话列表中未找到该会话。")

    # ACP has no requested page size or sort order. Cap the returned rows at the adapter's catalogue read bound.
    return SessionDirectory(
        active_page=DirectoryPage(read, limits.THREAD_CATALOG_MAX_ITEMS, frozenset(), timestamp_fields=frozenset({"updated_at"})),
        summary_exact=summary_exact,
    )


async def find_session_row(client: ClientSideConnection, session_id: str) -> schema.SessionInfo | None:
    """None proves absence only after exhausting the native cursor within the read limits."""
    cursor = None
    seen: set[str] = set()
    remaining = limits.THREAD_CATALOG_MAX_ITEMS
    async with asyncio.timeout(_SESSION_LOOKUP_SECONDS):
        for _ in range(limits.THREAD_CATALOG_MAX_PAGES):
            page = await client.list_sessions(cursor=cursor)
            match = next((row for row in islice(page.sessions, remaining) if row.session_id == session_id), None)
            if match is not None:
                return match
            remaining -= len(page.sessions)
            if remaining < 0:
                break
            cursor = page.next_cursor
            if cursor is None:
                return None
            if not cursor or not remaining or cursor in seen:
                break
            seen.add(cursor)
    raise ThreadCatalogError("无法完整读取会话列表。")


async def exact_workspace_row(client: ClientSideConnection, session_id: str) -> schema.SessionInfo:
    """Only the matching active row proves cwd. An exhausted scan proves no lifecycle state."""
    try:
        row = await find_session_row(client, session_id)
        if row is not None and Path(row.cwd).is_absolute():
            return row
    except Exception as error:
        if isinstance(error, RequestError) and login_required(error):
            raise InputRejected(LOGIN_REQUIRED + "本条消息未发送。") from None
    raise InputRejected("无法核实工作目录。")
