"""SEC EDGAR: the ticker map, submissions, XBRL company facts, filing indexes, documents and
full-text search.

Every request goes through PublicHTTP, which declares the SEC_USER_AGENT, keeps all SEC hosts
under one 5 req/s limit, caches on disk and stops on a 403. This module never builds headers
or talks to the network itself.

How the pieces fit, in plain terms:

- **Ticker map** (www.sec.gov/files/company_tickers.json): ticker -> CIK, the company's
  permanent SEC id. An acquired company drops out of the map.
- **Submissions** (data.sec.gov/submissions/CIK##########.json): the company profile plus its
  filings as parallel columns. The recent list holds the last year or 1,000 filings; older
  filings live on extra pages, fetched only when a caller asks for dates that far back.
- **Company facts** (data.sec.gov/api/xbrl/companyfacts/...): every XBRL value the company
  has filed, keyed by concept and unit, each entry naming the filing (accession) it came from.
  The checker ties an XBRL fact to exactly one of these entries.
- **Filing index** ({accession}-index.htm): the table of documents in a filing with their
  EDGAR types (10-Q, EX-99.1 ...). The folder's index.json has no types, so we parse the page.
- **Documents**: filings on www.sec.gov/Archives, turned into visible text by html_to_text.
- **Full-text search** (efts.sec.gov/LATEST/search-index): which documents mention a phrase.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from datetime import date, timedelta
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

from lxml import html as lxml_html

from bankdesk.sources import Filing, FtsHit
from bankdesk.sources.http import PublicHTTP
from bankdesk.text import html_to_text, normalize

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SUBMISSIONS_PAGE_URL = "https://data.sec.gov/submissions/{name}"
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
ARCHIVES_ROOT = "https://www.sec.gov/Archives/edgar/data/"
FTS_URL = "https://efts.sec.gov/LATEST/search-index"

# Default cache ages when a caller doesn't pass max_age. The checker passes timedelta(0).
TTL_TICKERS = timedelta(days=7)
TTL_SUBMISSIONS = timedelta(hours=1)
TTL_COMPANYFACTS = timedelta(hours=6)
TTL_ARCHIVE = timedelta(days=30)  # filed documents are immutable
TTL_FTS = timedelta(hours=1)

FTS_PAGE_SIZE = 100  # efts returns at most 100 hits per request
FTS_MAX_PAGES = 3  # bounds one search to 3 requests (300 hits)

_ACCESSION_DIGITS = re.compile(r"^\d{18}$")


class _Default:
    """Sentinel: the caller didn't pass max_age, so use this source's default."""

    def __repr__(self) -> str:
        return "DEFAULT"


DEFAULT: Any = _Default()


def _age(max_age: Any, default: timedelta) -> timedelta | None:
    return default if isinstance(max_age, _Default) else max_age


def normalize_accession(accession: str) -> str:
    """'000181661324000050' or '0001816613-24-000050' -> '0001816613-24-000050'."""
    digits = re.sub(r"[^0-9]", "", str(accession))
    if not _ACCESSION_DIGITS.match(digits):
        raise ValueError(f"not an EDGAR accession number: {accession!r}")
    return f"{digits[:10]}-{digits[10:12]}-{digits[12:]}"


def archive_url(cik: int, accession: str, filename: str) -> str:
    acc = normalize_accession(accession).replace("-", "")
    return f"{ARCHIVES_ROOT}{int(cik)}/{acc}/{filename}"


def index_url(cik: int, accession: str) -> str:
    acc = normalize_accession(accession)
    return archive_url(cik, acc, f"{acc}-index.htm")


def canonical_document_url(url: str) -> str:
    """Validate a filing document URL and return its canonical https Archives form.

    Only www.sec.gov/Archives/ paths are allowed. The inline-XBRL viewer form
    (www.sec.gov/ix?doc=/Archives/...) is unwrapped to the document itself.
    """
    p = urlparse(url.strip())
    if p.scheme not in ("http", "https") or (p.hostname or "").lower() != "www.sec.gov":
        raise ValueError(f"only www.sec.gov filing documents can be read, got {url!r}")
    path = p.path
    if path.rstrip("/") == "/ix":
        doc = parse_qs(p.query).get("doc", [""])[0]
        path = doc if doc.startswith("/") else "/" + doc
    if not path.startswith("/Archives/") or ".." in path.split("/"):
        raise ValueError(f"only www.sec.gov/Archives/ filing documents can be read, got {url!r}")
    return f"https://www.sec.gov{path}"


def _parse_date(s: Any) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def _filings_from_columns(cols: dict[str, list], cik: int) -> Iterator[Filing]:
    """Rows from the submissions API's parallel-column format (recent list or an older page)."""
    acc = cols.get("accessionNumber") or []
    n = len(acc)

    def col(name: str) -> list:
        v = list(cols.get(name) or [])
        return v + [""] * (n - len(v))

    forms, filed, report = col("form"), col("filingDate"), col("reportDate")
    primary, desc, items = col("primaryDocument"), col("primaryDocDescription"), col("items")
    for i in range(n):
        filed_d = _parse_date(filed[i])
        if filed_d is None:
            continue
        accession = normalize_accession(acc[i])
        doc = primary[i] or ""
        yield Filing(
            cik=cik,
            accession=accession,
            form=forms[i] or "",
            filed=filed_d,
            report_date=_parse_date(report[i]),
            primary_document=doc,
            url=archive_url(cik, accession, doc) if doc else index_url(cik, accession),
            items=items[i] or "",
            description=desc[i] or "",
        )


