"""Read dates, periods and numbers out of a quoted passage, and decide whether a fact's value
is stated in it.

A document fact carries a verbatim quote and a structured value. The checker ties the value to
the quote: the quote must *state* the value, at the precision the quote gives.

How a passage is read (in plain terms):

- The passage is scanned with a fixed list of patterns, most specific first. Once a phrase is
  read ("first half of 2027"), its words are used up, so the bare year inside it isn't read
  again as a separate "2027". That is what makes precision strict: a fact of "2027" does not
  tie to "first half of 2027"; the fact must be "2027-H1".
- Dates become "YYYY-MM-DD", or "YYYY-MM" for month-only phrasings ("December 2026").
- Periods become the brief.py period forms: "YYYY", "YYYY-Hn", "YYYY-Qn", "YYYY-MM",
  "YYYY-YE" (year-end, "by the end of 2026") and "YYYY-MID" ("mid-2027").
- Phrases with no year ("the second half", "year-end", "this year", "next year") are read
  against ref_year, the calendar year of the filing date, because a filing's forward-looking
  words are relative to when it was filed. Without a ref_year they are recorded as vague.
- Phrases with no period form ("early 2027", "late 2026", "later this year") are recorded as
  vague: a fact can't tie to them as a date or period. Cite them as value_type text instead.
- Numbers are read with their scale: "$7.8 billion" is 7,800,000,000. A number fact ties only
  when its value equals the quoted figure times its scale exactly (relative tolerance 1e-9,
  for float noise). 7,812,000,000 does not tie to "$7.8 billion": the renderer prints the
  fact's value, so extra precision would publish a figure no source states. Signs aren't read
  from prose ("a net loss of $45.2 million" states 45.2 million), so numbers compare by
  magnitude.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from bankdesk.text import normalize, normalize_for_match

# --- canonical value forms ----------------------------------------------------------------

DATE_VALUE = re.compile(r"^(?P<y>\d{4})-(?P<m>\d{2})(?:-(?P<d>\d{2}))?$")
PERIOD_VALUE = re.compile(r"^(?P<y>\d{4})(?:-(?P<p>H[12]|Q[1-4]|\d{2}|YE|MID))?$")


REL_TOL = Decimal("1e-9")


def canonical_date(value: str) -> str | None:
    """'2026-12-27' or '2026-12' if value is a real date in that form, else None."""
    m = DATE_VALUE.match(value.strip())
    if not m:
        return None
    y, mo = int(m["y"]), int(m["m"])
    try:
        date(y, mo, int(m["d"]) if m["d"] else 1)
    except ValueError:
        return None
    return value.strip()


def canonical_period(value: str) -> str | None:
    """The period in canonical case ('2027-H1'), or None if it isn't a valid period form."""
    v = value.strip().upper()
    m = PERIOD_VALUE.match(v)
    if not m:
        return None
    p = m["p"]
    if p and p.isdigit() and not 1 <= int(p) <= 12:
        return None
    return v


# --- mentions -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Mention:
    """One value read from a passage."""

    kind: str  # "date" | "period" | "number" | "vague"
    text: str  # the phrase as written
    start: int
    end: int
    value: str | None = None  # date/period: canonical form
    number: Decimal | None = None  # number: the figure as written ("7.8" for "$7.8 billion")
    scale: Decimal = Decimal(1)  # number: thousand/million/billion multiplier
    decimals: int = 0  # number: digits after the decimal point as written

    @property
    def amount(self) -> Decimal | None:
        """A number mention's value in base units (7.8 billion -> 7800000000)."""
        return None if self.number is None else self.number * self.scale

    def show(self) -> str:
        if self.kind == "number":
            return f'"{self.text}"'
        if self.kind == "vague":
            return f'"{self.text}" (no exact period form)'
        return f'{self.value} ("{self.text}")'


_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4,
    "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8,
    "september": 9, "sept": 9, "sep": 9, "october": 10, "oct": 10, "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}
