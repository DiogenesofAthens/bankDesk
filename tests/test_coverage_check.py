"""bankdesk verify-coverage against mocked SEC responses."""

from __future__ import annotations

import json
from argparse import Namespace
from datetime import date
from pathlib import Path

import httpx
import pytest
import respx

from bankdesk import coverage_check
from bankdesk.sources.http import PublicHTTP

FIX = Path(__file__).parent / "fixtures" / "edgar"
TEST_UA = "bankDesk-tests tests@bankdesk.invalid"  # only ever seen by the mock transport
NRIX, IRON, GONE = 1549595, 1816613, 1111111
TODAY = date(2026, 11, 30)


def fx(name: str) -> bytes:
    return (FIX / name).read_bytes()


def submissions(cik: int, name: str, fye: str, rows: list[tuple[str, str, str, str]]) -> dict:
    """A minimal submissions document: rows are (accession, form, filed, report_date)."""
    return {
        "cik": str(cik),
        "name": name,
        "tickers": [],
        "exchanges": [],
        "sic": "2834",
        "sicDescription": "Pharmaceutical Preparations",
        "fiscalYearEnd": fye,
        "filings": {
            "recent": {
                "accessionNumber": [r[0] for r in rows],
                "form": [r[1] for r in rows],
                "filingDate": [r[2] for r in rows],
                "reportDate": [r[3] for r in rows],
                "primaryDocument": ["doc.htm" for _ in rows],
                "primaryDocDescription": [r[1] for r in rows],
                "items": ["" for _ in rows],
            },
            "files": [],
        },
    }


