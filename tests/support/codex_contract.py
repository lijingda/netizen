"""Decoded behavior captured at bdf0875, before the ADR 0116 port changes."""

import json
from pathlib import Path


FIXTURE = Path(__file__).parents[1] / "fixtures" / "codex_contract_bdf0875.json"


def assert_reference(case, section, actual):
    # Decode tuples and string enums exactly as their JSON representation.
    expected = json.loads(FIXTURE.read_text())[section]
    if section == "admission":
        for capture in expected["captures"]:
            del capture["context_revision"]
    case.assertEqual(expected, json.loads(json.dumps(actual)))