MONTH_RE = (
    r"(?P<mon>january|february|march|april|may|june|july|august|september|october|november|"
    r"december|sept|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)\b"
)
_ORDINAL = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4}
_Y4 = r"(?P<y>(?:19|20)\d{2})"
_FISCAL = r"(?:(?:the\s+)?(?:fiscal|calendar)\s+)?(?:year\s+)?"
_REL = r"(?P<rel>this|the|next)"
_SCALES = {
    "thousand": Decimal(10) ** 3, "k": Decimal(10) ** 3,
    "million": Decimal(10) ** 6, "mm": Decimal(10) ** 6, "m": Decimal(10) ** 6,
    "billion": Decimal(10) ** 9, "bn": Decimal(10) ** 9, "b": Decimal(10) ** 9,
    "trillion": Decimal(10) ** 12,
}


def _yy(s: str) -> int:
    s = s.lstrip("'")
    return int(s) if len(s) == 4 else 2000 + int(s)


def _rel_year(rel: str | None, ref_year: int | None) -> int | None:
    if ref_year is None:
        return None
    return ref_year + 1 if (rel or "").lower() == "next" else ref_year


def _date(y: int, m: int, d: int | None = None) -> str | None:
    try:
        date(y, m, d or 1)
    except ValueError:
        return None
    return f"{y:04d}-{m:02d}" + (f"-{d:02d}" if d else "")


# Each rule: (pattern, handler). A handler takes (match, ref_year) and returns a list of
# (kind, value) pairs; an empty list means "consume the phrase but read nothing from it".
_F = re.IGNORECASE | re.VERBOSE


def _full_date(m, _ry):
    v = _date(int(m["y"]), _MONTHS[m["mon"].lower()] if m.groupdict().get("mon") else int(m["m"]), int(m["d"]))
    return [("date", v)] if v else []


def _month_year(m, _ry):
    v = _date(int(m["y"]), _MONTHS[m["mon"].lower()])
    return [("date", v), ("period", v)] if v else []


def _half(m, ry):
    n = _ORDINAL.get((m.groupdict().get("n") or "").lower()) or int(m.groupdict().get("a") or m.groupdict().get("b"))
    y = _yy(m["y"]) if m.groupdict().get("y") else (_yy(m["yy"]) if m.groupdict().get("yy") else _rel_year(m.groupdict().get("rel"), ry))
    return [("period", f"{y}-H{n}")] if y else [("vague", None)]


def _quarter(m, ry):
    n = _ORDINAL.get((m.groupdict().get("n") or "").lower()) or int(m.groupdict().get("a") or m.groupdict().get("b"))
    y = _yy(m["y"]) if m.groupdict().get("y") else (_yy(m["yy"]) if m.groupdict().get("yy") else _rel_year(m.groupdict().get("rel"), ry))
    return [("period", f"{y}-Q{n}")] if y else [("vague", None)]


def _suffix(suffix: str):
    def h(m, ry):
        y = int(m["y"]) if m.groupdict().get("y") else _rel_year(m.groupdict().get("rel"), ry)
        return [("period", f"{y}{suffix}")] if y else [("vague", None)]

    return h


def _vague(_m, _ry):
    return [("vague", None)]


def _year(m, _ry):
    return [("period", str(_yy(m["y"])))]


def _bare_year(m, _ry):
    return [("period", m["y"]), ("number", m["y"])]