class EdgarClient:
    """The Edgar source (see bankdesk.sources.Edgar). Built on the shared PublicHTTP."""

    def __init__(self, http: PublicHTTP):
        self.http = http
        self._ticker_cache: tuple[str, dict[str, int], dict[int, dict]] | None = None
        self._text_cache: OrderedDict[str, str] = OrderedDict()  # body sha256 -> text

    # -- ticker map ---------------------------------------------------------------------

    def _tickers(self, max_age: Any = DEFAULT) -> tuple[dict[str, int], dict[int, dict]]:
        f = self.http.get(TICKERS_URL, max_age=_age(max_age, TTL_TICKERS))
        if self._ticker_cache and self._ticker_cache[0] == f.sha256:
            return self._ticker_cache[1], self._ticker_cache[2]
        by_ticker: dict[str, int] = {}
        by_cik: dict[int, dict] = {}
        for row in f.json().values():
            cik = int(row["cik_str"])
            t = str(row["ticker"]).upper()
            by_ticker.setdefault(t, cik)
            entry = by_cik.setdefault(cik, {"title": row.get("title", ""), "tickers": []})
            entry["tickers"].append(t)
        self._ticker_cache = (f.sha256, by_ticker, by_cik)
        return by_ticker, by_cik

    @staticmethod
    def _norm_ticker(ticker: str) -> str:
        return ticker.strip().lstrip("$").upper().replace(".", "-").replace("/", "-")

    def cik_for_ticker(self, ticker: str) -> int | None:
        by_ticker, _ = self._tickers()
        return by_ticker.get(self._norm_ticker(ticker))

    def ticker_entry(self, cik: int) -> dict | None:
        """{'title', 'tickers'} from the ticker map, or None if the CIK has no listed ticker."""
        _, by_cik = self._tickers()
        return by_cik.get(int(cik))

    # -- submissions --------------------------------------------------------------------

    def submissions(self, cik: int, max_age: Any = DEFAULT) -> dict[str, Any]:
        url = SUBMISSIONS_URL.format(cik=int(cik))
        return self.http.get(url, max_age=_age(max_age, TTL_SUBMISSIONS)).json()

    def recent_filings(self, cik: int, max_age: Any = DEFAULT) -> list[Filing]:
        """The submissions recent list only (last year or 1,000 filings), newest first."""
        sub = self.submissions(cik, max_age)
        rows = list(_filings_from_columns(sub.get("filings", {}).get("recent", {}), int(cik)))
        rows.sort(key=lambda f: f.filed, reverse=True)
        return rows

    def filings(
        self,
        cik: int,
        forms: set[str] | None = None,
        since: date | None = None,
        max_age: Any = DEFAULT,
    ) -> list[Filing]:
        """Filings newest first, merged across the recent list and older pages.

        Older pages are fetched only when `since` (or since=None, meaning all) reaches past the
        oldest filing in the recent list, and only the pages whose date range overlaps.
        """
        cik = int(cik)
        sub = self.submissions(cik, max_age)
        block = sub.get("filings", {})
        rows = list(_filings_from_columns(block.get("recent", {}), cik))
        oldest_recent = min((f.filed for f in rows), default=None)
        if oldest_recent is None or since is None or since <= oldest_recent:
            for page in block.get("files", []) or []:
                page_to = _parse_date(page.get("filingTo"))
                if since is not None and page_to is not None and page_to < since:
                    continue
                url = SUBMISSIONS_PAGE_URL.format(name=page["name"])
                cols = self.http.get(url, max_age=_age(max_age, TTL_SUBMISSIONS)).json()
                rows.extend(_filings_from_columns(cols, cik))

        seen: set[str] = set()
        out: list[Filing] = []
        for f in rows:
            if f.accession in seen:
                continue
            seen.add(f.accession)
            if forms is not None and f.form not in forms:
                continue
            if since is not None and f.filed < since:
                continue
            out.append(f)
        out.sort(key=lambda f: f.filed, reverse=True)  # stable: keeps the API's same-day order
        return out

    # -- XBRL ---------------------------------------------------------------------------

    def company_facts(self, cik: int, max_age: Any = DEFAULT) -> dict[str, Any]:
        url = COMPANYFACTS_URL.format(cik=int(cik))
        return self.http.get(url, max_age=_age(max_age, TTL_COMPANYFACTS)).json()

    # -- filing index -------------------------------------------------------------------

    def filing_index(self, cik: int, accession: str, max_age: Any = DEFAULT) -> dict[str, Any]:
        """The {accession}-index.htm page: form, header info (Filing Date, Period of Report,
        Items ...) and the document table."""
        url = index_url(cik, accession)
        f = self.http.get(url, max_age=_age(max_age, TTL_ARCHIVE))
        parsed = parse_filing_index(f.body)
        parsed["url"] = url
        parsed["accession"] = normalize_accession(accession)
        return parsed

    def filing_documents(self, cik: int, accession: str, max_age: Any = DEFAULT) -> list[dict]:
        """Documents in a filing: seq, name, type (e.g. EX-99.1), description, size, url, table."""
        return self.filing_index(cik, accession, max_age)["documents"]

    # -- documents ----------------------------------------------------------------------

    def document_text(self, url: str, max_age: Any = DEFAULT) -> str:
        """Visible text of a www.sec.gov/Archives document (HTML via html_to_text, .txt as-is)."""
        u = canonical_document_url(url)
        f = self.http.get(u, max_age=_age(max_age, TTL_ARCHIVE))
        key = f.sha256
        if key in self._text_cache:
            self._text_cache.move_to_end(key)
            return self._text_cache[key]
        text = _body_to_text(u, f.body, f.content_type)
        self._text_cache[key] = text
        while len(self._text_cache) > 8:
            self._text_cache.popitem(last=False)
        return text

    # -- full-text search ---------------------------------------------------------------

    def search_hits(
        self,
        query: str,
        ciks: list[int] | None = None,
        forms: list[str] | None = None,
        start: date | None = None,
        end: date | None = None,
        max_age: Any = DEFAULT,
        max_pages: int = FTS_MAX_PAGES,
    ) -> tuple[list[dict], int, bool]:
        """Full-text search with every field efts gives: (hits newest first, total, complete).

        `complete` is False when efts had more hits than max_pages fetched; then "newest first"
        holds only within what was fetched, so narrow the dates.
        """
        q = query.strip()
        if not q:
            raise ValueError("full-text search needs a query")
        if '"' not in q:
            q = f'"{q}"'
        params: dict[str, str] = {"q": q}
        want_ciks = [int(c) for c in ciks] if ciks else []
        if want_ciks:
            params["ciks"] = ",".join(f"{c:010d}" for c in want_ciks)
        if forms:
            params["forms"] = ",".join(forms)
        if start or end:
            params["dateRange"] = "custom"
            params["startdt"] = (start or date(2001, 1, 1)).isoformat()
            params["enddt"] = (end or date.today()).isoformat()

        hits: list[dict] = []
        total = 0
        offset = 0
        for _ in range(max(1, max_pages)):
            p = dict(params)
            if offset:
                p["from"] = str(offset)
            data = self.http.get(FTS_URL, params=p, max_age=_age(max_age, TTL_FTS)).json()
            block = data.get("hits") or {}
            total = int((block.get("total") or {}).get("value") or 0)
            page = block.get("hits") or []
            hits.extend(_fts_hit_dict(h, want_ciks) for h in page)
            offset += len(page)
            if not page or offset >= total:
                break
        hits = [h for h in hits if h is not None]
        hits.sort(key=lambda h: (h["filed"], h["accession"]), reverse=True)
        return hits, total, offset >= total

    def full_text_search(
        self,
        query: str,
        ciks: list[int] | None = None,
        forms: list[str] | None = None,
        start: date | None = None,
        end: date | None = None,
        max_age: Any = DEFAULT,
    ) -> list[FtsHit]:
        """EDGAR full-text search (efts.sec.gov), newest first."""
        hits, _, _ = self.search_hits(query, ciks, forms, start, end, max_age)
        return [
            FtsHit(
                accession=h["accession"],
                ciks=tuple(h["ciks"]),
                form=h["form"],
                filed=date.fromisoformat(h["filed"]),
                url=h["url"],
                document=h["document"],
            )
            for h in hits
        ]


