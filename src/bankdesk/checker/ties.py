"""Tie one fact to its source, by kind. Each function returns a FactResult.

The sources are read through the Protocols in bankdesk.sources (wrapped by the checker so
each distinct source is fetched once per check). Source exceptions that a function doesn't
handle itself are turned into not_found or error by the caller, never a crash.
"""

from __future__ import annotations

import difflib
import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import urlparse

from bankdesk.brief import Brief, Fact
from bankdesk.config import Rules
from bankdesk.sources.http import NotFound
from bankdesk.text import normalize_for_match

from .report import FactResult, Issue
from .values import ValueTie, base_units, parse, value_in_quote


@dataclass
class Ctx:
    brief: Brief
    rules: Rules
    edgar: Any
    ctgov: Any
    openfda: Any
    max_age: timedelta
    results: dict[str, FactResult] = field(default_factory=dict)
    ytd_partners: dict[str, str] = field(default_factory=dict)  # fact id -> later same-year operand
    issues: list[Issue] = field(default_factory=list)


def _result(fact: Fact, status: str, detail: str, **evidence: Any) -> FactResult:
    ev = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in evidence.items() if v is not None}
    return FactResult(
        fact_id=fact.id, kind=fact.kind, status=status, detail=detail, label=fact.label, metric=fact.metric, evidence=ev
    )


def fmt_num(v: Any) -> str:
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return f"{v:,}"
    if isinstance(v, float):
        return f"{int(v):,}" if v.is_integer() and abs(v) < 1e18 else f"{v:,.10g}"
    return str(v)


def values_equal(a: Any, b: Any) -> bool:
    """Exact for ints, within 1e-9 relative for floats."""
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
        return a == b
    if isinstance(a, int) and isinstance(b, int):
        return a == b
    try:
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=0.0)
    except (TypeError, ValueError):
        return False


# --- xbrl ----------------------------------------------------------------------------------


def duration_class(start: str, end: str) -> str:
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days
    if days <= 120:
        return "quarter"
    if days >= 330:
        return "annual"
    return "ytd"


def _period_words(e: dict) -> str:
    if e.get("start"):
        return f"{e['start']} to {e['end']}"
    return f"at {e['end']}"


def _entry_words(e: dict, unit: str) -> str:
    return (
        f"{fmt_num(e.get('val'))} {unit} for {_period_words(e)} in {e.get('form', '?')} "
        f"{e.get('accn', '?')} (filed {e.get('filed', '?')})"
    )


def later_period(entries: list[dict], start: str | None, end: str) -> dict | None:
    """The latest entry after (start, end) in the same comparison class, or None.

    Instants compare with instants. A duration compares with durations of the same length
    class (quarter, year-to-date, annual) and with durations that share its start date (the
    same fiscal year reported further, e.g. Q1 then six months then nine months).
    """
    if start is None:
        later = [e for e in entries if not e.get("start") and e.get("end", "") > end]
    else:
        cls = duration_class(start, end)
        later = [
            e
            for e in entries
            if e.get("start") and e.get("end", "") > end and (e["start"] == start or duration_class(e["start"], e["end"]) == cls)
        ]
    if not later:
        return None
    last_end = max(e["end"] for e in later)
    return max((e for e in later if e["end"] == last_end), key=lambda e: e.get("filed", ""))