_RULES: list[tuple[re.Pattern, object]] = [
    # full dates
    (re.compile(r"\b(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})\b", _F), _full_date),
    (re.compile(r"\b(?P<m>\d{1,2})/(?P<d>\d{1,2})/(?P<y>\d{4})\b", _F), _full_date),
    (re.compile(r"\b" + MONTH_RE + r"\.?\s+(?P<d>\d{1,2})(?:st|nd|rd|th)?\b(?:,\s*|\s+)(?P<y>\d{4})\b", _F), _full_date),
    (re.compile(r"\b(?P<d>\d{1,2})(?:st|nd|rd|th)?\s+" + MONTH_RE + r"\.?,?\s+(?P<y>\d{4})\b", _F), _full_date),
    # vague with a year: no period form exists
    (re.compile(r"\b(?:early|late|beginning\s+of|start\s+of)[\s-]+" + _FISCAL + _Y4 + r"\b", _F), _vague),
    # halves with a year
    (re.compile(r"\b(?P<n>first|second|1st|2nd)[\s-]+half,?\s+(?:of\s+)?" + _FISCAL + _Y4 + r"\b", _F), _half),
    (re.compile(r"\b(?:(?P<a>[12])H|H(?P<b>[12]))(?:\s+of\s+|\s+|-|')?(?:(?:FY|CY|fiscal|calendar)\s*'?)?" + _Y4 + r"\b", _F), _half),
    (re.compile(r"\b(?:(?P<a>[12])H|H(?P<b>[12]))(?:'|-)?(?:FY|CY)?(?P<yy>\d{2})\b", _F), _half),
    # quarters with a year
    (re.compile(r"\b(?P<n>first|second|third|fourth|1st|2nd|3rd|4th)[\s-]+quarter,?\s+(?:of\s+)?" + _FISCAL + _Y4 + r"\b", _F), _quarter),
    (re.compile(r"\b(?:Q(?P<a>[1-4])|(?P<b>[1-4])Q)(?:\s+of\s+|\s+|-|')?(?:(?:FY|CY|fiscal|calendar)\s*'?)?" + _Y4 + r"\b", _F), _quarter),
    (re.compile(r"\b(?:Q(?P<a>[1-4])|(?P<b>[1-4])Q)(?:'|-)?(?:FY|CY)?(?P<yy>\d{2})\b", _F), _quarter),
    # year-end and mid-year with a year
    (re.compile(r"\b(?:(?:by\s+)?(?:the\s+)?end\s+of\s+(?:the\s+)?" + _FISCAL + r"|year[\s-]?end\s+(?:of\s+)?" + _FISCAL + r")" + _Y4 + r"\b", _F), _suffix("-YE")),
    (re.compile(r"\b" + _Y4 + r"\s+year[\s-]?end\b", _F), _suffix("-YE")),
    (re.compile(r"\bmid(?:dle\s+of\s+|[\s-]+|(?=(?:19|20)\d{2}))" + _FISCAL + _Y4 + r"\b", _F), _suffix("-MID")),
    # month and year
    (re.compile(r"\b" + MONTH_RE + r"\.?,?\s+(?:of\s+)?(?P<y>\d{4})\b", _F), _month_year),
    # yearless phrases, read against the filing's year
    (re.compile(r"\b(?:early|late|later|beginning\s+of|start\s+of)\s+(?:this|next|the)\s+year\b", _F), _vague),
    (re.compile(r"\b(?P<n>first|second|1st|2nd)[\s-]+half\b(?:\s+of\s+" + _REL + r"\s+(?:(?:fiscal|calendar)\s+)?year)?", _F), _half),
    (re.compile(r"\b(?P<n>first|second|third|fourth|1st|2nd|3rd|4th)[\s-]+quarter\b(?:\s+of\s+" + _REL + r"\s+(?:(?:fiscal|calendar)\s+)?year)?", _F), _quarter),
    (re.compile(r"\b(?:by\s+)?(?:the\s+)?end\s+of\s+" + _REL + r"\s+(?:(?:fiscal|calendar)\s+)?year\b", _F), _suffix("-YE")),
    (re.compile(r"\byear[\s-]?end\b", _F), _suffix("-YE")),
    (re.compile(r"\b(?:mid[\s-]?year|middle\s+of\s+" + _REL + r"\s+year)\b", _F), _suffix("-MID")),
    (re.compile(r"\b(?:(?P<a>[12])H|H(?P<b>[12]))\b", _F), _half),
    (re.compile(r"\b(?:Q(?P<a>[1-4])|(?P<b>[1-4])Q)\b", _F), _quarter),
    (re.compile(r"\b(?P<rel>this|next)\s+(?:(?:fiscal|calendar)\s+)?year\b", _F), _suffix("")),
    # fiscal-year tokens and bare years
    (re.compile(r"\b(?:FY|CY)\s?(?P<y>'?\d{2}|(?:19|20)\d{2})\b", _F), _year),
    (re.compile(r"(?<![\d.,$])\b(?P<y>(?:19|20)\d{2})\b(?![.,]\d)", _F), _bare_year),
]

