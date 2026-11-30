"""Prose lint: no bare numbers, dates or periods outside {F#} slots, and no banned phrases.

Every number and date in a brief must come from a slot, because only slotted values are tied
to a source. The lint reads each paragraph and table cell with its slots blanked out and
flags whatever could still carry a number, date, period or trial phase.

What is flagged (each hit is a blocking issue):

- **bare_number:** any digit outside a slot, unless it's part of an identifier (below).
  "50%", "1.5", "1,234", "2nd", "10mg", "5M", "3x", "mid-2027", "Type 2" and "1L" all fail.
- **bare_month:** month names and their abbreviations (December, Dec, Sept). "May" and "March"
  count only when capitalized (lowercase is the verb), and a sentence-initial "May" counts
  only when a slot or digit follows it.
- **bare_period:** quarter and half tokens (Q4, 4Q, H1, 1H, Q4'26, 1H27), fiscal-year tokens
  (FY2026, FY26, CY2026), period phrases ("first half", "fourth quarter", "year-end", "end of
  the year", "mid-year"), and a qualifier glued to a slot ("early {F3}", "mid-{F3}",
  "end of {F3}"), which would make the rendered period more precise than the cited fact.
- **bare_phase:** "Phase 3", "Phase III", "phase 2b", "Phase 1/2", "Ph3". Trial phase comes
  from the ClinicalTrials.gov record through a slot. "Phase {F5}" is fine.
- **spelled_number:** cardinal words from two up (two ... ninety, hundred, thousand,
  million, billion, trillion, dozen). "one" is allowed (it's usually a pronoun: "one of the"),
  as are ordinals outside period phrases ("first-in-class", "second-line"), plural
  magnitudes ("hundreds of patients") and "once"/"twice" (dosing regimens are descriptions).
  "{F1} million" fails here: slots carry whole values in base units.

What is allowed:

- **Identifiers** made of letters and digits: VK2735, GLP-1, CD19, IL-23, PD-L1, HER2,
  H5N1, COVID-19, mRNA-1273, 5-HT2A, T2D, NCT07221500. Rule: a token (parts joined by - or /)
  is an identifier when some part starts with a letter and either contains a digit or has two
  or more capitals, and no part starts with a digit and then has letters (that shape is a
  number with a unit: 10mg, 2nd, 4Q).
- **SEC form names:** 10-K, 10-Q, 8-K, 8-K/A, 20-F, S-1, S-3.
- **The covered company's own name and ticker:** tokens of brief.company and brief.ticker
  that contain digits ("4D" in 4D Molecular Therapeutics, "2seventy", "89bio").
- **The sector's allowed phrases** (rules.prose.allowed_phrases, case-insensitive, whole
  words): names with digits that aren't facts, e.g. "type 2 diabetes", "22q11.2", and
  regulatory pathways like 505(b)(2) and 351(k).
  They're removed from the text before the number lint. Anything not listed ("type 3") fails.

Banned patterns (rules.prose.banned_patterns) run case-insensitively over the text with its
slots in place. Each hit is a blocking issue.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from bankdesk.brief import SLOT, Brief, Section
from bankdesk.config import ProseRules

from .report import Issue

MARK = ""  # slot filler: same length as the slot, so offsets match the original text


_FORM = re.compile(r"^(?:\d{1,2}-[A-Z]|[A-Z]-\d{1,2})(?:/A)?$")

_PHASE = re.compile(
    r"\b(?:phase[\s-]*(?:[1-4]|IV|I{1,3})|ph[1-4])[ab]?"
    r"(?:\s*/\s*(?:phase\s*)?(?:[1-4]|IV|I{1,3})[ab]?)?(?!\w)",
    re.IGNORECASE,
)
_PERIOD_TOKEN = re.compile(
    r"\b(?:(?:Q[1-4]|[1-4]Q|H[12]|[12]H)(?:'?\d{2}|\d{4})?|(?:FY|CY)\s?'?\d{2,4})\b", re.IGNORECASE
)
_PERIOD_PHRASE = re.compile(
    r"\b(?:(?:first|second|third|fourth|1st|2nd|3rd|4th)[\s-]+(?:half|quarter)"
    r"|year[\s-]?end|end\s+of\s+(?:the\s+)?year|mid[\s-]?year|middle\s+of\s+(?:the\s+)?year)\b",
    re.IGNORECASE,
)
_QUALIFIED_SLOT = re.compile(
    r"\b(?:early|late|mid|end\s+of|beginning\s+of|start\s+of|middle\s+of)(?:\s+the)?[\s-]*" + MARK,
    re.IGNORECASE,
)
_MONTH_FULL = re.compile(
    r"\b(?:january|february|april|june|july|august|september|october|november|december)\b", re.IGNORECASE
)
_MONTH_CAP = re.compile(
    r"\b(?:March|MARCH|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec|JAN|FEB|MAR|APR|JUN|JUL|AUG|SEPT|SEP|OCT|NOV|DEC)\b\.?"
)
_MAY = re.compile(r"\b(?:May|MAY)\b")
_SPELLED = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|"
    r"eighty|ninety|hundred|thousand|million|billion|trillion|dozen)\b",
    re.IGNORECASE,
)
_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-/.,][A-Za-z0-9]+)*")


@dataclass
class Text:
    where: str
    text: str


def section_texts(section: Section) -> list[Text]:
    out = [Text(f"section '{section.key}', paragraph {i}", p) for i, p in enumerate(section.paragraphs, 1)]
    if section.table:
        for r, row in enumerate(section.table.rows, 1):
            for c, cell in enumerate(row):
                col = section.table.columns[c]
                out.append(Text(f"section '{section.key}', table row {r}, column '{col}'", cell))
    return out


def _context(text: str, a: int, b: int, width: int = 40) -> str:
    lo, hi = max(0, a - width), min(len(text), b + width)
    return ("…" if lo else "") + text[lo:hi] + ("…" if hi < len(text) else "")


def _has_letter(s: str) -> bool:
    return any(c.isalpha() for c in s)


def _has_digit(s: str) -> bool:
    return any(c.isdigit() for c in s)


def is_identifier(token: str) -> bool:
    """VK2735, GLP-1, CD19, IL-23, PD-L1, mRNA-1273, 10-K: yes. 2nd, 10mg, mid-2027, 1.5: no."""
    if _FORM.match(token):
        return True
    parts = [p for p in re.split(r"[-/.,]", token) if p]
    code_like = False
    for p in parts:
        if p[0].isdigit() and _has_letter(p):
            return False  # 10mg, 2nd, 4Q, 5M: a number with a unit
        if p[0].isalpha() and (_has_digit(p) or sum(c.isupper() for c in p) >= 2):
            code_like = True
    return code_like


def company_tokens(brief: Brief) -> set[str]:
    """Digit-bearing tokens of the company's own name and ticker, allowed in prose."""
    toks = set(_TOKEN.findall(brief.company)) | set(_TOKEN.findall(brief.ticker))
    return {t.casefold() for t in toks if _has_digit(t) and _has_letter(t) and not _PERIOD_TOKEN.fullmatch(t)}


