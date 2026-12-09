"""ACP v1 catalogue pages and the bounded exact-row lookup used to prove cwd."""

from __future__ import annotations

import asyncio
from datetime import datetime
from itertools import islice
from pathlib import Path

from acp import schema
from acp.client import ClientSideConnection

from ...session_providers import DirectoryPage, SessionDirectory
from ...session_views import SessionQuery
from .. import limits
from ..contracts import InputRejected, NativeThreadCatalogPage, NativeThreadMetadata, ThreadCatalogError
from .process import AgyProcess


def native_timestamp(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return int(parsed.timestamp()) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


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
        return NativeThreadCatalogPage(tuple(
            NativeThreadMetadata(row.session_id, row.title, "", native_timestamp(row.updated_at))
            for row in page.sessions
        ), page.next_cursor)

    return SessionDirectory(active_page=DirectoryPage(read))


async def exact_workspace_row(client: ClientSideConnection, session_id: str) -> schema.SessionInfo:
    """Only the matching active row proves cwd. An exhausted scan proves no lifecycle state."""
    cursor = None
    seen: set[str] = set()
    remaining = limits.THREAD_CATALOG_MAX_ITEMS
    try:
        async with asyncio.timeout(limits.PREPARED_CWD_READ_TIMEOUT_SECONDS):
            for _ in range(limits.THREAD_CATALOG_MAX_PAGES):
                page = await client.list_sessions(cursor=cursor)
                row = next((item for item in islice(page.sessions, remaining) if item.session_id == session_id), None)
                if row is not None:
                    if Path(row.cwd).is_absolute():
                        return row
                    break
                remaining -= len(page.sessions)
                cursor = page.next_cursor
                if remaining <= 0 or not cursor or cursor in seen:
                    break
                seen.add(cursor)
    except Exception:
        raise InputRejected("无法核实工作目录。") from None
    raise InputRejected("无法核实工作目录。")