_NUMBER = re.compile(
    r"(?<![\w.,])(?<![A-Za-z]-)"
    r"(?P<cur>US\$|\$|€|£)?\s?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s?(?P<scale>thousand|million|billion|trillion|mm|bn)\b|(?-i:(?P<abbr>[KMB]))\b)?",
    re.IGNORECASE,
)


def parse(text: str, ref_year: int | None = None) -> list[Mention]:
    """Every date, period, vague period and number in text, in reading order."""
    s = normalize(text)
    taken: list[tuple[int, int]] = []
    out: list[Mention] = []

    def free(a: int, b: int) -> bool:
        return all(b <= x or a >= y for x, y in taken)

    for pattern, handler in _RULES:
        for m in pattern.finditer(s):
            if not free(m.start(), m.end()):
                continue
            taken.append((m.start(), m.end()))
            for kind, value in handler(m, ref_year):  # type: ignore[operator]
                if kind == "number":
                    out.append(Mention("number", m.group(0), m.start(), m.end(), number=Decimal(value)))
                else:
                    out.append(Mention(kind, m.group(0), m.start(), m.end(), value=value))

    for m in _NUMBER.finditer(s):
        if not free(m.start("num"), m.end("num")):
            continue
        raw = m["num"].replace(",", "")
        scale_word = (m["scale"] or m["abbr"] or "").lower()
        decimals = len(raw.split(".")[1]) if "." in raw else 0
        out.append(
            Mention(
                "number",
                m.group(0).strip(),
                m.start(),
                m.end(),
                number=Decimal(raw),
                scale=_SCALES.get(scale_word, Decimal(1)),
                decimals=decimals,
            )
        )
    out.sort(key=lambda x: (x.start, x.kind))
    return out


# --- does the quote state the fact's value? --------------------------------------------------


@dataclass(frozen=True)
class ValueTie:
    ok: bool
    matched: Mention | None  # the mention that states the value
    candidates: list[Mention]  # mentions of the fact's type the quote does state
    vague: list[Mention]  # periods the quote gives with no exact form


def to_decimal(v: int | float | str | Decimal) -> Decimal:
    if isinstance(v, Decimal):
        return v
    if isinstance(v, float):
        return Decimal(repr(v))
    return Decimal(str(v))


def number_matches(value: int | float, m: Mention) -> bool:
    """|value| equals the quoted figure times its scale (relative tolerance 1e-9)."""
    if m.amount is None:
        return False
    try:
        mine, theirs = abs(to_decimal(value)), abs(m.amount)
    except InvalidOperation:
        return False
    return mine == theirs or abs(mine - theirs) <= REL_TOL * max(mine, theirs)


def base_units(m: Mention) -> str:
    """A number mention's value in base units, as the analyst should write it: 7800000000."""
    a = m.amount
    if a is None:
        return ""
    a = a.normalize()
    return f"{a:f}" if a != a.to_integral_value() else f"{int(a)}"


def value_in_quote(value: int | float | str, value_type: str, quote: str, ref_year: int | None = None) -> ValueTie:
    """Whether quote states value (as value_type). Text compares as a normalized substring."""
    if value_type == "text":
        ok = normalize_for_match(str(value)) in normalize_for_match(quote)
        return ValueTie(ok, None, [], [])
    mentions = parse(quote, ref_year)
    vague = [m for m in mentions if m.kind == "vague"]
    if value_type == "number":
        cands = [m for m in mentions if m.kind == "number"]
        hit = next((m for m in cands if number_matches(value, m)), None)  # type: ignore[arg-type]
        return ValueTie(hit is not None, hit, cands, vague)
    if value_type == "date":
        want = canonical_date(str(value))
        cands = [m for m in mentions if m.kind == "date"]
    else:  # period
        want = canonical_period(str(value))
        cands = [m for m in mentions if m.kind == "period"]
    hit = next((m for m in cands if want is not None and m.value == want), None)
    return ValueTie(hit is not None, hit, cands, vague)
