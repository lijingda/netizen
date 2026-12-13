import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

from scripts import probe_work_item_mount as probe


class WorkItemMountProbeTest(unittest.TestCase):
    def test_catalog_requires_each_tool_in_its_own_namespace(self):
        ns = "mcp__netizen_items_test"
        expected = {(ns, name) for name in probe.ITEM_TOOLS}
        others = {("session", name) for name in probe.TOOL_ARGUMENTS}
        others.update({("schedule", "cron_manage"), ("mcp__user_existing", "cron_manage")})
        valid = expected | others
        probe.verify_catalog([{"catalog": valid}], ns, "session", "schedule")
        for entries in ([], [{"catalog": valid - {(ns, "list_labels")}}],
                        [{"catalog": valid | {("unexpected", "list_labels")}}],
                        [{"catalog": valid - {("mcp__user_existing", "cron_manage")}}]):
            with self.subTest(entries=entries), self.assertRaises(AssertionError):
                probe.verify_catalog(entries, ns, "session", "schedule")
        with self.assertRaises(AssertionError):
            probe.verify_catalog([{"catalog": valid}], None, "session", "schedule")

    def test_session_off_rejects_stale_namespaces_and_unlisted_tools(self):
        session = "mcp__netizen_sessions_current"
        valid = {(session, "suppress_reply"), ("schedule", "cron_manage"), ("mcp__user_existing", "cron_manage")}

        def verify(tools):
            probe.verify_catalog([{"catalog": tools}], None, session, "schedule", sessions_enabled=False)

        verify(valid)
        for invalid in (valid - {(session, "suppress_reply")}, valid | {(session, "create_thread")},
                        valid | {("mcp__netizen_sessions_old", "create_thread")}):
            with self.subTest(tools=invalid), self.assertRaises(AssertionError):
                verify(invalid)

    def test_result_must_be_from_the_current_calling_thread_and_turn(self):
        def call(thread="caller", turn="turn", subagent=None):
            return probe.Call("create_item", thread, turn, subagent, {"currentSessionLinked": True})
        self.assertEqual(probe.exact_call([call()], "create_item", "caller", "turn"), call().result)
        for calls in ([], [call("wrong")], [call(turn="old")], [call(subagent="thread_spawn")], [call(), call()]):
            with self.subTest(calls=calls), self.assertRaises(AssertionError):
                probe.exact_call(calls, "create_item", "caller", "turn")

    def test_selected_case_emits_evidence_only_after_success(self):
        evidence = {"cases": [{"name": "observed fork", "passed": True}]}
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "result.json"
            with patch("sys.argv", ["probe", "--case", "fork", "--output", str(output)]):
                with patch.object(probe, "probe", new_callable=AsyncMock, side_effect=AssertionError("missing fork")), \
                        redirect_stdout(StringIO()) as stdout, self.assertRaisesRegex(AssertionError, "missing fork"):
                    probe.main()
                self.assertEqual(stdout.getvalue(), "")
                self.assertFalse(output.exists())
                with patch.object(probe, "probe", new_callable=AsyncMock, return_value=evidence) as run, \
                        redirect_stdout(StringIO()) as stdout:
                    probe.main()
                run.assert_awaited_once_with("fork")
                self.assertEqual(stdout.getvalue(), output.read_text())
                self.assertEqual(json.loads(output.read_text()), evidence)
