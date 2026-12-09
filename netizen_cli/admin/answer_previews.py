"""Independent answer previews for a read-only native conversation page.

Image paths match final Markdown references to the same Turn's generated images.
Answer file links identify directory roots using string parsing only.
No filesystem, network, history cache or additional native request is involved.
"""
from __future__ import annotations

import base64
import json
import re
import string
from collections.abc import Callable, Mapping
from dataclasses import asdict
from urllib.parse import quote, unquote, urlsplit

from ..file_citations import FileCitation, citation_code, citation_label, rewrite_file_citations
from ..project_files import FileBrowseError, validate_image
from ..runtime.contracts import NativeLatestAnswer, NativeConversationPage
from .file_previews import BoundedBlockTokens, PreviewUnavailable, check_markdown_source_size, render_markdown


MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 20 * 1024 * 1024
MAX_ANSWER_IMAGES = 16
MAX_TOTAL_IMAGE_PIXELS = 32_000_000
MAX_IMAGE_DIMENSION = 16_384
MAX_IMAGE_RESPONSE_BYTES = 32 * 1024 * 1024


def conversation_raw_text_within_limit(page: NativeConversationPage, maximum: int) -> bool:
    """Bound a saturated executor's raw fallback without encoding large strings.

    Count input display metadata and failure text too, so they cannot bypass the
    input/answer text budget. A character precheck bounds each UTF-8 allocation.
    """
    remaining = maximum
    for turn in page.turns:
        texts = [turn.answer, turn.error]
        for part in turn.inputs:
            texts.extend((part.text, part.source, part.display_name, part.kind,
                          part.source_thread_id, *part.attachments))
        for text in texts:
            if text is None:
                continue
            if len(text) > remaining:
                return False
            remaining -= len(text.encode("utf-8"))
            if remaining < 0:
                return False
    return True


def render_conversation_page(page: NativeConversationPage, *, preview: bool = True) -> dict:
    """Render each answer independently in the caller's single bounded job."""
    turns = []
    for turn in page.turns:
        item = {
            "turnId": turn.turn_id, "status": turn.status,
            "inputs": [asdict(part) for part in turn.inputs], "answer": turn.answer,
            "error": turn.error, "startedAt": turn.started_at, "completedAt": turn.completed_at,
        }
        if preview and turn.answer:
            try:
                if turn.latest:
                    item.update(render_answer_preview(NativeLatestAnswer(
                        page.thread_id, turn.turn_id, turn.status, turn.answer,
                        images=turn.images,
                    ), answer_link=answer_file_link))
                else:
                    item["markdownHtml"] = render_markdown(
                        _answer_markdown(turn.answer), inert_image_reason="更早轮次不加载图片",
                        answer_link=answer_file_link,
                    )
            except PreviewUnavailable:
                item["previewMessage"] = "回答超出排版预览限制，已显示原文。"
        turns.append(item)
    result: dict[str, object] = {"threadId": page.thread_id, "turns": turns, "nextCursor": page.next_cursor}
    if page.cursor_reset:
        result["cursorReset"] = True
    if not preview and any(turn.answer for turn in page.turns):
        result["previewMessage"] = "排版预览暂不可用，已显示原文。"
    return result


def _absolute_path(value: str) -> bool:
    return (
        0 < len(value) <= 4096
        and value.startswith("/") and not value.startswith("//")
        and "\\" not in value
        and not any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)
        and all(part not in {"", ".", ".."} for part in value.split("/")[1:])
    )


def _reference_path(value: str) -> str | None:
    try:
        parts = urlsplit(value)
        if parts.scheme or parts.netloc or parts.query or parts.fragment:
            return None
        path = unquote(parts.path, errors="strict")
        if unquote(path, errors="strict") != path or not _absolute_path(path):
            return None
        return path
    except (ValueError, UnicodeError):
        return None


def _answer_link_target(href: str) -> tuple[str, str | None, bool] | None:
    try:
        parts = urlsplit(href)
        if parts.scheme or parts.netloc or parts.query:
            return None
        if not parts.path.startswith("/") or parts.path.startswith("//"):
            return None
        fragment = re.fullmatch(r"L([1-9]\d*)(C\d+)?(-L?\d+(C\d+)?)?", parts.fragment)
        line = fragment[1] if fragment else None
        path = unquote(parts.path, errors="strict")
        if unquote(path, errors="strict") != path:
            return None
        if line is None and (suffix := re.fullmatch(r"(.+?):([1-9]\d*)((:|-)\d+)?", path)):
            path, line = suffix[1], suffix[2]
        directory = path.endswith("/")
        if directory:
            path, line = path[:-1], None
        if not _absolute_path(path):
            return None
    except (ValueError, UnicodeError):
        return None
    # Avoid converting arbitrarily long digit strings from a fragment.
    digits = line.lstrip("0") if line is not None else ""
    number = int(digits or "0") if line is not None and len(digits) <= 5 else None
    line = str(number) if number is not None and number <= 10_000 else None
    return path, line, directory


