from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ParallelRunnerTest(unittest.TestCase):
    def run_tree(self, source: str, *, jobs: int = 2, success: bool = False) -> str:
        with tempfile.TemporaryDirectory() as directory:
            tests = Path(directory) / "tests"
            tests.mkdir()
            (tests / "test_example.py").write_text(
                "import os, sys, unittest\n" + textwrap.dedent(source), encoding="utf-8"
            )
            result = subprocess.run(
                [sys.executable, "-m", "scripts.run_tests"], cwd=directory,
                env={**os.environ, "PYTHONPATH": str(ROOT), "JOBS": str(jobs)},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=20,
            )
        self.assertEqual(result.returncode == 0, success, result.stdout)
        return result.stdout

    def test_discovery_class_fixtures_buffering_and_skips(self) -> None:
        output = self.run_tree("""
            class Example(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    with open("setup", "x"):
                        pass

                def test_first(self):
                    self.assertEqual(__name__, "test_example")
                    self.assertEqual(sys.path[0], os.path.abspath("tests"))
                    print("passing output")

                def test_second(self):
                    self.skipTest("optional")

            class Other(unittest.TestCase):
                @unittest.expectedFailure
                def test_known(self):
                    self.fail()
        """, success=True)
        self.assertNotIn("passing output", output)
        self.assertIn("discovered=3 ran=3 skipped=1 failed=0", output)

    def test_failure_shows_traceback_and_captured_streams(self) -> None:
        output = self.run_tree("""
            class Example(unittest.TestCase):
                def test_fails(self):
                    print("captured stdout")
                    print("captured stderr", file=sys.stderr)
                    self.fail("assertion detail")
        """, jobs=1)
        for detail in ("Traceback", "AssertionError: assertion detail", "captured stdout",
                       "captured stderr", "ran=1 skipped=0 failed=1"):
            self.assertIn(detail, output)

    def test_setup_class_error(self) -> None:
        output = self.run_tree("""
            class Example(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise RuntimeError("fixture failed")

                def test_never_runs(self):
                    pass
        """)
        self.assertIn("RuntimeError: fixture failed", output)
        self.assertIn("discovered=1 ran=0", output)

    def test_unexpected_success(self) -> None:
        output = self.run_tree("""
            class Example(unittest.TestCase):
                @unittest.expectedFailure
                def test_surprise(self):
                    pass
        """)
        self.assertIn("UNEXPECTED SUCCESS", output)
        self.assertIn("test_surprise", output)

    def test_import_error(self) -> None:
        output = self.run_tree("raise ImportError('missing dependency')")
        self.assertIn("ImportError: missing dependency", output)

    def test_worker_dies_mid_test(self) -> None:
        output = self.run_tree("""
            import signal
            class Example(unittest.TestCase):
                def test_killed(self):
                    os.kill(os.getpid(), signal.SIGKILL)
        """)
        self.assertIn("test_example.Example", output)
        self.assertIn("worker", output)

    def test_missing_execution_even_if_result_is_successful(self) -> None:
        output = self.run_tree("""
            class Example(unittest.TestCase):
                def run(self, result):
                    return result

                def test_missing(self):
                    pass
        """)
        self.assertIn("discovered=1 ran=0", output)

    def test_no_tests(self) -> None:
        self.assertIn("discovered=0", self.run_tree(""))
