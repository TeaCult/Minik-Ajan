"""Convert assistant Markdown into safe DOM instructions for the Web UI."""

from __future__ import annotations

from typing import Iterator

from markdown_it import MarkdownIt
from markdown_it.token import Token

# Raw HTML remains text. Images stay local to the message as alt text, so opening
# a chat never makes a request to a model-supplied URL.
_PARSER = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


def _element(token: Token) -> dict:
    """Only structured attributes are needed for links and numbered lists."""
    node = {"tag": token.tag}
    if token.tag == "a":
        node["href"] = token.attrGet("href")
    elif token.tag == "ol":
        node["start"] = token.attrGet("start") or 1
    return node


def _nodes(tokens: list[Token]) -> Iterator[dict]:
    for token in tokens:
        if token.hidden:
            continue
        if token.type == "inline":
            yield from _nodes(token.children or [])
        elif token.nesting == 1:
            yield _element(token)
        elif token.nesting == -1:
            yield {"close": True}
        elif token.type in ("fence", "code_block"):
            language = token.info.split(maxsplit=1)
            yield {"tag": "pre", "text": token.content, "language": language[0] if language else ""}
        elif token.type == "code_inline":
            yield {"tag": "code", "text": token.content}
        elif token.type in ("hardbreak", "softbreak"):
            yield {"tag": "br"}
        elif token.type == "hr":
            yield {"tag": "hr"}
        else:
            yield {"text": token.content}


def browser_event(event: dict) -> dict:
    """Decorate only the outgoing copy. History and model context retain raw Markdown."""
    if not isinstance(event, dict) or event.get("type") not in ("assistant", "team"):
        return event
    text = event.get("text")
    if not isinstance(text, str) or not text:
        return event
    output = {**event, "markdown": list(_nodes(_PARSER.parse(text)))}
    if event["type"] == "team" and isinstance(event.get("meta"), dict):
        full = event["meta"].get("full_text")
        if isinstance(full, str) and full != text:
            output["full_markdown"] = list(_nodes(_PARSER.parse(full)))
    return output