def check_xbrl(ctx: Ctx, fact: Fact) -> FactResult:
    src = fact.source
    cik = src.cik
    concept = f"{src.taxonomy}:{src.concept}"
    acc = src.accession
    pe = src.period_end.isoformat()
    ps = src.period_start.isoformat() if src.period_start else None
    ev = {
        "url": f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json",
        "filing_index": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/",
        "concept": concept,
        "unit": src.unit,
        "period_start": ps,
        "period_end": pe,
        "accession": acc,
    }
    try:
        cf = ctx.edgar.company_facts(cik, max_age=ctx.max_age)
    except NotFound:
        return _result(fact, "not_found", f"SEC has no XBRL company facts for CIK {cik}. Check the CIK.", **ev)

    tax = (cf.get("facts") or {}).get(src.taxonomy) or {}
    node = tax.get(src.concept)
    if node is None:
        similar = difflib.get_close_matches(src.concept, list(tax), n=5, cutoff=0.6)
        hint = f" Similar concepts it reports: {', '.join(f'{src.taxonomy}:{c}' for c in similar)}." if similar else ""
        return _result(fact, "not_found", f"CIK {cik}'s XBRL company facts have no {concept}.{hint}", **ev)
    units = node.get("units") or {}
    entries = units.get(src.unit)
    if entries is None:
        return _result(
            fact, "not_found", f"{concept} has no values in unit {src.unit!r}; units reported: {', '.join(units) or 'none'}.", **ev
        )

    same_period = [e for e in entries if e.get("end") == pe and (e.get("start") or None) == ps]
    period = f"{ps} to {pe}" if ps else f"at {pe}"
    if not same_period:
        in_filing = sorted({_period_words(e) for e in entries if e.get("accn") == acc}, reverse=True)
        other_shape = [e for e in entries if e.get("end") == pe and (e.get("start") or None) != ps]
        parts = [f"{concept} ({src.unit}) has no value for {period}."]
        if other_shape:
            parts.append(
                "Values ending " + pe + " exist for: " + "; ".join(sorted({_period_words(e) for e in other_shape})) + "."
                " Instants (balance sheet) have no period_start; durations (cash flow, income) need the exact start."
            )
        if in_filing:
            parts.append(f"Accession {acc} reports it for: {'; '.join(in_filing[:8])}.")
        else:
            recent = sorted(entries, key=lambda e: e.get("end", ""), reverse=True)[:5]
            parts.append("Latest values reported: " + "; ".join(_entry_words(e, src.unit) for e in recent) + ".")
        return _result(fact, "not_found", " ".join(parts), **ev)

    in_accn = [e for e in same_period if e.get("accn") == acc]
    if not in_accn:
        by = sorted(same_period, key=lambda e: e.get("filed", ""))
        listing = "; ".join(f"{e.get('accn')} ({e.get('form')} filed {e.get('filed')}, value {fmt_num(e.get('val'))})" for e in by)
        return _result(
            fact,
            "not_found",
            f"accession {acc} doesn't report {concept} for {period}. Accessions that do: {listing}. "
            "Cite one of these, normally the first filing for that period.",
            **ev,
        )

    match = next((e for e in in_accn if values_equal(fact.value, e.get("val"))), None)
    if match is None:
        e = in_accn[0]
        return _result(
            fact,
            "mismatch",
            f"{fact.id} says {fmt_num(fact.value)} but {e.get('form')} {acc} reports {concept} = "
            f"{fmt_num(e.get('val'))} {src.unit} for {period}. Use the source value, in base units "
            "(dollars, not thousands or millions).",
            source_value=e.get("val"),
            **ev,
        )
    ev.update(form=match.get("form"), filed=match.get("filed"), source_value=match.get("val"))
    if src.form and match.get("form") and src.form.strip().upper() != str(match["form"]).strip().upper():
        return _result(
            fact, "mismatch", f"accession {acc} is a {match['form']}, not a {src.form}. Correct the form.", **ev
        )

    if fact.metric and fact.metric in ctx.rules.facts.xbrl.require_latest_period:
        later = later_period(entries, ps, pe)
        if later is not None:
            partner = ctx.ytd_partners.get(fact.id)
            if partner:
                return _result(
                    fact,
                    "tied",
                    f"{concept} = {fmt_num(match.get('val'))} {src.unit} for {period} in {match.get('form')} {acc}. "
                    f"A later period exists, but this is the earlier operand of a same-fiscal-year "
                    f"difference with {partner}, so it is accepted.",
                    ytd_partner=partner,
                    **ev,
                )
            ev["latest"] = {
                "period_start": later.get("start"),
                "period_end": later.get("end"),
                "value": later.get("val"),
                "accession": later.get("accn"),
                "form": later.get("form"),
                "filed": later.get("filed"),
            }
            return _result(
                fact,
                "stale",
                f"{fact.id} is the value for {period}, but metric '{fact.metric}' must use the latest "
                f"reported period and a later one exists: {_entry_words(later, src.unit)}. Cite that "
                "(period_start/period_end, accession and value).",
                **ev,
            )

    return _result(
        fact,
        "tied",
        f"{concept} = {fmt_num(match.get('val'))} {src.unit} for {period} in {match.get('form')} {acc} (filed {match.get('filed')}).",
        **ev,
    )


# --- ClinicalTrials.gov and openFDA fields ----------------------------------------------------

_ENUM_FIELDS = {
    "overall_status", "enrollment_type", "start_date_type", "primary_completion_date_type", "completion_date_type",
    "submission_type", "submission_status", "application_type",
}
_LIST_FIELDS = {"condition", "intervention", "brand_name", "generic_name"}
_DATE_FIELDS = {
    "start_date", "primary_completion_date", "completion_date", "last_update_post_date",
    "submission_status_date", "approval_date",
}


