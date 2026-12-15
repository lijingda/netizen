from __future__ import annotations

import json
import unittest

from netizen_cli.backends import BackendPolicy, CapabilityItem
from tests.admin.ui_harness import harness_source, read_fixture, run_harness


class ProjectDeleteUiTest(unittest.TestCase):
    def test_preview_confirmation_partial_results_and_connection_loss(self) -> None:
        before, after = read_fixture("project_delete_ui_harness.js", "// SHIPPED_PROJECT_CONTROLLER\n")
        for backend in ("codex", "agy"):
            with self.subTest(backend=backend):
                policy = BackendPolicy(backend)
                missing = " ".join(item.value for item in CapabilityItem if not policy.supports(item))
                setup = f"document.body.dataset.missingItems = {json.dumps(missing)};\n"
                script = harness_source("index.html", None, setup + before, after)
                result = run_harness(self, script, timeout=10)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
