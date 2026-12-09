"""Convert mixed Markdown and Jira wiki markup to Jira REST v2 wiki or v3 ADF.

One shared parser produces a lightweight typed IR; two pure renderers emit
either Jira wiki markup (REST v2: ``basic``/``pat``) or Atlassian Document
Format v1 (REST v3: ``oauth``/``atst``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from rootcoz.url_utils import sanitize_http_href, strip_url_userinfo

_MAX_LIST_DEPTH = 8
_MAX_QUOTE_DEPTH = 8
_MAX_INLINE_DEPTH = 8


def normalize_newlines(text: str) -> str:
    """Normalize CRLF and CR line endings to LF without folding other separators."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


# ---------------------------------------------------------------------------
# Intermediate Representation (IR)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Text:
    text: str


@dataclass(frozen=True, slots=True)
class CodeSpan:
    text: str


@dataclass(frozen=True, slots=True)
class Link:
    text: str
    href: str


@dataclass(frozen=True, slots=True)
class Strong:
    children: tuple[Inline, ...]


@dataclass(frozen=True, slots=True)
class Em:
    children: tuple[Inline, ...]


@dataclass(frozen=True, slots=True)
class Strike:
    children: tuple[Inline, ...]


type Inline = Text | CodeSpan | Link | Strong | Em | Strike


@dataclass(frozen=True, slots=True)
class Heading:
    level: int
    inlines: tuple[Inline, ...]


@dataclass(frozen=True, slots=True)
class CodeBlock:
    language: str
    text: str
    noformat: bool = False


@dataclass(frozen=True, slots=True)
class HorizontalRule:
    pass


@dataclass(frozen=True, slots=True)
class Table:
    headers: tuple[tuple[Inline, ...], ...]
    rows: tuple[tuple[tuple[Inline, ...], ...], ...]


@dataclass(frozen=True, slots=True)
class ListItem:
    lines: tuple[tuple[Inline, ...], ...]
    children: tuple[ListBlock | Paragraph, ...] = ()


@dataclass(frozen=True, slots=True)
class ListBlock:
    ordered: bool
    items: tuple[ListItem, ...]


@dataclass(frozen=True, slots=True)
class Blockquote:
    blocks: tuple[Block, ...]


@dataclass(frozen=True, slots=True)
class Paragraph:
    lines: tuple[tuple[Inline, ...], ...]


type Block = (
    Heading | CodeBlock | HorizontalRule | Table | ListBlock | Blockquote | Paragraph
)


# ---------------------------------------------------------------------------
# Shared Parser Helpers & Patterns
# ---------------------------------------------------------------------------

_LANG_ALIASES: dict[str, str] = {
    "py": "python",
    "js": "javascript",
    "ts": "typescript",
    "yml": "yaml",
    "sh": "bash",
    "shell": "bash",
    "dockerfile": "docker",
    "text": "none",
    "plaintext": "none",
}
_VALID_LANG_RE = re.compile(r"^[a-z0-9+#_-]{1,32}$")

_MD_BACKTICK_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,})([^`\n]*)$")
_MD_TILDE_FENCE_RE = re.compile(r"^[ ]{0,3}(~{3,})([^\n]*)$")
_WIKI_CODE_OPEN_RE = re.compile(r"^\{code(?::([^}\n]*))?\}$", re.IGNORECASE)
_WIKI_NOFORMAT_OPEN_RE = re.compile(r"^\{noformat(?::([^}\n]*))?\}$", re.IGNORECASE)

_HR_RE = re.compile(r"^[ ]{0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$")
_MD_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*)$")
_MD_HEADING_TRAIL_RE = re.compile(r"[ \t]+#+[ \t]*$")
_WIKI_HEADING_RE = re.compile(r"^h([1-6])\.[ \t]+(.*)$")

_MD_TABLE_DELIM_CELL_RE = re.compile(r"^:?-+:?$")

_WIKI_BULLET_RE = re.compile(r"^(\*+)[ \t]+(.*)$")
_MD_BULLET_RE = re.compile(r"^([ \t]*)[-*+][ \t]+(.*)$")
_MD_ORDERED_RE = re.compile(r"^([ \t]*)\d+\.[ \t]+(.*)$")

_MD_QUOTE_RE = re.compile(r"^[ \t]*>[ \t]?(.*)$")
_WIKI_BQ_RE = re.compile(r"^bq\.[ \t]+(.*)$")

_ESCAPED_BRACE_RE = re.compile(r"\\([{}])")
_ESCAPED_LINK_LABEL_RE = re.compile(r"\\([\[\]|{}])")

# Single-pass linear-time inline grammar using possessive quantifiers and
# bracket-excluding character classes to eliminate catastrophic backtracking.
_INLINE_RE = re.compile(
    # Double-backtick inline code (allows single backticks inside)
    r"``(?P<code2>(?:[^`\n]|`(?!`))++)``"
    # Single-backtick inline code
    r"|`(?P<code1>[^`\n]++)`"
    # Jira wiki monospace {{...}} (allows escaped \{ and \})
    r"|\{\{(?P<wiki_mono>(?:\\[{}]|[^{}\n])++)\}\}"
    # Markdown link [text](url) with balanced single-level parens in URL
    r"|\[(?P<md_text>[^\[\]\n]++)\]\([ \t]*+(?P<md_url>(?:[^()\s]++|\([^()\s]*+\))++)[ \t]*+\)"
    # Opening bracket for Jira wiki links [text|url] and bare URLs [http(s)://...]
    r"|(?P<bracket>\[)"
    # Markdown bold **...**
    r"|\*\*(?!\s)(?P<strong_md>(?:[^*\n]|\*(?!\*))++(?<!\s))\*\*"
    # Markdown bold __...__ (word-boundary guarded)
    r"|(?<!\w)__(?!\s)(?P<strong_under>(?:[^_\n]|_(?!_))++(?<!\s))__(?!\w)"
    # Jira wiki bold *...* (word-boundary guarded; preserves *Test:*, skips 2 * 3 * 4)
    r"|(?<!\w)\*(?!\s)(?P<strong_wiki>[^*\n]++(?<!\s))\*(?!\w)"
    # Italic _..._ (word-boundary guarded; allows snake_case inside an italic span)
    r"|(?<!\w)_(?!\s)(?P<em_text>(?:[^_\n]|(?<=[^\W_])_(?=[^\W_]))++(?<!\s))_(?!\w)"
    # Markdown strikethrough ~~...~~
    r"|~~(?!\s)(?P<strike>(?:[^~\n]|~(?!~))++(?<!\s))~~"
)

