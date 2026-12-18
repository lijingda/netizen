"""Locate Markdown images in the source, with token rendering as a fallback."""

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unicodedata import category
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.helpers import parseLinkDestination
from markdown_it.rules_inline import StateInline, image
from markdown_it.token import Token
from mdformat.plugins import PARSER_EXTENSIONS
from mdformat.renderer import MDRenderer


_GFM = PARSER_EXTENSIONS["gfm"]


def answer_markdown_parser(*, image_targets: bool = False) -> MarkdownIt:
    parser = MarkdownIt("commonmark", {
        "mdformat": {"wrap": "keep", "number": True},
        "parser_extension": [_GFM],
    }, renderer_cls=MDRenderer)
    _GFM.update_mdit(parser)
    default_validate_link = parser.validateLink

    def validate_local_file_link(target: str) -> bool:
        # Feishu resolves reference definitions as well as inline images.
        # Preserve every destination here and check upload eligibility separately.
        if image_targets:
            return True
        # Permit local file URLs for image reads, retaining the other default restrictions.
        try:
            parts = urlsplit(target)
        except ValueError:
            return False
        if parts.scheme == "file":
            return not (parts.netloc or parts.query or parts.fragment)
        return default_validate_link(target)

    parser.validateLink = validate_local_file_link  # type: ignore[method-assign, assignment]  # markdown-it hook
    return parser


def _image_with_span(state: StateInline, silent: bool) -> bool:
    start = state.pos
    matched = image(state, silent)
    if matched and not silent:
        state.tokens[-1].meta["span"] = (start, state.pos)
    return matched


_MARKDOWN = answer_markdown_parser(image_targets=True)
_MARKDOWN.inline.ruler.at("image", _image_with_span)


def parse_markdown(content: str) -> tuple[list[Token], dict[str, Any]]:
    env: dict[str, Any] = {}
    return _MARKDOWN.parse(content, env), env


def _walk_tokens(tokens: Sequence[Token]) -> Iterator[Token]:
    for token in tokens:
        yield token
        # Alt text is not a separate image or link to be rewritten.
        if token.type != "image" and token.children:
            yield from _walk_tokens(token.children)


LinkPosition = tuple[list[Token], int]


def _inline_images(tokens: Sequence[Token]) -> Iterator[tuple[Token, Token, LinkPosition | None]]:
    for inline in _walk_tokens(tokens):
        if inline.type != "inline" or not inline.children:
            continue
        inside_link = False
        for index, child in enumerate(inline.children):
            if child.type == "link_open":
                inside_link = True
            elif child.type == "link_close":
                inside_link = False
            elif child.type == "image":
                yield inline, child, None if inside_link else (inline.children, index)


def image_locations(tokens: Sequence[Token]) -> Iterator[tuple[Token, LinkPosition | None]]:
    """Yield each image with its inline position if a link can replace it."""
    for _, child, position in _inline_images(tokens):
        yield child, position


_LABEL_TRANSLATION = str.maketrans("[]<>|`", "［］＜＞｜ˋ")


def inert_link_text(text: str) -> str:
    # Feishu cards show backslash escapes literally in link text.
    return text.translate(_LABEL_TRANSLATION)


@dataclass(frozen=True, slots=True)
class ImageSite:
    start: int
    end: int
    src: str
    alt_source: str
    inside_link: bool
    destination_source: str

    @property
    def label(self) -> str:
        return inert_link_text(_image_label(self.alt_source, self.src))

    def placeholder(self, detail: str) -> str:
        label = self.label
        parts = urlsplit(self.src)
        if not self.inside_link and parts.scheme in {"http", "https"} and parts.netloc:
            label = f"[{label}]({self.destination_source})"
        return f"〔图片：{label}；{detail}〕"