def phase_set(v: Any) -> frozenset[str]:
    """'PHASE2/PHASE3', 'Phase 2/3', ['PHASE2', 'PHASE3'] -> {PHASE2, PHASE3}."""
    if isinstance(v, (list, tuple, set, frozenset)):
        v = "/".join(map(str, v))
    s = str(v).upper().replace("_", " ")
    out: set[str] = set()
    if re.search(r"EARLY\s*PHASE\s*(?:1|I)\b", s):
        out.add("EARLY_PHASE1")
        s = re.sub(r"EARLY\s*PHASE\s*(?:1|I)\b", " ", s)
    for m in re.finditer(r"PHASE\s*([1-4])((?:\s*/\s*[1-4](?!\d))*)", s):
        out.add(f"PHASE{m[1]}")
        out.update(f"PHASE{d}" for d in re.findall(r"[1-4]", m[2]))
    if re.fullmatch(r"\s*(?:NA|N/A|NOT APPLICABLE)\s*", s):
        out.add("NA")
    return frozenset(out)


def _enum(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", normalize_for_match(str(s))).strip("_")


def compare_field(field_name: str, fact_value: Any, source_value: Any) -> bool:
    if field_name == "phase":
        mine = phase_set(fact_value)
        return bool(mine) and mine == phase_set(source_value)
    if field_name in _LIST_FIELDS:
        items = source_value if isinstance(source_value, (list, tuple)) else [source_value]
        return normalize_for_match(str(fact_value)) in {normalize_for_match(str(x)) for x in items}
    if field_name == "enrollment":
        try:
            return float(fact_value).is_integer() and int(float(fact_value)) == int(source_value)
        except (TypeError, ValueError):
            return False
    if field_name in _DATE_FIELDS:
        return str(fact_value).strip() == str(source_value).strip()
    if field_name in _ENUM_FIELDS:
        return _enum(fact_value) == _enum(source_value)
    return normalize_for_match(str(fact_value)) == normalize_for_match(str(source_value))


def _show_source(v: Any) -> str:
    if isinstance(v, (list, tuple)):
        shown = ", ".join(repr(x) for x in v[:12])
        return f"[{shown}{', ...' if len(v) > 12 else ''}]"
    return repr(v)


def _field_mismatch(fact: Fact, where: str, field_name: str, got: Any) -> str:
    if field_name in _LIST_FIELDS:
        return f"{fact.value!r} isn't one of {where}'s {field_name} entries: {_show_source(got)}. Use one entry exactly."
    if field_name == "phase":
        return (
            f"{fact.id} says {fact.value!r} but {where}'s phase is {got!r}. Use the record's phase "
            f"({got!r}); phases compare as sets, so 'PHASE2/PHASE3' and 'Phase 2/3' are the same."
        )
    if field_name in _DATE_FIELDS:
        return f"{fact.id} says {fact.value!r} but {where}'s {field_name} is {got!r}. Dates must match the record exactly, at its precision."
    return f"{fact.id} says {fact.value!r} but {where}'s {field_name} is {got!r}."


def check_ctgov(ctx: Ctx, fact: Fact) -> FactResult:
    src = fact.source
    url = f"https://clinicaltrials.gov/study/{src.nct_id}"
    try:
        rec = ctx.ctgov.study(src.nct_id, max_age=ctx.max_age)
    except NotFound:
        return _result(fact, "not_found", f"ClinicalTrials.gov has no study {src.nct_id}. Check the NCT ID.", url=url, nct_id=src.nct_id)
    ev: dict[str, Any] = {"url": url, "nct_id": src.nct_id, "field": src.field}
    where = src.nct_id
    note = ""
    got_id = getattr(rec, "nct_id", src.nct_id)
    if got_id and got_id != src.nct_id:
        # The registry merged the cited ID into another record; compare against what came back.
        where = got_id
        ev["record_nct_id"] = got_id
        note = f" ClinicalTrials.gov now serves {src.nct_id} as {got_id}; cite {got_id}."
    try:
        got = rec.field_value(src.field)
    except ValueError as e:
        return _result(fact, "rule_violation", f"ClinicalTrials.gov field {src.field!r} can't be read: {e}{note}", **ev)
    ev["source_value"] = got
    try:
        updated = rec.field_value("last_update_post_date")
    except Exception:  # noqa: BLE001 - context only
        updated = None
    if updated:
        ev["last_update_post_date"] = str(updated)
    if got is None or got == "" or got == []:
        return _result(
            fact, "not_found", f"{where}'s ClinicalTrials.gov record has no {src.field}; cite a field the record gives.{note}", **ev
        )
    if compare_field(src.field, fact.value, got):
        said = (
            f"{fact.value!r} is one of {where}'s {src.field} entries."
            if src.field in _LIST_FIELDS
            else f"{where} {src.field} is {got!r} on ClinicalTrials.gov."
        )
        return _result(fact, "tied", said + note, **ev)
    detail = _field_mismatch(fact, where, src.field, got) + (f" (record last updated {updated})" if updated else "")
    return _result(fact, "mismatch", detail + note, **ev)


def check_openfda(ctx: Ctx, fact: Fact) -> FactResult:
    src = fact.source
    url = f'https://api.fda.gov/drug/drugsfda.json?search=application_number:"{src.application_number}"'
    try:
        app = ctx.openfda.application(src.application_number, max_age=ctx.max_age)
    except NotFound:
        return _result(fact, "not_found", f"openFDA Drugs@FDA has no application {src.application_number}. Check the number (e.g. NDA215939).", url=url)
    ev: dict[str, Any] = {"url": url, "application_number": src.application_number, "field": src.field, "submission_number": src.submission_number}
    where = src.application_number + (f" submission {src.submission_number}" if src.submission_number else "")
    try:
        got = app.field_value(src.field, src.submission_number)
    except ValueError as e:
        return _result(fact, "rule_violation", f"openFDA field {src.field!r} of {where} can't be read: {e}", **ev)
    ev["source_value"] = got
    if got is None or got == "" or got == []:
        return _result(fact, "not_found", f"{where} has no {src.field} in openFDA Drugs@FDA.", **ev)
    if compare_field(src.field, fact.value, got):
        return _result(fact, "tied", f"{where} {src.field} is {got!r} in openFDA Drugs@FDA.", **ev)
    return _result(fact, "mismatch", _field_mismatch(fact, where, src.field, got), **ev)


# --- documents ---------------------------------------------------------------------------------

_WORD = re.compile(r"\w+(?:['.,-]\w+)*")


def closest_passage(quote: str, doc: str, min_ratio: float = 0.5) -> tuple[str, float] | None:
    """The document passage most like the quote, by word overlap around distinctive words."""
    qn, dn = normalize_for_match(quote), normalize_for_match(doc)
    qwords = [m.group(0) for m in _WORD.finditer(qn)]
    if len(qwords) < 3:
        return None
    anchors = sorted({(w, i) for i, w in enumerate(qwords) if len(w) >= 5}, key=lambda x: -len(x[0]))[:5]
    if not anchors:
        anchors = [(qwords[0], 0)]
    anchor_words = {w for w, _ in anchors}
    dtoks = list(_WORD.finditer(dn))
    dwords = [m.group(0) for m in dtoks]
    starts: set[int] = set()
    per_anchor: dict[str, int] = {}
    for j, w in enumerate(dwords):
        if w in anchor_words and per_anchor.get(w, 0) < 12:
            per_anchor[w] = per_anchor.get(w, 0) + 1
            for aw, ai in anchors:
                if aw == w:
                    starts.add(max(0, j - ai))
    best: tuple[float, int] | None = None
    n = len(qwords)
    for s in starts:
        r = SequenceMatcher(None, qwords, dwords[s : s + n], autojunk=False).ratio()
        if best is None or r > best[0]:
            best = (r, s)
    if best is None or best[0] < min_ratio:
        return None
    s = best[1]
    e = min(len(dtoks), s + n) - 1
    passage = dn[dtoks[s].start() : dtoks[e].end()]
    return passage, best[0]


def _path_has(url: str, cik: int, accession: str) -> tuple[bool, bool]:
    segs = [p for p in urlparse(url).path.split("/") if p]
    has_cik = any(p.isdigit() and int(p) == cik for p in segs)
    has_acc = accession.replace("-", "") in segs
    return has_cik, has_acc


def _mention_passage(text: str, subject: str, terms: list[str], window: int = 600) -> tuple[str, str] | None:
    """(term, passage) where subject and a mention term appear within `window` characters."""
    nt = normalize_for_match(text)
    subj = normalize_for_match(subject)
    if not subj:
        return None
    term_res = [(t, re.compile(r"(?<!\w)" + re.escape(normalize_for_match(t)) + r"(?!\w)")) for t in terms]
    for m in re.finditer(r"(?<!\w)" + re.escape(subj) + r"(?!\w)", nt):
        lo, hi = max(0, m.start() - window), min(len(nt), m.end() + window)
        best = None
        for term, rx in term_res:
            for tm in rx.finditer(nt, lo, hi):
                dist = abs(tm.start() - m.start())
                if best is None or dist < best[0]:
                    best = (dist, term, tm)
        if best:
            _, term, tm = best
            a = max(0, min(m.start(), tm.start()) - 120)
            b = min(len(nt), max(m.end(), tm.end()) + 240)
            return term, ("…" if a else "") + nt[a:b] + ("…" if b < len(nt) else "")
    return None


def _value_words(tie: ValueTie, value_type: str) -> str:
    if tie.candidates and value_type == "number":
        shown = "; ".join(f'"{m.text}" = {base_units(m)}' for m in tie.candidates[:8])
        return f"the numbers it states, in base units, are: {shown}"
    if tie.candidates:
        shown = "; ".join(m.show() for m in tie.candidates[:8])
        return f"the {value_type}s it states are: {shown}"
    return f"it states no {value_type}"


def check_document(ctx: Ctx, fact: Fact) -> FactResult:
    src = fact.source
    rules = ctx.rules
    acc = src.accession
    ev: dict[str, Any] = {"url": src.url, "accession": acc, "cik": src.cik, "form": src.form, "filed": src.filed}

    host = urlparse(src.url).hostname or ""
    allowed = rules.facts.document.allowed_hosts
    if host not in allowed:
        return _result(fact, "rule_violation", f"document URL host {host!r} isn't allowed; cite the document on {', '.join(allowed)} (press releases: the 8-K's EX-99.1).", **ev)
    has_cik, has_acc = _path_has(src.url, src.cik, acc)
    if not (has_cik and has_acc):
        missing = " and ".join(x for x, ok in (("the CIK " + str(src.cik), has_cik), ("the accession " + acc.replace("-", ""), has_acc)) if not ok)
        return _result(
            fact,
            "rule_violation",
            f"the URL path doesn't contain {missing}. Cite the document inside the filing's folder: "
            f"https://www.sec.gov/Archives/edgar/data/{src.cik}/{acc.replace('-', '')}/<document>.",
            **ev,
        )

    problems: list[tuple[str, str]] = []  # (status, sentence), in the order found

    # Filing metadata: the accession must be this filer's, with this form and filed date.
    filed = src.filed
    try:
        filings = ctx.edgar.filings(src.cik, max_age=ctx.max_age)
    except NotFound:
        return _result(fact, "not_found", f"EDGAR has no filings for CIK {src.cik}. Check the CIK.", **ev)
    filing = next((f for f in filings if f.accession == acc), None)
    if filing is None:
        problems.append(("mismatch", f"accession {acc} isn't among CIK {src.cik}'s filings on EDGAR; check the accession and CIK."))
    else:
        filed = filing.filed
        ev["edgar_form"], ev["edgar_filed"] = filing.form, filing.filed.isoformat()
        if filing.form.strip().upper() != src.form.strip().upper():
            problems.append(("mismatch", f"EDGAR lists {acc} as a {filing.form}, not a {src.form}."))
        if filing.filed != src.filed:
            problems.append(("mismatch", f"EDGAR lists {acc} as filed {filing.filed.isoformat()}, not {src.filed.isoformat()}."))

    # The quote must be in the document, verbatim up to whitespace, quotes, dashes and case.
    try:
        text = ctx.edgar.document_text(src.url, max_age=ctx.max_age)
    except NotFound:
        hint = ""
        try:
            docs = ctx.edgar.filing_documents(src.cik, acc, max_age=ctx.max_age)
            names = [f"{d.get('name')} ({d.get('type', '')})" for d in docs[:15]]
            if names:
                hint = " Documents in that filing: " + ", ".join(names) + "."
        except Exception:  # noqa: BLE001 - only a hint
            pass
        return _result(fact, "not_found", f"{src.url} returned 404 on sec.gov.{hint}", **ev)
    nq = normalize_for_match(src.quote)
    if nq not in normalize_for_match(text):
        near = closest_passage(src.quote, text)
        hint = (
            f' Closest passage ({near[1]:.0%} similar): "{near[0][:500]}". Quote the document verbatim.'
            if near
            else " No similar passage found; check that the URL is the document that says this."
        )
        return _result(fact, "not_found", f"the quote isn't in {src.url}.{hint}", **ev)
    ev["matched_text"] = src.quote

    # The fact's value must be stated inside the quote.
    tie = value_in_quote(fact.value, fact.value_type, src.quote, ref_year=filed.year)
    if tie.ok:
        if tie.matched is not None:
            ev["matched_value"] = tie.matched.text
    else:
        if fact.value_type == "text":
            problems.append(("not_found", f"the quote doesn't contain the text {fact.value!r}; a text value must appear in the quote."))
        else:
            want = fmt_num(fact.value) if fact.value_type == "number" else repr(fact.value)
            msg = f"the quote doesn't state {fact.id}'s {fact.value_type} {want}: {_value_words(tie, fact.value_type)}."
            if tie.vague:
                msg += (
                    " It also gives " + ", ".join(m.show() for m in tie.vague) + "; cite timing like that as "
                    "value_type text with the exact words."
                )
            if fact.value_type == "number" and tie.candidates:
                msg += (
                    " Set value to exactly the figure the quote states, in base units (\"$7.8 billion\" = "
                    "7800000000), with no extra precision: the brief prints the value as given."
                )
            problems.append(("mismatch" if tie.candidates else "not_found", msg))

    # The citation must be the latest filing that mentions the subject with a mention term.
    metric = rules.metrics.get(fact.metric) if fact.metric else None
    if metric is not None and metric.require_latest_mention:
        newer = _newer_mention(ctx, fact, filed, metric.mention_terms, ev)
        if isinstance(newer, FactResult):
            return newer  # an error: the check can't confirm this is the latest mention
        if newer is not None:
            problems.append(("superseded", newer))

    if problems:
        status = problems[0][0]
        return _result(fact, status, " ".join(p[1] for p in problems), **ev)
    return _result(
        fact,
        "tied",
        f"the quote is in {src.form} {acc} (filed {filed.isoformat()}) and states {fact.id}'s value"
        + (f' ("{tie.matched.text}")' if tie.matched is not None else "")
        + ".",
        **ev,
    )


def _newer_mention(ctx: Ctx, fact: Fact, filed: date, terms: list[str], ev: dict) -> FactResult | str | None:
    """A sentence naming a newer filing that mentions the subject with a term, an error
    FactResult if that can't be determined, or None if the cited filing is the latest."""
    src = fact.source
    subject = (fact.subject or "").strip()
    start = filed + timedelta(days=1)
    try:
        hits = ctx.edgar.full_text_search(f'"{subject}"', ciks=[src.cik], start=start, max_age=ctx.max_age)
    except Exception as e:  # noqa: BLE001 - any failure means we can't confirm, never a pass
        return _result(
            fact,
            "error",
            f"EDGAR full-text search for \"{subject}\" since {start.isoformat()} failed ({type(e).__name__}: {e}), "
            "so the checker can't confirm this is the latest filing that mentions it. Retry the check.",
            **ev,
        )
    seen: set[str] = set()
    for hit in sorted(hits, key=lambda h: h.filed, reverse=True):
        if hit.accession == src.accession or hit.url in seen:
            continue
        seen.add(hit.url)
        try:
            text = ctx.edgar.document_text(hit.url, max_age=ctx.max_age)
        except Exception as e:  # noqa: BLE001
            return _result(
                fact,
                "error",
                f"couldn't read newer filing {hit.form} {hit.accession} ({hit.url}) that full-text search "
                f"matched for \"{subject}\" ({type(e).__name__}: {e}), so the checker can't confirm this is "
                "the latest mention. Retry the check.",
                **ev,
            )
        found = _mention_passage(text, subject, terms)
        if found is None:
            continue
        term, passage = found
        dates = [m.value for m in parse(passage, ref_year=hit.filed.year) if m.kind in ("date", "period") and m.value]
        ev["superseded_by"] = {
            "form": hit.form,
            "filed": hit.filed.isoformat(),
            "accession": hit.accession,
            "url": hit.url,
            "passage": passage,
        }
        said = f" Dates and periods in that passage: {', '.join(dict.fromkeys(dates))}." if dates else ""
        return (
            f"superseded: a newer filing, {hit.form} {hit.accession} filed {hit.filed.isoformat()} ({hit.url}), "
            f"mentions \"{subject}\" with \"{term}\": \"{passage[:500]}\".{said} Cite the most recent filing "
            "that mentions it, quoting it exactly."
        )
    return None