_WIKI_URL_RE = re.compile(r"(?P<wiki_url>(?:\[[0-9a-fA-F:.%]++\]|[^\[\]\n])++)\]")
_BARE_URL_RE = re.compile(
    r"\[(?P<bare_url>https?://(?:\[[0-9a-fA-F:.%]++\]|[^\[\]\n])++)\]"
)


def _scan_wiki_link(text: str, start: int) -> tuple[str | None, str | None, int]:
    """Match ``[wiki_text|wiki_url]`` at *start* with exact original semantics.

    Returns ``(wiki_text, wiki_url, end_pos)`` on match, or ``(None, None, k)``
    where *k* is the scan stop index so failed ``\\[`` runs are skipped in O(n).
    """
    n = len(text)
    k = start + 1
    while k < n:
        ch = text[k]
        if ch == "\\" and k + 1 < n and text[k + 1] in "[]|{}":
            k += 2
            continue
        if ch in "[]|\n":
            break
        k += 1
    if k > start + 1 and k < n and text[k] == "|":
        url_m = _WIKI_URL_RE.match(text, k + 1)
        if url_m is not None:
            return text[start + 1 : k], url_m.group("wiki_url"), url_m.end()
    return None, None, k


def _unescape_braces(text: str) -> str:
    return _ESCAPED_BRACE_RE.sub(r"\1", text)


def _sanitize_language(raw: str) -> str:
    """Normalize and validate a code-block language token against a strict allowlist."""
    token = raw.strip().lower()
    if not token:
        return ""
    token = _LANG_ALIASES.get(token, token)
    return token if _VALID_LANG_RE.match(token) else ""


def _extract_md_language(info: str) -> str:
    parts = info.strip().split()
    return _sanitize_language(parts[0]) if parts else ""


def _extract_wiki_code_language(params: str | None) -> str:
    if not params:
        return ""
    first_positional = ""
    for segment in params.split("|"):
        part = segment.strip()
        if not part:
            continue
        if "=" in part:
            key, _, val = part.partition("=")
            if key.strip().lower() == "language":
                return _sanitize_language(val)
        elif not first_positional:
            first_positional = part
    return _sanitize_language(first_positional)


def _strip_commonmark_code_padding(raw: str) -> str:
    if len(raw) >= 2 and raw.startswith(" ") and raw.endswith(" ") and raw.strip(" "):
        return raw[1:-1]
    return raw


def _parse_inlines(text: str, *, depth: int = 0) -> tuple[Inline, ...]:
    if not text:
        return ()
    if depth >= _MAX_INLINE_DEPTH:
        return (Text(_unescape_braces(text)),)

    nodes: list[Inline] = []
    text_buf: list[str] = []

    def _flush_text() -> None:
        if text_buf:
            nodes.append(Text("".join(text_buf)))
            text_buf.clear()

    pos = 0
    n = len(text)
    wiki_fail_until = -1
    while pos < n:
        match = _INLINE_RE.search(text, pos)
        if match is None:
            tail = _unescape_braces(text[pos:])
            if tail:
                text_buf.append(tail)
            break

        if match.start() > pos:
            chunk = _unescape_braces(text[pos : match.start()])
            if chunk:
                text_buf.append(chunk)

        if (code2 := match.group("code2")) is not None:
            _flush_text()
            nodes.append(CodeSpan(_strip_commonmark_code_padding(code2)))
        elif (code1 := match.group("code1")) is not None:
            _flush_text()
            nodes.append(CodeSpan(_strip_commonmark_code_padding(code1)))
        elif (wiki_mono := match.group("wiki_mono")) is not None:
            _flush_text()
            nodes.append(CodeSpan(_unescape_braces(wiki_mono)))
        elif (md_text := match.group("md_text")) is not None:
            href = sanitize_http_href(match.group("md_url"))
            label = _unescape_braces(md_text)
            if href:
                _flush_text()
                nodes.append(Link(text=label, href=href))
            elif label:
                text_buf.append(label)
        elif match.group("bracket") is not None:
            start = match.start()
            wiki_text: str | None = None
            wiki_url: str | None = None
            end_pos = start
            if start >= wiki_fail_until:
                wiki_text, wiki_url, end_pos = _scan_wiki_link(text, start)
                if wiki_text is None:
                    wiki_fail_until = end_pos
            if wiki_text is not None and wiki_url is not None:
                href = sanitize_http_href(wiki_url)
                label = _ESCAPED_LINK_LABEL_RE.sub(r"\1", wiki_text)
                if href:
                    _flush_text()
                    nodes.append(Link(text=label, href=href))
                elif label:
                    text_buf.append(label)
                pos = end_pos
                continue
            bare_m = _BARE_URL_RE.match(text, start)
            if bare_m is not None:
                bare_url = bare_m.group("bare_url")
                href = sanitize_http_href(bare_url)
                if href:
                    _flush_text()
                    # Never reuse raw bare_url as visible label: userinfo must be stripped.
                    nodes.append(Link(text=href, href=href))
                else:
                    safe_fallback = strip_url_userinfo(bare_url)
                    if safe_fallback:
                        text_buf.append(safe_fallback)
                pos = bare_m.end()
                continue
            text_buf.append("[")
            pos = start + 1
            continue
        elif (strong_md := match.group("strong_md")) is not None:
            children = _parse_inlines(strong_md, depth=depth + 1)
            if children:
                _flush_text()
                nodes.append(Strong(children))
        elif (strong_under := match.group("strong_under")) is not None:
            children = _parse_inlines(strong_under, depth=depth + 1)
            if children:
                _flush_text()
                nodes.append(Strong(children))
        elif (strong_wiki := match.group("strong_wiki")) is not None:
            children = _parse_inlines(strong_wiki, depth=depth + 1)
            if children:
                _flush_text()
                nodes.append(Strong(children))
        elif (em_text := match.group("em_text")) is not None:
            children = _parse_inlines(em_text, depth=depth + 1)
            if children:
                _flush_text()
                nodes.append(Em(children))
        elif (strike := match.group("strike")) is not None:
            children = _parse_inlines(strike, depth=depth + 1)
            if children:
                _flush_text()
                nodes.append(Strike(children))

        pos = match.end()

    _flush_text()
    return tuple(nodes)


