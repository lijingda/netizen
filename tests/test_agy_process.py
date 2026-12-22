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
from acp.schema import InitializeResponse

from netizen_cli.runtime.agy.process import AgyProcess, AgyUnavailable, _check_handshake


FIXTURES = Path(__file__).parent / "fixtures" / "agy"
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
            owner = AgyProcess(client, on_exit or self.exits.put, initialize_timeout=timeout)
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

    def script(self, *steps, result=None):
        self.steps(INITIALIZE, {"reply": "initialize", "result": result or handshake()}, *steps)

    def steps(self, *steps):
        (self.directory / "steps.json").write_text(json.dumps(steps))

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
    async def test_installed_identity_tracks_the_spawned_file_at_the_cached_path(self):
        self.script()
        owner = self.owner()
        self.assertFalse(owner.installed_changed())
        await owner.acquire()
        with patch("shutil.which", side_effect=AssertionError("PATH must stay resolved")):
            self.assertFalse(owner.installed_changed())
            self.replace_executable()
            self.assertTrue(owner.installed_changed())
            await owner.retire(1)
            self.assertFalse(owner.installed_changed())
            self.assertEqual((await owner.acquire()).generation, 2)
            self.assertFalse(owner.installed_changed())
            self.executable.rename(self.directory / "hidden")
            self.assertTrue(owner.installed_changed())

    async def test_unknown_identity_at_spawn_counts_as_changed(self):
        self.script()
        owner = self.owner()
        with patch("netizen_cli.runtime.agy.process.os", wraps=os) as system:
            system.stat.side_effect = OSError()
            await owner.acquire()
            self.assertTrue(owner.installed_changed())
        self.assertTrue(owner.installed_changed())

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
            self.assertFalse(owner.installed_changed())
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
        self.steps(INITIALIZE, {"barrier": "release"}, {"reply": "initialize", "result": handshake()})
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
