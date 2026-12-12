"""Inspect the exact native input layout before asserting its decoded fields."""

import json
from typing import Any

from netizen_cli.prompt_projection import RUNTIME_GUIDANCE


def without_runtime_guidance(text: str) -> str:
    suffix = f"\n\n<netizen_runtime_guidance>\n{RUNTIME_GUIDANCE}\n</netizen_runtime_guidance>"
    assert text.endswith(suffix), "missing final runtime guidance block"
    return text[:-len(suffix)]


def decode_context_prompt(text: str) -> dict[str, Any]:
    return json.loads(without_runtime_guidance(text))
