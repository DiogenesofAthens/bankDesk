"""check_brief end to end against in-memory fakes of the source Protocols (no network).

The data is synthetic (tests/fixtures/checker/checker_fakes.py). The Praxis and Nurix tests
reproduce those companies' situations (a date that moved between filings; a fiscal year
ending Nov 30) with made-up names and values.
"""

from __future__ import annotations

import argparse
import json
import sys
import types
from datetime import date, timedelta

import pytest

from bankdesk.checker import STATUSES, check_brief, format_report
from bankdesk.config import load_sector
from bankdesk.sources import FtsHit
from bankdesk.sources.http import SECAccessBlocked, SourceError
from tests.fixtures.checker import checker_fakes as cf
from tests.fixtures.checker.checker_fakes import CIK, brief, fact, fakes


@pytest.fixture(scope="module")
def sector():
    return load_sector("biotech")


def run(sector, mutate=None, **edgar_kw):
    f = fakes(**edgar_kw)
    return check_brief(brief(mutate), sector, **f), f


def result(report, fid):
    return next(r for r in report.fact_results if r.fact_id == fid)


def codes(report):
    return [i.code for i in report.issues]


# --- the whole brief --------------------------------------------------------------------------


def test_fully_tying_brief_passes(sector):
    report, _ = run(sector)
    assert report.passed, format_report(report)
    assert report.tie_rate == 1.0
    assert report.facts_total == report.facts_tied == 12
    assert report.counts == {s: (12 if s == "tied" else 0) for s in STATUSES}
    assert report.issues == []
    assert report.sector == "biotech" and report.ticker == "EXBO"
    assert report.checked_at.tzinfo is not None
    text = format_report(report)
    assert text.startswith("# Check PASSED") and "12/12 (100%)" in text


def test_report_json_has_the_documented_shape(sector):
    report, _ = run(sector, lambda d: fact(d, "F1").update(value=1))
    dumped = report.model_dump(mode="json")
    json.dumps(dumped)  # JSON-safe throughout, evidence included
    assert {"passed", "tie_rate", "counts", "fact_results", "issues", "checked_at", "sector"} <= set(dumped)
    r = dumped["fact_results"][0]
    assert {"fact_id", "kind", "status", "detail", "evidence"} <= set(r)
    assert r["evidence"]["accession"] == cf.ACC_Q3 and r["evidence"]["url"].startswith("https://data.sec.gov/")


def test_each_source_is_fetched_once_per_check_and_fresh(sector):
    def more_facts(d):
        # A second fact from the same 10-Q document and the same trial record.
        d["facts"].append(
            {"id": "F13", "label": "ZEN-1 enrollment", "metric": "trial_enrollment", "value": 450, "value_type": "number",
             "unit": "participants", "source": {"type": "ctgov", "nct_id": cf.NCT, "field": "enrollment"}}
        )
        d["facts"].append(
            {"id": "F14", "label": "Lead program code", "value": "EXB-101", "value_type": "text",
             "source": {"type": "document", "url": cf.URL_Q3, "cik": CIK, "accession": cf.ACC_Q3, "form": "10-Q",
                        "filed": "2026-11-05", "quote": "Zelvamotide (EXB-101) is our lead program."}}
        )
        d["sections"][4]["paragraphs"].append("Trial enrollment is {F13} for {F14}.")

    f = fakes()
    report = check_brief(brief(more_facts), sector, **f)
    assert report.passed, format_report(report)
    e = f["edgar"].calls
    assert e[("company_facts", CIK)] == 1  # five XBRL facts, one download
    assert e[("filings", CIK)] == 1
    assert e[("document_text", cf.URL_Q3)] == 1  # two quotes from one document
    assert e[("document_text", cf.URL_8K)] == 1
    assert e[("full_text_search", ('"zelvamotide"', (CIK,), date(2026, 11, 6)))] == 1
    assert f["ctgov"].calls[("study", cf.NCT)] == 1  # four facts, one record
    assert f["openfda"].calls[("application", cf.APP)] == 1
    assert f["edgar"].max_ages == f["ctgov"].max_ages == f["openfda"].max_ages == {timedelta(0)}

    # The memo lasts one check: the next check reads the sources again.
    check_brief(brief(more_facts), sector, **f)
    assert e[("company_facts", CIK)] == 2


