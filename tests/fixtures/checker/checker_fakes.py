"""In-memory fakes of the Edgar, Ctgov and OpenFda Protocols, and a fully tying brief.

All data here is synthetic: hand-built in the real formats (companyfacts JSON, Filing and
FtsHit records, document text as html_to_text returns it), with made-up companies, drugs,
CIKs and values. Each fake counts its calls so tests can check that the checker fetches each
distinct source once per check and always asks for a fresh read.
"""

from __future__ import annotations

import copy
from collections import Counter
from datetime import date, timedelta
from typing import Any, get_args

from bankdesk.brief import Brief, CtgovField
from bankdesk.sources import Filing, FtsHit
from bankdesk.sources.http import NotFound

CIK = 1234567
NCT = "NCT01234567"
ACC_Q3 = "0001234567-26-000045"  # 10-Q for the quarter ended 2026-09-30, filed 2026-11-05
ACC_Q2 = "0001234567-26-000030"  # 10-Q for the quarter ended 2026-06-30, filed 2026-08-06
ACC_8K = "0001234567-26-000050"  # 8-K with a press release (EX-99.1), filed 2026-11-20
ACC_8K_OLD = "0001234567-26-000020"  # 8-K, filed 2026-07-15
APP = "NDA215000"
CTGOV_FIELDS = set(get_args(CtgovField))


def doc_url(acc: str, name: str, cik: int = CIK) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{name}"


URL_Q3 = doc_url(ACC_Q3, "exbo-20260930.htm")
URL_Q2 = doc_url(ACC_Q2, "exbo-20260630.htm")
URL_8K = doc_url(ACC_8K, "ex99-1.htm")
URL_8K_OLD = doc_url(ACC_8K_OLD, "ex99-1.htm")


def entry(end: str, val: int | float, accn: str, form: str, filed: str, start: str | None = None, **kw: Any) -> dict:
    e = {"end": end, "val": val, "accn": accn, "fy": int(end[:4]), "fp": kw.pop("fp", "Q3"), "form": form, "filed": filed}
    if start:
        e = {"start": start, **e}
    e.update(kw)
    return e


def companyfacts(cik: int, facts: dict[str, dict[str, list[dict]]], name: str = "Example Bio, Inc.") -> dict:
    """facts: {"us-gaap:Concept": {"USD": [entries]}} -> the companyfacts JSON shape."""
    out: dict[str, Any] = {"cik": cik, "entityName": name, "facts": {}}
    for key, units in facts.items():
        tax, concept = key.split(":")
        out["facts"].setdefault(tax, {})[concept] = {"label": concept, "description": "", "units": units}
    return out


BASE_FACTS = companyfacts(
    CIK,
    {
        "us-gaap:CashAndCashEquivalentsAtCarryingValue": {
            "USD": [
                entry("2025-12-31", 150_000_000, "0001234567-26-000010", "10-K", "2026-02-25", fp="FY"),
                entry("2025-12-31", 150_000_000, ACC_Q2, "10-Q", "2026-08-06", fp="Q2"),
                entry("2026-06-30", 140_000_000, ACC_Q2, "10-Q", "2026-08-06", fp="Q2"),
                entry("2025-12-31", 150_000_000, ACC_Q3, "10-Q", "2026-11-05"),
                entry("2026-09-30", 123_456_000, ACC_Q3, "10-Q", "2026-11-05", frame="CY2026Q3I"),
            ]
        },
        "us-gaap:MarketableSecuritiesCurrent": {
            "USD": [
                entry("2026-06-30", 210_000_000, ACC_Q2, "10-Q", "2026-08-06", fp="Q2"),
                entry("2026-09-30", 200_000_000, ACC_Q3, "10-Q", "2026-11-05"),
            ]
        },
        "us-gaap:NetCashProvidedByUsedInOperatingActivities": {
            "USD": [
                entry("2025-09-30", -80_000_000, "0001234567-25-000040", "10-Q", "2025-11-06", start="2025-01-01"),
                entry("2025-12-31", -110_000_000, "0001234567-26-000010", "10-K", "2026-02-25", start="2025-01-01", fp="FY"),
                entry("2026-03-31", -29_000_000, "0001234567-26-000015", "10-Q", "2026-05-07", start="2026-01-01", fp="Q1"),
                entry("2026-06-30", -58_000_000, ACC_Q2, "10-Q", "2026-08-06", start="2026-01-01", fp="Q2"),
                entry("2025-09-30", -80_000_000, ACC_Q3, "10-Q", "2026-11-05", start="2025-01-01"),
                entry("2026-09-30", -90_000_000, ACC_Q3, "10-Q", "2026-11-05", start="2026-01-01"),
            ]
        },
        "dei:EntityCommonStockSharesOutstanding": {
            "shares": [entry("2026-10-31", 50_123_456, ACC_Q3, "10-Q", "2026-11-05")]
        },
    },
)

