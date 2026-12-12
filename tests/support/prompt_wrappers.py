"""Inspect the exact native input layout before asserting its decoded fields."""

import json
from typing import Any

from netizen_cli.prompt_projection import RUNTIME_GUIDANCE


def without_runtime_guidance(text: str) -> str:
    suffix = f"\n\n<netizen_runtime_guidance>\n{RUNTIME_GUIDANCE}\n</netizen_runtime_guidance>"
    assert text.endswith(suffix), "missing final runtime guidance block"
    return text[:-len(suffix)]


def decode_trailer(text: str, tag: str) -> tuple[str, dict[str, Any]]:
    request, separator, trailer = without_runtime_guidance(text).rpartition(f"\n\n<{tag}>\n")
    end = f"\n</{tag}>"
    assert separator and trailer.endswith(end), f"missing {tag} trailer"
    return request, json.loads(trailer[:-len(end)])


def decode_context_prompt(text: str) -> dict[str, Any]:
    body = without_runtime_guidance(text)
    start, end = "<feishu_message_context>\n", "\n</feishu_message_context>"
    assert body.startswith(start) and body.endswith(end), "missing context envelope"
    return json.loads(body[len(start):-len(end)])