# ---------------------------------------------------------------------------
# Table Scanner & Detection
# ---------------------------------------------------------------------------


def _has_unescaped_suffix(text: str, suffix: str) -> bool:
    if not text.endswith(suffix):
        return False
    idx = len(text) - len(suffix) - 1
    backslashes = 0
    while idx >= 0 and text[idx] == "\\":
        backslashes += 1
        idx -= 1
    return backslashes % 2 == 0


_IPV6_CHARS = frozenset("0123456789abcdefABCDEF:.%")


def _split_table_cells(line: str, *, wiki_header: bool = False) -> list[str]:
    """Split a Markdown or Jira wiki table row in linear time.

    Respects escaped ``\\|``, backtick code spans, ``{{...}}`` monospace spans,
    and ``[text|url]`` / ``[text](url)`` links so pipes inside them do not split
    table cells.
    """
    s = line.strip()
    if wiki_header:
        s = s.removeprefix("||")
        if _has_unescaped_suffix(s, "||"):
            s = s[:-2]
    else:
        s = s.removeprefix("|")
        if _has_unescaped_suffix(s, "|"):
            s = s[:-1]

    n = len(s)

    # Pre-index backtick runs once so matching any backtick-run length is O(1) amortized.
    tick_runs: dict[int, list[tuple[int, int]]] = {}
    if "`" in s:
        p = 0
        while p < n:
            if s[p] == "`":
                q = p + 1
                while q < n and s[q] == "`":
                    q += 1
                tick_runs.setdefault(q - p, []).append((p, q))
                p = q
            else:
                p += 1
    tick_cursors: dict[int, int] = {}

    # Pre-match non-whitespace balanced (...) destinations for Markdown links in O(n).
    paren_match: dict[int, int] = {}
    if "](" in s:
        paren_stack: list[int] = []
        for idx, c in enumerate(s):
            if c == "(":
                paren_stack.append(idx)
            elif c == ")":
                if paren_stack:
                    paren_match[paren_stack.pop()] = idx
            elif c.isspace():
                paren_stack.clear()

    cells: list[str] = []
    buf: list[str] = []
    i = 0
    no_more_wiki_mono = False
    no_more_links = False
    link_skip_until = 0

    while i < n:
        ch = s[i]

        # Escaped pipe outside code/link spans
        if ch == "\\" and i + 1 < n and s[i + 1] == "|":
            buf.append("|")
            i += 2
            continue

        # Backtick code span (exact matching tick count)
        if ch == "`":
            j = i + 1
            while j < n and s[j] == "`":
                j += 1
            tick_len = j - i
            runs = tick_runs[tick_len]
            cur = tick_cursors.get(tick_len, 0)
            while cur < len(runs) and runs[cur][0] <= i:
                cur += 1
            if cur < len(runs):
                close_end = runs[cur][1]
                tick_cursors[tick_len] = cur + 1
                buf.append(s[i:close_end])
                i = close_end
                continue
            tick_cursors[tick_len] = cur
            buf.append(s[i:j])
            i = j
            continue

        # Jira wiki monospace {{...}}
        if ch == "{" and i + 1 < n and s[i + 1] == "{" and not no_more_wiki_mono:
            k = i + 2
            close_pos = -1
            while k < n:
                if s[k] == "\\" and k + 1 < n and s[k + 1] in "{}":
                    k += 2
                    continue
                if s[k] == "}" and k + 1 < n and s[k + 1] == "}":
                    close_pos = k + 2
                    break
                if s[k] in "{}":
                    break
                k += 1
            if close_pos != -1:
                buf.append(s[i:close_pos])
                i = close_pos
                continue
            if k >= n:
                no_more_wiki_mono = True
            buf.append("{{")
            i += 2
            continue

        # Link [text|url] or [text](url) (allowing one IPv6 [...] inside URL)
        if ch == "[" and not no_more_links and i >= link_skip_until:
            k = i + 1
            in_url = False
            used_ipv6 = False
            close_pos = -1
            aborted = False
            while k < n:
                ck = s[k]
                if ck == "\\" and k + 1 < n:
                    k += 2
                    continue
                if ck == "]":
                    close_pos = k
                    break
                if ck == "[":
                    if in_url and not used_ipv6:
                        m = k + 1
                        while m < n and s[m] in _IPV6_CHARS:
                            m += 1
                        if m > k + 1 and m < n and s[m] == "]":
                            used_ipv6 = True
                            k = m + 1
                            continue
                    aborted = True
                    break
                if not in_url:
                    if ck == "|":
                        in_url = True
                    elif ck == ":" and s[k : k + 3] == "://":
                        in_url = True
                        k += 3
                        continue
                k += 1

            if close_pos != -1:
                end = close_pos + 1
                if end < n and s[end] == "(" and end in paren_match:
                    end = paren_match[end] + 1
                buf.append(s[i:end])
                i = end
                continue
            if not aborted:
                no_more_links = True
            elif not used_ipv6:
                link_skip_until = k

        # Cell delimiter
        if wiki_header:
            if ch == "|" and i + 1 < n and s[i + 1] == "|":
                cells.append("".join(buf).strip())
                buf.clear()
                i += 2
                continue
        elif ch == "|":
            cells.append("".join(buf).strip())
            buf.clear()
            i += 1
            continue

        buf.append(ch)
        i += 1

    cells.append("".join(buf).strip())
    return cells


