from __future__ import annotations

import json
import unittest

from tests.admin.ui_harness import harness_source, read_fixture, run_harness


class WorkItemsUiTest(unittest.TestCase):
    def scenario(self, name):
        common, _ = read_fixture("side_sessions_ui_harness.js", "// SHIPPED_ADMIN_PAGE\n")
        navigation, _ = read_fixture("navigation_ui_harness.js", "// SHIPPED_ADMIN_PAGE\n")
        before, after = read_fixture("work_items_ui_harness.js", "// SHIPPED_ADMIN_PAGE\n")
        initial = {
            "navigation": "/items?view=list&status=done&keyword=guide&partOf=T-3&dependencies=met&pageSize=50&label=exhibit&label=editor&cursor=old&actionToken=old",
            "board": "/items?label=exhibit&label=editor",
            "stale": "/items?label=exhibit&label=editor",
            "invalid-label": "/items?view=list&label=exhibit&label=",
            "invalid": "/items?dependencies=unknown",
            "repeated": "/items?dependencies=met&dependencies=met",
        }.get(name, "/items")
        source = harness_source("index.html", None, common + navigation + before, after)
        prefix = f"const initialSearch = '', initialUrl = {json.dumps(initial)}, scenario = {json.dumps(name)};\n"
        result = run_harness(self, prefix + source, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_switch_and_config_drafts(self):
        self.scenario("settings")

    def test_columns_paging_retries_and_partial_failures(self):
        self.scenario("board")

    def test_applied_url_restore_and_list_cursor_commit(self):
        self.scenario("navigation")

    def test_stale_query_visit_and_login(self):
        self.scenario("stale")

    def test_details_focus_independent_pages_and_plain_text(self):
        self.scenario("detail")

    def test_dependency_query_errors_and_reset(self):
        self.scenario("invalid")
        self.scenario("repeated")

    def test_label_suggestions_keyboard_and_errors(self):
        self.scenario("labels")
        self.scenario("invalid-label")