_MESSAGES = {
    "bare_number": (
        'bare number "{hit}" in "{ctx}". Every number and date in prose must be a {{F#}} slot '
        "backed by a cited fact: replace it with a slot or remove it."
    ),
    "bare_month": (
        'month name "{hit}" in "{ctx}". Put the whole date in one {{F#}} slot (value_type date, '
        "e.g. 2026-12-27 or 2026-12) instead of writing the month in prose."
    ),
    "bare_period": (
        '"{hit}" in "{ctx}" writes a period in prose. Put the whole period in one {{F#}} slot '
        "(value_type period: 2027-H1, 2026-Q4, 2026-YE, 2027-MID, 2026-12 or 2027), with no "
        "qualifier like early/mid/end of around the slot."
    ),
    "bare_phase": (
        '"{hit}" in "{ctx}" states a trial phase without a slot. Trial phase comes from the '
        "trial's ClinicalTrials.gov record: cite a ctgov fact (field phase) and write {{F#}}."
    ),
    "spelled_number": (
        '"{hit}" in "{ctx}" is a number written as a word. Cite it as a fact in a {{F#}} slot, '
        "or rephrase without it. A slot already carries the whole value in base units, so never "
        "write million/billion after one."
    ),
}


def lint_text(t: Text, allowed_tokens: set[str], allowed_phrases: list[str] | tuple[str, ...] = ()) -> list[Issue]:
    """Number, date and period lint for one paragraph or cell."""
    original = t.text
    s = SLOT.sub(lambda m: MARK * len(m.group(0)), original)
    taken: list[tuple[int, int]] = []
    hits: list[tuple[int, str, str]] = []  # (offset, code, matched text)

    def free(a: int, b: int) -> bool:
        return all(b <= x or a >= y for x, y in taken)

    def flag(code: str, a: int, b: int) -> None:
        while 0 < b < len(s) and s[b - 1] == MARK and s[b] == MARK:
            b += 1  # a hit that ends inside a slot shows the whole slot
        taken.append((a, b))
        hits.append((a, code, original[a:b]))

    for phrase in sorted({p.strip() for p in allowed_phrases if p.strip()}, key=len, reverse=True):
        rx = r"(?<![A-Za-z0-9])" + re.escape(phrase) + r"(?![A-Za-z0-9])"
        for m in re.finditer(rx, s, re.IGNORECASE):
            if free(m.start(), m.end()):
                taken.append((m.start(), m.end()))
    for tok in allowed_tokens:
        for m in re.finditer(r"(?<![A-Za-z0-9])" + re.escape(tok) + r"(?![A-Za-z0-9])", s, re.IGNORECASE):
            taken.append((m.start(), m.end()))

    for pattern, code in (
        (_PHASE, "bare_phase"),
        (_QUALIFIED_SLOT, "bare_period"),
        (_PERIOD_PHRASE, "bare_period"),
        (_PERIOD_TOKEN, "bare_period"),
        (_MONTH_FULL, "bare_month"),
        (_MONTH_CAP, "bare_month"),
    ):
        for m in pattern.finditer(s):
            if free(m.start(), m.end()):
                flag(code, m.start(), m.end())

    for m in _MAY.finditer(s):
        if not free(m.start(), m.end()):
            continue
        before = s[: m.start()].rstrip()
        sentence_start = not before or before[-1] in ".!?:;"
        followed = re.match(r"\s*(?:" + MARK + r"|\d)", s[m.end():])
        if not sentence_start or followed:
            flag("bare_month", m.start(), m.end())

    for m in _SPELLED.finditer(s):
        if free(m.start(), m.end()):
            flag("spelled_number", m.start(), m.end())

    for m in _TOKEN.finditer(s):
        tok = m.group(0).rstrip(".,")
        if not _has_digit(tok) or not free(m.start(), m.start() + len(tok)):
            continue
        if is_identifier(tok):
            continue
        flag("bare_number", m.start(), m.start() + len(tok))

    issues = []
    for a, code, hit in sorted(hits):
        ctx = _context(original, a, a + len(hit))
        issues.append(Issue(code=code, where=t.where, detail=_MESSAGES[code].format(hit=hit, ctx=ctx)))
    return issues