def image_sites(content: str, tokens: Sequence[Token]) -> tuple[ImageSite, ...] | None:
    """Map every inline image to disjoint source spans, or render the whole document."""
    if "\r" in content or "\0" in content:
        return None  # markdown-it normalizes these before parsing.
    offsets = [0, *(match.end() for match in re.finditer("\n", content)), len(content)]
    sites: list[ImageSite] = []
    for inline, token, position in _inline_images(tokens):
        span = token.meta.get("span")
        if not inline.map or not span:
            return None
        start, end = span
        raw = inline.content[start:end]
        # Reference images need their definitions removed. A GFM extension
        # may also have changed the inline content since the rule ran.
        prefix = f"![{token.content}]("
        if not raw.startswith(prefix) or not raw.endswith(")"):
            return None
        dest = len(prefix)
        while raw[dest] in " \t\n":
            dest += 1
        parsed = parseLinkDestination(raw, dest, len(raw))
        destination = raw[dest:parsed.pos] if parsed.ok else ""

        # Block parsing strips prefixes such as "> ". Match the same occurrence
        # in the original lines, including any earlier copies in code spans.
        first, last = inline.map
        offset = offsets[first]
        region = content[offset:offsets[last]]
        if inline.content.count(raw) != region.count(raw):
            return None
        if region.startswith(inline.content):
            index = start
        else:
            index = region.find(raw)
            for _ in range(inline.content.count(raw, 0, start)):
                index = region.find(raw, index + len(raw))
        left = offset + index
        if sites and left < sites[-1].end:
            return None
        sites.append(ImageSite(
            left, left + len(raw), token.attrGet("src") or "", token.content, position is None, destination,
        ))
    return tuple(sites)


def splice_images(content: str, replacements: Sequence[tuple[ImageSite, str]]) -> str:
    if not replacements:
        return content
    pieces: list[str] = []
    end = len(content)
    for site, replacement in reversed(replacements):
        pieces.extend((content[site.end:end], replacement))
        end = site.start
    pieces.append(content[:end])
    return "".join(reversed(pieces))


def image_tokens(tokens: Sequence[Token]) -> Iterator[Token]:
    return (token for token in _walk_tokens(tokens) if token.type == "image")


def render_markdown(tokens: Sequence[Token], env: dict[str, Any]) -> str:
    for token in _walk_tokens(tokens):
        if token.type not in {"image", "link_open"}:
            continue
        if token.type == "image":
            # mdformat 1.0 otherwise drops escaped/entity text in image alt.
            token.children = [Token("text", "", 0, content=token.content)]
        # Feishu reads href/src literally, including entities and backslash
        # escapes. Keep decoded destinations and let mdformat bracket parentheses.
        if (title := token.attrGet("title")) is not None:
            title = title.replace("&", "&amp;").replace("\\", "\\\\")
            if token.type == "image":  # Link rendering already escapes quotes.
                title = title.replace('"', '\\"')
            token.attrSet("title", title)
    return _MARKDOWN.renderer.render(tokens, _MARKDOWN.options, env).rstrip("\n")


def _image_label(alt: str, target: str) -> str:
    label = " ".join(alt.split())[:120]
    if not label:
        parts = urlsplit(target)
        path = parts.path if parts.scheme or parts.netloc else target
        fallback_label = Path(unquote(path)).name if parts.scheme != "data" else ""
        label = "".join(" " if category(char) == "Cc" else char for char in fallback_label) or "图片"
        # A Markdown target can exceed filesystem name limits. Keep its identifying suffix.
        if len(label) > 255:
            label = label[:127] + "…" + label[-127:]
    return label


def replace_image_with_text(token: Token, detail: str, *, link_position: LinkPosition | None = None) -> None:
    target = token.attrGet("src") or ""
    parts = urlsplit(target)
    label = _image_label(token.content, target)
    if link_position is not None and parts.scheme in {"http", "https"} and parts.netloc:
        children, index = link_position
        children[index:index + 1] = [
            Token("text", "", 0, content="〔图片："),
            Token("link_open", "a", 1, attrs={"href": target}),
            Token("text", "", 0, content=label),
            Token("link_close", "a", -1),
            Token("text", "", 0, content=f"；{detail}〕"),
        ]
        return
    token.type, token.tag = "text", ""
    token.content = f"〔图片：{label}；{detail}〕"
    token.attrs, token.children = {}, None
