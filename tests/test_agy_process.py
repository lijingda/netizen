from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from netizen_cli.runtime.agy.session_resources import AgySessionResources
from acp import RequestError, spawn_agent_process
from acp.connection import StreamDirection, StreamEvent
from acp.schema import InitializeResponse

from netizen_cli.runtime.agy.process import AgyLoginRequired, AgyProcess, AgyUnavailable, _check_handshake


FIXTURES = Path(__file__).parent / "fixtures" / "agy"
FILE_STORAGE = "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"
LOGIN_ERROR = {"code": -32000, "message": "Authentication required"}
INITIALIZE = {"expect": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {"fs": {}, "auth": {}, "elicitation": {"form": {}}}}}


def handshake():
    return json.loads((FIXTURES / "initialize.json").read_text())


class Client:
    def __init__(self):
        self.updates = asyncio.Queue()

    async def session_update(self, session_id, update, **kwargs):
        self.updates.put_nowait((session_id, update.session_update))


class ScriptedAcpTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.login_cwd = self.directory / "model-catalog"
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(FILE_STORAGE, None)
        self.executable = self.directory / "agy"
        self.executable.write_text(f"#!{sys.executable}\n" + (FIXTURES / "agent.py").read_text())
        self.executable.chmod(0o700)
        self.resources = AgySessionResources()
        self.clients = {}
        self.exits = asyncio.Queue()

    async def asyncSetUp(self):
        self.skill_root = self.directory / "skill-root"
        inner = self.skill_root / ".agents" / "skills"
        inner.mkdir(parents=True)
        await self.resources.prepare_root(inner)

    def owner(self, *, timeout=5.0, on_exit=None):
        def client(generation):
            self.clients[generation] = Client()
            return self.clients[generation]

        # Use only the fixture PATH. The SDK defaults drop the two login-shell values.
        with self.environment():
            owner = AgyProcess(client, on_exit or self.exits.put, login_cwd=self.login_cwd, initialize_timeout=timeout)
        self.addAsyncCleanup(owner.close)
        return owner

    def environment(self):
        return patch.dict(os.environ, {"PATH": str(self.directory), "SCRIPTED_ACP_DIR": str(self.directory),
                                       "SCRIPTED_LOGIN_VALUE": "from-launcher"})

    def replace_executable(self):
        replacement = self.directory / "agy.new"
        replacement.write_bytes(self.executable.read_bytes())
        replacement.chmod(0o700)
        stamp = self.executable.stat().st_mtime_ns
        os.utime(replacement, ns=(stamp, stamp))
        os.rename(replacement, self.executable)

    def login(self, error=None):
        response = {"error": error} if error else {"result": {"sessionId": "catalog"}}
        return ({"expect": "session/new", "params": {"cwd": str(self.login_cwd), "mcpServers": []}},
                {"reply": "session/new", **response})

    def script(self, *steps, result=None, login=None, fallback=False):
        init = (INITIALIZE, {"reply": "initialize", "result": result or handshake()})
        script = (*init, *(self.login() if login is None else login), *steps)
        if fallback:
            self.steps(*init, *self.login(LOGIN_ERROR), file_steps=script)
        else:
            self.steps(*script)

    def steps(self, *steps, file_steps=None):
        script = steps if file_steps is None else {"native": steps, "file": file_steps}
        (self.directory / "steps.json").write_text(json.dumps(script))

    def modes(self, command="acp"):
        records = (self.directory / "environments").read_text().splitlines()
        return [value for name, value in map(json.loads, records) if name == command]

    def starts(self):
        record = self.directory / "starts"
        return [int(s) for s in record.read_text().splitlines()] if record.exists() else []

    async def at_barrier(self):
        async with asyncio.timeout(5):
            while not (self.directory / "waiting").exists():
                await asyncio.sleep(0.01)

    async def next_exit(self):
        return await asyncio.wait_for(self.exits.get(), 5)

    def assert_exited(self, pid):
        # The scripted child has exited and the SDK/event loop has reaped it.
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