def _is_wiki_table_header(line: str) -> bool:
    s = line.strip()
    return len(s) >= 4 and s.startswith("||") and _has_unescaped_suffix(s, "||")


def _is_md_table_delimiter(line: str) -> list[str] | None:
    s = line.strip()
    if "|" not in s:
        return None
    cells = _split_table_cells(s, wiki_header=False)
    if not cells:
        return None
    if len(cells) == 1 and not (s.startswith("|") and _has_unescaped_suffix(s, "|")):
        return None
    if all(_MD_TABLE_DELIM_CELL_RE.match(cell) for cell in cells):
        return cells
    return None


def _build_table(header_cells: list[str], raw_rows: list[list[str]]) -> Table:
    col_count = max(
        len(header_cells),
        *(len(row) for row in raw_rows),
    )
    padded_headers = [*header_cells, *([""] * (col_count - len(header_cells)))]
    padded_rows = [[*row, *([""] * (col_count - len(row)))] for row in raw_rows]
    return Table(
        headers=tuple(_parse_inlines(cell) for cell in padded_headers),
        rows=tuple(tuple(_parse_inlines(cell) for cell in row) for row in padded_rows),
    )


# ---------------------------------------------------------------------------
# Stack-Based Relative List Parser (Capped at _MAX_LIST_DEPTH)
# ---------------------------------------------------------------------------


@dataclass
class _MutableParagraph:
    lines: list[tuple[Inline, ...]]


@dataclass
class _MutableListItem:
    content_indent: int
    lines: list[tuple[Inline, ...]]
    children: list[_ListFrame | _MutableParagraph]


@dataclass
class _ListFrame:
    indent: int
    ordered: bool
    items: list[_MutableListItem]


def _indent_width(line: str) -> int:
    ws_len = len(line) - len(line.lstrip(" \t"))
    return len(line[:ws_len].replace("\t", "  "))


def _match_list_line(line: str) -> tuple[int, int, bool, str] | None:
    if _HR_RE.match(line):
        return None
    if (m_wiki := _WIKI_BULLET_RE.match(line)) is not None:
        marker_indent = (len(m_wiki.group(1)) - 1) * 2
        return (marker_indent, marker_indent + 2, False, m_wiki.group(2))
    if (m_md := _MD_BULLET_RE.match(line)) is not None:
        marker_indent = len(m_md.group(1).replace("\t", "  "))
        content_indent = len(line[: m_md.start(2)].replace("\t", "  "))
        return (marker_indent, content_indent, False, m_md.group(2))
    if (m_ord := _MD_ORDERED_RE.match(line)) is not None:
        marker_indent = len(m_ord.group(1).replace("\t", "  "))
        content_indent = len(line[: m_ord.start(2)].replace("\t", "  "))
        return (marker_indent, content_indent, True, m_ord.group(2))
    return None


def _freeze_list_frame(frame: _ListFrame) -> ListBlock:
    return ListBlock(
        ordered=frame.ordered,
        items=tuple(
            ListItem(
                lines=tuple(item.lines),
                children=tuple(
                    Paragraph(lines=tuple(c.lines))
                    if isinstance(c, _MutableParagraph)
                    else _freeze_list_frame(c)
                    for c in item.children
                ),
            )
            for item in frame.items
        ),
    )


def _parse_list_block(
    lines: list[str],
    start: int,
    first: tuple[int, int, bool, str],
) -> tuple[list[ListBlock], int]:
    top_blocks: list[_ListFrame] = []
    stack: list[_ListFrame] = []

    def _add_item(indent: int, content_indent: int, ordered: bool, text: str) -> None:
        item = _MutableListItem(
            content_indent=content_indent,
            lines=[_parse_inlines(text)],
            children=[],
        )
        if not stack:
            frame = _ListFrame(indent=indent, ordered=ordered, items=[item])
            top_blocks.append(frame)
            stack.append(frame)
            return

        if indent > stack[-1].indent:
            if len(stack) < _MAX_LIST_DEPTH:
                child = _ListFrame(indent=indent, ordered=ordered, items=[item])
                stack[-1].items[-1].children.append(child)
                stack.append(child)
            elif ordered == stack[-1].ordered:
                stack[-1].items.append(item)
            else:
                old = stack.pop()
                sibling = _ListFrame(indent=old.indent, ordered=ordered, items=[item])
                if stack:
                    stack[-1].items[-1].children.append(sibling)
                else:
                    top_blocks.append(sibling)
                stack.append(sibling)
            return

        while len(stack) > 1 and indent < stack[-1].indent:
            stack.pop()

        if indent > stack[-1].indent and len(stack) < _MAX_LIST_DEPTH:
            child = _ListFrame(indent=indent, ordered=ordered, items=[item])
            stack[-1].items[-1].children.append(child)
            stack.append(child)
            return

        if len(stack) == 1 and indent < stack[0].indent:
            stack[0].indent = indent

        if ordered == stack[-1].ordered:
            stack[-1].items.append(item)
        else:
            old = stack.pop()
            sibling = _ListFrame(indent=old.indent, ordered=ordered, items=[item])
            if stack:
                stack[-1].items[-1].children.append(sibling)
            else:
                top_blocks.append(sibling)
            stack.append(sibling)

    def _add_continuation(cont_indent: int, text: str) -> bool:
        target_idx = next(
            (
                idx
                for idx in range(len(stack) - 1, -1, -1)
                if stack[idx].items[-1].content_indent <= cont_indent
            ),
            None,
        )
        if target_idx is None:
            target_idx = next(
                (
                    idx
                    for idx in range(len(stack) - 1, -1, -1)
                    if stack[idx].indent < cont_indent
                ),
                None,
            )
        if target_idx is None:
            return False

        del stack[target_idx + 1 :]
        target = stack[target_idx].items[-1]
        inlines = _parse_inlines(text)
        if not target.children:
            target.lines.append(inlines)
        elif isinstance(target.children[-1], _MutableParagraph):
            target.children[-1].lines.append(inlines)
        else:
            target.children.append(_MutableParagraph(lines=[inlines]))
        return True

    _add_item(*first)
    i = start + 1
    n = len(lines)
    while i < n:
        nxt = _match_list_line(lines[i])
        if nxt is not None:
            _add_item(*nxt)
            i += 1
            continue
        cur_line = lines[i]
        if (
            cur_line
            and cur_line[0] in (" ", "\t")
            and cur_line.strip()
            and not _is_block_interrupt(cur_line.lstrip())
            and not _is_md_table_start(lines, i)
            and _add_continuation(_indent_width(cur_line), cur_line.strip())
        ):
            i += 1
            continue
        break

    return [_freeze_list_frame(frame) for frame in top_blocks], i