FILINGS = [
    Filing(CIK, ACC_8K, "8-K", date(2026, 11, 20), date(2026, 11, 20), "exbo-20261120.htm", doc_url(ACC_8K, "exbo-20261120.htm"), items="1.01,9.01"),
    Filing(CIK, ACC_Q3, "10-Q", date(2026, 11, 5), date(2026, 9, 30), "exbo-20260930.htm", URL_Q3),
    Filing(CIK, ACC_Q2, "10-Q", date(2026, 8, 6), date(2026, 6, 30), "exbo-20260630.htm", URL_Q2),
    Filing(CIK, ACC_8K_OLD, "8-K", date(2026, 7, 15), date(2026, 7, 15), "exbo-20260715.htm", doc_url(ACC_8K_OLD, "exbo-20260715.htm"), items="8.01,9.01"),
]

DOC_Q3 = """EXAMPLE BIO, INC.
Quarterly Report on Form 10-Q
Item 2. Management's Discussion and Analysis
Zelvamotide (EXB-101) is our lead program. We are conducting ZEN-1, a Phase 2/3 trial of zelvamotide in adults with obesity. Topline data from the ZEN-1 trial of zelvamotide are expected in the first half of 2027.
We believe that our cash, cash equivalents and marketable securities will be sufficient to fund operations for at least the next twelve months."""

DOC_8K = """Example Bio Announces Collaboration
SAN DIEGO, November 20, 2026 -- Example Bio, Inc. (Nasdaq: EXBO) today announced a global collaboration. Under the agreement, Example Bio received an upfront payment of $350.2 million and is eligible for up to $1.2 billion in milestones."""

STUDY = {
    "brief_title": "A Study of Zelvamotide in Adults With Obesity (ZEN-1)",
    "overall_status": "RECRUITING",
    "phase": "PHASE2/PHASE3",
    "enrollment": 450,
    "enrollment_type": "ESTIMATED",
    "start_date": "2025-09",
    "primary_completion_date": "2027-03",
    "primary_completion_date_type": "ESTIMATED",
    "lead_sponsor": "Example Bio, Inc.",
    "condition": ["Obesity", "Overweight"],
    "intervention": ["Zelvamotide", "Placebo"],
    "last_update_post_date": "2026-10-14",
}

APPLICATION = {
    "fields": {
        "sponsor_name": "EXAMPLE BIO INC",
        "brand_name": ["EXAMPLIX"],
        "generic_name": ["EXAMPLAMAB"],
        "application_type": "NDA",
        "approval_date": "2025-06-12",
    },
    "submissions": {
        "ORIG-1": {"submission_type": "ORIG", "submission_status": "AP", "submission_status_date": "2025-06-12", "approval_date": "2025-06-12"},
        "SUPPL-4": {"submission_type": "SUPPL", "submission_status": "AP", "submission_status_date": "2026-03-02", "approval_date": "2026-03-02"},
    },
}