def _fts_hit_dict(hit: dict, want_ciks: list[int]) -> dict | None:
    src = hit.get("_source") or {}
    adsh, _, filename = str(hit.get("_id", "")).partition(":")
    adsh = src.get("adsh") or adsh
    filed = _parse_date(src.get("file_date"))
    try:
        accession = normalize_accession(adsh)
    except ValueError:
        return None
    ciks = [int(c) for c in src.get("ciks") or [] if str(c).strip().isdigit()]
    if not filename or filed is None or not ciks:
        return None
    path_cik = next((c for c in want_ciks if c in ciks), ciks[0])
    return {
        "accession": accession,
        "document": filename,
        "url": archive_url(path_cik, accession, filename),
        "ciks": ciks,
        "form": src.get("form") or "",
        "filed": filed.isoformat(),
        "file_type": src.get("file_type") or "",
        "file_description": src.get("file_description") or "",
        "companies": list(src.get("display_names") or []),
        "items": list(src.get("items") or []),
        "period_ending": src.get("period_ending") or None,
    }


def _body_to_text(url: str, body: bytes, content_type: str) -> str:
    path = urlparse(url).path.lower()
    ctype = (content_type or "").lower()
    if path.endswith(".txt"):
        return _decode(body)
    if path.endswith((".htm", ".html", ".xhtml")) or "html" in ctype:
        return html_to_text(body)
    if path.endswith((".pdf", ".jpg", ".jpeg", ".gif", ".png", ".zip", ".xlsx", ".xls")):
        raise ValueError(f"can't read {path.rsplit('/', 1)[-1]}: not a text or HTML document")
    head = body[:2048].lstrip().lower()
    if head.startswith(b"<") and (b"<html" in head or b"<!doctype html" in head or b"<body" in head):
        return html_to_text(body)
    if "text/plain" in ctype:
        return _decode(body)
    raise ValueError(f"can't read {url}: unsupported document type ({content_type or 'unknown'})")