def test_max_age_is_passed_through(sector):
    f = fakes()
    check_brief(brief(), sector, **f, max_age=timedelta(hours=1))
    assert f["edgar"].max_ages == {timedelta(hours=1)}


def test_failures_come_first_in_the_report(sector):
    report, _ = run(sector, lambda d: fact(d, "F8").update(value="COMPLETED"))
    text = format_report(report)
    assert text.startswith("# Check FAILED")
    assert text.index("## Facts that failed") < text.index("## Tied")
    assert "**F8** (ctgov, mismatch)" in text


# --- xbrl -----------------------------------------------------------------------------------


def test_xbrl_value_mismatch_shows_the_source_value(sector):
    report, _ = run(sector, lambda d: fact(d, "F1").update(value=123_000_000))
    r = result(report, "F1")
    assert r.status == "mismatch"
    assert "123,456,000" in r.detail and "123,000,000" in r.detail
    assert r.evidence["source_value"] == 123_456_000
    assert not report.passed
    # Its derived dependants can't tie either.
    assert result(report, "F6").status == "error" and "input F1 did not tie" in result(report, "F6").detail


def test_xbrl_float_within_tolerance_ties(sector):
    report, _ = run(sector, lambda d: fact(d, "F1").update(value=123_456_000.0000001))
    assert result(report, "F1").status == "tied"


def test_xbrl_wrong_accession_lists_the_accessions_that_report_it(sector):
    def wrong(d):
        fact(d, "F1")["source"]["accession"] = "0001234567-26-000099"

    report, _ = run(sector, wrong)
    r = result(report, "F1")
    assert r.status == "not_found"
    assert cf.ACC_Q3 in r.detail and "0001234567-26-000099" in r.detail


def test_xbrl_stale_balance_sheet_period(sector):
    def older(d):
        f = fact(d, "F1")
        f["value"] = 140_000_000
        f["source"].update(period_end="2026-06-30", accession=cf.ACC_Q2)

    report, _ = run(sector, older)
    r = result(report, "F1")
    assert r.status == "stale"
    assert r.evidence["latest"]["period_end"] == "2026-09-30"
    assert r.evidence["latest"]["accession"] == cf.ACC_Q3
    assert "123,456,000" in r.detail and "2026-09-30" in r.detail


def test_xbrl_stale_ytd_when_a_later_ytd_exists(sector):
    # The six-month YTD alone (not paired in a derived difference) is stale once nine months exist.
    def alone(d):
        d["facts"] = [f for f in d["facts"] if f["id"] not in ("F5", "F6")]
        d["sections"][0]["paragraphs"] = ["Cash was {F1}, securities {F2}, operating cash flow {F3} and {F4}."]

    report, _ = run(sector, alone)
    assert result(report, "F4").status == "stale"
    assert result(report, "F3").status == "tied"


def test_xbrl_period_shape_and_missing_concept(sector):
    def bad(d):
        fact(d, "F2")["source"]["concept"] = "MarketableSecuritiesNoncurrent"  # allowed, but not reported
        fact(d, "F3")["source"].pop("period_start")  # a duration cited as an instant

    report, _ = run(sector, bad)
    assert result(report, "F2").status == "not_found"
    assert "MarketableSecuritiesCurrent" in result(report, "F2").detail  # similar concept hint
    r3 = result(report, "F3")
    assert r3.status == "not_found" and "2026-01-01 to 2026-09-30" in r3.detail


def test_xbrl_concept_not_allowed_for_metric_is_rule_violation(sector):
    report, _ = run(sector, lambda d: fact(d, "F1")["source"].update(concept="Cash"))
    r = result(report, "F1")
    assert r.status == "rule_violation" and "CashAndCashEquivalentsAtCarryingValue" in r.detail


def test_xbrl_unknown_cik_is_not_found(sector):
    report, _ = run(sector, lambda d: fact(d, "F1")["source"].update(cik=7654321))
    assert result(report, "F1").status == "not_found"


# --- documents ------------------------------------------------------------------------------


def test_paraphrased_quote_is_not_found_with_closest_passage(sector):
    def paraphrase(d):
        fact(d, "F9")["source"]["quote"] = "Topline results from the ZEN-1 study of zelvamotide are expected in the first half of 2027."

    report, _ = run(sector, paraphrase)
    r = result(report, "F9")
    assert r.status == "not_found"
    assert "Closest passage" in r.detail and "topline data from the zen-1 trial" in r.detail