# ---------------------------------------------------------------------------
# Block Parser
# ---------------------------------------------------------------------------


def _match_heading(line: str) -> Heading | None:
    if (m_md := _MD_HEADING_RE.match(line)) is not None:
        level = len(m_md.group(1))
        raw_content = _MD_HEADING_TRAIL_RE.sub("", m_md.group(2)).strip()
        if not raw_content or re.fullmatch(r"#+", raw_content):
            return None
        inlines = _parse_inlines(raw_content)
        return Heading(level=level, inlines=inlines) if inlines else None

    if (m_wiki := _WIKI_HEADING_RE.match(line)) is not None:
        raw_content = m_wiki.group(2).strip()
        if not raw_content:
            return None
        inlines = _parse_inlines(raw_content)
        return Heading(level=int(m_wiki.group(1)), inlines=inlines) if inlines else None

    return None


def _is_md_table_start(lines: list[str], idx: int) -> bool:
    if "|" not in lines[idx] or idx + 1 >= len(lines):
        return False
    delim_cells = _is_md_table_delimiter(lines[idx + 1])
    if delim_cells is None:
        return False
    return len(_split_table_cells(lines[idx], wiki_header=False)) == len(delim_cells)


def _is_block_interrupt(line: str) -> bool:
    """True when *line* starts a non-table block construct that terminates a table."""
    stripped = line.strip()
    if not stripped:
        return True
    return bool(
        _MD_BACKTICK_FENCE_RE.match(line)
        or _MD_TILDE_FENCE_RE.match(line)
        or _WIKI_CODE_OPEN_RE.match(stripped)
        or _WIKI_NOFORMAT_OPEN_RE.match(stripped)
        or _HR_RE.match(line)
        or _match_heading(line) is not None
        or _MD_QUOTE_RE.match(line)
        or _WIKI_BQ_RE.match(line)
        or stripped.lower() == "{quote}"
        or _is_wiki_table_header(line)
    )


