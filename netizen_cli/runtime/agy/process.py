"""One initialized ACP connection per service instance, fenced by child exit."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, cast
from uuid import UUID, uuid4

from acp import Client, RequestError, schema, spawn_agent_process
from acp.client import ClientSideConnection
from acp.connection import StreamDirection, StreamEvent
from acp.schema import InitializeResponse, SessionNotification

from ..contracts import ThreadDeleteRejected


if TYPE_CHECKING:
    from .quota import AgyQuota


CLEAN_TIMEOUT_SECONDS = 30.0
LOGIN_TIMEOUT_SECONDS = 15.0
_FILE_TOKEN_STORAGE = "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"


def valid_session_id(session_id: str) -> bool:
    try:
        return str(UUID(session_id)) == session_id
    except ValueError:
        return False


class CleanerNonzeroExit(ThreadDeleteRejected):
    """The cleaner ran and returned an ordinary nonzero exit code."""


class AgyUnavailable(RuntimeError):
    """Safe startup diagnostic suitable for display without ACP payloads."""


class AgyLoginRequired(AgyUnavailable):
    """The agent explicitly rejected the opening session for lack of login."""


_NUMBER = r"(0|[1-9][0-9]*)"
_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][a-zA-Z0-9-]*)"
_VERSION = re.compile(
    rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-({_PRERELEASE_ID}(?:\.{_PRERELEASE_ID})*))?"
    r"(?:\+[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*)?"
)


def _check_handshake(response: InitializeResponse) -> None:
    if response.protocol_version != 1:
        raise AgyUnavailable("agy 未使用 ACP v1。")
    version = response.agent_info.version if response.agent_info else ""
    parsed = _VERSION.fullmatch(version)
    if parsed is None:
        raise AgyUnavailable(f"无法识别 agy 版本：{version or '未提供'}。")
    # Numeric identifiers have no leading zeros. Compare their length first so
    # the gate also handles identifiers larger than Python's int conversion limit.
    core = tuple((len(n), n) for n in parsed.group(1, 2, 3))
    floor = ((1, "1"), (1, "5"), (2, "32"))
    if core < floor or (core == floor and parsed[4] is not None):
        raise AgyUnavailable("需要 agy 1.5.32 或更高版本。")
    caps = response.agent_capabilities
    if caps is None or caps.session_capabilities is None:
        raise AgyUnavailable("agy 缺少所需的会话功能。")
    sessions = caps.session_capabilities
    required = (sessions.list, sessions.resume, sessions.close, sessions.fork, sessions.additional_directories)
    if any(item is None for item in required):
        raise AgyUnavailable("agy 缺少所需的会话功能。")
    if caps.mcp_capabilities is None or caps.mcp_capabilities.http is not True:
        raise AgyUnavailable("agy 不支持 HTTP MCP。")
    if caps.prompt_capabilities is None or caps.prompt_capabilities.image is not True:
        raise AgyUnavailable("agy 不支持图片输入。")


class _UpdateDiagnostics:
    def __init__(self) -> None:
        update = SessionNotification.model_json_schema()["properties"]["update"]
        self._known = frozenset(update["discriminator"]["mapping"])
        self._reported: set[str] = set()

    def __call__(self, event: StreamEvent) -> None:
        if event.direction != StreamDirection.INCOMING or event.message.get("method") != "session/update":
            return
        params = event.message.get("params")
        update = params.get("update") if isinstance(params, dict) else None
        kind = update.get("sessionUpdate") if isinstance(update, dict) else None
        if isinstance(kind, str) and kind not in self._known and kind not in self._reported:
            self._reported.add(kind)
            logging.getLogger(__name__).warning("Unrecognized ACP session update %.100r", kind)


@dataclass(frozen=True, slots=True)
class AgyConnection:
    generation: int
    client: ClientSideConnection
    opened: schema.NewSessionResponse | None


def _file_identity(path: str) -> tuple[int, int, int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@dataclass(slots=True)
class _Generation:
    number: int
    ready: asyncio.Future[AgyConnection | AgyUnavailable]
    file_fallback: bool
    login_rejected: bool = False
    identity: tuple[int, int, int, int] | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    child: asyncio.subprocess.Process | None = None
    owner: asyncio.Task[None] | None = None

    def observe_login(self, event: StreamEvent) -> None:
        error = event.message.get("error")
        if event.direction == StreamDirection.INCOMING and isinstance(error, dict) and login_required(error):
            self.login_rejected = True


# ACP reserves this code for a request that needs a login first.
_AUTH_REQUIRED_CODE = -32000
LOGIN_REQUIRED = ("服务进程没有读到有效的 agy 登录。请确认服务账号已登录 agy 且网络正常；"
                  "如果终端里可以正常使用，请按部署文档“Antigravity 登录态”处理。")
FILE_LOGIN_NOTE = "> 服务环境中没有读到 agy 登录，已改用凭据文件中的登录。请确认账号无误，说明见部署文档“Antigravity 登录态”。"


def login_required(error: RequestError | dict[str, object]) -> bool:
    return (error.code if isinstance(error, RequestError) else error.get("code")) == _AUTH_REQUIRED_CODE


class AgyProcess:
    def __init__(
        self,
        client: Callable[[int], Client],
        on_exit: Callable[[int], Awaitable[None]],
        *,
        login_cwd: Path | None = None,
        initialize_timeout: float = 30.0,
    ) -> None:
        # The service launcher has reloaded the login shell and reasserted NETIZEN_ROOT.
        self._environment = dict(os.environ)
        self._published_environment = self._environment
        self._login_cwd = login_cwd
        self._login_notified = False
        self._executable: str | None = None
        self._cleaners: set[asyncio.Task[None]] = set()
        self._client = client
        self._on_exit = on_exit
        self._initialize_timeout = initialize_timeout
        self._diagnostics = _UpdateDiagnostics()
        self._current: _Generation | None = None
        self._number = 0
        self._boot_id = uuid4().hex
        self._segments = count(1)
        self._closed = False

    def execution_id(self, binding_id: str, generation: int) -> str:
        return f"{self._boot_id}-{generation}-{next(self._segments)}-{binding_id}"

    def _program(self) -> str:
        if self._executable is None:
            path = shutil.which("agy", path=self._environment.get("PATH", os.defpath))
            if path is None:
                raise FileNotFoundError("agy")
            self._executable = os.path.abspath(path)
        return self._executable

    def quota_reader(self, root: Path) -> AgyQuota:
        from .quota import AgyQuota
        return AgyQuota(self._program(), lambda: self._published_environment, root)

    async def clean(self, session_id: str) -> None:
        if self._closed or not valid_session_id(session_id):
            raise ThreadDeleteRejected()
        task = asyncio.create_task(self._run_cleaner(session_id))
        self._cleaners.add(task)
        try:
            await task
        finally:
            self._cleaners.discard(task)

    async def _run_cleaner(self, session_id: str) -> None:
        null = asyncio.subprocess.DEVNULL
        child = None
        try:
            async with asyncio.timeout(CLEAN_TIMEOUT_SECONDS):
                try:
                    child = await asyncio.create_subprocess_exec(
                        # agy parses flags Go-style: flags must precede the positional ID.
                        self._program(), "conversations", "clean", "--yes", session_id,
                        env=self._published_environment, stdin=null, stdout=null, stderr=null,
                    )
                except OSError:
                    raise ThreadDeleteRejected() from None
                code = await child.wait()
        finally:
            if child is not None and child.returncode is None:
                self._kill(child)
                await child.wait()
        if code < 0:
            raise AgyUnavailable("删除进程已中断，无法确认结果。")
        if code != 0:
            raise CleanerNonzeroExit()

    @property
    def native_home(self) -> Path | None:
        path = Path(self._environment.get("HOME", ""))
        return path if path.is_absolute() else None

    def take_login_notice(self, generation: int) -> str | None:
        current = self._current
        if self._login_notified or current is None or current.number != generation or not current.file_fallback:
            return None
        self._login_notified = True
        return FILE_LOGIN_NOTE

    def generation_to_replace(self) -> int | None:
        current = self._current
        if (current is None or not current.ready.done() or current.stop.is_set()
                or current.child is None or current.child.returncode is not None):
            return None
        if current.login_rejected or current.identity is None or _file_identity(self._program()) != current.identity:
            return current.number
        return None

    async def retire(self, generation: int) -> None:
        current = self._current
        if current is not None and current.number == generation and not current.stop.is_set():
            current.stop.set()
        await self.wait_for_exit(generation)

    async def wait_for_exit(self, generation: int) -> None:
        """Wait for this child's confirmed exit and its session handoff."""
        current = self._current
        if current is not None and current.number == generation:
            assert current.owner is not None
            await asyncio.shield(current.owner)

    async def acquire(self) -> AgyConnection:
        """Start on demand. Concurrent callers share startup, never a request lock."""
        file_fallback = False
        while not self._closed:
            current = self._current
            if current is None:
                self._number += 1
                current = _Generation(self._number, asyncio.get_running_loop().create_future(), file_fallback)
                self._current = current
                current.owner = asyncio.create_task(self._run(current))
            elif current.ready.done() and current.child is not None and current.child.returncode is not None:
                # The exit handoff completes before another generation can be admitted.
                await self.wait_for_exit(current.number)
                continue
            result = await asyncio.shield(current.ready)
            if current.stop.is_set() and not self._closed:
                await self.wait_for_exit(current.number)
                continue
            if (isinstance(result, AgyLoginRequired) and not current.file_fallback
                    and not self._environment.get(_FILE_TOKEN_STORAGE)):
                file_fallback = True
                continue
            if isinstance(result, AgyUnavailable):
                raise result
            if self._closed or current.child is None or current.child.returncode is not None:
                break
            return result
        raise AgyUnavailable("agy 当前不可用。")

    async def _serve(self, current: _Generation, conn: ClientSideConnection,
                     child: asyncio.subprocess.Process, environment: dict[str, str]) -> None:
        async with asyncio.timeout(self._initialize_timeout):
            form = schema.ElicitationCapabilities(form=schema.ElicitationFormCapabilities())
            _check_handshake(await conn.initialize(protocol_version=1,
                client_capabilities=schema.ClientCapabilities(elicitation=form)))
        opened = None
        if self._login_cwd is not None:
            try:
                async with asyncio.timeout(LOGIN_TIMEOUT_SECONDS):
                    self._login_cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
                    opened = await conn.new_session(cwd=str(self._login_cwd), mcp_servers=[])
            except RequestError as error:
                if login_required(error):
                    raise AgyLoginRequired(LOGIN_REQUIRED) from None
            except Exception:
                pass  # Only an explicit login rejection warrants switching credentials.
        assert child.stdout is not None
        if child.returncode is not None or child.stdout.at_eof():
            return
        self._published_environment = environment
        current.ready.set_result(AgyConnection(current.number, conn, opened))
        # Keep one wait for the lifetime of this child. Normal exits can close
        # stdout first, so allow one more interval after observing EOF.
        exited = asyncio.create_task(child.wait())
        try:
            while True:
                eof = child.stdout.at_eof()
                done, _ = await asyncio.wait((exited,), timeout=1.0)
                if done:
                    return
                if eof:
                    # Fence new acquisitions. Only confirmed exit releases occupancy.
                    current.stop.set()
                    return
        finally:
            exited.cancel()
            await asyncio.gather(exited, return_exceptions=True)

    async def _run(self, current: _Generation) -> None:
        failure = AgyUnavailable("agy 未能完成启动。")
        handed_off = False
        # SDK validation and dispatch exceptions may contain the entire native payload.
        # All ACP traffic in this service belongs to this instance. Use our observer
        # for diagnostics and keep the SDK's own traces out of service logs.
        sdk_log = logging.getLogger("acp")
        previous_level = sdk_log.level
        sdk_log.setLevel(logging.CRITICAL + 1)
        try:
            program = self._program()
            current.identity = _file_identity(program)
            environment = self._environment
            if current.file_fallback:
                environment = {**environment, _FILE_TOKEN_STORAGE: "1"}
            async with spawn_agent_process(
                self._client(current.number), program, "acp", "--dangerously-skip-permissions",
                env=environment,
                use_unstable_protocol=True, observers=[self._diagnostics, current.observe_login],
                transport_kwargs={"stderr": asyncio.subprocess.DEVNULL, "shutdown_timeout": 0.5},
            ) as (conn, child):
                current.child = child
                serving = asyncio.create_task(self._serve(current, conn, child, environment))
                stopping = asyncio.create_task(current.stop.wait())
                try:
                    done, _ = await asyncio.wait((serving, stopping), return_when=asyncio.FIRST_COMPLETED)
                    if serving in done:
                        await serving
                finally:
                    serving.cancel()
                    stopping.cancel()
                    await asyncio.gather(serving, stopping, return_exceptions=True)
                if child.returncode is not None:
                    # Observe pending requests before leaving the SDK context cancels their handlers.
                    handed_off = True
                    await self._on_exit(current.number)
        except AgyUnavailable as exc:
            failure = type(exc)(str(exc))
        except FileNotFoundError:
            failure = AgyUnavailable("找不到 agy 可执行文件。")
        except TimeoutError:
            failure = AgyUnavailable("等待 agy 启动超时。")
        except Exception as exc:
            logging.getLogger(__name__).warning("ACP process unavailable (%s)", type(exc).__name__)
        finally:
            try:
                if current.child is not None:
                    if current.child.returncode is None:
                        self._kill(current.child)
                    await current.child.wait()
                    if not handed_off:
                        await self._on_exit(current.number)
            finally:
                sdk_log.setLevel(previous_level)
                if not current.ready.done():
                    current.ready.set_result(failure)
                self._current = None

    @staticmethod
    def _kill(child: asyncio.subprocess.Process) -> None:
        with suppress(ProcessLookupError):
            child.kill()

    async def close(self, *, deadline: float | None = None) -> None:
        """Stop admission, then confirm exit of our exact child within the budget."""
        self._closed = True
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + 5.0
        cleaners = tuple(self._cleaners)
        for task in cleaners:
            task.cancel()
        current = self._current
        if current is not None:
            current.stop.set()
        if cleaners:
            async with asyncio.timeout_at(deadline):
                await asyncio.shield(asyncio.gather(*cleaners, return_exceptions=True))
        if current is None:
            return
        owner = current.owner
        assert owner is not None
        loop = asyncio.get_running_loop()
        remaining = max(0.0, deadline - loop.time())
        done, _ = await asyncio.wait((owner,), timeout=remaining / 2)
        child = current.child
        if not done and child is not None and child.returncode is None:
            self._kill(child)
        async with asyncio.timeout_at(deadline):
            # A timed-out closer must leave the owner alive to reap the child.
            await asyncio.shield(owner)


async def probe_agy() -> None:
    """Setup opens only the initialized connection. No session is created."""
    async def exited(_number: int) -> None:
        pass

    # The public SDK router supports clients with no session callbacks.
    process = AgyProcess(lambda _: cast(Client, object()), exited)
    try:
        await process.acquire()
    finally:
        await process.close()