def test_quote_that_does_not_state_the_facts_date(sector):
    report, _ = run(sector, lambda d: fact(d, "F9").update(value="2026-H2"))
    r = result(report, "F9")
    assert r.status == "mismatch"
    assert "2027-H1" in r.detail and "2026-H2" in r.detail


def test_quote_with_no_date_at_all(sector):
    def nodate(d):
        f = fact(d, "F9")
        f["source"]["quote"] = "Zelvamotide (EXB-101) is our lead program."

    report, _ = run(sector, nodate)
    r = result(report, "F9")
    assert r.status == "not_found" and "states no period" in r.detail


def test_period_fact_less_precise_than_quote_does_not_tie(sector):
    report, _ = run(sector, lambda d: fact(d, "F9").update(value="2027"))
    assert result(report, "F9").status == "mismatch"


def test_document_number_must_equal_the_quoted_figure_exactly(sector):
    report, _ = run(sector, lambda d: fact(d, "F11").update(value=350_200_000.0))
    assert result(report, "F11").status == "tied"
    for wrong in (350_180_000, 350_000_000):  # more precise than the quote, or a different figure
        report, _ = run(sector, lambda d, w=wrong: fact(d, "F11").update(value=w))
        r = result(report, "F11")
        assert r.status == "mismatch"
        assert '"$350.2 million" = 350200000' in r.detail and "exactly" in r.detail


def test_document_filing_metadata_must_match_edgar(sector):
    report, _ = run(sector, lambda d: fact(d, "F11")["source"].update(filed="2026-11-21"))
    r = result(report, "F11")
    assert r.status == "mismatch" and "2026-11-20" in r.detail
    report, _ = run(sector, lambda d: fact(d, "F11")["source"].update(form="10-Q"))
    assert result(report, "F11").status == "mismatch"


def test_document_url_rules(sector):
    def host(d):
        fact(d, "F11")["source"]["url"] = "https://example.com/Archives/edgar/data/1234567/000123456726000050/ex99-1.htm"

    def path(d):
        fact(d, "F11")["source"]["url"] = cf.doc_url(cf.ACC_Q3, "ex99-1.htm")

    report, _ = run(sector, host)
    assert result(report, "F11").status == "rule_violation" and "www.sec.gov" in result(report, "F11").detail
    report, _ = run(sector, path)
    r = result(report, "F11")
    assert r.status == "rule_violation" and "000123456726000050" in r.detail


def test_document_404_lists_the_filings_documents(sector):
    report, _ = run(sector, lambda d: fact(d, "F11")["source"].update(url=cf.doc_url(cf.ACC_8K, "ex99.htm")))
    r = result(report, "F11")
    assert r.status == "not_found" and "ex99-1.htm" in r.detail


def test_catalyst_without_subject_is_rule_violation(sector):
    report, _ = run(sector, lambda d: fact(d, "F9").update(subject=None))
    r = result(report, "F9")
    assert r.status == "rule_violation" and "subject" in r.detail


# --- the Praxis case: a date that moved between filings --------------------------------------

PRAXIS_8K = (
    "Example Bio Announces FDA Acceptance of NDA for Zelvamotide. The FDA has assigned a "
    "Prescription Drug User Fee Act (PDUFA) target action date of December 27, 2026 for zelvamotide."
)
PRAXIS_10Q = (
    "In October 2026 the FDA extended its review of the NDA for zelvamotide by three months to "
    "review a major amendment. The new PDUFA target action date for zelvamotide is March 15, 2027."
)


def praxis(sector, **edgar_overrides):
    def mutate(d):
        f = fact(d, "F9")
        f.update(value="2026-12-27", value_type="date", label="Zelvamotide PDUFA date")
        f["source"].update(url=cf.URL_8K_OLD, accession=cf.ACC_8K_OLD, form="8-K", filed="2026-07-15",
                           quote="PDUFA) target action date of December 27, 2026 for zelvamotide")

    docs = {cf.URL_Q3: cf.DOC_Q3, cf.URL_8K: cf.DOC_8K, cf.URL_8K_OLD: PRAXIS_8K, cf.URL_Q3 + "#mdna": PRAXIS_10Q}
    hits = [FtsHit(cf.ACC_Q3, (CIK,), "10-Q", date(2026, 11, 5), cf.URL_Q3 + "#mdna", "exbo-20260930.htm")]
    kw = {"documents": docs, "fts_hits": hits} | edgar_overrides
    return run(sector, mutate, **kw)


