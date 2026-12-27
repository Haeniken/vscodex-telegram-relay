"""Small Markdown subset for Telegram. A link can also have a bold label."""
import re
from bisect import bisect_right
from itertools import accumulate
from urllib.parse import urlsplit

_SPECIAL = re.compile(r"([\\*#>`\[+\-])")
_INLINE = re.compile(
    r"\\(?P<escape>[\\*#>`\[+\-])"
    r"|`(?P<code>[^`\n]+)`"
    r"|\*\*(?P<bold>(?:\\.|[^\\*\n]|\*(?!\*))+)\*\*"
    r"|\[(?P<label>[^\[\]\n]+)\]\((?P<url>(?:[^()\n]|\([^()\n]*\))+)\)"
)
_FENCE = re.compile(r"(?m)^ {0,3}`{3}[ \t]*([\w#+.-]{0,32})[ \t]*\r?$")
_CELL_MARKER = re.compile(r"\\.|`[^`\r\n]*`|\|")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.IGNORECASE)


def literal(text: str) -> str:
    """Quote plain text for use in format_parts, including inside **titles**."""
    return _SPECIAL.sub(r"\\\1", text)


def _url_ok(url):
    if not url.isascii() or len(url) > 1024 or re.search(r'[\x00-\x20\x7f\\<>"`]|%(?![\da-fA-F]{2})', url):
        return False
    try:
        p = urlsplit(url)
        return (p.scheme in ("http", "https") and p.username is None and p.port != 0
                and not p.netloc.endswith(":") and _HOST.fullmatch(p.hostname or ""))
    except ValueError:
        return False


def _inline(line, style):
    start, plain = 0, []
    for match in _INLINE.finditer(line):
        plain.append(line[start:match.start()])
        start = match.end()
        if match["escape"]:
            plain.append(match["escape"])
            continue
        yield "".join(plain), style
        plain.clear()
        if match["code"]:
            yield match["code"], {"type": "code"}
        elif match["bold"]:
            # Parse links inside emphasis too. The bold pattern excludes a
            # nested delimiter, and link labels cannot contain another link.
            yield from _inline(match["bold"], {"type": "bold"})
        elif match["label"].strip() and _url_ok(match["url"]):
            for label, emphasis in _inline(match["label"], style):
                if label:
                    # Code and links cannot overlap. Keep the label clickable.
                    kind = "bold_link" if emphasis.get("type") == "bold" else "text_link"
                    yield label, {"type": kind, "url": match["url"]}
        else:
            yield match[0], style
    plain.append(line[start:])
    yield "".join(plain), style


def _row(line):
    """Split at unescaped pipes outside inline code, allowing optional outer pipes."""
    if line.startswith(("    ", "\t")):
        return []  # Indented code.
    line = line.strip()
    cells, start = [], 0
    for m in _CELL_MARKER.finditer(line):
        if m[0] == "|":
            if m.start():
                cells.append(line[start:m.start()].strip())
            start = m.end()
    if start and start < len(line):
        cells.append(line[start:].strip())
    return [cell.replace(r"\|", "|") for cell in cells]


def _lines(text, tables=True):
    lines = text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if tables and "|" in line and i < len(lines) and "|" in lines[i] and "-" in lines[i]:
            header, rules = _row(line), _row(lines[i])
            if any(header) and len(header) == len(rules) and all(re.fullmatch(":?-+:?", s) for s in rules):
                align = ["left" if not s.endswith(":") else "center" if s.startswith(":") else "right"
                         for s in rules]
                rows = [header]
                i += 1
                while i < len(lines):
                    cells = _row(lines[i])
                    if len(cells) != len(header):
                        break
                    rows.append(cells)
                    i += 1
                end = "\n" if lines[i - 1].endswith("\n") else ""
                yield rows, {"type": "table", "align": align, "end": end}
                continue
        if m := re.match(r"^ {0,3}(#{1,6})[ \t]+", line):
            yield line[m.end():], {"type": "heading", "size": len(m[1])}
        elif m := re.match(r"^ {0,3}>[ \t]?", line):
            yield line[m.end():], {"type": "blockquote"}
        else:
            yield re.sub(r"^([ \t]*)[-*+][ \t]+", r"\1• ", line), {"type": "paragraph"}


def _blocks(text):
    text = re.sub(r"[\x00\ud800-\udfff]", "\ufffd", text)
    start = 0
    markers = _FENCE.finditer(text)
    for opening in markers:
        yield from _lines(text[start:opening.start()])
        closing = next((m for m in markers if not m[1]), None)
        if closing is None:
            yield from _lines(text[opening.start():], tables=False)
            return
        pre = {"type": "pre"}
        if opening[1] and opening[1].isascii():
            pre["language"] = opening[1]
        code = text[opening.end() + 1:closing.start()]
        yield code.removesuffix("\n").removesuffix("\r"), pre
        start = closing.end()
    yield from _lines(text[start:])


