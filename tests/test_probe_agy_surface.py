import asyncio
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import probe_agy_surface as probe


class SurfaceProbeTests(unittest.TestCase):
    def test_guard_precedes_file_creation_and_process_start(self):
        with TemporaryDirectory() as temp, redirect_stderr(StringIO()):
            path = Path(temp) / "capture.json"
            for flags, env in (([], {}), (["--live"], {"CI": "1"})):
                with (patch.dict(os.environ, env, clear=True),
                      patch.object(sys, "argv", ["probe", *flags, "--output", str(path)]),
                      patch.object(probe, "run") as run, self.assertRaises(SystemExit)):
                    probe.main()
                run.assert_not_called()
                self.assertFalse(path.exists())
            with (patch.dict(os.environ, {}, clear=True),
                  patch.object(sys, "argv", ["probe", "--live", "--output", str(path)]),
                  patch.object(probe.logging, "disable"),
                  patch.object(probe, "run", side_effect=TimeoutError) as run):
                self.assertEqual(probe.main(), 1)
                self.assertFalse(path.exists())
                path.write_text("keep")
                with self.assertRaises(SystemExit):
                    probe.main()
                run.assert_called_once()
                self.assertEqual(path.read_text(), "keep")

    def test_offline_compare(self):
        with TemporaryDirectory() as temp, redirect_stdout(StringIO()) as output:
            old, new = Path(temp) / "old", Path(temp) / "new"
            old.write_text(json.dumps({"cli_version": "1", "acp": {"gone": True, "ids": [{"id": "a"}]}}))
            new.write_text(json.dumps({"cli_version": "2", "acp": {"added": 3, "ids": [{"id": "b"}]}}))
            with patch.object(sys, "argv", ["probe", "--compare", str(old), str(new)]):
                self.assertEqual(probe.main(), 0)
            self.assertEqual(output.getvalue().splitlines(), [
                "1 → 2", "+ $.acp.added = 3", "- $.acp.gone = true", '~ $.acp.ids[0].id "a" → "b"',
                '~ $.cli_version "1" → "2"'])

    def test_scalar_lists_compare_multiplicities_without_shifted_entries(self):
        self.assertEqual(list(probe.differences(["b", "b", "c"], ["a", "c", "b"], "$.commands")),
                         ['- $.commands ∋ "b"', '+ $.commands ∋ "a"'])
        self.assertEqual(list(probe.differences([None, True, 1.0], [1, None, 1.0])),
                         ["- $ ∋ true", "+ $ ∋ 1"])

    def test_shape_discards_values_and_repeated_array_entries(self):
        value = {"groups": [{"name": "private"}, {"name": "other"}], "n": 2, "ok": False, "empty": None}
        self.assertEqual(probe.json_shape(value), {
            "groups": [{"name": "string"}], "n": "number", "ok": "boolean", "empty": "null"})

    def test_help_is_read_from_stderr_and_must_not_be_empty(self):
        with TemporaryDirectory() as temp:
            program = Path(temp) / "agy"
            program.write_text("#!/bin/sh\necho 'Usage of agy:' >&2\necho 1.0\n")
            program.chmod(0o700)
            self.assertEqual(asyncio.run(probe.cli(str(program), "--help", help_text=True)), "Usage of agy:\n1.0")
            self.assertEqual(asyncio.run(probe.cli(str(program), "--version")), "1.0")
            program.write_text("#!/bin/sh\n")
            with self.assertRaises(RuntimeError):
                asyncio.run(probe.cli(str(program), "--help", help_text=True))

    def test_normalizes_nested_ids_and_paths_longest_first(self):
        data = {"session-id": ["/fixture/bin/agy /fixture/tmp/work", "/fixture/session-id", 2]}
        replacements = {"/fixture": "<HOME>", "/fixture/tmp": "<ROOT>", "/fixture/bin/agy": "agy",
                        "session-id": "<SESSION>"}
        self.assertEqual(probe.normalize(data, replacements),
                         {"<SESSION>": ["agy <ROOT>/work", "<HOME>/<SESSION>", 2]})