def lint_banned(t: Text, patterns: list[tuple[int, str, re.Pattern]]) -> list[Issue]:
    out = []
    for i, raw, rx in patterns:
        for m in rx.finditer(t.text):
            out.append(
                Issue(
                    code="banned_phrase",
                    where=t.where,
                    detail=(
                        f'"{m.group(0)}" in "{_context(t.text, m.start(), m.end())}" matches banned '
                        f"pattern {raw!r} (rules.prose.banned_patterns[{i}]). Briefs state facts "
                        "only: no investment calls, price targets, forecasts in our own voice or "
                        "medical/scientific judgments. Remove it, or quote the company's own words "
                        "as a cited document fact."
                    ),
                )
            )
    return out


def lint_prose(brief: Brief, rules: ProseRules) -> list[Issue]:
    issues: list[Issue] = []
    compiled: list[tuple[int, str, re.Pattern]] = []
    for i, raw in enumerate(rules.banned_patterns):
        try:
            compiled.append((i, raw, re.compile(raw, re.IGNORECASE)))
        except re.error as e:
            issues.append(
                Issue(
                    code="bad_banned_pattern",
                    where=f"rules.prose.banned_patterns[{i}]",
                    detail=f"the sector's banned pattern {raw!r} isn't a valid regex ({e}); fix rules.yaml.",
                )
            )
    allowed = company_tokens(brief)
    for section in brief.sections:
        for t in section_texts(section):
            issues += lint_banned(t, compiled)
            if rules.forbid_bare_numbers:
                issues += lint_text(t, allowed, rules.allowed_phrases)
    return issues
