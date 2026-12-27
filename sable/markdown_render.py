"""Small, dependency-free Markdown -> styled-fragment renderer.

Used by the TUI reply zone. Model text is untrusted: existing ANSI escape
sequences are stripped before parsing, and the output is a list of
``(style, text)`` fragments — never raw terminal escapes. The same zone
contract is documented in docs/ui-protocol.md for the Node.js port, which
mirrors these block/inline rules.

Supported: headings, bold, italic, inline code, fenced code blocks (no
Markdown processing inside), bullet/numbered lists with hanging indent,
blockquotes, horizontal rules, links (text + dim URL), and simple tables
left readable as-is.
"""

from __future__ import annotations

import re

from .presentation import ANSI_PATTERN

Fragment = tuple[str, str]

_INLINE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<bold>\*\*[^*\n]+?\*\*|__[^_\n]+?__)"
    r"|(?P<strike>~~[^~\n]+?~~)"
    r"|(?P<link>\[[^\]\n]+\]\([^)\n]+\))"
    r"|(?P<italic>\*[^*\n]+?\*|(?<![\w])_[^_\n]+?_(?![\w]))"
)
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^(\s*)(\d{1,3})[.)]\s+(.*)$")
_QUOTE = re.compile(r"^>\s?(.*)$")
_RULE = re.compile(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$")
_FENCE = re.compile(r"^\s*```\s*([\w+-]*)\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$")


def strip_ansi(text: str) -> str:
    return ANSI_PATTERN.sub("", str(text))


def render_inline(text: str, base: str = "class:reply") -> list[Fragment]:
    """Render inline Markdown in one line to fragments."""
    clean = strip_ansi(text)
    fragments: list[Fragment] = []
    pos = 0
    for match in _INLINE.finditer(clean):
        if match.start() > pos:
            fragments.append((base, clean[pos : match.start()]))
        token = match.group(0)
        if match.group("code"):
            fragments.append(("class:md-code", token[1:-1]))
        elif match.group("bold"):
            fragments.append(("class:md-bold", token[2:-2]))
        elif match.group("strike"):
            fragments.append(("class:md-strike", token[2:-2]))
        elif match.group("link"):
            label, _, rest = token[1:].partition("](")
            url = rest[:-1]
            fragments.append(("class:md-link", label))
            if url and url != label:
                fragments.append(("class:md-dim", f" ({url})"))
        elif match.group("italic"):
            fragments.append(("class:md-italic", token[1:-1]))
        pos = match.end()
    if pos < len(clean):
        fragments.append((base, clean[pos:]))
    return fragments or [(base, "")]


def _line(fragments: list[Fragment], prefix: list[Fragment] | None = None) -> list[Fragment]:
    return [*(prefix or []), *fragments, ("", "\n")]


def markdown_fragments(text: str, *, spine: str = "▎ ") -> list[Fragment]:
    """Render a Markdown reply to fragments, each line carrying the spine."""
    clean = strip_ansi(text).replace("\t", "  ")
    out: list[Fragment] = []
    lines = clean.splitlines()
    index = 0
    in_fence = False
    while index < len(lines):
        raw = lines[index]
        fence = _FENCE.match(raw)
        if fence:
            if not in_fence:
                in_fence = True
                lang = fence.group(1)
                label = f"┌─ {lang}" if lang else "┌─ code"
                out += _line([("class:md-dim", label)], [("class:spine", spine)])
            else:
                in_fence = False
                out += _line([("class:md-dim", "└─")], [("class:spine", spine)])
            index += 1
            continue
        if in_fence:
            out += _line([("class:md-codeblock", raw)], [("class:spine", spine)])
            index += 1
            continue
        if not raw.strip():
            out += _line([], [("class:spine", spine.rstrip())])
            index += 1
            continue
        heading = _HEADING.match(raw)
        if heading:
            level = len(heading.group(1))
            marker = "◆ " if level <= 2 else "◇ "
            frags = render_inline(heading.group(2), base="class:md-heading")
            out += _line([("class:amber", marker), *frags], [("class:spine", spine)])
            index += 1
            continue
        if _RULE.match(raw):
            out += _line([("class:md-dim", "─" * 32)], [("class:spine", spine)])
            index += 1
            continue
        quote = _QUOTE.match(raw)
        if quote:
            frags = render_inline(quote.group(1), base="class:md-quote")
            out += _line([("class:md-dim", "│ "), *frags], [("class:spine", spine)])
            index += 1
            continue
        bullet = _BULLET.match(raw)
        if bullet:
            indent = "  " * (len(bullet.group(1)) // 2)
            frags = render_inline(bullet.group(2))
            out += _line(
                [("class:reply", indent), ("class:md-dim", "• "), *frags],
                [("class:spine", spine)],
            )
            index += 1
            continue
        numbered = _NUMBERED.match(raw)
        if numbered:
            indent = "  " * (len(numbered.group(1)) // 2)
            frags = render_inline(numbered.group(3))
            out += _line(
                [("class:reply", indent), ("class:md-dim", f"{numbered.group(2)}. "), *frags],
                [("class:spine", spine)],
            )
            index += 1
            continue
        if "|" in raw and index + 1 < len(lines) and _TABLE_SEP.match(lines[index + 1]):
            # Simple table: keep rows readable, dim the separator row.
            out += _line(render_inline(raw.strip()), [("class:spine", spine)])
            out += _line([("class:md-dim", lines[index + 1].strip())], [("class:spine", spine)])
            index += 2
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                out += _line(render_inline(lines[index].strip()), [("class:spine", spine)])
                index += 1
            continue
        out += _line(render_inline(raw), [("class:spine", spine)])
        index += 1
    if in_fence:  # unterminated fence: close the box visually
        out += _line([("class:md-dim", "└─")], [("class:spine", spine)])
    return out


def markdown_plain(text: str) -> str:
    """Plain-text view of rendered Markdown (tests, snapshots, classic)."""
    return "".join(fragment for _style, fragment in markdown_fragments(text, spine=""))


__all__ = ["markdown_fragments", "markdown_plain", "render_inline", "strip_ansi"]
