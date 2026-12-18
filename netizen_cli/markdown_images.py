"""Image-token editing through the standard Markdown parser and renderer."""

from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from unicodedata import category
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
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
        # Image destinations must reach the preview or placeholder decision.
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


def _parse_image(state: StateInline, silent: bool) -> bool:
    # Recognize unsupported destinations for replacement only. Ordinary links
    # and the file-citation parser retain their normal URL validation.
    if not state.src.startswith("![", state.pos):
        return False
    original = state.md
    state.md = _IMAGE_MARKDOWN
    try:
        return image(state, silent)
    finally:
        state.md = original


_IMAGE_MARKDOWN = answer_markdown_parser(image_targets=True)
_MARKDOWN = answer_markdown_parser()
_MARKDOWN.inline.ruler.at("image", _parse_image)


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


def image_locations(tokens: Sequence[Token]) -> Iterator[tuple[Token, LinkPosition | None]]:
    """Yield each image with its inline position if a link can replace it."""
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
                yield child, None if inside_link else (inline.children, index)


def image_tokens(tokens: Sequence[Token]) -> Iterator[Token]:
    return (token for token in _walk_tokens(tokens) if token.type == "image")


def render_markdown(tokens: Sequence[Token], env: dict[str, Any]) -> str:
    for token in _walk_tokens(tokens):
        if token.type not in {"image", "link_open"}:
            continue
        if token.type == "image":
            # mdformat 1.0 otherwise drops escaped/entity text in image alt.
            token.children = [Token("text", "", 0, content=token.content)]
        # Attributes are already decoded. Escape literal entities/backslashes
        # for Markdown output; autolinks do not interpret character references.
        uri_attr = "src" if token.type == "image" else "href"
        if token.info != "auto" and (uri := token.attrGet(uri_attr)) is not None:
            token.attrSet(uri_attr, uri.replace("&", "&amp;"))
        if (title := token.attrGet("title")) is not None:
            title = title.replace("&", "&amp;").replace("\\", "\\\\")
            if token.type == "image":  # Link rendering already escapes quotes.
                title = title.replace('"', '\\"')
            token.attrSet("title", title)
    return _MARKDOWN.renderer.render(tokens, _MARKDOWN.options, env).rstrip("\n")


def replace_image_with_text(token: Token, detail: str, *, link_position: LinkPosition | None = None) -> None:
    target = token.attrGet("src") or ""
    parts = urlsplit(target)
    label = " ".join(token.content.split())[:120]
    if not label:
        path = parts.path if parts.scheme or parts.netloc else target
        fallback_label = Path(unquote(path)).name if parts.scheme != "data" else ""
        label = "".join(" " if category(char) == "Cc" else char for char in fallback_label) or "图片"
        # A Markdown target can exceed filesystem name limits. Keep its identifying suffix.
        if len(label) > 255:
            label = label[:127] + "…" + label[-127:]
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