def _rich_text(text):
    parts = []
    for part, style in _inline(text, {}):
        if not part:
            continue
        if not style:
            parts.append(part)
        elif style["type"] in ("text_link", "bold_link"):
            if style["type"] == "bold_link":
                part = {"type": "bold", "text": part}
            parts.append({"type": "url", "url": style["url"], "text": part})
        else:
            parts.append(dict(style, text=part))
    if all(isinstance(part, str) for part in parts):
        return "".join(parts)
    return parts[0] if len(parts) == 1 else parts


def rich_message(text: str) -> dict | None:
    """Use explicit Bot API blocks for tables. Never interpret arbitrary HTML or media."""
    if "|" not in text or len(text) > 32768:
        return None
    blocks, count, has_table = [], 0, False
    for body, style in _blocks(text):
        kind = style["type"]
        if kind == "table":
            if len(style["align"]) > 20:
                return None
            has_table = True
            count += len(body)
            cells = [[{"text": _rich_text(cell), "align": align, "valign": "top"}
                      for cell, align in zip(row, style["align"])] for row in body]
            for cell in cells[0]:
                cell["is_header"] = True
            blocks.append({"type": "table", "cells": cells, "is_bordered": True, "is_compact": True})
        elif not body.strip():
            continue
        elif kind == "pre":
            blocks.append(dict(style, text=body))
        elif kind == "blockquote":
            count += 1
            blocks.append(dict(style, blocks=[{"type": "paragraph", "text": _rich_text(body.rstrip("\r\n"))}]))
        else:
            blocks.append(dict(style, text=_rich_text(body.rstrip("\r\n"))))
        count += 1
        if count > 500:
            return None
    if has_table:
        return {"blocks": blocks, "skip_entity_detection": True}
    return None


def _segments(text):
    for body, style in _blocks(text):
        kind = style["type"]
        if kind == "table":
            # Plain-message fallback wraps naturally, even for long cells on a phone.
            for i, row in enumerate(body):
                if i:
                    yield "• ", {}
                for j, cell in enumerate(row):
                    if j:
                        yield " · ", {}
                    yield from _inline(cell or "—", {} if i else {"type": "bold"})
                yield "\n" if i + 1 < len(body) else style["end"], {}
        elif kind == "pre":
            yield body, style
        elif kind == "blockquote":
            # Telegram cannot nest text_link inside a blockquote entity.
            quote = list(_inline(body, {}))
            if any("url" in e for _, e in quote):
                yield "│ ", {}
                yield from quote
            else:
                yield "".join(t for t, _ in quote), style
        else:
            yield from _inline(body, {"type": "bold"} if kind == "heading" else {})


def format_parts(text: str, limit: int = 3800) -> list[tuple[str, list[dict]]]:
    """Split rendered text, then clip entities and translate indices to UTF-16."""
    if not 2 <= limit <= 4096:
        raise ValueError("limit must fit one Unicode code point and a Telegram message")
    parts, pieces, spans = [], [], []
    pos = 0
    for piece, style in _segments(text):
        pieces.append(piece)
        if style and piece.strip():
            end = pos + len(piece.rstrip())
            if style["type"] == "bold_link":
                spans.append((pos, end, {"type": "text_link", "url": style["url"]}))
                style = {"type": "bold"}
            spans.append((pos, end, style))
        pos += len(piece)
    text = "".join(pieces)
    units = list(accumulate((1 + (ord(c) > 0xffff) for c in text), initial=0))
    start = index = 0
    while start < len(text):
        end = bisect_right(units, units[start] + limit) - 1
        if index + 100 < len(spans):
            end = min(end, spans[index + 100][0])
        if end < len(text):
            split = text.rfind("\n", (start + end) // 2, end)
            if split >= 0:
                end = split + 1
        entities = []
        # A long label can have two coincident spans. Clip both in this
        # chunk and advance past them only once the label is complete.
        cursor = index
        while cursor < len(spans) and spans[cursor][0] < end:
            a, b, style = spans[cursor]
            a = max(a, start)
            piece = text[a:min(b, end)].rstrip()
            if piece:
                entities.append(dict(style, offset=units[a] - units[start],
                                     length=units[a + len(piece)] - units[a]))
            cursor += 1
            if b <= end:
                index = cursor
        if text[start:end].strip():
            parts.append((text[start:end], entities))
        start = end
    return parts