def test_praxis_older_8k_date_is_superseded_by_newer_10q(sector):
    report, f = praxis(sector)
    r = result(report, "F9")
    assert r.status == "superseded", r.detail
    s = r.evidence["superseded_by"]
    assert s["form"] == "10-Q" and s["filed"] == "2026-11-05" and s["accession"] == cf.ACC_Q3
    assert "march 15, 2027" in s["passage"]
    assert "2027-03-15" in r.detail and cf.ACC_Q3 in r.detail
    assert f["edgar"].calls[("full_text_search", ('"zelvamotide"', (CIK,), date(2026, 7, 16)))] == 1
    assert not report.passed


def test_newer_filing_without_a_mention_term_does_not_supersede(sector):
    docs = {cf.URL_Q3: cf.DOC_Q3, cf.URL_8K: cf.DOC_8K, cf.URL_8K_OLD: PRAXIS_8K,
            cf.URL_Q3 + "#mdna": "Zelvamotide manufacturing scale-up continued during the quarter."}
    report, _ = praxis(sector, documents=docs)
    assert result(report, "F9").status == "tied"


def test_full_text_search_failure_is_error_never_a_pass(sector):
    report, _ = praxis(sector, fts_error=SourceError("503 from efts.sec.gov"))
    r = result(report, "F9")
    assert r.status == "error" and "full-text search" in r.detail
    assert not report.passed


# --- the Nurix case: fiscal year ending Nov 30 ------------------------------------------------

NCIK = 7654321
N_Q2 = "0007654321-26-000030"  # 10-Q, six months ended 2026-05-31
N_Q3 = "0007654321-26-000045"  # 10-Q, nine months ended 2026-08-31

NURIX_FACTS = cf.companyfacts(
    NCIK,
    {
        "us-gaap:CashAndCashEquivalentsAtCarryingValue": {"USD": [
            cf.entry("2025-11-30", 90_000_000, "0007654321-26-000005", "10-K", "2026-01-28", fp="FY"),
            cf.entry("2025-11-30", 90_000_000, N_Q3, "10-Q", "2026-10-08"),
            cf.entry("2026-08-31", 75_500_000, N_Q3, "10-Q", "2026-10-08"),
        ]},
        "us-gaap:MarketableSecuritiesCurrent": {"USD": [
            cf.entry("2026-08-31", 310_000_000, N_Q3, "10-Q", "2026-10-08"),
        ]},
        "us-gaap:NetCashProvidedByUsedInOperatingActivities": {"USD": [
            cf.entry("2025-08-31", -150_000_000, "0007654321-25-000088", "10-Q", "2025-10-09", start="2024-12-01"),
            cf.entry("2025-11-30", -205_000_000, "0007654321-26-000005", "10-K", "2026-01-28", start="2024-12-01", fp="FY"),
            cf.entry("2026-02-28", -61_000_000, "0007654321-26-000012", "10-Q", "2026-04-09", start="2025-12-01", fp="Q1"),
            cf.entry("2026-05-31", -118_000_000, N_Q2, "10-Q", "2026-07-09", start="2025-12-01", fp="Q2"),
            cf.entry("2025-08-31", -150_000_000, N_Q3, "10-Q", "2026-10-08", start="2024-12-01"),
            cf.entry("2026-08-31", -176_500_000, N_Q3, "10-Q", "2026-10-08", start="2025-12-01"),
        ]},
    },
    name="Example Therapeutics, Inc.",
)