def _decode(body: bytes) -> str:
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("cp1252", errors="replace")


# -- filing index parsing -------------------------------------------------------------------


def _cell_text(el) -> str:
    return normalize(" ".join(el.itertext()))


def parse_filing_index(body: bytes | str) -> dict[str, Any]:
    """Parse an EDGAR {accession}-index.htm page.

    Returns {"form", "info": {"Filing Date": ..., "Period of Report": ..., "Items": ...},
    "documents": [{"seq", "description", "name", "type", "size", "url", "table"}]}.
    """
    if isinstance(body, bytes):
        body = _decode(body)
    doc = lxml_html.document_fromstring(body)

    form = ""
    for el in doc.xpath('//*[@id="formName"]//strong'):
        form = re.sub(r"^Form\s+", "", _cell_text(el)).strip()
        break

    info: dict[str, str] = {}
    for head in doc.xpath('//*[contains(concat(" ", normalize-space(@class), " "), " infoHead ")]'):
        sib = head.getnext()
        if sib is None or "info" not in (sib.get("class") or "").split():
            continue
        parts = [normalize(t) for t in sib.itertext()]
        info[_cell_text(head)] = "; ".join(p for p in parts if p)

    documents: list[dict] = []
    for table in doc.xpath('//table[contains(concat(" ", normalize-space(@class), " "), " tableFile ")]'):
        label = table.get("summary") or ""
        for tr in table.xpath(".//tr"):
            tds = tr.xpath("./td")
            if len(tds) < 4:
                continue
            seq, desc, docu, typ = tds[0], tds[1], tds[2], tds[3]
            size = tds[4] if len(tds) > 4 else None
            links = docu.xpath(".//a[@href]")
            if not links:
                continue
            a = links[0]
            name = normalize(a.text_content())
            href = a.get("href", "")
            if "ix?doc=" in href:
                href = parse_qs(urlparse(href).query).get("doc", [href])[0]
            if href.startswith("/"):
                href = "https://www.sec.gov" + href
            size_txt = _cell_text(size) if size is not None else ""
            documents.append(
                {
                    "seq": _cell_text(seq) or None,
                    "description": _cell_text(desc),
                    "name": name,
                    "type": _cell_text(typ),
                    "size": int(size_txt) if size_txt.isdigit() else None,
                    "url": href,
                    "table": label,
                }
            )
    return {"form": form, "info": info, "documents": documents}
