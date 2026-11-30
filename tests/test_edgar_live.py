"""Live checks against SEC EDGAR. Run with `uv run pytest -m live tests/test_edgar_live.py`.

Skipped unless SEC_USER_AGENT is configured in .env. Every request goes through PublicHTTP
(declared User-Agent, 5 req/s across all SEC hosts, stop on 403).
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from bankdesk.config import load_sector
from bankdesk.settings import MissingSetting, sec_user_agent
from bankdesk.sources.edgar import EdgarClient
from bankdesk.sources.http import PublicHTTP
import bankdesk.tools.edgar_tools  # noqa: F401  (registers the edgar tools)
from bankdesk.tools import MAX_RESULT_CHARS, ToolContext, run_tool

pytestmark = pytest.mark.live

COMPANIES = {"IRON": "1231", "PRAX": "1231", "NRIX": "1130"}  # ticker -> fiscal year end


def _configured() -> bool:
    try:
        sec_user_agent()
        return True
    except MissingSetting:
        return False


@pytest.fixture(scope="module")
def ctx():
    if not _configured():
        pytest.skip("SEC_USER_AGENT is not configured in .env; no SEC request is made without it")
    with PublicHTTP() as http:
        yield ToolContext(http, load_sector("biotech"))


def call(ctx, name: str, **args) -> dict:
    text, is_error = run_tool(ctx, name, args)
    assert len(text) < MAX_RESULT_CHARS
    out = json.loads(text)
    assert not is_error, out
    return out


@pytest.mark.parametrize("ticker", sorted(COMPANIES))
def test_company_profile_and_filings(ctx, ticker):
    out = call(ctx, "edgar_company", ticker=ticker)
    assert out["cik"] and ticker in out["tickers"]
    assert out["fiscal_year_end"] == COMPANIES[ticker]
    forms = {f["form"] for f in out["recent_filings"]}
    assert "10-Q" in forms or "10-K" in forms
    for f in out["recent_filings"]:
        assert f["url"].startswith(f"https://www.sec.gov/Archives/edgar/data/{out['cik']}/")


@pytest.mark.parametrize("ticker", sorted(COMPANIES))
def test_xbrl_rows_are_companyfacts_entries(ctx, ticker):
    edgar: EdgarClient = ctx.edgar
    cik = edgar.cik_for_ticker(ticker)
    out = call(ctx, "edgar_xbrl_facts", cik=cik)
    cf = edgar.company_facts(cik)
    real = set()
    for tax, concepts in cf["facts"].items():
        for name, node in concepts.items():
            for unit, entries in node["units"].items():
                for e in entries:
                    real.add((f"{tax}:{name}", unit, e.get("start"), e["end"], e["accn"], e["val"]))
    rows = 0
    for c in out["concepts"]:
        for unit, rs in c["units"].items():
            for r in rs:
                assert (c["concept"], unit, r["period_start"], r["period_end"], r["accession"], r["value"]) in real
                rows += 1
    assert rows > 0
    assert any(c["concept"] == "us-gaap:NetCashProvidedByUsedInOperatingActivities" for c in out["concepts"])


def test_latest_10q_text_reads_cleanly(ctx):
    edgar: EdgarClient = ctx.edgar
    cik = edgar.cik_for_ticker("NRIX")
    tenq = edgar.filings(cik, forms={"10-Q"})[0]
    text = edgar.document_text(tenq.url)
    assert len(text) > 20_000
    assert "QUARTERLY REPORT" in text.upper()
    assert "ix:header" not in text and "xbrli:" not in text
    found = call(ctx, "edgar_find_in_document", url=tenq.url, terms=["cash equivalents"], context_chars=200)
    assert found["passages"]
    for p in found["passages"]:
        assert text[p["start"] : p["end"]] == p["text"]


def test_8k_press_release_found_and_read(ctx):
    edgar: EdgarClient = ctx.edgar
    cik = edgar.cik_for_ticker("IRON")
    eight_ks = [f for f in edgar.filings(cik, forms={"8-K"}, since=date.today() - timedelta(days=730)) if "9.01" in f.items]
    assert eight_ks
    for f in eight_ks[:5]:
        docs = call(ctx, "edgar_filing_documents", cik=cik, accession=f.accession)
        ex = next((d for d in docs["documents"] if d["type"].startswith("EX-99")), None)
        if ex:
            page = call(ctx, "edgar_read_document", url=ex["url"], max_chars=3000)
            assert page["total_chars"] > 500 and page["text"].strip()
            return
    pytest.fail("no EX-99 exhibit in the last five 8-Ks with item 9.01")


def test_full_text_search_newest_first(ctx):
    edgar: EdgarClient = ctx.edgar
    cik = edgar.cik_for_ticker("PRAX")
    out = call(ctx, "edgar_full_text_search", query="Praxis Precision Medicines", cik=cik, since="2025-01-01", limit=10)
    assert out["hits"]
    filed = [h["filed"] for h in out["hits"]]
    assert filed == sorted(filed, reverse=True)
    assert all(h["url"].startswith("https://www.sec.gov/Archives/edgar/data/") for h in out["hits"])
