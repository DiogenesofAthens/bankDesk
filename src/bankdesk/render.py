"""Render a brief to Markdown by filling each {F#} slot from its checked fact.

The published text is generated from the structured values the checker verified, so the two
can't drift apart. Each slot becomes the formatted value plus a footnote naming its source.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from bankdesk.brief import SLOT, Brief, Fact
from bankdesk.config import Sector, load_sector

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_HALF = {"1": "first half", "2": "second half"}
_STATUS = {
    "ACTIVE_NOT_RECRUITING": "Active, not recruiting",
    "NOT_YET_RECRUITING": "Not yet recruiting",
    "ENROLLING_BY_INVITATION": "Enrolling by invitation",
    "APPROVED_FOR_MARKETING": "Approved for marketing",
    "NO_LONGER_AVAILABLE": "No longer available",
    "TEMPORARILY_NOT_AVAILABLE": "Temporarily not available",
}


def _money(v: float) -> str:
    sign = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1e9:
        return f"{sign}${a / 1e9:,.2f} billion"
    if a >= 1e6:
        return f"{sign}${a / 1e6:,.1f} million"
    return f"{sign}${a:,.0f}"


def _number(v: float | int, unit: str | None) -> str:
    if unit == "USD":
        return _money(v)
    if isinstance(v, float) and not v.is_integer():
        s = f"{v:,.2f}".rstrip("0").rstrip(".")
    else:
        s = f"{int(v):,}"
    return f"{s} {unit}" if unit else s


def _date(v: str) -> str:
    parts = v.split("-")
    if len(parts) == 3:
        d = date.fromisoformat(v)
        return f"{_MONTHS[d.month - 1]} {d.day}, {d.year}"
    if len(parts) == 2 and parts[1].isdigit():
        return f"{_MONTHS[int(parts[1]) - 1]} {parts[0]}"
    return v


def _period(v: str) -> str:
    year, _, rest = v.partition("-")
    if not rest:
        return year
    if rest.startswith("H") and rest[1:] in _HALF:
        return f"{_HALF[rest[1:]]} of {year}"
    if rest.startswith("Q"):
        return f"{rest} {year}"
    if rest == "YE":
        return f"year-end {year}"
    if rest == "MID":
        return f"mid-{year}"
    if rest.isdigit():
        return _date(v)
    return v


def _phase(v: str) -> str:
    out = []
    for p in v.split("/"):
        p = p.strip().upper()
        if p == "NA":
            out.append("N/A")
        elif p == "EARLY_PHASE1":
            out.append("Early Phase 1")
        else:
            out.append(p.replace("PHASE", ""))
    if all(x.isdigit() for x in out):
        return "Phase " + "/".join(out)
    return "/".join(out)


def _enum(v: str) -> str:
    if v in _STATUS:
        return _STATUS[v]
    return v.replace("_", " ").capitalize()


def format_value(f: Fact) -> str:
    if f.value_type == "number":
        return _number(f.value, f.unit)  # type: ignore[arg-type]
    v = str(f.value)
    if f.value_type == "date":
        return _date(v)
    if f.value_type == "period":
        return _period(v)
    src = f.source
    if src.type == "ctgov":
        if src.field == "phase":
            return _phase(v)
        if src.field in ("overall_status", "enrollment_type", "primary_completion_date_type", "completion_date_type"):
            return _enum(v).lower() if src.field.endswith("_type") else _enum(v)
    if src.type == "openfda" and src.field == "submission_status" and v == "AP":
        return "approved"
    return v


def source_line(f: Fact) -> str:
    s = f.source
    if s.type == "xbrl":
        acc = s.accession.replace("-", "")
        period = f"{s.period_start} to {s.period_end}" if s.period_start else f"at {s.period_end}"
        url = f"https://www.sec.gov/Archives/edgar/data/{s.cik}/{acc}/"
        return f"SEC XBRL {s.taxonomy}:{s.concept} ({s.unit}), {period}, {s.form or 'filing'} [{s.accession}]({url})"
    if s.type == "ctgov":
        return f"ClinicalTrials.gov [{s.nct_id}](https://clinicaltrials.gov/study/{s.nct_id}), field `{s.field}`"
    if s.type == "document":
        quote = s.quote if len(s.quote) <= 300 else s.quote[:297] + "..."
        return f'{s.form} filed {s.filed} [{s.accession}]({s.url}): "{quote}"'
    if s.type == "openfda":
        digits = "".join(c for c in s.application_number if c.isdigit())
        url = f"https://www.accessdata.fda.gov/scripts/cder/daf/index.cfm?event=overview.process&ApplNo={digits}"
        sub = f", submission {s.submission_number}" if s.submission_number else ""
        return f"openFDA Drugs@FDA [{s.application_number}]({url}){sub}, field `{s.field}`"
    if s.type == "derived":
        return f"Computed: `{s.expr}` (rounded to {s.decimals} decimals)"
    return "unknown source"


def _fill(text: str, facts: dict[str, Fact]) -> str:
    def sub(m):
        f = facts.get(m.group(1))
        return f"{format_value(f)}[^{f.id}]" if f else f"[missing {m.group(1)}]"

    return SLOT.sub(sub, text)


def render_markdown(brief: Brief, sector: Sector, checked_at: str | None = None) -> str:
    facts = brief.fact_map()
    out = [f"# {brief.company} ({brief.ticker})", ""]
    meta = f"{sector.meta.name} brief, as of {_date(brief.as_of.isoformat())}. Facts from public sources only; no investment recommendations and no medical advice."
    if checked_at:
        meta += f" Every number and date was checked against its source on {checked_at}."
    out += [f"*{meta}*", ""]
    order = {s.key: i for i, s in enumerate(sector.template.sections)}
    for sec in sorted(brief.sections, key=lambda s: order.get(s.key, 99)):
        ts = sector.template.section(sec.key)
        out += [f"## {ts.title if ts else sec.key}", ""]
        for para in sec.paragraphs:
            out += [_fill(para, facts), ""]
        if sec.table:
            out.append("| " + " | ".join(sec.table.columns) + " |")
            out.append("|" + "---|" * len(sec.table.columns))
            for row in sec.table.rows:
                out.append("| " + " | ".join(_fill(c, facts).replace("|", "\\|") for c in row) + " |")
            out.append("")
    used = brief.slots_used()
    out += ["## Sources", ""]
    for f in brief.facts:
        if f.id in used:
            out.append(f"[^{f.id}]: {f.label}. {source_line(f)}")
    return "\n".join(out) + "\n"


def main(args) -> int:
    brief = Brief.model_validate(json.loads(Path(args.brief).read_text()))
    md = render_markdown(brief, load_sector(brief.sector))
    if args.out:
        Path(args.out).write_text(md)
    print(md)
    return 0
