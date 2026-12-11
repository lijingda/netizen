import asyncio
from contextlib import AsyncExitStack, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from scripts import probe_agy_adapter as probe
from tests.test_agy_blocking import FORM, PERMISSION, answer
from tests.test_agy_execution import USAGE, expect_prompt, response, text_update
from tests.test_agy_catalog import page
from tests.test_agy_lifecycle import CHILD, SOURCE, close
from tests.test_agy_process import ScriptedAcpTest


class ProbeGuardTests(unittest.TestCase):
    def test_opt_in_precedes_evidence_creation_and_native_start(self):
        with TemporaryDirectory() as temp, redirect_stderr(StringIO()):
            path = Path(temp) / "evidence.jsonl"
            for flags, ci in (([], ""), (["--live"], "1")):
                with (patch.object(sys, "argv", ["probe", *flags, "--evidence", str(path)]),
                      patch.dict(os.environ, CI=ci), patch.object(probe, "run_phase", new_callable=AsyncMock) as start,
                      self.assertRaises(SystemExit)):
                    probe.main()
                self.assertFalse(path.exists())
                start.assert_not_called()

    def test_failure_evidence_contains_only_phase_and_classified_outcome(self):
        with patch.object(probe, "run_phase", side_effect=OSError("private-input /private/path")):
            output = StringIO()
            self.assertFalse(asyncio.run(probe.record("form", output)))
            self.assertTrue(output.getvalue().endswith("\n"))
            record, = output.getvalue().splitlines()
            self.assertEqual(json.loads(record), {"phase": "form", "result": "error", "type": "OSError"})



class ProbeWireTests(ScriptedAcpTest):
    async def driver(self, stack, phase):
        driver = probe.Probe(stack, self.directory, phase)
        with self.environment(), patch("netizen_cli.builtin_skills.builtin_skill_root",
                 return_value=self.skill_root / ".agents" / "skills"):
            await driver.start()
        return driver

    async def test_fork_checks_child_under_publication_ownership_and_releases_it(self):
        self.script({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": SOURCE}},
            expect_prompt("hello", SOURCE), response("hello"), {"expect": "session/fork"},
            {"reply": "session/fork", "result": {"sessionId": CHILD}}, *page({"sessionId": CHILD, "cwd": str(self.directory / "work")}),
            *close(CHILD), {"reply": "session/close", "result": {}})
        (self.directory / "clean-mode").write_text("ok")
        async with asyncio.timeout(8), AsyncExitStack() as stack:
            driver = await self.driver(stack, "fork")
            self.assertEqual(await driver.fork(), {"distinct_child": True, "child_cwd_matches": True,
                                                  "child_closed": True, "child_deleted": True})

    async def test_wake_probe_fails_reversed_or_out_of_grace_tool_starts(self):
        tool = {"update": {"sessionUpdate": "tool_call", "toolCallId": "one", "title": "tool"}}
        self.script({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
                    expect_prompt("reversed"), tool, USAGE, tool, response("reversed"),
                    expect_prompt("slow"), USAGE, tool, response("slow"))
        async with asyncio.timeout(8), AsyncExitStack() as stack:
            driver = await self.driver(stack, "wake")

            async def run_prompt():
                await driver.prompt("fixture")
                return {}

            with patch.object(driver, "daemon_wake", run_prompt):
                for grace in (3, 0):
                    with (self.subTest(grace=grace), patch.object(probe, "BACKGROUND_IDLE_GRACE_SECONDS", grace),
                          self.assertRaisesRegex(probe.CheckFailed, "usage-to-tool-start-within-grace")):
                        await driver.wake()

    async def test_quota_phase_records_only_window_recognition(self):
        self.script()
        (self.directory / "usage-mode").write_text("ok")
        (self.directory / "usage-output").write_text(json.dumps({"command": {"data": {"groups": [
            {"name": "private group", "buckets": [{"window": "5h", "remaining_fraction": 0.8}]}]}}}))
        async with AsyncExitStack() as stack:
            driver = await self.driver(stack, "usage")
            self.assertEqual(await driver.usage(), {"recognized_quota_window": True})
        self.assertEqual(len((self.directory / "usage-calls").read_text().splitlines()), 1)

    async def test_compact_phase_requires_advertisement_and_exact_completion(self):
        commands = {"update": {"sessionUpdate": "available_commands_update",
                               "availableCommands": [{"name": "compact", "description": "Compact"}]}}
        self.script({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            expect_prompt("opening"), commands, response("opening"), expect_prompt("compact"), response("compact"))
        async with asyncio.timeout(8), AsyncExitStack() as stack:
            driver = await self.driver(stack, "compact")
            self.assertEqual(await driver.compact(), {"advertised_compact": True, "end_turn": True})

    async def test_offline_card_driver_decodes_rendered_controls_and_returns_native_answers(self):
        self.script({"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "s"}},
            expect_prompt("form"), PERMISSION, {"receive": [answer(PERMISSION, {
                "outcome": {"outcome": "selected", "optionId": "no"}})]},
            FORM, {"receive": [answer(FORM, {"action": "accept", "content": {"color": "red", "second": "red"}})]},
            text_update("红色"), response("form"))
        async with asyncio.timeout(8), AsyncExitStack() as stack:
            driver = await self.driver(stack, "form")
            self.assertEqual(await driver.form(), {"form_rendered_and_answered": True})