class FakeEdgar:
    def __init__(
        self,
        facts: dict[int, dict] | None = None,
        filings: dict[int, list[Filing]] | None = None,
        documents: dict[str, str] | None = None,
        fts_hits: list[FtsHit] | None = None,
        fts_error: Exception | None = None,
        raise_on: dict[str, Exception] | None = None,
    ):
        self.facts = facts if facts is not None else {CIK: copy.deepcopy(BASE_FACTS)}
        self.filing_lists = filings if filings is not None else {CIK: list(FILINGS)}
        self.documents = documents if documents is not None else {URL_Q3: DOC_Q3, URL_8K: DOC_8K}
        self.fts_hits = fts_hits or []
        self.fts_error = fts_error
        self.raise_on = raise_on or {}
        self.calls: Counter = Counter()
        self.max_ages: set = set()

    def _note(self, method: str, key: Any, max_age: Any) -> None:
        self.calls[(method, key)] += 1
        self.max_ages.add(max_age)
        if method in self.raise_on:
            raise self.raise_on[method]

    def cik_for_ticker(self, ticker: str) -> int | None:
        return CIK

    def submissions(self, cik: int, max_age: timedelta | None = None) -> dict:
        self._note("submissions", cik, max_age)
        return {}

    def filings(self, cik: int, forms=None, since=None, max_age: timedelta | None = None) -> list[Filing]:
        self._note("filings", cik, max_age)
        if cik not in self.filing_lists:
            raise NotFound(f"404 for submissions CIK{cik:010d}")
        out = self.filing_lists[cik]
        if forms:
            out = [f for f in out if f.form in forms]
        if since:
            out = [f for f in out if f.filed >= since]
        return out

    def company_facts(self, cik: int, max_age: timedelta | None = None) -> dict:
        self._note("company_facts", cik, max_age)
        if cik not in self.facts:
            raise NotFound(f"404 for companyfacts CIK{cik:010d}")
        return self.facts[cik]

    def filing_documents(self, cik: int, accession: str, max_age: timedelta | None = None) -> list[dict]:
        self._note("filing_documents", (cik, accession), max_age)
        return [{"name": u.rsplit("/", 1)[1], "type": "EX-99.1", "url": u} for u in self.documents if accession.replace("-", "") in u]

    def document_text(self, url: str, max_age: timedelta | None = None) -> str:
        self._note("document_text", url, max_age)
        if url not in self.documents:
            raise NotFound(f"404 for {url}")
        return self.documents[url]

    def full_text_search(self, query, ciks=None, forms=None, start=None, end=None, max_age=None) -> list[FtsHit]:
        self._note("full_text_search", (query, tuple(ciks or ()), start), max_age)
        if self.fts_error:
            raise self.fts_error
        hits = [h for h in self.fts_hits if (not ciks or set(h.ciks) & set(ciks)) and (start is None or h.filed >= start)]
        return sorted(hits, key=lambda h: h.filed, reverse=True)


OPENFDA_FIELDS = {
    "sponsor_name", "brand_name", "generic_name", "application_type", "submission_type",
    "submission_status", "submission_status_date", "approval_date",
}


class FakeTrial:
    def __init__(self, nct_id: str, fields: dict):
        self.nct_id = nct_id
        self.raw = {"protocolSection": {}}
        self._fields = fields

    def field_value(self, field: str) -> Any:
        if field not in CTGOV_FIELDS:
            raise ValueError(f"unknown ClinicalTrials.gov field {field!r}")
        return self._fields.get(field)