def answer_file_link(href: str) -> dict[str, str] | None:
    """Identify absolute links without resolving or testing filesystem paths."""
    target = _answer_link_target(href)
    if target is None:
        return None
    path, line, directory = target
    segments = path.split("/")[1:]
    reason = None
    if any(part.casefold() == ".git" for part in segments):
        reason = ".git 目录不开放"
    elif segments[0].casefold() in {"proc", "sys", "dev"}:
        reason = "系统目录 /proc、/sys、/dev 不开放"
    if reason:
        return {"class": "answer-file-link-unavailable", "title": f"{reason}：{path}"}
    attributes = {
        "href": "#", "data-answer-file-root": path if directory else path.rsplit("/", 1)[0] or "/",
        "title": f"{path}:{line}" if line else path,
    }
    if not directory:
        attributes["data-answer-file-name"] = segments[-1]
    if line:
        attributes["data-answer-file-line"] = line
    return attributes


_ESCAPE_LINK_TEXT = str.maketrans({char: "\\" + char for char in string.punctuation})


def _citation_link(citation: FileCitation) -> str:
    destination = quote(citation.path)
    if _answer_link_target(destination) != (citation.path, None, False):
        return citation_code(citation)
    label = citation_label(citation).translate(_ESCAPE_LINK_TEXT)
    return f"[{label}]({destination})"


def _answer_markdown(text: str) -> str:
    if "codex-file-citation" not in text:
        return text
    check_markdown_source_size(text)
    return rewrite_file_citations(text, _citation_link, block_tokens=BoundedBlockTokens)


def render_answer_preview(
    answer: NativeLatestAnswer, *,
    answer_link: Callable[[str], Mapping[str, str] | None] | None = None,
) -> dict:
    """Validate only referenced images; failures preserve the complete text."""
    candidates: dict[str, str | None] = {}
    if answer.status == "completed":
        for image in answer.images:
            if _absolute_path(image.saved_path):
                # Multiple native items for one path are ambiguous, even when
                # their current bytes happen to agree. Never choose the last.
                candidates[image.saved_path] = None if image.saved_path in candidates else image.data
    selected: dict[str, str | None] = {}
    pixels: dict[str, int] = {}
    images: list[dict] = []
    remaining = MAX_TOTAL_IMAGE_BYTES
    remaining_pixels = MAX_TOTAL_IMAGE_PIXELS

    def select(target: str) -> str | None:
        nonlocal remaining, remaining_pixels
        path = _reference_path(target)
        if path is None:
            return None
        if path in selected:
            if selected[path] is not None:
                if pixels[path] > remaining_pixels:
                    return None
                remaining_pixels -= pixels[path]
            return selected[path]
        selected[path] = None
        data = candidates.get(path)
        if not data or len(images) >= MAX_ANSWER_IMAGES:
            return None
        if len(data) % 4 or len(data) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
            return None
        size = len(data) // 4 * 3 - (2 if data.endswith("==") else 1 if data.endswith("=") else 0)
        if size > MAX_IMAGE_BYTES or size > remaining:
            return None
        # Charge attempted decoding, including invalid images, once per path.
        remaining -= size
        try:
            decoded = base64.b64decode(data, validate=True)
            if not decoded.startswith(b"\x89PNG\r\n\x1a\n") or not decoded.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82"):
                return None
            width, height = validate_image(
                decoded, "image/png", max_bytes=MAX_IMAGE_BYTES,
                max_pixels=MAX_TOTAL_IMAGE_PIXELS, max_dimension=MAX_IMAGE_DIMENSION,
            )
        except (ValueError, FileBrowseError):
            return None
        if width * height > remaining_pixels:
            return None
        # Count every rendered occurrence, even when Blob bytes are shared.
        pixels[path] = width * height
        remaining_pixels -= pixels[path]
        slot = f"image-{len(images)}"
        images.append({"id": slot, "mime": "image/png", "data": data, "width": width, "height": height})
        selected[path] = slot
        return slot

    markdown = _answer_markdown(answer.answer or "")
    html = render_markdown(markdown, answer_image=select, max_images=MAX_ANSWER_IMAGES,
                           answer_link=answer_link)
    preview = {"markdownHtml": html, "images": images}
    # Include text plus HTML and leave room for the fixed identity/time envelope.
    # This budget does not truncate the pre-existing text-only response.
    # Validated base64 is ASCII without JSON escapes. Count it directly instead
    # of serializing/copying all image strings a second time just to measure.
    envelope = {"answer": answer.answer, "markdownHtml": html,
                "images": [{**image, "data": ""} for image in images]}
    response_size = len(json.dumps(envelope, ensure_ascii=True)) + sum(len(image["data"]) for image in images)
    if images and response_size + 4096 > MAX_IMAGE_RESPONSE_BYTES:
        return {
            "markdownHtml": render_markdown(markdown, answer_image=lambda _: None,
                                             answer_link=answer_link),
            "images": [],
            "previewMessage": "图片超过预览总量限制，已保留正文。",
        }
    return preview
