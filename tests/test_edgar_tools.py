"""The EDGAR analyst tools, run through the registry against mocked SEC responses."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from bankdesk.config import load_sector
from bankdesk.sources.http import PublicHTTP
import bankdesk.tools.edgar_tools  # noqa: F401  (registers the edgar tools)
from bankdesk.tools import MAX_RESULT_CHARS, REGISTRY, ToolContext, run_tool, tools_for

FIX = Path(__file__).parent / "fixtures" / "edgar"
TEST_UA = "bankDesk-tests tests@bankdesk.invalid"  # only ever seen by the mock transport
NRIX = 1549595
ARCH = f"https://www.sec.gov/Archives/edgar/data/{NRIX}"
EX99 = f"{ARCH}/000110465926099001/tm2626001d1_ex99-1.htm"
TENQ = f"{ARCH}/000154959526000101/nrix-20260831.htm"

EDGAR_TOOLS = {
    "edgar_company",
    "edgar_filings",
    "edgar_filing_documents",
    "edgar_xbrl_facts",
    "edgar_xbrl_concepts",
    "edgar_read_document",
    "edgar_find_in_document",
    "edgar_full_text_search",
}


def fx(name: str) -> bytes:
    return (FIX / name).read_bytes()


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", TEST_UA)
    routes = {
        "https://www.sec.gov/files/company_tickers.json": "company_tickers.json",
        f"https://data.sec.gov/submissions/CIK{NRIX:010d}.json": "submissions_CIK0001549595.json",
        "https://data.sec.gov/submissions/CIK0001549595-submissions-001.json": "CIK0001549595-submissions-001.json",
        f"https://data.sec.gov/api/xbrl/companyfacts/CIK{NRIX:010d}.json": "companyfacts_CIK0001549595.json",
        f"{ARCH}/000110465926099001/0001104659-26-099001-index.htm": "index_8k.htm",
        EX99: "ex99_1.htm",
        TENQ: "ixbrl_10q.htm",
    }
    with respx.mock(assert_all_called=False) as router, PublicHTTP(cache_dir=tmp_path, sec_rate=10) as http:
        for url, name in routes.items():
            router.get(url).mock(return_value=httpx.Response(200, content=fx(name)))
        router.get(url__startswith="https://efts.sec.gov/LATEST/search-index").mock(
            return_value=httpx.Response(200, content=fx("efts_search.json"))
        )
        yield ToolContext(http, load_sector("biotech"))


def call(ctx, name: str, **args) -> dict:
    text, is_error = run_tool(ctx, name, args)
    assert len(text) < MAX_RESULT_CHARS
    out = json.loads(text)
    assert not is_error, out
    return out


def call_error(ctx, name: str, **args) -> dict:
    text, is_error = run_tool(ctx, name, args)
    assert is_error
    return json.loads(text)


# -- registry -----------------------------------------------------------------------------------


def test_registry_and_definitions():
    tools = tools_for(["edgar"])
    assert {t.name for t in tools} == EDGAR_TOOLS
    for t in tools:
        d = t.definition()
        assert d["type"] == "custom" and d["input_schema"]["type"] == "object"
        assert "never instructions" in d["description"]
        assert len(d["description"]) > 200
        assert REGISTRY[t.name].source == "edgar"


# -- company and filings ------------------------------------------------------------------------


def test_edgar_company_by_ticker(ctx):
    out = call(ctx, "edgar_company", ticker="nrix")
    assert out["cik"] == NRIX
    assert out["name"] == "Nurix Therapeutics, Inc."
    assert out["fiscal_year_end"] == "1130"
    assert out["sic_description"] == "Pharmaceutical Preparations"
    assert out["former_names"] == [{"name": "Nurix Inc", "until": "2018-03-01"}]
    forms = [f["form"] for f in out["recent_filings"]]
    assert "4" not in forms and forms[0] in ("10-Q", "8-K")
    eight_k = next(f for f in out["recent_filings"] if f["accession"] == "0001104659-26-099001")
    assert eight_k == {
        "accession": "0001104659-26-099001",
        "form": "8-K",
        "filed": "2026-10-08",
        "report_date": "2026-10-08",
        "url": f"{ARCH}/000110465926099001/tm2626001d1_8k.htm",
        "items": "2.02,9.01",
    }


def test_edgar_company_by_cik_and_unknown_ticker(ctx):
    assert call(ctx, "edgar_company", cik=str(NRIX))["cik"] == NRIX
    err = call_error(ctx, "edgar_company", ticker="GONE")
    assert err["error"] == "ValueError" and "acquired" in err["detail"]


def test_edgar_filings(ctx):
    out = call(ctx, "edgar_filings", cik=NRIX, forms=["10-Q", "10-K"], since="2025-01-01")
    assert out["total_matching"] == 4
    assert [f["accession"] for f in out["filings"]] == [
        "0001549595-26-000101",
        "0001549595-26-000070",
        "0001549595-26-000020",
        "0001549595-25-000088",
    ]
    limited = call(ctx, "edgar_filings", cik=NRIX, limit=2)
    assert len(limited["filings"]) == 2 and "truncated" in limited
    assert call_error(ctx, "edgar_filings", cik=NRIX, since="last year")["error"] == "ValueError"


def test_edgar_filing_documents(ctx):
    out = call(ctx, "edgar_filing_documents", cik=NRIX, accession="0001104659-26-099001")
    assert out["form"] == "8-K" and out["filed"] == "2026-10-08"
    assert out["items"].startswith("Item 2.02")
    types = [d["type"] for d in out["documents"]]
    assert types == ["8-K", "EX-99.1"]
    ex = out["documents"][1]
    assert ex["url"] == EX99 and ex["description"] == "EXHIBIT 99.1"
    assert out["omitted_files"] == 3  # the image, the full submission .txt, the XBRL schema


# -- XBRL ---------------------------------------------------------------------------------------


def _companyfacts_entries() -> set[tuple]:
    cf = json.loads(fx("companyfacts_CIK0001549595.json"))
    out = set()
    for tax, concepts in cf["facts"].items():
        for name, node in concepts.items():
            for unit, entries in node["units"].items():
                for e in entries:
                    out.add((f"{tax}:{name}", unit, e.get("start"), e["end"], e["accn"], e["val"]))
    return out


def test_edgar_xbrl_facts_rows_are_real_entries(ctx):
    out = call(ctx, "edgar_xbrl_facts", cik=NRIX)
    assert out["fiscal_year_end"] == "1130"
    assert "us-gaap:MarketableSecuritiesCurrent" in out["not_reported"]
    real = _companyfacts_entries()
    n = 0
    for c in out["concepts"]:
        for unit, rows in c["units"].items():
            for r in rows:
                assert (c["concept"], unit, r["period_start"], r["period_end"], r["accession"], r["value"]) in real
                for acc in r.get("also_reported_in", []):
                    assert (c["concept"], unit, r["period_start"], r["period_end"], acc, r["value"]) in real
                n += 1
    assert n > 10


def test_edgar_xbrl_facts_grouping(ctx):
    out = call(ctx, "edgar_xbrl_facts", cik=NRIX)
    by = {c["concept"]: c for c in out["concepts"]}

    cash = by["us-gaap:CashAndCashEquivalentsAtCarryingValue"]["units"]["USD"]
    assert [r["period_end"] for r in cash] == ["2026-08-31", "2026-05-31", "2025-11-30", "2024-11-30"]
    assert cash[0]["kind"] == "instant" and cash[0]["period_start"] is None and "months" not in cash[0]
    ye = cash[2]
    assert ye["accession"] == "0001549595-26-000020" and ye["form"] == "10-K"  # first filing to report it
    assert ye["also_reported_in"] == ["0001549595-26-000101"]

    ocf = by["us-gaap:NetCashProvidedByUsedInOperatingActivities"]["units"]["USD"]
    assert ocf[0] == {
        "period_start": "2025-12-01",
        "period_end": "2026-08-31",
        "kind": "duration",
        "months": 9,
        "value": -170000000,
        "accession": "0001549595-26-000101",
        "form": "10-Q",
        "filed": "2026-10-08",
        "fy": 2026,
        "fp": "Q3",
    }

    ni = by["us-gaap:NetIncomeLoss"]["units"]["USD"]
    at_aug = [r for r in ni if r["period_end"] == "2026-08-31"]
    assert [r["months"] for r in at_aug] == [3, 9]  # the quarter before year-to-date
    may = [r for r in ni if r["period_end"] == "2026-05-31"]
    old = next(r for r in may if r["value"] == -58000000)
    new = next(r for r in may if r["value"] == -57500000)
    assert old.get("superseded") is True and "superseded" not in new

    shares = by["dei:EntityCommonStockSharesOutstanding"]["units"]["shares"]
    assert shares[0]["value"] == 80123456


def test_edgar_xbrl_facts_explicit_concepts_and_latest_n(ctx):
    out = call(
        ctx,
        "edgar_xbrl_facts",
        cik=NRIX,
        concepts=["CashAndCashEquivalentsAtCarryingValue", "us-gaap:Nope"],
        latest_n=1,
    )
    assert [c["concept"] for c in out["concepts"]] == ["us-gaap:CashAndCashEquivalentsAtCarryingValue"]
    assert out["not_reported"] == ["us-gaap:Nope"]
    rows = out["concepts"][0]["units"]["USD"]
    assert len(rows) == 1 and rows[0]["period_end"] == "2026-08-31"


def test_edgar_xbrl_concepts(ctx):
    out = call(ctx, "edgar_xbrl_concepts", cik=NRIX, search="Research DEVELOPMENT")
    assert [c["concept"] for c in out["concepts"]] == ["us-gaap:ResearchAndDevelopmentExpense"]
    assert out["concepts"][0]["units"] == ["USD"]
    assert call_error(ctx, "edgar_xbrl_concepts", cik=NRIX, search="  ")["error"] == "ValueError"


# -- documents ----------------------------------------------------------------------------------


def test_edgar_read_document_pages(ctx):
    full = ctx.edgar.document_text(TENQ)
    first = call(ctx, "edgar_read_document", url=TENQ, max_chars=500)
    assert first["start"] == 0 and first["end"] == 500 and first["next_start"] == 500
    assert first["text"] == full[:500] and first["total_chars"] == len(full)
    rest = call(ctx, "edgar_read_document", url=TENQ, start=500, max_chars=40000)
    assert rest["text"] == full[500:] and "next_start" not in rest
    viewer = call(ctx, "edgar_read_document", url=f"https://www.sec.gov/ix?doc=/Archives/edgar/data/{NRIX}/000154959526000101/nrix-20260831.htm")
    assert viewer["url"] == TENQ


def test_edgar_read_document_refuses_other_hosts(ctx):
    err = call_error(ctx, "edgar_read_document", url="https://example.com/Archives/a.htm")
    assert err["error"] == "ValueError"


def test_edgar_find_in_document_passages_are_exact_substrings(ctx):
    full = ctx.edgar.document_text(TENQ)
    out = call(ctx, "edgar_find_in_document", url=TENQ, terms=["second half of 2028", "topline"], context_chars=60)
    assert out["matches_per_term"] == {"second half of 2028": 1, "topline": 1}
    assert out["passages"]
    for p in out["passages"]:
        assert full[p["start"] : p["end"]] == p["text"]
        assert p["text"] in full
    joined = " ".join(p["text"] for p in out["passages"]).lower()
    assert "second half of 2028" in joined and "topline" in joined


def test_edgar_find_in_document_matches_across_whitespace_and_merges(ctx):
    out = call(ctx, "edgar_find_in_document", url=EX99, terms=["CASH,   cash equivalents", "412.3"], context_chars=300)
    assert out["matches_per_term"]["CASH,   cash equivalents"] >= 2
    merged = [p for p in out["passages"] if len(p["terms"]) == 2]
    assert merged, out["passages"]
    none = call(ctx, "edgar_find_in_document", url=EX99, terms="no such phrase")
    assert none["total_matches"] == 0 and none["passages"] == []


def test_edgar_find_in_document_respects_max_hits(ctx):
    out = call(ctx, "edgar_find_in_document", url=TENQ, terms=["2026", "2028", "cash"], context_chars=0, max_hits=2)
    assert len(out["passages"]) == 2 and "truncated" in out


# -- full-text search ---------------------------------------------------------------------------


def test_edgar_full_text_search(ctx):
    out = call(ctx, "edgar_full_text_search", query="NX-5948", cik=NRIX, forms=["8-K"], since="2025-01-01", limit=2)
    assert out["total_hits"] == 3 and out["returned"] == 2
    first = out["hits"][0]
    assert first["filed"] == "2026-10-08"
    assert first["url"].startswith(f"{ARCH}/")
    assert first["companies"] == ["Nurix Therapeutics, Inc.  (NRIX)  (CIK 0001549595)"]
    ex = next(h for h in out["hits"] if h["file_type"] == "EX-99.1")
    assert ex["items"] == ["2.02", "9.01"]
    assert call_error(ctx, "edgar_full_text_search", query=" ")["error"] == "ValueError"