class FakeCtgov:
    def __init__(self, studies: dict[str, dict] | None = None, error: Exception | None = None, merged: dict[str, str] | None = None):
        self.studies = studies if studies is not None else {NCT: dict(STUDY)}
        self.merged = merged or {}
        self.error = error
        self.calls: Counter = Counter()
        self.max_ages: set = set()

    def study(self, nct_id: str, max_age: timedelta | None = None) -> FakeTrial:
        self.calls[("study", nct_id)] += 1
        self.max_ages.add(max_age)
        if self.error:
            raise self.error
        served = self.merged.get(nct_id, nct_id)  # the registry may serve an old ID's merged record
        if served not in self.studies:
            raise NotFound(f"404 for study {nct_id}")
        return FakeTrial(served, self.studies[served])

    def search(self, *a, **kw) -> list:
        return []


class FakeApplication:
    def __init__(self, number: str, data: dict):
        self.application_number = number
        self.raw = data
        self._data = data

    def field_value(self, field: str, submission_number: str | None = None) -> Any:
        # Like the real client: per-submission fields need "ORIG-1"/"SUPPL-15"; bare numbers are ambiguous.
        if field not in OPENFDA_FIELDS:
            raise ValueError(f"unknown openFDA field {field!r}")
        if submission_number is not None:
            if submission_number not in self._data["submissions"]:
                raise ValueError(f"no submission {submission_number!r}; give it as ORIG-1 or SUPPL-15")
            return self._data["submissions"][submission_number].get(field)
        if field in ("submission_type", "submission_status", "submission_status_date"):
            raise ValueError(f"{field} is per submission: give submission_number")
        return self._data["fields"].get(field)


class FakeOpenFda:
    def __init__(self, apps: dict[str, dict] | None = None):
        self.apps = apps if apps is not None else {APP: copy.deepcopy(APPLICATION)}
        self.calls: Counter = Counter()
        self.max_ages: set = set()

    def application(self, application_number: str, max_age: timedelta | None = None) -> FakeApplication:
        self.calls[("application", application_number)] += 1
        self.max_ages.add(max_age)
        if application_number not in self.apps:
            raise NotFound(f"404 for {application_number}")
        return FakeApplication(application_number, self.apps[application_number])

    def search_applications(self, *a, **kw) -> list:
        return []


def fakes(**edgar_kw: Any) -> dict[str, Any]:
    return {"edgar": FakeEdgar(**edgar_kw), "ctgov": FakeCtgov(), "openfda": FakeOpenFda()}


def xbrl(concept: str, end: str, acc: str = ACC_Q3, start: str | None = None, cik: int = CIK, unit: str = "USD") -> dict:
    tax, name = concept.split(":")
    src = {"type": "xbrl", "cik": cik, "taxonomy": tax, "concept": name, "unit": unit, "period_end": end, "accession": acc}
    if start:
        src["period_start"] = start
    return src