def nurix_brief(runway=6.6, burn=-58_500_000):
    def x(concept, end, acc, start=None):
        return cf.xbrl(concept, end, acc=acc, start=start, cik=NCIK)

    ocf = "us-gaap:NetCashProvidedByUsedInOperatingActivities"
    return {
        "sector": "biotech", "ticker": "EXTX", "company": "Example Therapeutics, Inc.", "cik": NCIK, "as_of": "2026-11-30",
        "sections": [
            {"key": "cash_runway", "paragraphs": [
                "Cash and cash equivalents were {F1} and marketable securities {F2} at the latest balance-sheet date. "
                "Quarterly operating burn was {F5}, a runway of {F6} at that rate."]},
            {"key": "pipeline", "paragraphs": ["No registered trial is cited in this test brief."],
             "table": {"columns": ["Asset", "Indication", "Phase", "Trial status", "Next readout"], "rows": []}},
            {"key": "catalysts", "paragraphs": ["None are cited in this test brief."]},
            {"key": "partnerships_financing", "paragraphs": ["None are cited in this test brief."]},
            {"key": "changes", "paragraphs": ["This is the first brief on the company."]},
        ],
        "facts": [
            {"id": "F1", "label": "Cash and cash equivalents", "metric": "cash_and_equivalents", "value": 75_500_000,
             "value_type": "number", "unit": "USD", "source": x("us-gaap:CashAndCashEquivalentsAtCarryingValue", "2026-08-31", N_Q3)},
            {"id": "F2", "label": "Marketable securities", "metric": "marketable_securities", "value": 310_000_000,
             "value_type": "number", "unit": "USD", "source": x("us-gaap:MarketableSecuritiesCurrent", "2026-08-31", N_Q3)},
            {"id": "F3", "label": "Operating cash flow, nine months to Aug 31", "metric": "operating_cash_flow",
             "value": -176_500_000, "value_type": "number", "unit": "USD", "source": x(ocf, "2026-08-31", N_Q3, "2025-12-01")},
            {"id": "F4", "label": "Operating cash flow, six months to May 31", "metric": "operating_cash_flow",
             "value": -118_000_000, "value_type": "number", "unit": "USD", "source": x(ocf, "2026-05-31", N_Q2, "2025-12-01")},
            {"id": "F5", "label": "Quarterly operating burn, fiscal Q3", "metric": "quarterly_operating_burn", "value": burn,
             "value_type": "number", "unit": "USD", "source": {"type": "derived", "expr": "F3 - F4", "decimals": 0}},
            {"id": "F6", "label": "Runway in quarters", "metric": "runway_quarters", "value": runway, "value_type": "number",
             "unit": "quarters", "source": {"type": "derived", "expr": "(F1 + F2) / -F5", "decimals": 1}},
        ],
    }


def nurix_fakes():
    return {"edgar": cf.FakeEdgar(facts={NCIK: NURIX_FACTS}, filings={NCIK: []}, documents={}),
            "ctgov": cf.FakeCtgov(), "openfda": cf.FakeOpenFda()}


def test_nurix_fiscal_year_ending_nov_30_runway_ties(sector):
    from bankdesk.brief import Brief

    report = check_brief(Brief.model_validate(nurix_brief()), sector, **nurix_fakes())
    assert report.passed, format_report(report)
    # burn = YTD9 - YTD6 = -176.5M - (-118.0M) = -58.5M; runway = 385.5M / 58.5M = 6.589... -> 6.6
    r4 = result(report, "F4")
    assert r4.status == "tied" and r4.evidence["ytd_partner"] == "F3"  # the earlier YTD isn't stale here
    assert result(report, "F5").evidence["rounded"] == "-58500000"
    assert result(report, "F6").evidence["rounded"] == "6.6"


def test_nurix_wrong_runway_rounding_is_mismatch(sector):
    from bankdesk.brief import Brief

    report = check_brief(Brief.model_validate(nurix_brief(runway=6.8)), sector, **nurix_fakes())
    r = result(report, "F6")
    assert r.status == "mismatch" and "Use 6.6" in r.detail


# --- derived ----------------------------------------------------------------------------------


def test_derived_with_untied_input_is_error(sector):
    report, _ = run(sector, lambda d: fact(d, "F3").update(value=-91_000_000))
    assert result(report, "F3").status == "mismatch"
    r5 = result(report, "F5")
    assert r5.status == "error" and "input F3 did not tie" in r5.detail
    r6 = result(report, "F6")
    assert r6.status == "error" and "input F5 did not tie" in r6.detail


def test_derived_unsafe_expressions_are_rule_violations(sector):
    for expr in ("__import__('os').system('true')", "F3 ** 2", "abs(F3)", "F3 if F4 else F1", "F3 % 2", "+F3", "True + F3"):
        report, _ = run(sector, lambda d, e=expr: fact(d, "F5")["source"].update(expr=e))
        assert result(report, "F5").status == "rule_violation", expr


