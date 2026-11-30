"""bankdesk verify-coverage: check every covered company against SEC EDGAR.

For each company in the sector's coverage list: resolve the CIK from SEC's ticker map (and flag
a mismatch with the cik in the file), then report the SEC name, fiscal year end, SIC, the
latest 10-Q and 10-K, days since the last periodic report, and whether XBRL company facts exist
(the latest cash value and its date). Flags a company that isn't filing (no periodic report in
~200 days) or whose ticker isn't in the map (often an acquired company).

Public SEC data only. Exit code 0 when every company is clean, 1 when any is flagged, 2 when
SEC can't be reached (no SEC contact configured, or SEC refused access).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from bankdesk.config import load_sector
from bankdesk.settings import MissingSetting
from bankdesk.sources.edgar import EdgarClient
from bankdesk.sources.http import NotFound, PublicHTTP, SECAccessBlocked, SourceError

NOT_FILING_DAYS = 200  # a 10-Q filer files every ~90 days; 10-K filers at most ~105 days apart
NOT_FILING_DAYS_ANNUAL_ONLY = 400  # 20-F / 40-F filers report once a year
QUARTERLY = ("10-Q", "10-QT")
ANNUAL = ("10-K", "10-KT", "20-F", "40-F")
FOREIGN_ANNUAL = ("20-F", "40-F")
DEREGISTRATION = ("15-12B", "15-12G", "15-15D", "25-NSE", "25")  # Form 15 ends reporting; 25 delists
DEFAULT_CASH_CONCEPTS = [
    "us-gaap:CashAndCashEquivalentsAtCarryingValue",
    "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
]
IFRS_CASH = "ifrs-full:CashAndCashEquivalents"


def _today() -> date:
    return date.today()


@dataclass
class Row:
    ticker: str
    file_name: str
    file_cik: int | None
    group: str = "companies"
    cik: int | None = None
    sec_name: str | None = None
    fye: str | None = None
    sic: str | None = None
    latest_10q: dict | None = None
    latest_10k: dict | None = None
    days_since_periodic: int | None = None
    xbrl: str | None = None
    flags: list[str] = field(default_factory=list)


def _fye(mmdd: str | None) -> str | None:
    if not mmdd or len(mmdd) != 4 or not mmdd.isdigit():
        return mmdd or None
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    m = int(mmdd[:2])
    return f"{months[m - 1]} {int(mmdd[2:])}" if 1 <= m <= 12 else mmdd


def _filing_summary(f) -> dict:
    return {
        "form": f.form,
        "filed": f.filed,
        "period": f.report_date,
        "accession": f.accession,
    }


def cash_concepts(sector) -> list[str]:
    """The sector's cash concepts (rules.yaml metric cash_and_equivalents), else a default."""
    rule = sector.rules.metrics.get("cash_and_equivalents")
    concepts = list(rule.concepts) if rule and rule.concepts else list(DEFAULT_CASH_CONCEPTS)
    if IFRS_CASH not in concepts:
        concepts.append(IFRS_CASH)
    return concepts


def latest_cash(cf: dict, concepts: list[str]) -> tuple[str, dict] | None:
    """The most recent instant value across the cash concepts: (concept, entry)."""
    best: tuple[str, dict] | None = None
    facts = cf.get("facts") or {}
    for c in concepts:
        tax, _, name = c.partition(":")
        node = (facts.get(tax) or {}).get(name)
        if not node:
            continue
        for unit, entries in (node.get("units") or {}).items():
            for e in entries:
                if e.get("start") or not e.get("end"):
                    continue
                key = (e["end"], e.get("filed", ""))
                if best is None or key > (best[1]["end"], best[1].get("filed", "")):
                    best = (c, {**e, "unit": unit})
    return best


def check_company(edgar, row: Row, cash: list[str], today: date) -> Row:
    cik = edgar.cik_for_ticker(row.ticker)
    if cik is None:
        row.flags.append("ticker not found in SEC ticker map (acquired, delisted or renamed?)")
        cik = row.file_cik
    elif row.file_cik is not None and row.file_cik != cik:
        row.flags.append(f"CIK mismatch: file has {row.file_cik}, SEC ticker map has {cik}")
    row.cik = cik
    if cik is None:
        return row

    try:
        sub = edgar.submissions(cik)
    except NotFound:
        row.flags.append(f"no SEC submissions for CIK {cik}")
        return row
    row.sec_name = sub.get("name")
    row.fye = sub.get("fiscalYearEnd")
    sic, sic_desc = sub.get("sic"), sub.get("sicDescription")
    row.sic = f"{sic} {sic_desc}".strip() if sic else None

    periodic = edgar.filings(cik, forms=set(QUARTERLY + ANNUAL), since=date(today.year - 3, 1, 1))
    q = next((f for f in periodic if f.form in QUARTERLY), None)
    k = next((f for f in periodic if f.form in ANNUAL), None)
    row.latest_10q = _filing_summary(q) if q else None
    row.latest_10k = _filing_summary(k) if k else None
    last = max((f.filed for f in (q, k) if f), default=None)
    row.days_since_periodic = (today - last).days if last else None
    foreign = bool(k and k.form in FOREIGN_ANNUAL and not q)
    limit = NOT_FILING_DAYS_ANNUAL_ONLY if foreign else NOT_FILING_DAYS
    if last is None:
        row.flags.append("not filing: no 10-Q/10-K (or 20-F) in the last three years")
    elif row.days_since_periodic > limit:
        row.flags.append(f"not filing: last periodic report {row.days_since_periodic} days ago")
    if foreign:
        row.flags.append(f"foreign private issuer ({k.form}): annual reports only, no 10-Q")
    dereg = edgar.filings(cik, forms=set(DEREGISTRATION), since=date(today.year - 2, today.month, 1))
    if dereg:
        row.flags.append(f"deregistration: {dereg[0].form} filed {dereg[0].filed.isoformat()}")

    try:
        cf = edgar.company_facts(cik)
    except NotFound:
        row.xbrl = "none"
        row.flags.append("no XBRL company facts")
        return row
    hit = latest_cash(cf, cash)
    if hit is None:
        row.xbrl = "yes; no cash concept reported"
    else:
        concept, e = hit
        val = e.get("val")
        amount = f"{val / 1e6:,.1f}M {e['unit']}" if isinstance(val, (int, float)) else str(val)
        row.xbrl = f"{amount} at {e['end']} ({concept.split(':', 1)[1]}, {e.get('form')} filed {e.get('filed')})"
    return row