class AgyProcessTests(ScriptedAcpTest):
    async def test_native_login_publishes_the_opened_session_without_a_second_start(self):
        self.script()
        owner = self.owner()
        handle = await owner.acquire()
        self.assertEqual(handle.opened.session_id, "catalog")
        self.assertEqual(self.login_cwd.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.modes(), [None])

    async def test_concurrent_callers_share_file_fallback_after_native_exit_handoff(self):
        release = asyncio.Event()

        async def handoff(number):
            await self.exits.put(number)
            await release.wait()

        self.script(fallback=True)
        owner = self.owner(on_exit=handoff)
        self.addCleanup(release.set)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            callers = [group.create_task(owner.acquire()) for _ in range(4)]
            self.assertEqual(await self.next_exit(), 1)
            pid, = self.starts()
            self.assert_exited(pid)
            retired = owner._current
            self.assertFalse(any(c.done() for c in callers))
            callers.append(group.create_task(owner.acquire()))
            release.set()
        handle = callers[0].result()
        self.assertTrue(all(c.result() is handle for c in callers))
        self.assertEqual((handle.generation, handle.opened.session_id), (2, "catalog"))
        self.assertEqual(self.modes(), [None, "1"])
        retired.observe_login(StreamEvent(StreamDirection.INCOMING, {"error": LOGIN_ERROR}))
        self.assertIsNone(owner.generation_to_replace())

    async def test_outgoing_login_error_and_malformed_errors_do_not_mark_the_process(self):
        async def refuse(**kwargs):
            raise RequestError.auth_required()

        request = {"id": 70, "request": "session/request_permission",
                   "params": {"sessionId": "s", "toolCall": {"toolCallId": "t"}, "options": []}}
        self.script({"expect": "session/list"}, request,
                    {"receive": [{"id": 70, "error": RequestError.auth_required().to_error_obj()}]},
                    {"reply": "session/list", "result": {"sessions": []}})
        owner = self.owner()
        with patch.object(Client, "request_permission", staticmethod(refuse), create=True):
            handle = await owner.acquire()
            await asyncio.wait_for(handle.client.list_sessions(), 5)
        for error in (None, "invalid", [], {}, {"code": "-32000"}):
            owner._current.observe_login(StreamEvent(StreamDirection.INCOMING, {"error": error}))
        self.assertIsNone(owner.generation_to_replace())

    async def test_joined_native_rejection_still_shares_the_file_fallback(self):
        late = []

        async def handoff(number):
            if number == 1:
                # Queue the new caller before the original waiter resumes from ready.
                late.append(asyncio.create_task(owner.acquire()))

        def spawn(*args, **kwargs):
            for pid in self.starts():
                self.assert_exited(pid)
            return spawn_agent_process(*args, **kwargs)

        self.script(fallback=True)
        owner = self.owner(on_exit=handoff)
        with patch("netizen_cli.runtime.agy.process.spawn_agent_process", spawn):
            async with asyncio.timeout(5):
                first, = await asyncio.gather(owner.acquire(), return_exceptions=True)
                second, = await asyncio.gather(*late)
        self.assertEqual(self.modes(), [None, None, "1"])
        self.assertEqual(second.generation, 3)
        self.assertIs(first, second)

    async def test_both_modes_rejected_including_caller_joining_file_start_then_native_recovers(self):
        request, denied = self.login(LOGIN_ERROR)
        self.script(login=(request, {"barrier": "reject"}, denied), fallback=True)
        owner = self.owner()
        async with asyncio.timeout(5):
            first = asyncio.create_task(owner.acquire())
            await self.at_barrier()
            second = asyncio.create_task(owner.acquire())
            (self.directory / "reject").touch()
            results = await asyncio.gather(first, second, return_exceptions=True)
        for result in results:
            self.assertIsInstance(result, AgyLoginRequired)
        self.assertEqual(self.modes(), [None, "1"])
        for pid in self.starts():
            self.assert_exited(pid)
        self.script()
        self.assertEqual((await owner.acquire()).generation, 3)
        self.assertEqual(self.modes(), [None, "1", None])

    async def test_user_storage_setting_does_not_retry_on_login_rejection(self):
        self.script(login=self.login(LOGIN_ERROR))
        with patch.dict(os.environ, {FILE_STORAGE: "custom"}):
            owner = self.owner()
        with self.assertRaises(AgyLoginRequired):
            await owner.acquire()
        self.assertEqual(self.modes(), ["custom"])

    async def test_empty_storage_setting_allows_only_the_file_fallback_to_publish_after_rejection(self):
        self.script(fallback=True)
        with patch.dict(os.environ, {FILE_STORAGE: ""}):
            owner = self.owner()
        handle = await owner.acquire()
        self.assertEqual(handle.generation, 2)
        self.assertEqual(self.modes(), ["", "1"])

    async def test_close_during_file_login_reaps_both_children(self):
        self.script(login=(self.login()[0], {"barrier": "never"}), fallback=True)
        owner = self.owner()
        async with asyncio.timeout(5):
            start = asyncio.create_task(owner.acquire())
            await self.at_barrier()
            await owner.close()
            with self.assertRaises(AgyUnavailable):
                await start
        self.assertEqual(self.modes(), [None, "1"])
        for pid in self.starts():
            self.assert_exited(pid)

    async def test_inconclusive_login_still_publishes_a_usable_connection(self):
        owner = self.owner()
        request, _ = self.login()
        for login in (self.login({"code": -32603, "message": "unknown"}),
                      (request, {"expect": "$/cancel_request"})):
            with self.subTest(login=login), patch("netizen_cli.runtime.agy.process.LOGIN_TIMEOUT_SECONDS", 0.2):
                self.script({"expect": "session/list"}, {"reply": "session/list", "result": {"sessions": []}},
                            login=login)
                async with asyncio.timeout(5):
                    handle = await owner.acquire()
                    self.assertIsNone(handle.opened)
                    self.assertEqual((await handle.client.list_sessions()).sessions, [])
                    await owner.retire(handle.generation)
        self.assertEqual(self.modes(), [None, None])

    async def test_exit_during_login_does_not_publish_or_retry(self):
        self.script(login=(self.login()[0], "exit"))
        owner = self.owner()
        with self.assertRaises(AgyUnavailable):
            await asyncio.wait_for(owner.acquire(), 5)
        self.assertEqual(self.modes(), [None])
        self.assert_exited(self.starts()[0])

    async def test_usage_and_clean_follow_last_published_environment(self):
        (self.directory / "usage-mode").write_text("ok")
        (self.directory / "clean-mode").write_text("ok")
        (self.directory / "usage-output").write_text(json.dumps({"command": {"data": {"groups": [
            {"name": "group", "buckets": [{"window": "5h", "remaining_fraction": 0.8}]}]}}}))
        owner = self.owner()
        quota = owner.quota_reader(self.directory)

        async def commands():
            await quota.account_rate_limits()
            await owner.clean("12345678-abcd-4000-8000-000000000001")

        await commands()
        self.script(fallback=True)
        handle = await owner.acquire()
        await commands()
        await owner.retire(handle.generation)
        self.script(login=self.login(LOGIN_ERROR))
        with self.assertRaises(AgyLoginRequired):
            await owner.acquire()
        await commands()
        self.script()
        await owner.acquire()
        await commands()
        for command in ("usage", "conversations"):
            self.assertEqual(self.modes(command), [None, "1", "1", None])

    async def test_installed_identity_tracks_the_spawned_file_at_the_cached_path(self):
        self.script()
        owner = self.owner()
        self.assertIsNone(owner.generation_to_replace())
        await owner.acquire()
        with patch("shutil.which", side_effect=AssertionError("PATH must stay resolved")):
            self.assertIsNone(owner.generation_to_replace())
            self.replace_executable()
            self.assertEqual(owner.generation_to_replace(), 1)
            await owner.retire(1)
            self.assertIsNone(owner.generation_to_replace())
            self.assertEqual((await owner.acquire()).generation, 2)
            self.assertIsNone(owner.generation_to_replace())
            self.executable.rename(self.directory / "hidden")
            self.assertEqual(owner.generation_to_replace(), 2)

    async def test_unknown_identity_at_spawn_counts_as_changed(self):
        self.script()
        owner = self.owner()
        with patch("netizen_cli.runtime.agy.process.os", wraps=os) as system:
            system.stat.side_effect = OSError()
            await owner.acquire()
            self.assertEqual(owner.generation_to_replace(), 1)
        self.assertEqual(owner.generation_to_replace(), 1)

    async def test_acquire_during_retirement_shares_one_replacement_after_exit(self):
        self.script()
        owner = self.owner()
        old = await owner.acquire()
        pid, = self.starts()
        self.replace_executable()
        stopping = owner._current.stop

        async def switch():
            await owner.retire(old.generation)
            return await owner.acquire()

        async with asyncio.timeout(5):
            first = asyncio.create_task(switch())
            await stopping.wait()
            self.assertIsNone(owner._current.child.returncode)
            self.assertIsNone(owner.generation_to_replace())
            second = await owner.acquire()
            self.assertIs(second, await first)
        self.assertEqual(second.generation, 2)
        self.assertEqual(await self.next_exit(), 1)
        self.assert_exited(pid)
        self.assertEqual(len(self.starts()), 2)
        await owner.retire(old.generation)
        self.assertIs(await owner.acquire(), second)
        await owner.close()
        self.assert_exited(self.starts()[1])
        with self.assertRaises(AgyUnavailable):
            await owner.acquire()

    async def test_close_during_retirement_prevents_restart(self):
        self.script()
        owner = self.owner()
        old = await owner.acquire()
        stopping = owner._current.stop
        async with asyncio.timeout(5):
            retiring = asyncio.create_task(owner.retire(old.generation))
            await stopping.wait()
            await owner.close()
            await retiring
        pid, = self.starts()
        self.assert_exited(pid)
        with self.assertRaises(AgyUnavailable):
            await owner.acquire()

    async def test_concurrent_start_and_cancel_share_one_initialized_process(self):
        self.steps(INITIALIZE, {"barrier": "release"}, {"reply": "initialize", "result": handshake()}, *self.login())
        owner = self.owner()
        first = asyncio.create_task(owner.acquire())
        await self.at_barrier()
        others = [asyncio.create_task(owner.acquire()) for _ in range(4)]
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        (self.directory / "release").touch()
        handles = await asyncio.wait_for(asyncio.gather(*others), 5)
        self.assertTrue(all(h is handles[0] for h in handles))
        self.assertEqual(handles[0].generation, 1)
        pid, = self.starts()
        await owner.close()
        self.assertEqual(await self.next_exit(), 1)
        self.assert_exited(pid)
        with self.assertRaises(AgyUnavailable):
            await owner.acquire()

    async def test_gate_each_new_child_before_use_then_retry_on_demand(self):
        owner = self.owner()
        for index, (section, key, value) in enumerate([
            (None, "protocolVersion", 2),
            ("agentInfo", "version", "1.5.9"),
            ("agentInfo", "version", "1.5.invalid"),
            (None, "agentInfo", None),
            *(("sessionCapabilities", k, None) for k in ("list", "resume", "close", "fork", "additionalDirectories")),
            ("mcpCapabilities", "http", False),
            ("promptCapabilities", "image", False),
            ("sessionCapabilities", "resume", "malformed"),
        ], start=1):
            with self.subTest(section=section, key=key, value=value):
                response = handshake()
                response["agentCapabilities"]["loadSession"] = True
                obj = (response if section is None else response["agentInfo"] if section == "agentInfo"
                       else response["agentCapabilities"][section])
                if value is None:
                    del obj[key]
                else:
                    obj[key] = value
                self.script(result=response)
                with self.assertRaises(AgyUnavailable) as denied:
                    await owner.acquire()
                if key == "version":
                    self.assertIn("无法识别 agy 版本：1.5.invalid" if value == "1.5.invalid" else "需要 agy 1.5.32",
                                  str(denied.exception))
                self.assert_exited(self.starts()[-1])
                self.assertEqual(await self.next_exit(), index)
        response = handshake()
        response["agentInfo"]["version"] = "1.10.0"
        # Resume alone suffices, even with loadSession absent.
        self.script(result=response)
        self.assertEqual((await owner.acquire()).generation, index + 1)
        self.assertEqual(len(self.starts()), index + 1)

    def test_complete_semantic_version_and_stable_floor(self):
        for version, reason in (
            ("1.5.32-alpha.7+build", "需要 agy"), ("1.5.31+new", "需要 agy"),
            ("1.5.32garbage", "无法识别"), ("01.5.32", "无法识别"), ("1.5.32-01", "无法识别"),
            ("1.5.32+", "无法识别"), ("1.5.32-rc..a", "无法识别"), ("1.5.32+中文", "无法识别"),
            ("1.5.32+001", None), ("1.5.33-0.01a+local.0", None), ("2.0.0-alpha", None)):
            with self.subTest(version=version):
                result = handshake()
                result["agentInfo"]["version"] = version
                response = InitializeResponse.model_validate(result)
                if reason:
                    with self.assertRaisesRegex(AgyUnavailable, reason):
                        _check_handshake(response)
                else:
                    _check_handshake(response)

    async def test_newer_prerelease_and_build_versions_pass_the_gate(self):
        for version in ("1.6.0-rc.1", "1.6.0+build.7"):
            with self.subTest(version=version):
                result = handshake()
                result["agentInfo"]["version"] = version
                self.script(result=result)
                owner = self.owner()
                await owner.acquire()
                await owner.close()

    async def test_missing_executable_and_exit_before_handshake(self):
        self.executable.rename(self.directory / "hidden")
        owner = self.owner()
        with self.assertRaisesRegex(AgyUnavailable, "找不到 agy"):
            await owner.acquire()
        (self.directory / "hidden").rename(self.executable)
        self.steps(INITIALIZE, "exit")
        with self.assertRaises(AgyUnavailable):
            await owner.acquire()
        self.assert_exited(self.starts()[0])
        self.script()
        self.assertEqual((await owner.acquire()).generation, 3)

    async def test_handshake_timeout_reaps_unresponsive_child(self):
        self.steps(INITIALIZE, {"barrier": "never"})
        owner = self.owner(timeout=0.5)
        with self.assertRaisesRegex(AgyUnavailable, "超时"):
            await owner.acquire()
        self.assert_exited(self.starts()[0])
        self.assertEqual(await self.next_exit(), 1)

    async def test_transport_eof_is_not_exit_and_next_use_waits_for_exit_handoff(self):
        finish_exit = asyncio.Event()

        async def on_exit(number):
            await self.exits.put(number)
            await finish_exit.wait()

        # Keep the child alive even after stdin closes. Only the owner can end it.
        self.script({"expect": "session/list"}, "disconnect", {"barrier": "never"})
        owner = self.owner(on_exit=on_exit)
        self.addCleanup(finish_exit.set)
        handle = await owner.acquire()
        generation = owner._current
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(handle.client.list_sessions(), 5)
        await self.at_barrier()
        pid, = self.starts()
        await asyncio.wait_for(generation.stop.wait(), 5)
        self.assertIsNone(generation.child.returncode)
        self.assertTrue(self.exits.empty())
        self.script()
        next_use = asyncio.create_task(owner.acquire())
        self.assertEqual(await self.next_exit(), 1)
        self.assert_exited(pid)
        self.assertEqual(self.starts(), [pid])
        self.assertFalse(next_use.done())
        finish_exit.set()
        self.assertEqual((await asyncio.wait_for(next_use, 5)).generation, 2)
        # A late transport error from the first connection must not wait on the new child.
        await asyncio.wait_for(owner.wait_for_exit(handle.generation), 1)
        self.assertEqual(len(self.starts()), 2)

    async def test_close_during_initialize_reaps_child_that_ignores_terminate(self):
        self.steps("ignore-terminate", INITIALIZE, {"barrier": "never"})
        owner = self.owner()
        start = asyncio.create_task(owner.acquire())
        await self.at_barrier()
        pid, = self.starts()
        await owner.close(deadline=asyncio.get_running_loop().time() + 2)
        self.assert_exited(pid)
        with self.assertRaises(AgyUnavailable):
            await start
        self.assertEqual(await self.next_exit(), 1)

    async def test_close_deadline_leaves_exit_handoff_owned_and_can_be_rejoined(self):
        release = asyncio.Event()

        async def on_exit(number):
            await self.exits.put(number)
            await release.wait()

        self.script()
        owner = self.owner(on_exit=on_exit)
        self.addCleanup(release.set)
        await owner.acquire()
        close = asyncio.create_task(owner.close(deadline=asyncio.get_running_loop().time() + 0.5))
        self.assertEqual(await self.next_exit(), 1)
        with self.assertRaises(TimeoutError):
            await close
        with self.assertRaises(AgyUnavailable):
            await owner.acquire()
        release.set()
        await owner.close()
        pid, = self.starts()
        self.assert_exited(pid)

    async def test_unknown_update_once_per_type_across_generations_and_safe_logs(self):
        # Minimized from the command/usage/info sequence in the 1.5.26 capture.
        updates = [
            {"sessionUpdate": "available_commands_update", "availableCommands": []},
            {"sessionUpdate": "usage_update", "used": 1, "size": 100},
            {"sessionUpdate": "session_info_update", "title": "fixture"},
        ]
        unknown = [{"sessionUpdate": k, "private": "payload-sentinel"} for k in ("extra_a", "extra_b", "extra_a")]
        self.script({"expect": "session/list"}, *({"update": u} for u in updates + unknown),
                    {"reply": "session/list", "result": {"sessions": []}}, {"expect": "session/list"}, "exit")
        owner = self.owner()
        with self.assertLogs(level="WARNING") as logs:
            for number in (1, 2):
                handle = await owner.acquire()
                self.assertEqual((await handle.client.list_sessions()).sessions, [])
                queue = self.clients[number].updates
                for update in updates:
                    self.assertEqual(await asyncio.wait_for(queue.get(), 5), ("s", update["sessionUpdate"]))
                with self.assertRaises(ConnectionError):
                    await asyncio.wait_for(handle.client.list_sessions(), 5)
                self.assertEqual(await self.next_exit(), number)
        observed = [r.getMessage() for r in logs.records if r.name.endswith(".agy.process")]
        self.assertCountEqual(observed, ["Unrecognized ACP session update 'extra_a'",
                                         "Unrecognized ACP session update 'extra_b'"])
        self.assertNotIn("payload-sentinel", "\n".join(logs.output))
        self.assertFalse(any(r.name.startswith("acp.") for r in logs.records))