def test_derived_unknown_input_and_cycle(sector):
    report, _ = run(sector, lambda d: fact(d, "F5")["source"].update(expr="F3 - F99"))
    assert result(report, "F5").status == "rule_violation" and "F99" in result(report, "F5").detail

    def cycle(d):
        fact(d, "F5")["source"]["expr"] = "F3 - F4 + 0 * F6"

    report, _ = run(sector, cycle)
    assert result(report, "F5").status == "rule_violation" and result(report, "F6").status == "rule_violation"


def test_derived_division_by_zero_is_error(sector):
    report, _ = run(sector, lambda d: fact(d, "F6")["source"].update(expr="F1 / (F3 - F3)"))
    r = result(report, "F6")
    assert r.status == "error" and "divides by zero" in r.detail


def test_derived_input_metric_must_be_allowed(sector):
    # runway_quarters takes cash/securities/burn/ocf inputs, not a trial enrollment.
    def bad(d):
        d["facts"].append({"id": "F13", "label": "ZEN-1 enrollment", "metric": "trial_enrollment", "value": 450,
                           "value_type": "number", "source": {"type": "ctgov", "nct_id": cf.NCT, "field": "enrollment"}})
        fact(d, "F6")["source"]["expr"] = "(F1 + F2) / -F5 + 0 * F13"

    report, _ = run(sector, bad)
    r = result(report, "F6")
    assert r.status == "rule_violation" and "F13" in r.detail


# --- ClinicalTrials.gov and openFDA ------------------------------------------------------------


@pytest.mark.parametrize(
    "value,status",
    [("PHASE2/PHASE3", "tied"), ("Phase 2/3", "tied"), ("PHASE3/PHASE2", "tied"), ("PHASE3", "mismatch"), ("Phase III", "mismatch")],
)
def test_ctgov_phase_compares_as_sets(sector, value, status):
    report, _ = run(sector, lambda d: fact(d, "F7").update(value=value))
    assert result(report, "F7").status == status


def test_ctgov_status_mismatch(sector):
    report, _ = run(sector, lambda d: fact(d, "F8").update(value="ACTIVE_NOT_RECRUITING"))
    r = result(report, "F8")
    assert r.status == "mismatch"
    assert "'ACTIVE_NOT_RECRUITING'" in r.detail and "'RECRUITING'" in r.detail and "2026-10-14" in r.detail


def test_ctgov_status_in_words_ties(sector):
    report, _ = run(sector, lambda d: fact(d, "F8").update(value="Recruiting"))
    assert result(report, "F8").status == "tied"


def test_ctgov_condition_membership_enrollment_and_dates(sector):
    def m(d):
        d["facts"] += [
            {"id": "F13", "label": "Condition", "value": "obesity", "value_type": "text",
             "source": {"type": "ctgov", "nct_id": cf.NCT, "field": "condition"}},
            {"id": "F14", "label": "Enrollment", "metric": "trial_enrollment", "value": 450, "value_type": "number",
             "source": {"type": "ctgov", "nct_id": cf.NCT, "field": "enrollment"}},
            {"id": "F15", "label": "Condition", "value": "Diabetes", "value_type": "text",
             "source": {"type": "ctgov", "nct_id": cf.NCT, "field": "condition"}},
        ]
        fact(d, "F12")["value"] = "2027-03-31"  # the record gives only the month

    report, _ = run(sector, m)
    assert result(report, "F13").status == "tied"
    assert result(report, "F14").status == "tied"
    assert result(report, "F15").status == "mismatch" and "'Obesity'" in result(report, "F15").detail
    assert result(report, "F12").status == "mismatch"


def test_ctgov_field_rules(sector):
    # trial_status allows only overall_status; a date field needs value_type date.
    report, _ = run(sector, lambda d: fact(d, "F8")["source"].update(field="enrollment_type"))
    assert result(report, "F8").status == "rule_violation"
    report, _ = run(sector, lambda d: fact(d, "F12").update(value_type="period"))
    assert result(report, "F12").status == "rule_violation"


def test_ctgov_merged_record_is_compared_and_the_redirect_named(sector):
    f = fakes()
    f["ctgov"] = cf.FakeCtgov(studies={"NCT07654321": dict(cf.STUDY)}, merged={cf.NCT: "NCT07654321"})
    report = check_brief(brief(), sector, **f)
    r = result(report, "F8")
    assert r.status == "tied" and "NCT07654321" in r.detail and r.evidence["record_nct_id"] == "NCT07654321"