def _parse_blocks(lines: list[str], *, quote_depth: int = 0) -> tuple[Block, ...]:
    blocks: list[Block] = []
    para_lines: list[tuple[Inline, ...]] = []

    def _flush_para() -> None:
        if para_lines:
            blocks.append(Paragraph(lines=tuple(para_lines)))
            para_lines.clear()

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Blank line separates blocks
        if not stripped:
            _flush_para()
            i += 1
            continue

        # 1. Markdown fenced code blocks (backticks or tildes)
        md_fence = _MD_BACKTICK_FENCE_RE.match(line) or _MD_TILDE_FENCE_RE.match(line)
        if md_fence is not None:
            _flush_para()
            fence_str = md_fence.group(1)
            fence_char = fence_str[0]
            fence_len = len(fence_str)
            language = _extract_md_language(md_fence.group(2))
            close_re = re.compile(
                rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$"
            )
            code_lines: list[str] = []
            i += 1
            while i < n and not close_re.match(lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1  # consume closing fence
            blocks.append(CodeBlock(language=language, text="\n".join(code_lines)))
            continue

        # 2. Jira wiki {code} / {code:...} and {noformat} blocks
        wiki_code = _WIKI_CODE_OPEN_RE.match(stripped)
        if wiki_code is not None:
            _flush_para()
            language = _extract_wiki_code_language(wiki_code.group(1))
            code_lines = []
            i += 1
            while i < n and lines[i].strip().lower() != "{code}":
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            blocks.append(CodeBlock(language=language, text="\n".join(code_lines)))
            continue

        if _WIKI_NOFORMAT_OPEN_RE.match(stripped) is not None:
            _flush_para()
            code_lines = []
            i += 1
            while i < n and lines[i].strip().lower() != "{noformat}":
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            blocks.append(
                CodeBlock(language="", text="\n".join(code_lines), noformat=True)
            )
            continue

        # 3. Horizontal rule (checked before bullet lists)
        if _HR_RE.match(line) is not None:
            _flush_para()
            blocks.append(HorizontalRule())
            i += 1
            continue

        # 4. Headings (Markdown ATX or Jira wiki hN.)
        heading = _match_heading(line)
        if heading is not None:
            _flush_para()
            blocks.append(heading)
            i += 1
            continue

        # 5. Blockquotes (Markdown >, Jira bq., Jira {quote}...{quote})
        if quote_depth < _MAX_QUOTE_DEPTH:
            if _MD_QUOTE_RE.match(line) is not None:
                _flush_para()
                quote_lines: list[str] = []
                while i < n and (qm := _MD_QUOTE_RE.match(lines[i])) is not None:
                    quote_lines.append(qm.group(1))
                    i += 1
                blocks.append(
                    Blockquote(
                        blocks=_parse_blocks(quote_lines, quote_depth=quote_depth + 1)
                    )
                )
                continue

            if (bq_match := _WIKI_BQ_RE.match(line)) is not None:
                _flush_para()
                inner = _parse_blocks([bq_match.group(1)], quote_depth=quote_depth + 1)
                blocks.append(Blockquote(blocks=inner))
                i += 1
                continue

            if stripped.lower() == "{quote}":
                _flush_para()
                quote_lines = []
                i += 1
                while i < n and lines[i].strip().lower() != "{quote}":
                    quote_lines.append(lines[i])
                    i += 1
                if i < n:
                    i += 1
                blocks.append(
                    Blockquote(
                        blocks=_parse_blocks(quote_lines, quote_depth=quote_depth + 1)
                    )
                )
                continue

        # 6. Tables (Markdown GFM pipe tables and Jira wiki ||...|| tables)
        if "|" in line and i + 1 < n:
            delim_cells = _is_md_table_delimiter(lines[i + 1])
            if delim_cells is not None:
                header_cells = _split_table_cells(line, wiki_header=False)
                if len(header_cells) == len(delim_cells):
                    _flush_para()
                    i += 2  # consume header and delimiter
                    raw_rows: list[list[str]] = []
                    while (
                        i < n and "|" in lines[i] and not _is_block_interrupt(lines[i])
                    ):
                        raw_rows.append(_split_table_cells(lines[i], wiki_header=False))
                        i += 1
                    blocks.append(_build_table(header_cells, raw_rows))
                    continue

        if _is_wiki_table_header(line):
            _flush_para()
            header_cells = _split_table_cells(line, wiki_header=True)
            i += 1
            raw_rows = []
            while i < n:
                row_stripped = lines[i].strip()
                if (
                    len(row_stripped) >= 2
                    and row_stripped.startswith("|")
                    and not row_stripped.startswith("||")
                ):
                    raw_rows.append(_split_table_cells(lines[i], wiki_header=False))
                    i += 1
                else:
                    break
            blocks.append(_build_table(header_cells, raw_rows))
            continue

        # 7. Lists (Markdown bullets, Jira wiki bullets, Markdown ordered)
        first_list = _match_list_line(line)
        if first_list is not None:
            _flush_para()
            list_blocks, i = _parse_list_block(lines, i, first_list)
            blocks.extend(list_blocks)
            continue

        # 8. Plain paragraph line
        para_lines.append(_parse_inlines(line))
        i += 1

    _flush_para()
    return tuple(blocks)


# ---------------------------------------------------------------------------
# Renderer 1: Jira Wiki Markup (REST v2)
# ---------------------------------------------------------------------------


def _escape_wiki_braces(text: str) -> str:
    return text.replace("{", r"\{").replace("}", r"\}")


def _escape_wiki_link_label(text: str) -> str:
    return (
        text.replace("{", r"\{")
        .replace("}", r"\}")
        .replace("[", r"\[")
        .replace("|", r"\|")
        .replace("]", r"\]")
    )


def _escape_wiki_href(href: str) -> str:
    sanitized = sanitize_http_href(href)
    if not sanitized:
        return ""
    parts = urlsplit(sanitized)

    def _enc_netloc(val: str) -> str:
        return val.replace("|", "%7C").replace("{", "%7B").replace("}", "%7D")

    def _enc_part(val: str) -> str:
        return (
            val.replace("|", "%7C")
            .replace("{", "%7B")
            .replace("}", "%7D")
            .replace("[", "%5B")
            .replace("]", "%5D")
        )

    return urlunsplit(
        (
            parts.scheme,
            _enc_netloc(parts.netloc),
            _enc_part(parts.path),
            _enc_part(parts.query),
            _enc_part(parts.fragment),
        )
    )


def _render_wiki_inlines(inlines: tuple[Inline, ...], *, in_table: bool = False) -> str:
    out: list[str] = []
    for node in inlines:
        if isinstance(node, Text):
            escaped = _escape_wiki_braces(node.text)
            if in_table:
                escaped = escaped.replace("|", r"\|")
            out.append(escaped)
        elif isinstance(node, CodeSpan):
            escaped = _escape_wiki_braces(node.text)
            if in_table:
                escaped = escaped.replace("|", r"\|")
            out.append(f"{{{{{escaped}}}}}")
        elif isinstance(node, Link):
            safe_text = _escape_wiki_link_label(node.text)
            safe_href = _escape_wiki_href(node.href)
            if safe_href:
                out.append(f"[{safe_text}|{safe_href}]")
            else:
                out.append(safe_text)
        elif isinstance(node, Strong):
            out.append(f"*{_render_wiki_inlines(node.children, in_table=in_table)}*")
        elif isinstance(node, Em):
            out.append(f"_{_render_wiki_inlines(node.children, in_table=in_table)}_")
        elif isinstance(node, Strike):
            out.append(f"-{_render_wiki_inlines(node.children, in_table=in_table)}-")
    return "".join(out)


def _render_wiki_code_block(block: CodeBlock) -> str:
    lower = block.text.lower()
    has_code = "{code" in lower
    has_noformat = "{noformat" in lower
    open_code = f"{{code:{block.language}}}" if block.language else "{code}"

    if not block.noformat:
        if not has_code:
            return (
                f"{open_code}\n{block.text}\n{{code}}"
                if block.text
                else f"{open_code}\n{{code}}"
            )
        if not has_noformat:
            return f"{{noformat}}\n{block.text}\n{{noformat}}"
    else:
        if not has_noformat:
            return (
                f"{{noformat}}\n{block.text}\n{{noformat}}"
                if block.text
                else "{noformat}\n{noformat}"
            )
        if not has_code:
            return f"{{code}}\n{block.text}\n{{code}}"

    # Both {code and {noformat appear in the body: split around {code-bearing
    # lines so no raw block ever contains its own closing tag literally.
    parts: list[str] = []
    buf: list[str] = []
    seg_open = "{code}" if block.noformat else open_code

    def _flush() -> None:
        if buf:
            parts.append(f"{seg_open}\n" + "\n".join(buf) + "\n{code}")
            buf.clear()

    for raw_line in block.text.split("\n"):
        if "{code" in raw_line.lower():
            _flush()
            escaped = _escape_wiki_braces(raw_line)
            parts.append(f"{{{{{escaped}}}}}" if escaped else "")
        else:
            buf.append(raw_line)
    _flush()
    return "\n".join(parts)


def _render_wiki_list(block: ListBlock, prefix: str = "") -> list[str]:
    marker = "#" if block.ordered else "*"
    cur_prefix = prefix + marker
    lines: list[str] = []
    for item in block.items:
        # Jira wiki v2 cannot emit an un-prefixed paragraph mid-list without
        # splitting the list, so trailing Paragraph children fold onto the
        # owning item's line while sublists render beneath it.
        item_lines = list(item.lines)
        sublists: list[ListBlock] = []
        for child in item.children:
            if isinstance(child, Paragraph):
                item_lines.extend(child.lines)
            else:
                sublists.append(child)
        rendered = " ".join(
            part for ln in item_lines if (part := _render_wiki_inlines(ln))
        )
        lines.append(f"{cur_prefix} {rendered}")
        for sublist in sublists:
            lines.extend(_render_wiki_list(sublist, cur_prefix))
    return lines


def _flatten_quote_blocks(blocks: tuple[Block, ...]) -> list[Block]:
    flat: list[Block] = []
    for blk in blocks:
        if isinstance(blk, Blockquote):
            flat.extend(_flatten_quote_blocks(blk.blocks))
        else:
            flat.append(blk)
    return flat


def _render_wiki_quote_slice(blocks: list[Block]) -> str:
    if not blocks:
        return ""
    if (
        len(blocks) == 1
        and isinstance(blocks[0], Paragraph)
        and len(blocks[0].lines) == 1
    ):
        return f"bq. {_render_wiki_inlines(blocks[0].lines[0])}"
    return f"{{quote}}\n{_join_wiki_blocks(blocks)}\n{{quote}}"


def _render_wiki_blockquote(block: Blockquote) -> str:
    flat = _flatten_quote_blocks(block.blocks)
    if not flat:
        return "{quote}\n{quote}"
    if len(flat) == 1 and isinstance(flat[0], Paragraph) and len(flat[0].lines) == 1:
        return f"bq. {_render_wiki_inlines(flat[0].lines[0])}"

    rendered_items = [_render_wiki_block(b) for b in flat]
    if all("{quote" not in r.lower() for r in rendered_items):
        return f"{{quote}}\n{_join_wiki_blocks(flat)}\n{{quote}}"

    # Never emit literal {quote inside {quote}...{quote}: split safe blocks
    # around offending raw blocks (e.g. a CodeBlock containing {quote}).
    segments: list[str] = []
    safe_buf: list[Block] = []

    def _flush_safe() -> None:
        if safe_buf:
            segments.append(_render_wiki_quote_slice(safe_buf))
            safe_buf.clear()

    for blk, rendered in zip(flat, rendered_items, strict=True):
        if "{quote" not in rendered.lower():
            safe_buf.append(blk)
        else:
            _flush_safe()
            if isinstance(blk, CodeBlock):
                segments.append(rendered)
            else:
                segments.append("\n".join(f"bq. {ln}" for ln in rendered.split("\n")))
    _flush_safe()
    return "\n\n".join(segments)


def _render_wiki_cell(inlines: tuple[Inline, ...]) -> str:
    rendered = _render_wiki_inlines(inlines, in_table=True)
    return rendered if rendered else " "


def _render_wiki_block(block: Block) -> str:
    if isinstance(block, Heading):
        return f"h{block.level}. {_render_wiki_inlines(block.inlines)}"
    if isinstance(block, CodeBlock):
        return _render_wiki_code_block(block)
    if isinstance(block, HorizontalRule):
        return "----"
    if isinstance(block, Table):
        header_line = (
            "|| " + " || ".join(_render_wiki_cell(c) for c in block.headers) + " ||"
        )
        data_lines = [
            "| " + " | ".join(_render_wiki_cell(c) for c in row) + " |"
            for row in block.rows
        ]
        return "\n".join([header_line, *data_lines])
    if isinstance(block, ListBlock):
        return "\n".join(_render_wiki_list(block))
    if isinstance(block, Blockquote):
        return _render_wiki_blockquote(block)
    return "\n".join(_render_wiki_inlines(line) for line in block.lines)


def _join_wiki_blocks(blocks: list[Block] | tuple[Block, ...]) -> str:
    if not blocks:
        return ""
    rendered = [_render_wiki_block(b) for b in blocks]
    out = [rendered[0]]
    for prev, cur, cur_str in zip(blocks[:-1], blocks[1:], rendered[1:], strict=True):
        sep = (
            "\n"
            if isinstance(prev, HorizontalRule) and isinstance(cur, Paragraph)
            else "\n\n"
        )
        out.append(sep)
        out.append(cur_str)
    return "".join(out)


def text_to_jira_wiki(text: str) -> str:
    """Convert mixed Markdown and Jira wiki text into safe Jira v2 wiki markup."""
    normalized = normalize_newlines(text)
    blocks = _parse_blocks(normalized.split("\n"))
    return _join_wiki_blocks(blocks)


# ---------------------------------------------------------------------------
# Renderer 2: Atlassian Document Format v1 (REST v3)
# ---------------------------------------------------------------------------

_CODE_INCOMPATIBLE_MARKS = frozenset({"strong", "em", "strike"})


def _with_adf_mark(
    nodes: list[dict[str, Any]], mark: dict[str, Any]
) -> list[dict[str, Any]]:
    """Attach *mark* to inline ADF nodes while enforcing schema constraints.

    ADF v1 forbids duplicate mark types on the same text node and forbids
    combining ``code`` with ``strong``/``em``/``strike`` (``link`` + ``code``
    is permitted).
    """
    mark_type = mark["type"]
    result: list[dict[str, Any]] = []
    for node in nodes:
        existing: list[dict[str, Any]] = list(node.get("marks", []))
        existing_types = {m["type"] for m in existing}
        if mark_type in existing_types:
            result.append({**node, "marks": existing} if existing else {**node})
            continue
        if mark_type in _CODE_INCOMPATIBLE_MARKS and "code" in existing_types:
            result.append({**node, "marks": existing})
            continue
        if mark_type == "code" and (existing_types & _CODE_INCOMPATIBLE_MARKS):
            filtered = [
                m for m in existing if m["type"] not in _CODE_INCOMPATIBLE_MARKS
            ]
            result.append({**node, "marks": [*filtered, mark]})
            continue
        result.append({**node, "marks": [*existing, mark]})
    return result


def _render_adf_inlines(inlines: tuple[Inline, ...]) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for item in inlines:
        if isinstance(item, Text):
            if item.text:
                nodes.append({"type": "text", "text": item.text})
        elif isinstance(item, CodeSpan):
            if item.text:
                nodes.append(
                    {"type": "text", "text": item.text, "marks": [{"type": "code"}]}
                )
        elif isinstance(item, Link):
            if item.text:
                nodes.append(
                    {
                        "type": "text",
                        "text": item.text,
                        "marks": [{"type": "link", "attrs": {"href": item.href}}],
                    }
                )
        elif isinstance(item, Strong):
            nodes.extend(
                _with_adf_mark(_render_adf_inlines(item.children), {"type": "strong"})
            )
        elif isinstance(item, Em):
            nodes.extend(
                _with_adf_mark(_render_adf_inlines(item.children), {"type": "em"})
            )
        elif isinstance(item, Strike):
            nodes.extend(
                _with_adf_mark(_render_adf_inlines(item.children), {"type": "strike"})
            )
    return nodes


def _render_adf_lines(lines: tuple[tuple[Inline, ...], ...]) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    for idx, line_inlines in enumerate(lines):
        if idx > 0:
            content.append({"type": "hardBreak"})
        content.extend(_render_adf_inlines(line_inlines))
    return content


def _render_adf_paragraph(block: Paragraph) -> dict[str, Any]:
    return {"type": "paragraph", "content": _render_adf_lines(block.lines)}


def _render_adf_code_block(block: CodeBlock) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "codeBlock"}
    if block.language and not block.noformat:
        node["attrs"] = {"language": block.language}
    if block.text:
        node["content"] = [{"type": "text", "text": block.text}]
    return node


