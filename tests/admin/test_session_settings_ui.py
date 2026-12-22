from __future__ import annotations

import json
import unittest

from netizen_cli.backends import BackendPolicy, CapabilityItem
from netizen_cli.domain import ActiveState, GoalOperationState, GoalStatus, SESSION_IDLE_STATE
from netizen_cli.runtime.contracts import ThreadLifecycleState, ThreadSubscriptionState

from tests.admin.ui_harness import harness_source, read_fixture, run_harness


class SessionSettingsUiTest(unittest.TestCase):
    def test_session_configuration_drawer_and_request_boundaries(self) -> None:
        before, after = read_fixture("session_settings_ui_harness.js", "// SHIPPED_SESSION_SETTINGS_CONTROLLER\n")
        statuses = [state.value for enum in (ActiveState, GoalOperationState, ThreadLifecycleState) for state in enum]
        statuses += [f"goal-{state.value}" for state in GoalStatus]
        statuses += ["compacting", SESSION_IDLE_STATE]
        before += "\nconst knownRuntimeStates = " + json.dumps(statuses) + ";\n"
        before += "const knownSubscriptionStates = " + json.dumps([state.value for state in ThreadSubscriptionState]) + ";\n"
        script = harness_source(
            "index.html", None, before, after,
        )
        # Visible help lines per declared capability set: (switch, discovery, readSend, item note).
        only = {
            CapabilityItem.COLLABORATION_CREATE: (1, 0, 0, False),
            CapabilityItem.COLLABORATION_DISCOVERY: (1, 1, 0, False),
            CapabilityItem.COLLABORATION_READ: (1, 0, 1, False),
            CapabilityItem.COLLABORATION_SEND: (1, 0, 1, False),
            CapabilityItem.WORKTREES: (1, 1, 1, False),
            CapabilityItem.WORK_ITEM_TOOLS: (0, 1, 1, True),
            CapabilityItem.SILENCE: (0, 0, 0, False),
        }
        combinations = [(item.value, frozenset({item}), counts) for item, counts in only.items()]
        combinations += [("codex", None, (5, 3, 4, True)), ("agy", None, (1, 2, 2, True))]
        for label, declared, (switch, discovery, read_send, item_note) in combinations:
            policy = BackendPolicy(label) if declared is None else None
            missing = " ".join(item.value for item in CapabilityItem
                               if (not policy.supports(item) if policy else item not in declared))
            expected = {"switch": switch, "discovery": discovery, "readSend": read_send, "itemNote": item_note}
            with self.subTest(case="session_tool_help", declared=label):
                case_script = script.replace("// SHIPPED_BACKEND_MISSING_ITEMS\n",
                    f"document.body.dataset.missingItems = {json.dumps(missing)};\n"
                    f"const expectedSessionToolHelp = {json.dumps(expected)};\n", 1)
                self.assertNotEqual(case_script, script)
                result = run_harness(self, case_script, timeout=10, args=("-", "session_tool_help"))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for case in (
            "stored_model_without_speed",
            "localized_presentation",
            "entry_and_complete_save",
            "progress_card_configuration",
            "global_progress_fallback",
            "restore_global_progress",
            "unavailable_global_preview",
            "global_preview_without_models",
            "inheritance_and_explicit_defaults",
            "missing_default_effort",
            "context_and_private_chat",
            "unavailable_catalog",
            "duplicate_save_and_failure",
            "cancel_and_stale_options",
            "saved_refresh_failure",
            "discard_confirmation",
        ):
            with self.subTest(case=case):
                result = run_harness(
                    self, script, timeout=10, args=("-", case),
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