def test_ctgov_start_date_type_compares_as_enum(sector):
    def m(d):
        d["facts"].append({"id": "F13", "label": "Start date type", "value": "Actual", "value_type": "text",
                           "source": {"type": "ctgov", "nct_id": cf.NCT, "field": "start_date_type"}})

    f = fakes()
    f["ctgov"].studies[cf.NCT]["start_date_type"] = "ACTUAL"
    report = check_brief(brief(m), sector, **f)
    assert result(report, "F13").status == "tied"


def test_ctgov_unknown_study_is_not_found(sector):
    report, _ = run(sector, lambda d: fact(d, "F8")["source"].update(nct_id="NCT09999999"))
    assert result(report, "F8").status == "not_found"


def test_openfda_approval_date(sector):
    report, _ = run(sector, lambda d: fact(d, "F10").update(value="2025-06-13"))
    r = result(report, "F10")
    assert r.status == "mismatch" and "2025-06-12" in r.detail

    def supplement(d):
        f = fact(d, "F10")
        f["value"] = "2026-03-02"
        f["source"].update(field="submission_status_date", submission_number="SUPPL-4")

    report, _ = run(sector, supplement)
    assert result(report, "F10").status == "tied"


def test_openfda_submission_field_needs_a_submission_number(sector):
    def m(d):
        fact(d, "F10")["source"]["field"] = "submission_status_date"

    report, _ = run(sector, m)
    assert result(report, "F10").status == "rule_violation"
    assert "ORIG-1" in result(report, "F10").detail


def test_openfda_field_value_error_is_rule_violation(sector):
    # A bare submission number is ambiguous: the client raises ValueError, the checker reports it.
    def m(d):
        fact(d, "F10")["source"].update(field="submission_status_date", submission_number="4")

    report, _ = run(sector, m)
    r = result(report, "F10")
    assert r.status == "rule_violation" and "ORIG-1 or SUPPL-15" in r.detail


def test_openfda_missing_value_is_not_found(sector):
    def m(d):
        f = fact(d, "F10")
        f.update(value="ORIG", value_type="text")
        f["source"].update(field="submission_type", submission_number="SUPPL-4")

    report, _ = run(sector, m)
    assert result(report, "F10").status == "mismatch"  # SUPPL-4 is a SUPPL, not ORIG

    f = fakes()
    f["openfda"].apps[cf.APP]["fields"].pop("approval_date")
    report = check_brief(brief(), load_sector("biotech"), **f)
    r = result(report, "F10")
    assert r.status == "not_found" and "approval_date" in r.detail


# --- source failures never crash the check ------------------------------------------------------


def test_source_exceptions_become_fact_statuses(sector):
    f = fakes()
    f["ctgov"] = cf.FakeCtgov(error=RuntimeError("connection reset"))
    report = check_brief(brief(), sector, **f)
    for fid in ("F7", "F8", "F12"):
        r = result(report, fid)
        assert r.status == "error" and "connection reset" in r.detail
    assert result(report, "F1").status == "tied"


def test_sec_block_is_error_and_a_blocking_issue(sector):
    report, _ = run(sector, raise_on={"company_facts": SECAccessBlocked("403 from data.sec.gov")})
    assert result(report, "F1").status == "error"
    assert codes(report).count("sec_blocked") == 1
    assert not report.passed


# --- rules, structure and prose through check_brief --------------------------------------------


def test_kind_not_allowed_in_sector(sector):
    s = sector.model_copy(deep=True)
    s.rules.facts.allowed_kinds = ["xbrl", "ctgov", "document", "derived"]
    report = check_brief(brief(), s, **fakes())
    assert result(report, "F10").status == "rule_violation" and "openfda" in result(report, "F10").detail


def test_unknown_metric_and_bad_period_format(sector):
    report, _ = run(sector, lambda d: fact(d, "F11").update(metric="upfront_payment"))
    assert result(report, "F11").status == "rule_violation"
    report, _ = run(sector, lambda d: fact(d, "F9").update(value="H1 2027"))
    assert result(report, "F9").status == "rule_violation" and "2027-H1" in result(report, "F9").detail