def _render_adf_list(block: ListBlock) -> dict[str, Any]:
    list_type = "orderedList" if block.ordered else "bulletList"
    return {
        "type": list_type,
        "content": [
            {
                "type": "listItem",
                "content": [
                    {"type": "paragraph", "content": _render_adf_lines(item.lines)},
                    *(
                        _render_adf_paragraph(child)
                        if isinstance(child, Paragraph)
                        else _render_adf_list(child)
                        for child in item.children
                    ),
                ],
            }
            for item in block.items
        ],
    }


def _render_adf_table(block: Table) -> dict[str, Any]:
    header_row: dict[str, Any] = {
        "type": "tableRow",
        "content": [
            {
                "type": "tableHeader",
                "content": [
                    {"type": "paragraph", "content": _render_adf_inlines(cell)}
                ],
            }
            for cell in block.headers
        ],
    }
    data_rows: list[dict[str, Any]] = [
        {
            "type": "tableRow",
            "content": [
                {
                    "type": "tableCell",
                    "content": [
                        {"type": "paragraph", "content": _render_adf_inlines(cell)}
                    ],
                }
                for cell in row
            ],
        }
        for row in block.rows
    ]
    return {
        "type": "table",
        "attrs": {"isNumberColumnEnabled": False, "layout": "default"},
        "content": [header_row, *data_rows],
    }