def base_brief_dict() -> dict:
    """A brief in which every fact ties against the default fakes."""
    return {
        "sector": "biotech",
        "ticker": "EXBO",
        "company": "Example Bio, Inc.",
        "cik": CIK,
        "as_of": "2026-11-30",
        "sections": [
            {
                "key": "cash_runway",
                "paragraphs": [
                    "Cash and cash equivalents were {F1} and marketable securities were {F2} at the latest "
                    "balance-sheet date. Operating cash flow was {F3} year to date, a quarterly burn of {F5}, "
                    "which gives a runway of {F6} at that rate."
                ],
            },
            {
                "key": "pipeline",
                "paragraphs": ["The company's marketed product was approved on {F10}."],
                "table": {
                    "columns": ["Asset", "Indication", "Phase", "Trial status", "Next readout"],
                    "rows": [["Zelvamotide (EXB-101)", "Obesity", "{F7}", "{F8}", "{F9}"]],
                },
            },
            {
                "key": "catalysts",
                "paragraphs": [
                    "Topline data from the ZEN-1 trial of zelvamotide are expected in {F9}. The trial's "
                    "primary completion date on its registry record is {F12}."
                ],
            },
            {"key": "partnerships_financing", "paragraphs": ["The company received an upfront payment of {F11} under a new collaboration."]},
            {"key": "changes", "paragraphs": ["This is the first brief on the company."]},
        ],
        "facts": [
            {"id": "F1", "label": "Cash and cash equivalents", "metric": "cash_and_equivalents", "value": 123_456_000,
             "value_type": "number", "unit": "USD", "source": xbrl("us-gaap:CashAndCashEquivalentsAtCarryingValue", "2026-09-30")},
            {"id": "F2", "label": "Marketable securities, current", "metric": "marketable_securities", "value": 200_000_000,
             "value_type": "number", "unit": "USD", "source": xbrl("us-gaap:MarketableSecuritiesCurrent", "2026-09-30")},
            {"id": "F3", "label": "Operating cash flow, nine months", "metric": "operating_cash_flow", "value": -90_000_000,
             "value_type": "number", "unit": "USD",
             "source": xbrl("us-gaap:NetCashProvidedByUsedInOperatingActivities", "2026-09-30", start="2026-01-01")},
            {"id": "F4", "label": "Operating cash flow, six months", "metric": "operating_cash_flow", "value": -58_000_000,
             "value_type": "number", "unit": "USD",
             "source": xbrl("us-gaap:NetCashProvidedByUsedInOperatingActivities", "2026-06-30", acc=ACC_Q2, start="2026-01-01")},
            {"id": "F5", "label": "Quarterly operating burn (Q3)", "metric": "quarterly_operating_burn", "value": -32_000_000,
             "value_type": "number", "unit": "USD", "source": {"type": "derived", "expr": "F3 - F4", "decimals": 0}},
            {"id": "F6", "label": "Runway at the current burn", "metric": "runway_quarters", "value": 10.1,
             "value_type": "number", "unit": "quarters", "source": {"type": "derived", "expr": "(F1 + F2) / -F5", "decimals": 1}},
            {"id": "F7", "label": "ZEN-1 phase", "metric": "trial_phase", "subject": "ZEN-1", "value": "PHASE2/PHASE3",
             "value_type": "text", "source": {"type": "ctgov", "nct_id": NCT, "field": "phase"}},
            {"id": "F8", "label": "ZEN-1 status", "metric": "trial_status", "subject": "ZEN-1", "value": "RECRUITING",
             "value_type": "text", "source": {"type": "ctgov", "nct_id": NCT, "field": "overall_status"}},
            {"id": "F9", "label": "ZEN-1 topline timing", "metric": "catalyst_date", "subject": "zelvamotide", "value": "2027-H1",
             "value_type": "period",
             "source": {"type": "document", "url": URL_Q3, "cik": CIK, "accession": ACC_Q3, "form": "10-Q", "filed": "2026-11-05",
                        "quote": "Topline data from the ZEN-1 trial of zelvamotide are expected in the first half of 2027."}},
            {"id": "F10", "label": "Approval date of the marketed product", "metric": "fda_action", "value": "2025-06-12",
             "value_type": "date", "source": {"type": "openfda", "application_number": APP, "field": "approval_date"}},
            {"id": "F11", "label": "Collaboration upfront payment", "value": 350_200_000, "value_type": "number", "unit": "USD",
             "source": {"type": "document", "url": URL_8K, "cik": CIK, "accession": ACC_8K, "form": "8-K", "filed": "2026-11-20",
                        "quote": "Example Bio received an upfront payment of $350.2 million"}},
            {"id": "F12", "label": "ZEN-1 primary completion date", "metric": "trial_primary_completion", "subject": "ZEN-1",
             "value": "2027-03", "value_type": "date",
             "source": {"type": "ctgov", "nct_id": NCT, "field": "primary_completion_date"}},
        ],
    }


def brief(mutate=None) -> Brief:
    d = base_brief_dict()
    if mutate:
        mutate(d)
    return Brief.model_validate(d)


def fact(d: dict, fid: str) -> dict:
    return next(f for f in d["facts"] if f["id"] == fid)