def test_prose_and_structure_failures(sector):
    def m(d):
        d["sections"][0]["paragraphs"].append("The company has 3 programs and a Phase 3 trial; we believe the stock has upside.")
        d["sections"] = [s for s in d["sections"] if s["key"] != "changes"]
        d["facts"].append({"id": "F13", "label": "Shares outstanding", "metric": "shares_outstanding", "value": 50_123_456,
                           "value_type": "number", "unit": "shares",
                           "source": cf.xbrl("dei:EntityCommonStockSharesOutstanding", "2026-10-31", unit="shares")})

    report, _ = run(sector, m)
    c = codes(report)
    assert "bare_number" in c and "bare_phase" in c
    assert c.count("banned_phrase") == 2  # "we believe" and "upside"
    assert "missing_section" in c
    unused = [i for i in report.issues if i.code == "unused_fact"]
    assert [i.where for i in unused] == ["F13"] and not unused[0].blocking
    assert result(report, "F13").status == "tied"  # still checked
    assert report.tie_rate == 1.0 and not report.passed
    bare = next(i for i in report.issues if i.code == "bare_number")
    assert '"3"' in bare.detail and "section 'cash_runway', paragraph 2" == bare.where


def test_structure_slots_sections_and_tables(sector):
    def m(d):
        d["sections"][4]["paragraphs"].append("See {F99} and {f1}.")
        d["sections"][1]["table"]["columns"] = ["Asset", "Indication", "Phase", "Status", "Next readout"]
        d["sections"].append({"key": "valuation", "paragraphs": ["Nothing here."]})

    report, _ = run(sector, m)
    c = codes(report)
    assert {"unknown_slot", "malformed_slot", "table_columns", "unknown_section"} <= set(c)
    assert all(i.blocking for i in report.issues)


def test_unused_fact_alone_does_not_block(sector):
    def m(d):
        d["facts"].append({"id": "F13", "label": "Shares outstanding", "value": 50_123_456, "value_type": "number",
                           "unit": "shares", "source": cf.xbrl("dei:EntityCommonStockSharesOutstanding", "2026-10-31", unit="shares")})

    report, _ = run(sector, m)
    assert report.passed and codes(report) == ["unused_fact"]
    assert "## Warnings" in format_report(report)


def test_derived_inputs_are_not_unused(sector):
    report, _ = run(sector)
    assert "unused_fact" not in codes(report)  # F4 appears only in F5's expression


def test_brief_with_no_facts_fails(sector):
    def m(d):
        d["facts"] = []
        for s in d["sections"]:
            s["paragraphs"] = ["Nothing to report."]
            if s.get("table"):
                s["table"]["rows"] = []

    report, _ = run(sector, m)
    assert not report.passed and report.tie_rate == 0.0 and "no_facts" in codes(report)


# --- CLI ------------------------------------------------------------------------------------------


@pytest.fixture
def fake_clients(monkeypatch):
    made = fakes()

    class HTTP:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def module(name, cls_name, obj):
        mod = types.ModuleType(name)
        setattr(mod, cls_name, lambda http: obj)
        monkeypatch.setitem(sys.modules, name, mod)

    module("bankdesk.sources.edgar", "EdgarClient", made["edgar"])
    module("bankdesk.sources.ctgov", "CtgovClient", made["ctgov"])
    module("bankdesk.sources.openfda", "OpenFdaClient", made["openfda"])
    import bankdesk.sources.http as http_mod

    monkeypatch.setattr(http_mod, "PublicHTTP", HTTP)
    return made


def test_cli_pass_and_fail(tmp_path, capsys, fake_clients):
    from bankdesk.checker.cli import main

    good = tmp_path / "brief.json"
    good.write_text(json.dumps(cf.base_brief_dict()))
    out = tmp_path / "out" / "report.json"
    assert main(argparse.Namespace(brief=str(good), sector=None, out=str(out))) == 0
    assert "# Check PASSED" in capsys.readouterr().out
    assert json.loads(out.read_text())["passed"] is True

    d = cf.base_brief_dict()
    fact(d, "F1")["value"] = 1
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(d))
    assert main(argparse.Namespace(brief=str(bad), sector="biotech", out=None)) == 1
    assert "# Check FAILED" in capsys.readouterr().out


def test_cli_invalid_brief_returns_1(tmp_path, capsys, fake_clients):
    from bankdesk.checker.cli import main

    p = tmp_path / "brief.json"
    p.write_text('{"sector": "biotech"}')
    assert main(argparse.Namespace(brief=str(p), sector=None, out=None)) == 1
    assert "can't load brief" in capsys.readouterr().err