def _cell(v: Any) -> str:
    if v is None or v == "":
        return "-"
    return str(v).replace("|", "\\|").replace("\n", " ")


def _filing_cell(d: dict | None) -> str:
    if not d:
        return "-"
    period = d["period"].isoformat() if d.get("period") else "?"
    return f"{d['form']} filed {d['filed'].isoformat()} (period {period})"


def render(rows: list[Row], sector: str, coverage_path: Path, today: date, stopped: str | None) -> str:
    lines = [
        f"# Coverage check: {sector}",
        "",
        f"Checked {today.isoformat()} against SEC EDGAR (ticker map, submissions, XBRL company facts).",
        f"Coverage file: `{coverage_path.name}`. Companies: {sum(r.group == 'companies' for r in rows)}"
        + (f", alternates: {sum(r.group == 'alternates' for r in rows)}" if any(r.group == "alternates" for r in rows) else "")
        + f". Flagged: {sum(bool(r.flags) for r in rows)}.",
        "",
    ]
    if stopped:
        lines += [f"**Stopped early: {stopped}**", ""]
    for group in ("companies", "alternates"):
        grp = [r for r in rows if r.group == group]
        if not grp:
            continue
        lines += [
            f"## {group.capitalize()}",
            "",
            "| Ticker | CIK | SEC name | FYE | SIC | Latest 10-Q | Latest 10-K | Days since periodic | XBRL cash | Flags |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for r in grp:
            lines.append(
                "| "
                + " | ".join(
                    _cell(x)
                    for x in (
                        r.ticker,
                        r.cik,
                        r.sec_name,
                        _fye(r.fye),
                        r.sic,
                        _filing_cell(r.latest_10q),
                        _filing_cell(r.latest_10k),
                        r.days_since_periodic,
                        r.xbrl,
                        "; ".join(r.flags) or "ok",
                    )
                )
                + " |"
            )
        lines.append("")
    flagged = [r for r in rows if r.flags]
    if flagged:
        lines += ["## Flags", ""]
        for r in flagged:
            lines.append(f"- **{r.ticker}** ({r.file_name}): " + "; ".join(r.flags))
        lines.append("")
    return "\n".join(lines)


def main(args) -> int:
    coverage_path = Path(args.coverage) if getattr(args, "coverage", None) else None
    sector = load_sector(args.sector, coverage_path=coverage_path)
    coverage_path = coverage_path or sector.path / "coverage.yaml"
    today = _today()

    rows: list[Row] = [
        Row(ticker=c.ticker, file_name=c.name, file_cik=c.cik) for c in sector.coverage.companies
    ]
    for alt in sector.coverage.alternates:
        if alt.get("ticker"):
            cik = alt.get("cik")
            rows.append(
                Row(
                    ticker=str(alt["ticker"]),
                    file_name=str(alt.get("name", "")),
                    file_cik=int(cik) if cik not in (None, "") else None,
                    group="alternates",
                )
            )

    stopped: str | None = None
    exit_code = 0
    cash = cash_concepts(sector)
    with PublicHTTP() as http:
        edgar = EdgarClient(http)
        for row in rows:
            try:
                check_company(edgar, row, cash, today)
            except MissingSetting as e:
                stopped = str(e)
                exit_code = 2
                break
            except SECAccessBlocked as e:
                stopped = f"SEC refused access (403). All SEC requests stopped; report it. {e}"
                exit_code = 2
                break
            except SourceError as e:
                row.flags.append(f"error: {e}")

    report = render(rows, sector.key, coverage_path, today, stopped)
    sys.stdout.write(report)
    if getattr(args, "out", None):
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(report)
        print(f"\nwrote {args.out}", file=sys.stderr)
    if exit_code:
        return exit_code
    return 1 if any(r.flags for r in rows) else 0