COVERAGE = """\
sector: biotech
companies:
  - ticker: NRIX
    name: Nurix Therapeutics
    cik: 1549595
  - ticker: IRON
    name: Disc Medicine
    cik: 999
  - ticker: GONE
    name: Acquired Bio
    cik: 1111111
alternates:
  - ticker: PRAX
    name: Praxis Precision Medicines
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", TEST_UA)
    monkeypatch.setattr(coverage_check, "_today", lambda: TODAY)
    monkeypatch.setattr(coverage_check, "PublicHTTP", lambda: PublicHTTP(cache_dir=tmp_path / "cache", sec_rate=10))
    cov = tmp_path / "coverage.yaml"
    cov.write_text(COVERAGE)
    return tmp_path, cov


def mock_sec(router):
    sub = lambda cik: f"https://data.sec.gov/submissions/CIK{cik:010d}.json"  # noqa: E731
    facts = lambda cik: f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"  # noqa: E731
    router.get("https://www.sec.gov/files/company_tickers.json").mock(
        return_value=httpx.Response(200, content=fx("company_tickers.json"))
    )
    router.get(sub(NRIX)).mock(return_value=httpx.Response(200, content=fx("submissions_CIK0001549595.json")))
    router.get("https://data.sec.gov/submissions/CIK0001549595-submissions-001.json").mock(
        return_value=httpx.Response(200, content=fx("CIK0001549595-submissions-001.json"))
    )
    router.get(facts(NRIX)).mock(return_value=httpx.Response(200, content=fx("companyfacts_CIK0001549595.json")))
    router.get(sub(IRON)).mock(
        return_value=httpx.Response(
            200,
            json=submissions(
                IRON, "Disc Medicine, Inc.", "1231",
                [("0001816613-26-000090", "10-Q", "2026-11-05", "2026-09-30"),
                 ("0001816613-26-000010", "10-K", "2026-02-26", "2025-12-31")],
            ),
        )
    )
    router.get(facts(IRON)).mock(return_value=httpx.Response(404))
    router.get(sub(GONE)).mock(
        return_value=httpx.Response(
            200,
            json=submissions(
                GONE, "Acquired Bio, Inc.", "1231",
                [("0001111111-25-000030", "10-Q", "2025-08-07", "2025-06-30"),
                 ("0001111111-25-000040", "15-12B", "2025-10-01", "")],
            ),
        )
    )
    router.get(facts(GONE)).mock(
        return_value=httpx.Response(
            200,
            json={"cik": GONE, "entityName": "Acquired Bio, Inc.", "facts": {"us-gaap": {
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": {"label": "x", "units": {"USD": [
                    {"end": "2025-06-30", "val": 12500000, "accn": "0001111111-25-000030", "fy": 2025, "fp": "Q2",
                     "form": "10-Q", "filed": "2025-08-07"}]}}}}},
        )
    )
    router.get(sub(1689548)).mock(
        return_value=httpx.Response(
            200,
            json=submissions(1689548, "Praxis Precision Medicines, Inc.", "1231",
                             [("0001689548-26-000050", "10-Q", "2026-11-04", "2026-09-30")]),
        )
    )
    router.get(facts(1689548)).mock(
        return_value=httpx.Response(200, json={"cik": 1689548, "entityName": "Praxis", "facts": {"us-gaap": {}}})
    )


def test_verify_coverage_report(env, capsys):
    tmp_path, cov = env
    out_path = tmp_path / "out" / "report.md"
    with respx.mock() as router:
        mock_sec(router)
        code = coverage_check.main(Namespace(sector="biotech", coverage=str(cov), out=str(out_path)))
    assert code == 1  # flags present
    report = capsys.readouterr().out
    assert out_path.read_text() == report

    nrix = next(ln for ln in report.splitlines() if ln.startswith("| NRIX |"))
    assert "| 1549595 | Nurix Therapeutics, Inc. | Nov 30 | 2834 Pharmaceutical Preparations |" in nrix
    assert "10-Q filed 2026-10-08 (period 2026-08-31)" in nrix
    assert "10-K filed 2026-01-28 (period 2025-11-30)" in nrix
    assert "| 53 |" in nrix  # days since 2026-10-08
    assert "61.2M USD at 2026-08-31 (CashAndCashEquivalentsAtCarryingValue, 10-Q filed 2026-10-08)" in nrix
    assert nrix.endswith("| ok |")

    iron = next(ln for ln in report.splitlines() if ln.startswith("| IRON |"))
    assert "CIK mismatch: file has 999, SEC ticker map has 1816613" in iron
    assert "no XBRL company facts" in iron and "| none |" in iron

    gone = next(ln for ln in report.splitlines() if ln.startswith("| GONE |"))
    assert "ticker not found" in gone
    assert "| 1111111 | Acquired Bio, Inc. |" in gone  # still reported from the file's CIK
    assert "not filing: last periodic report 480 days ago" in gone
    assert "deregistration: 15-12B filed 2025-10-01" in gone

    assert "## Alternates" in report
    prax = next(ln for ln in report.splitlines() if ln.startswith("| PRAX |"))
    assert "yes; no cash concept reported" in prax and prax.endswith("| ok |")
    assert "## Flags" in report and "- **GONE** (Acquired Bio)" in report


def test_verify_coverage_stops_without_sec_contact(env, monkeypatch, capsys):
    _, cov = env
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    with respx.mock() as router:  # no routes: any request would fail the test
        code = coverage_check.main(Namespace(sector="biotech", coverage=str(cov), out=None))
        assert not router.calls
    assert code == 2
    assert "SEC_USER_AGENT is not set" in capsys.readouterr().out


def test_verify_coverage_stops_on_sec_403(env, capsys):
    _, cov = env
    with respx.mock() as router:
        route = router.get("https://www.sec.gov/files/company_tickers.json").mock(
            return_value=httpx.Response(403, text="blocked")
        )
        code = coverage_check.main(Namespace(sector="biotech", coverage=str(cov), out=None))
        assert route.call_count == 1  # one refusal, then nothing more
    assert code == 2
    assert "SEC refused access (403)" in capsys.readouterr().out


def test_latest_cash_picks_newest_instant():
    cf = json.loads(fx("companyfacts_CIK0001549595.json"))
    concept, entry = coverage_check.latest_cash(cf, coverage_check.DEFAULT_CASH_CONCEPTS)
    assert concept == "us-gaap:CashAndCashEquivalentsAtCarryingValue"
    assert entry["end"] == "2026-08-31" and entry["val"] == 61234000
