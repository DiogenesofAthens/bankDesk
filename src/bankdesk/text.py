"""Text normalization shared by the analyst tools and the checker.

A quote ties to a document only if it appears in the document's normalized text. The analyst's
document tools return text through the same normalize() the checker matches against, so a
verbatim copy always matches and a paraphrase never does.
"""

from __future__ import annotations

import re
import unicodedata

from lxml import html as lxml_html

_TRANSLATE = str.maketrans(
    {
        " ": " ",  # nbsp
        " ": " ",
        " ": " ",
        " ": " ",
        "​": "",  # zero-width space
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "′": "'",
        "″": '"',
        "‐": "-",
        "‑": "-",
        "‒": "-",
        "–": "-",
        "—": "-",
        "―": "-",
        "−": "-",
        "•": " ",  # bullets
        "­": "",  # soft hyphen
    }
)
_WS = re.compile(r"\s+")


def normalize(s: str) -> str:
    """NFKC, straight quotes, plain hyphens, single spaces. Case is preserved."""
    s = unicodedata.normalize("NFKC", s).translate(_TRANSLATE)
    return _WS.sub(" ", s).strip()


def normalize_for_match(s: str) -> str:
    """normalize() plus casefold: the form quotes are matched in."""
    return normalize(s).casefold()


_BLOCK_TAGS = frozenset({
    "p", "div", "br", "tr", "li", "table", "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "ul", "ol", "dl", "dd", "dt", "blockquote", "pre", "hr",
    "caption", "center", "address", "figure", "figcaption", "main", "header", "footer",
    "nav", "aside", "body", "html",
})
_DROP_TAGS = frozenset({"script", "style", "head", "title", "noscript", "ix:header"})
_CELL_TAGS = frozenset({"td", "th"})
_XML_DECL = re.compile(r"^\s*<\?xml[^>]*\?>", re.IGNORECASE)
_CELL_PREFIX = re.compile(r"^[$€£¥(]+$")  # a cell holding only "$" or "(" belongs to the next one
_CELL_SUFFIX = re.compile(r"^[)%]+$")  # a cell holding only ")" or "%" belongs to the previous one
_BR = None  # line-break token


def _decode_html(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")  # older EDGAR filings


def _token_lines(tokens: list) -> list[str]:
    """Split a token list on line breaks; normalize each line and drop empty ones."""
    lines: list[str] = []
    cur: list[str] = []
    for t in tokens:
        if t is _BR:
            lines.append(normalize("".join(cur)))
            cur = []
        else:
            cur.append(t)
    lines.append(normalize("".join(cur)))
    return [ln for ln in lines if ln]


def _join_cells(cells: list[str]) -> str:
    """Join a table row's non-empty cells with " | ", gluing "$" and "(" to the value after
    them and ")" and "%" to the value before, as a reader sees them: "$1,234", "(5,678)"."""
    out: list[str] = []
    prefix = ""
    for c in cells:
        compact = c.replace(" ", "")
        if _CELL_PREFIX.match(compact):
            prefix += compact
            continue
        if _CELL_SUFFIX.match(compact) and out and not prefix:
            out[-1] += compact
            continue
        out.append(prefix + c)
        prefix = ""
    if prefix:
        out.append(prefix)
    return " | ".join(out)


def html_to_text(raw: bytes | str) -> str:
    """Visible text of an HTML or inline-XBRL filing, one line per block.

    - Drops script/style/head and the hidden inline-XBRL header (ix:header and display:none
      blocks), which hold machine-readable facts rather than the text a reader sees.
    - Each block element (paragraph, div, list item, heading) is one line; line breaks in the
      HTML source are just spaces, so a sentence stays on one line.
    - A table row is one line: its non-empty cells joined by " | ", with "$", "(" , ")" and "%"
      cells glued to their numbers ("Net loss | $(12,345) | $(10,001)"). A row with a single
      non-empty cell (layout tables, bullet lists) keeps that cell's lines.
    - A superscript that starts with a digit or "(" (a footnote marker) is set off by a space,
      so "2025<sup>1</sup>" reads "2025 1", not "20251".
    - Each line is normalize()d. Matching a quote always goes through normalize_for_match on
      both sides, so line breaks never block a match.
    """
    if isinstance(raw, bytes):
        raw = _decode_html(raw)
    raw = _XML_DECL.sub("", raw, count=1)
    if not raw.strip():
        return ""
    parser = lxml_html.HTMLParser(huge_tree=True, remove_comments=True, remove_pis=True)
    doc = lxml_html.document_fromstring(raw, parser=parser)

    doomed = []
    for el in doc.iter():
        if not isinstance(el.tag, str):
            continue
        style = (el.get("style") or "").replace(" ", "").lower()
        if el.tag.lower() in _DROP_TAGS or "display:none" in style:
            doomed.append(el)
    for el in doomed:
        if el.getparent() is not None:
            el.drop_tree()  # keeps the element's tail text, which is outside it

    top: list = []  # tokens outside any table cell
    rows: list[list[list]] = []  # open table rows (nested tables stack), each a list of cells
    cells: list[list] = []  # open cells' token lists
    pre_depth = 0

    def sink() -> list:
        return cells[-1] if cells else top

    def emit_text(s: str) -> None:
        if pre_depth:
            for i, part in enumerate(s.split("\n")):
                if i:
                    sink().append(_BR)
                sink().append(part)
        else:
            sink().append(s)

    def start(el) -> None:
        nonlocal pre_depth
        tag = el.tag.lower()
        local = tag.split(":")[-1]
        if local == "tr":
            rows.append([])
        elif local in _CELL_TAGS:
            cells.append([])
        elif local in _BLOCK_TAGS:
            sink().append(_BR)
        if local == "pre":
            pre_depth += 1
        if local == "sup":
            inner = el.text_content().strip()
            if inner and (inner[0].isdigit() or inner[0] == "("):
                sink().append(" ")
        if el.text:
            emit_text(el.text)

    def end(el) -> None:
        nonlocal pre_depth
        tag = el.tag.lower()
        local = tag.split(":")[-1]
        if local in _CELL_TAGS and cells:
            tokens = cells.pop()
            if rows:
                rows[-1].append(tokens)
            else:  # a cell outside any row: treat as a block
                sink().extend([_BR, *tokens, _BR])
        elif local == "tr" and rows:
            row = [lines for lines in (_token_lines(c) for c in rows.pop()) if lines]
            if len(row) == 1:
                out_lines = row[0]
            elif row:
                out_lines = [_join_cells([" ".join(lines) for lines in row])]
            else:
                out_lines = []
            dest = sink()
            dest.append(_BR)
            for line in out_lines:
                dest.extend([line, _BR])
        elif local in _BLOCK_TAGS:
            sink().append(_BR)
        if local == "pre":
            pre_depth -= 1
        if el.tail:
            emit_text(el.tail)

    # Iterative walk (deeply nested filings would overflow recursion).
    stack: list[tuple] = [(doc, False)]
    while stack:
        el, closing = stack.pop()
        if not isinstance(el.tag, str):
            if closing is False and el.tail:
                emit_text(el.tail)
            continue
        if closing:
            end(el)
            continue
        start(el)
        stack.append((el, True))
        stack.extend((child, False) for child in reversed(el))

    return "\n".join(_token_lines(top))
