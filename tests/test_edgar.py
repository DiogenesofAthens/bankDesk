"""EdgarClient and html_to_text against mocked SEC responses (fixtures in the real formats).

No request leaves the machine: respx intercepts every httpx call and fails on any unmocked one.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from bankdesk.sources import Filing, FtsHit
from bankdesk.sources.edgar import (
    EdgarClient,
    canonical_document_url,
    normalize_accession,
    parse_filing_index,
)
from bankdesk.sources.http import PublicHTTP, SECAccessBlocked
from bankdesk.text import html_to_text, normalize, normalize_for_match

FIX = Path(__file__).parent / "fixtures" / "edgar"
TEST_UA = "bankDesk-tests tests@bankdesk.invalid"  # only ever seen by the mock transport

NRIX = 1549595
TICKERS = "https://www.sec.gov/files/company_tickers.json"
SUB = f"https://data.sec.gov/submissions/CIK{NRIX:010d}.json"
SUB_OLD = "https://data.sec.gov/submissions/CIK0001549595-submissions-001.json"
FACTS = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{NRIX:010d}.json"
ARCH = f"https://www.sec.gov/Archives/edgar/data/{NRIX}"
INDEX_8K = f"{ARCH}/000110465926099001/0001104659-26-099001-index.htm"
EX99 = f"{ARCH}/000110465926099001/tm2626001d1_ex99-1.htm"
TENQ = f"{ARCH}/000154959526000101/nrix-20260831.htm"
FTS = "https://efts.sec.gov/LATEST/search-index"


def fx(name: str) -> bytes:
    return (FIX / name).read_bytes()


@pytest.fixture
def http(tmp_path, monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", TEST_UA)
    with PublicHTTP(cache_dir=tmp_path, sec_rate=10) as h:
        yield h


@pytest.fixture
def sec():
    with respx.mock(assert_all_called=False) as router:
        router.get(TICKERS).mock(return_value=httpx.Response(200, content=fx("company_tickers.json")))
        router.get(SUB).mock(return_value=httpx.Response(200, content=fx("submissions_CIK0001549595.json")))
        router.get(SUB_OLD).mock(
            return_value=httpx.Response(200, content=fx("CIK0001549595-submissions-001.json"))
        )
        router.get(FACTS).mock(return_value=httpx.Response(200, content=fx("companyfacts_CIK0001549595.json")))
        router.get(INDEX_8K).mock(
            return_value=httpx.Response(200, content=fx("index_8k.htm"), headers={"content-type": "text/html"})
        )
        router.get(EX99).mock(
            return_value=httpx.Response(200, content=fx("ex99_1.htm"), headers={"content-type": "text/html"})
        )
        router.get(TENQ).mock(
            return_value=httpx.Response(200, content=fx("ixbrl_10q.htm"), headers={"content-type": "text/html"})
        )
        router.get(url__startswith=FTS).mock(return_value=httpx.Response(200, content=fx("efts_search.json")))
        yield router


@pytest.fixture
def edgar(http):
    return EdgarClient(http)


# -- identity and caching ------------------------------------------------------------------------


def test_requests_carry_declared_user_agent(edgar, sec):
    edgar.cik_for_ticker("NRIX")
    req = sec.calls.last.request
    assert req.headers["User-Agent"] == TEST_UA


def test_cik_for_ticker(edgar, sec):
    assert edgar.cik_for_ticker("NRIX") == NRIX
    assert edgar.cik_for_ticker("iron") == 1816613
    assert edgar.cik_for_ticker("$PRAX") == 1689548
    assert edgar.cik_for_ticker("BRK.B") == 1067983
    assert edgar.cik_for_ticker("NOPE") is None
    assert sec.routes[0].call_count == 1  # the ticker map is cached (7 days)
    assert edgar.ticker_entry(NRIX) == {"title": "Nurix Therapeutics, Inc.", "tickers": ["NRIX"]}


def test_default_cache_and_forced_refresh(edgar, sec):
    route = sec.routes[1]  # submissions
    edgar.submissions(NRIX)
    edgar.submissions(NRIX)
    assert route.call_count == 1
    edgar.submissions(NRIX, max_age=timedelta(0))  # the checker's live re-read
    assert route.call_count == 2


def test_sec_403_stops_all_sec_traffic(edgar):
    with respx.mock() as router:
        route = router.get(SUB).mock(return_value=httpx.Response(403, text="Request Rate Threshold Exceeded"))
        with pytest.raises(SECAccessBlocked):
            edgar.submissions(NRIX)
        with pytest.raises(SECAccessBlocked):
            edgar.company_facts(NRIX)
        assert route.call_count == 1  # no retry, and nothing after the block


# -- submissions and filings ------------------------------------------------------------------


def test_filings_recent_only_when_since_is_inside_recent(edgar, sec):
    rows = edgar.filings(NRIX, since=date(2026, 1, 1))
    assert sec.routes[2].call_count == 0  # older page not fetched
    assert [f.filed for f in rows] == sorted((f.filed for f in rows), reverse=True)
    assert all(f.filed >= date(2026, 1, 1) for f in rows)


def test_filings_fetch_older_pages_when_needed(edgar, sec):
    rows = edgar.filings(NRIX, forms={"10-Q"}, since=date(2025, 1, 1))
    assert sec.routes[2].call_count == 1
    assert [f.accession for f in rows] == [
        "0001549595-26-000101",
        "0001549595-26-000070",
        "0001549595-25-000088",  # from the older page
    ]
    all_rows = edgar.filings(NRIX)  # since=None: everything
    assert any(f.form == "S-1" for f in all_rows)


def test_filing_fields(edgar, sec):
    rows = edgar.filings(NRIX)
    eight_k = next(f for f in rows if f.accession == "0001104659-26-099001")
    assert isinstance(eight_k, Filing)
    assert eight_k.form == "8-K"
    assert eight_k.items == "2.02,9.01"
    assert eight_k.report_date == date(2026, 10, 8)
    assert eight_k.url == f"{ARCH}/000110465926099001/tm2626001d1_8k.htm"
    form4 = next(f for f in rows if f.form == "4")
    assert form4.report_date is None
    tenk = next(f for f in rows if f.form == "10-K")
    assert tenk.report_date == date(2025, 11, 30) and tenk.description == "10-K"


def test_recent_filings(edgar, sec):
    rows = edgar.recent_filings(NRIX)
    assert len(rows) == 6 and sec.routes[2].call_count == 0


def test_company_facts_raw(edgar, sec):
    cf = edgar.company_facts(NRIX)
    assert cf["entityName"] == "Nurix Therapeutics, Inc."
    assert "CashAndCashEquivalentsAtCarryingValue" in cf["facts"]["us-gaap"]


# -- filing index -------------------------------------------------------------------------------


def test_filing_documents(edgar, sec):
    docs = edgar.filing_documents(NRIX, "0001104659-26-099001")
    by_type = {d["type"]: d for d in docs}
    assert by_type["8-K"]["url"] == f"{ARCH}/000110465926099001/tm2626001d1_8k.htm"  # ix viewer unwrapped
    assert by_type["8-K"]["name"] == "tm2626001d1_8k.htm"
    assert by_type["EX-99.1"]["url"] == EX99
    assert by_type["EX-99.1"]["description"] == "EXHIBIT 99.1"
    assert by_type["EX-99.1"]["size"] == 98765
    assert by_type["EX-101.SCH"]["table"] == "Data Files"
    txt = next(d for d in docs if d["name"].endswith(".txt"))
    assert txt["type"] == "" and txt["seq"] is None


def test_filing_index_header(edgar, sec):
    idx = edgar.filing_index(NRIX, "000110465926099001")  # undashed accession works too
    assert idx["form"] == "8-K"
    assert idx["accession"] == "0001104659-26-099001"
    assert idx["info"]["Filing Date"] == "2026-10-08"
    assert idx["info"]["Period of Report"] == "2026-10-08"
    assert idx["info"]["Items"].startswith("Item 2.02: Results of Operations")
    assert idx["url"] == INDEX_8K


def test_parse_filing_index_without_tables():
    assert parse_filing_index("<html><body>nothing</body></html>")["documents"] == []


def test_normalize_accession():
    assert normalize_accession("000110465926099001") == "0001104659-26-099001"
    assert normalize_accession("0001104659-26-099001") == "0001104659-26-099001"
    with pytest.raises(ValueError):
        normalize_accession("12-34")


# -- documents ----------------------------------------------------------------------------------


def test_document_url_rules():
    assert canonical_document_url(f"http://www.sec.gov/Archives/edgar/data/1/2/a.htm") == (
        "https://www.sec.gov/Archives/edgar/data/1/2/a.htm"
    )
    assert canonical_document_url("https://www.sec.gov/ix?doc=/Archives/edgar/data/1/2/a.htm") == (
        "https://www.sec.gov/Archives/edgar/data/1/2/a.htm"
    )
    for bad in (
        "https://example.com/Archives/edgar/data/1/2/a.htm",
        "https://data.sec.gov/submissions/CIK0000000001.json",
        "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
        "file:///etc/passwd",
        "https://www.sec.gov/Archives/../cgi-bin/browse-edgar",
    ):
        with pytest.raises(ValueError):
            canonical_document_url(bad)


def test_document_text_rejects_other_hosts(edgar):
    with pytest.raises(ValueError):
        edgar.document_text("https://evil.example/Archives/x.htm")


def test_document_text_html_and_memo(edgar, sec):
    text = edgar.document_text(EX99)
    assert "Cash, cash equivalents and marketable securities were $412.3 million as of August 31, 2026." in text
    assert edgar.document_text(f"https://www.sec.gov/ix?doc=/Archives/edgar/data/{NRIX}/000110465926099001/tm2626001d1_ex99-1.htm") == text


def test_document_text_txt_passthrough_and_pdf_refused(edgar):
    url_txt = f"{ARCH}/000110465926099001/0001104659-26-099001.txt"
    url_pdf = f"{ARCH}/000110465926099001/deck.pdf"
    with respx.mock() as router:
        router.get(url_txt).mock(return_value=httpx.Response(200, content=b"<SEC-DOCUMENT>\nraw  text\n"))
        router.get(url_pdf).mock(return_value=httpx.Response(200, content=b"%PDF-1.4"))
        assert edgar.document_text(url_txt) == "<SEC-DOCUMENT>\nraw  text\n"
        with pytest.raises(ValueError):
            edgar.document_text(url_pdf)


# -- full-text search ---------------------------------------------------------------------------


def test_full_text_search_params_and_order(edgar, sec):
    hits = edgar.full_text_search(
        "NX-5948", ciks=[NRIX], forms=["8-K", "10-Q"], start=date(2025, 1, 1), end=date(2026, 11, 30)
    )
    req = sec.calls.last.request
    params = dict(req.url.params)
    assert params["q"] == '"NX-5948"'
    assert params["ciks"] == "0001549595"
    assert params["forms"] == "8-K,10-Q"
    assert params["dateRange"] == "custom"
    assert params["startdt"] == "2025-01-01" and params["enddt"] == "2026-11-30"
    assert req.headers["User-Agent"] == TEST_UA

    assert all(isinstance(h, FtsHit) for h in hits)
    assert [h.filed for h in hits] == sorted((h.filed for h in hits), reverse=True)
    newest = hits[0]
    assert newest.filed == date(2026, 10, 8)
    ex = next(h for h in hits if h.accession == "0001104659-25-120000")
    assert ex.document == "tm2531000d1_ex99-1.htm"
    assert ex.url == f"{ARCH}/000110465925120000/tm2531000d1_ex99-1.htm"
    assert ex.ciks == (NRIX,) and ex.form == "8-K"


def test_full_text_search_keeps_operator_queries(edgar, sec):
    edgar.full_text_search('"PDUFA" OR "target action date"')
    assert dict(sec.calls.last.request.url.params)["q"] == '"PDUFA" OR "target action date"'


def test_full_text_search_pages(edgar):
    page = json.loads(fx("efts_search.json"))
    page["hits"]["total"]["value"] = 150
    page["hits"]["hits"] = (page["hits"]["hits"] * 34)[:100]  # a full page
    page2 = json.loads(fx("efts_search.json"))
    page2["hits"]["total"]["value"] = 150
    with respx.mock() as router:
        route = router.get(url__startswith=FTS).mock(
            side_effect=[httpx.Response(200, json=page), httpx.Response(200, json=page2)]
        )
        hits, total, complete = edgar.search_hits("x", max_pages=2)
        assert route.call_count == 2
        assert dict(route.calls[1].request.url.params)["from"] == "100"
        assert total == 150 and complete is False  # 103 fetched of 150 reported


# -- html_to_text -------------------------------------------------------------------------------


def test_html_to_text_inline_xbrl_10q():
    text = html_to_text(fx("ixbrl_10q.htm"))
    # hidden ix:header content is gone
    assert "DocumentFiscalPeriodFocus" not in text and "0001549595" not in text
    assert "false" not in text
    lines = text.split("\n")
    assert "UNITED STATES" in lines and "SECURITIES AND EXCHANGE COMMISSION" in lines
    assert "For the quarterly period ended August 31, 2026" in lines
    assert "As of October 1, 2026, the registrant had 80,123,456 shares of common stock outstanding." in lines
    assert "August 31, 2026 | November 30, 2025" in lines
    assert "Cash and cash equivalents | $61,234 | $80,000" in lines
    assert "Net loss | $(60,000) | $(57,500)" in lines
    # a sentence split across source lines stays on one line; the footnote marker is set off
    assert any(
        ln.startswith("We believe that our existing cash")
        and "planned operating expenses and capital expenditure requirements into the second half of 2028. 1" in ln
        for ln in lines
    )
    # a bullet row (layout table) is just its text
    assert "We expect to report topline data from the Phase 2 trial of NX-5948 in the first half of 2027 (2)." in lines
    assert "The company's fiscal year ends November 30." in lines


def test_html_to_text_press_release():
    text = html_to_text(fx("ex99_1.htm"))
    lines = text.split("\n")
    assert "must not appear" not in text and "Exhibit 99.1</title>" not in text
    assert "Nurix Therapeutics Reports Financial Results for the Third Quarter of Fiscal 2026" in lines
    assert (
        "SAN FRANCISCO, Oct. 8, 2026 - Nurix Therapeutics, Inc. (Nasdaq: NRIX) today reported financial "
        "results for the three months ended August 31, 2026." in lines
    )
    assert "Cash, cash equivalents and marketable securities were $412.3 million as of August 31, 2026." in lines
    assert "Selected Balance Sheet Data" in lines
    assert "Cash, cash equivalents and marketable securities | $412,345" in lines
    assert "Operating margin | (12.5)%" in lines


def test_html_to_text_quotes_tie_through_normalize():
    text = html_to_text(fx("ex99_1.htm"))
    quote = "Research and development expenses were $55.0 million for the third quarter of fiscal 2026."
    assert normalize_for_match(quote) in normalize_for_match(text)
    # every line is already normalize()d
    assert all(normalize(ln) == ln for ln in text.split("\n"))


def test_html_to_text_xml_declaration_as_str():
    raw = fx("ixbrl_10q.htm").decode()
    assert raw.startswith("<?xml")
    assert html_to_text(raw) == html_to_text(fx("ixbrl_10q.htm"))


def test_html_to_text_cp1252_bytes():
    assert html_to_text(b"<p>The Company\x92s cash</p>") == "The Company's cash"


def test_html_to_text_deep_nesting():
    # deeper than Python's default recursion limit (1000); the walk is iterative
    raw = "<html><body>" + "<div>" * 1500 + "deep text" + "</div>" * 1500 + "</body></html>"
    assert html_to_text(raw) == "deep text"


def test_html_to_text_pre_and_empty():
    assert html_to_text("<pre>line one\nline two</pre>") == "line one\nline two"
    assert html_to_text("") == "" and html_to_text("   ") == ""


def test_html_to_text_display_none_with_spaces():
    assert html_to_text('<p>shown</p><div style="DISPLAY: none">hidden</div>') == "shown"