def _render_adf_blockquote_children(blocks: tuple[Block, ...]) -> list[dict[str, Any]]:
    """Render blocks into strictly valid ADF blockquote children."""
    children: list[dict[str, Any]] = []
    for blk in blocks:
        if isinstance(blk, Paragraph):
            children.append(_render_adf_paragraph(blk))
        elif isinstance(blk, ListBlock):
            children.append(_render_adf_list(blk))
        elif isinstance(blk, CodeBlock):
            children.append(_render_adf_code_block(blk))
        elif isinstance(blk, Heading):
            children.append(
                {
                    "type": "paragraph",
                    "content": _with_adf_mark(
                        _render_adf_inlines(blk.inlines), {"type": "strong"}
                    ),
                }
            )
        elif isinstance(blk, HorizontalRule):
            children.append(
                {"type": "paragraph", "content": [{"type": "text", "text": "---"}]}
            )
        elif isinstance(blk, Table):
            for row in (blk.headers, *blk.rows):
                row_content: list[dict[str, Any]] = []
                for idx, cell in enumerate(row):
                    if idx > 0:
                        row_content.append({"type": "text", "text": " | "})
                    row_content.extend(_render_adf_inlines(cell))
                children.append({"type": "paragraph", "content": row_content})
        elif isinstance(blk, Blockquote):
            children.extend(_render_adf_blockquote_children(blk.blocks))
    return children


def _render_adf_block(block: Block) -> dict[str, Any]:
    if isinstance(block, Heading):
        return {
            "type": "heading",
            "attrs": {"level": block.level},
            "content": _render_adf_inlines(block.inlines),
        }
    if isinstance(block, CodeBlock):
        return _render_adf_code_block(block)
    if isinstance(block, HorizontalRule):
        return {"type": "rule"}
    if isinstance(block, Table):
        return _render_adf_table(block)
    if isinstance(block, ListBlock):
        return _render_adf_list(block)
    if isinstance(block, Blockquote):
        children = _render_adf_blockquote_children(block.blocks)
        if not children:
            children = [{"type": "paragraph", "content": []}]
        return {"type": "blockquote", "content": children}
    return _render_adf_paragraph(block)


def text_to_adf(text: str) -> dict[str, Any]:
    """Convert mixed Markdown and Jira wiki text into an ADF v1 document."""
    normalized = normalize_newlines(text)
    blocks = _parse_blocks(normalized.split("\n"))
    return {
        "type": "doc",
        "version": 1,
        "content": [_render_adf_block(b) for b in blocks],
    }
