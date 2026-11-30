"""openFDA Drugs@FDA (no key; 240 requests/min, 1,000/day): applications and the canonical view.

How it works, in plain terms:

- `OpenFdaClient.application("NDA214787")` fetches one application record.
  `search_applications(sponsor=..., brand=..., generic=...)` finds applications.
- `FdaApplicationRecord.field_value(field, submission_number)` turns the raw JSON into the
  canonical values defined in bankdesk/sources/__init__.py. The analyst tools show these
  values and the checker compares against them, so both sides read the same function.
- `snapshot(app)` is the whole canonical view (application fields plus every submission,
  newest first), for the tools and for diffing an application between runs.

What the real data looks like (verified live 2026-11-30), and what we do about it:

- Submission numbers are only unique per type: 133 of 347 sampled applications have both an
  ORIG "1" and a SUPPL "1". A submission is therefore named "ORIG-1" or "SUPPL-15" (FDA's own
  notation). A bare "1" is accepted when only one submission has that number; when it's
  ambiguous, field_value raises ValueError rather than guess.
- Some applications have several ORIG submissions (BLA761215: ORIG-1 approved 2021-12-17,
  ORIG-2 approved 2022-11-16). approval_date is the earliest ORIG approval.
- Submissions arrive unordered; we sort newest first.
- sponsor_name is an exact, upper-case keyword field in FDA's abbreviated style ("GILEAD
  SCIENCES INC", "GILEAD", "VERTEX PHARMS INC"), and it keeps the original sponsor after an
  acquisition (Trodelvy is still "IMMUNOMEDICS INC"). Sponsor search therefore matches the
  name's first word as a prefix, or the labeler name in the openfda block, then filters.
- 146 of 347 sampled records have no openfda block (mostly discontinued products), so brand
  and generic names also come from the products list.
- A search with no matches is a 404 with error NOT_FOUND: an empty result for searches,
  NotFound for application().

All requests go through PublicHTTP (rate limit, cache, fetch log).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, get_args

from bankdesk.brief import OpenFdaField
from bankdesk.sources.http import NotFound, PublicHTTP

BASE_URL = "https://api.fda.gov/drug/drugsfda.json"
DEFAULT_MAX_AGE = timedelta(hours=12)

OPENFDA_FIELDS: tuple[str, ...] = get_args(OpenFdaField)
APPLICATION_FIELDS = ("sponsor_name", "application_type", "brand_name", "generic_name", "approval_date")
SUBMISSION_FIELDS = ("submission_type", "submission_status", "submission_status_date")
assert set(APPLICATION_FIELDS + SUBMISSION_FIELDS) == set(OPENFDA_FIELDS), "every OpenFdaField needs a home"

_APP_NUMBER = re.compile(r"^(NDA|ANDA|BLA)(\d{1,6})$")
_SUBMISSION_REF = re.compile(r"^(ORIG|SUPPL|S)?[\s\-_#]*0*(\d+)$")

PAGE_LIMIT = 100  # records per request
MAX_PAGES = 5  # a sponsor search reads at most 500 records (5 of the 1,000 daily requests)

# Legal-form words dropped from the end of a sponsor name before matching.
_LEGAL_SUFFIXES = frozenset(
    {
        "INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED",
        "LLC", "LLP", "LP", "PLC", "AG", "SA", "SE", "NV", "BV", "GMBH", "KK", "PTY",
        "SPA", "AB", "AS", "ASA", "OY", "OYJ", "SARL", "SAS", "ULC",
    }
)
# Connector words dropped anywhere: "MERCK SHARP AND DOHME LLC" vs "Merck Sharp & Dohme".
_CONNECTORS = frozenset({"AND", "OF"})
_LUCENE_SPECIAL = re.compile(r'([+\-=&|><!(){}\[\]^"~*?:\\/])')


# --- identifiers and inputs -----------------------------------------------------------------


def normalize_application_number(application_number: str) -> str:
    """"nda 214787", "NDA-214787", "BLA761115" -> "NDA214787" / "BLA761115" (6 digits, zero-padded)."""
    s = re.sub(r"[\s\-_#]", "", (application_number or "").upper())
    m = _APP_NUMBER.match(s)
    if not m:
        raise ValueError(
            f"application_number must be NDA, ANDA or BLA plus digits, e.g. NDA214787, got {application_number!r}"
        )
    return f"{m.group(1)}{int(m.group(2)):06d}"


def parse_submission_ref(ref: str | int) -> tuple[str | None, str]:
    """"ORIG-1" -> ("ORIG", "1"); "SUPPL-015" / "S-015" -> ("SUPPL", "15"); "15" -> (None, "15")."""
    s = str(ref).strip().upper()
    m = _SUBMISSION_REF.match(s)
    if not m:
        raise ValueError(f"submission must look like ORIG-1, SUPPL-15 or a number, got {ref!r}")
    kind = m.group(1)
    if kind == "S":
        kind = "SUPPL"
    return kind, str(int(m.group(2)))


def iso_date(yyyymmdd: Any) -> str | None:
    """openFDA's "20201022" -> "2020-10-22". Anything else is returned as given (never invented)."""
    if yyyymmdd in (None, ""):
        return None
    s = str(yyyymmdd).strip()
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def sponsor_words(name: str) -> list[str]:
    """Upper-case words of a sponsor name, legal-form suffix dropped.

    "Gilead Sciences, Inc." -> ["GILEAD", "SCIENCES"]; "Eli Lilly and Company" -> ["ELI", "LILLY"];
    "Merck Sharp & Dohme LLC" -> ["MERCK", "SHARP", "DOHME"]
    """
    s = (name or "").upper().replace(".", "").replace("&", " ")
    words = [w for w in re.split(r"[\s,;/()]+", s) if w and re.search(r"\w", w) and w not in _CONNECTORS]
    while len(words) > 1 and words[-1] in _LEGAL_SUFFIXES:
        words.pop()
    return words


def _words_compatible(wanted: list[str], candidate: str) -> bool:
    """Does a registry name plausibly name the same company as the words we searched for?

    The first word must match exactly; each later word must share a prefix of at least four
    letters with the candidate's word in that position (FDA abbreviates: PHARMACEUTICALS ->
    PHARMS). A candidate with fewer words passes ("GILEAD" for "Gilead Sciences").
    """
    have = sponsor_words(candidate)
    if not wanted or not have or have[0] != wanted[0]:
        return False
    for w, h in zip(wanted[1:], have[1:]):
        if h.startswith(w) or w.startswith(h):
            continue
        n = 0
        for a, b in zip(w, h):
            if a != b:
                break
            n += 1
        if n < 4:
            return False
    return True


def _lucene_escape(s: str) -> str:
    return _LUCENE_SPECIAL.sub(r"\\\1", s)


def _phrase(s: str) -> str:
    """A user value as a quoted Lucene phrase (quotes and backslashes removed)."""
    return '"' + re.sub(r'["\\]+', " ", s).strip() + '"'


# --- the record ------------------------------------------------------------------------------


def _dedupe(values: list[Any]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        if not isinstance(v, str) or not v.strip():
            continue
        k = v.strip().casefold()
        if k not in seen:
            seen.add(k)
            out.append(v.strip())
    return out


def submission_id(sub: dict[str, Any]) -> str:
    """FDA's name for a submission: "ORIG-1", "SUPPL-15"."""
    return f"{sub.get('submission_type') or '?'}-{sub.get('submission_number') or '?'}"


def _submission_sort_key(sub: dict[str, Any]) -> tuple:
    date = str(sub.get("submission_status_date") or "")
    num = str(sub.get("submission_number") or "0")
    return (date, 1 if sub.get("submission_type") == "SUPPL" else 0, int(num) if num.isdigit() else 0)


@dataclass
class FdaApplicationRecord:
    """One Drugs@FDA application (implements sources.FdaApplication). raw is the API record."""

    application_number: str
    raw: dict[str, Any]
    url: str = ""

    # -- application-level -------------------------------------------------------------------

    @property
    def application_type(self) -> str | None:
        m = _APP_NUMBER.match(self.application_number)
        return m.group(1) if m else None

    def brand_names(self) -> list[str]:
        """Drugs@FDA product names first, then openfda label names (REZVOGLAR, REZVOGLAR KWIKPEN)."""
        products = [p.get("brand_name") for p in self.raw.get("products") or [] if isinstance(p, dict)]
        labels = (self.raw.get("openfda") or {}).get("brand_name") or []
        return _dedupe(products + list(labels))

    def generic_names(self) -> list[str]:
        """openfda generic names, plus the active ingredient of each single-ingredient product.

        A combination product's individual ingredients are not its generic name, so they are
        left out (Stribild's generic name is the four-ingredient string, not "EMTRICITABINE").
        """
        labels = list((self.raw.get("openfda") or {}).get("generic_name") or [])
        sole: list[str] = []
        for p in self.raw.get("products") or []:
            ings = [a.get("name") for a in (p.get("active_ingredients") or []) if isinstance(a, dict)]
            if len(ings) == 1:
                sole.append(ings[0])
        return _dedupe(labels + sole)

    def submissions(self) -> list[dict[str, Any]]:
        """Raw submissions, newest status date first."""
        subs = [s for s in self.raw.get("submissions") or [] if isinstance(s, dict)]
        return sorted(subs, key=_submission_sort_key, reverse=True)

    def original_approval(self) -> dict[str, Any] | None:
        """The earliest approved ORIG submission, or None (no ORIG, or only tentative approval)."""
        aps = [
            s
            for s in self.raw.get("submissions") or []
            if s.get("submission_type") == "ORIG" and s.get("submission_status") == "AP"
        ]
        return min(aps, key=_submission_sort_key) if aps else None

    def find_submission(self, ref: str | int) -> dict[str, Any] | None:
        """The submission named by "ORIG-1", "SUPPL-15" or an unambiguous bare number.

        None if there's no such submission; ValueError if a bare number matches both an ORIG
        and a SUPPL submission.
        """
        kind, number = parse_submission_ref(ref)
        hits = [
            s
            for s in self.raw.get("submissions") or []
            if str(s.get("submission_number", "")).lstrip("0") == number.lstrip("0")
            and (kind is None or s.get("submission_type") == kind)
        ]
        if len(hits) > 1:
            kinds = sorted({submission_id(s) for s in hits})
            if len(kinds) > 1:
                raise ValueError(
                    f"{self.application_number} submission {ref!r} is ambiguous ({', '.join(kinds)}); "
                    f"name it as {' or '.join(kinds)}"
                )
        return hits[0] if hits else None

    def field_value(self, field: str, submission_number: str | None = None) -> Any:
        """The canonical value of an OpenFdaField (see bankdesk/sources/__init__.py); None if absent.

        Submission-level fields (submission_type, submission_status, submission_status_date)
        need submission_number ("ORIG-1", "SUPPL-15", or an unambiguous bare number).
        approval_date uses it when given. Raises ValueError for an unknown field, a missing
        submission_number on a submission-level field, or an ambiguous bare number.
        """
        if field not in OPENFDA_FIELDS:
            raise ValueError(f"unknown openFDA field {field!r}; known: {list(OPENFDA_FIELDS)}")
        if field == "sponsor_name":
            return self.raw.get("sponsor_name") or None
        if field == "application_type":
            return self.application_type
        if field == "brand_name":
            return self.brand_names() or None
        if field == "generic_name":
            return self.generic_names() or None
        if field == "approval_date":
            if submission_number in (None, ""):
                orig = self.original_approval()
                return iso_date(orig.get("submission_status_date")) if orig else None
            sub = self.find_submission(submission_number)
            if not sub or sub.get("submission_status") != "AP":
                return None
            return iso_date(sub.get("submission_status_date"))

        # submission-level
        if submission_number in (None, ""):
            raise ValueError(f"{field} is per submission: give submission_number, e.g. ORIG-1 or SUPPL-15")
        sub = self.find_submission(submission_number)
        if sub is None:
            return None
        if field == "submission_status_date":
            return iso_date(sub.get("submission_status_date"))
        return sub.get(field) or None


def canonical_submission(sub: dict[str, Any]) -> dict[str, Any]:
    """One submission in canonical form, without the document list."""
    out = {
        "submission": submission_id(sub),
        "submission_type": sub.get("submission_type"),
        "submission_number": sub.get("submission_number"),
        "submission_status": sub.get("submission_status"),
        "submission_status_date": iso_date(sub.get("submission_status_date")),
        "review_priority": sub.get("review_priority"),
        "submission_class_code": sub.get("submission_class_code"),
        "submission_class_code_description": sub.get("submission_class_code_description"),
    }
    return {k: v for k, v in out.items() if v not in (None, "")}


def snapshot(app: FdaApplicationRecord) -> dict[str, Any]:
    """The canonical view of an application: every application-level field and every
    submission (newest first). For the tools and for diffing between runs."""
    orig = app.original_approval()
    return {
        "application_number": app.application_number,
        "application_type": app.application_type,
        "sponsor_name": app.field_value("sponsor_name"),
        "brand_name": app.field_value("brand_name"),
        "generic_name": app.field_value("generic_name"),
        "approval_date": app.field_value("approval_date"),
        "approval_submission": submission_id(orig) if orig else None,
        "submissions": [canonical_submission(s) for s in app.submissions()],
    }


def _record_from(raw: dict[str, Any], url: str = "") -> FdaApplicationRecord:
    number = normalize_application_number(str(raw.get("application_number") or ""))
    return FdaApplicationRecord(application_number=number, raw=raw, url=url)


# --- the client ------------------------------------------------------------------------------


@dataclass
class FdaSearchResult:
    applications: list[FdaApplicationRecord]  # newest activity first, at most `limit`
    total: int  # matches after filtering (before `limit`)
    scanned: int  # records read from openFDA
    complete: bool  # False if the server had more records than MAX_PAGES let us read
    search: str  # the openFDA search expression sent


class OpenFdaClient:
    """openFDA Drugs@FDA (implements sources.OpenFda)."""

    def __init__(self, http: PublicHTTP):
        self.http = http

    def application(self, application_number: str, max_age: timedelta | None = DEFAULT_MAX_AGE) -> FdaApplicationRecord:
        """One application by number. Raises NotFound if openFDA has no such application."""
        number = normalize_application_number(application_number)
        fetched = self.http.get(
            BASE_URL, params={"search": f'application_number:"{number}"', "limit": "5"}, max_age=max_age
        )
        for raw in fetched.json().get("results") or []:
            if str(raw.get("application_number", "")).upper() == number:
                return _record_from(raw, fetched.url)
        raise NotFound(f"openFDA Drugs@FDA has no application {number}")

    def search_applications(
        self,
        sponsor: str | None = None,
        brand: str | None = None,
        generic: str | None = None,
        limit: int = 25,
        max_age: timedelta | None = DEFAULT_MAX_AGE,
        *,
        include_anda: bool = False,
    ) -> list[FdaApplicationRecord]:
        """Applications matching every criterion given, most recent activity first.

        Generic-drug applications (ANDAs) are left out unless include_anda is True.
        """
        return self.search_detailed(
            sponsor=sponsor, brand=brand, generic=generic, limit=limit, max_age=max_age, include_anda=include_anda
        ).applications

    def search_detailed(
        self,
        sponsor: str | None = None,
        brand: str | None = None,
        generic: str | None = None,
        limit: int = 25,
        max_age: timedelta | None = DEFAULT_MAX_AGE,
        *,
        include_anda: bool = False,
    ) -> FdaSearchResult:
        """search_applications(), plus the match count and the search expression sent."""
        sponsor, brand, generic = ((v or "").strip() or None for v in (sponsor, brand, generic))
        if not (sponsor or brand or generic):
            raise ValueError("give a sponsor, a brand, a generic name, or a combination")
        limit = max(1, min(int(limit), 100))

        clauses: list[str] = []
        words: list[str] = []
        if sponsor:
            words = sponsor_words(sponsor)
            if not words:
                raise ValueError(f"sponsor {sponsor!r} has no searchable words")
            clauses.append(
                f"(sponsor_name:{_lucene_escape(words[0])}* OR openfda.manufacturer_name:{_phrase(' '.join(words))})"
            )
        if brand:
            clauses.append(f"(products.brand_name:{_phrase(brand)} OR openfda.brand_name:{_phrase(brand)})")
        if generic:
            clauses.append(
                f"(openfda.generic_name:{_phrase(generic)} OR products.active_ingredients.name:{_phrase(generic)})"
            )
        if not include_anda:
            clauses.append("(application_number:NDA* OR application_number:BLA*)")
        search = " AND ".join(clauses)

        raws: list[dict[str, Any]] = []
        server_total = 0
        for page in range(MAX_PAGES):
            params = {"search": search, "limit": str(PAGE_LIMIT)}
            if page:
                params["skip"] = str(page * PAGE_LIMIT)
            try:
                data = self.http.get(BASE_URL, params=params, max_age=max_age).json()
            except NotFound:
                break  # openFDA answers a search with no matches with 404 NOT_FOUND
            server_total = int((((data.get("meta") or {}).get("results") or {}).get("total")) or 0)
            batch = data.get("results") or []
            raws.extend(batch)
            if not batch or len(raws) >= server_total:
                break

        apps: list[FdaApplicationRecord] = []
        seen: set[str] = set()
        for raw in raws:
            try:
                app = _record_from(raw, "")
            except ValueError:
                continue  # an application number we can't parse can't be cited either
            if app.application_number in seen:
                continue
            if words and not self._sponsor_matches(app, words):
                continue
            seen.add(app.application_number)
            apps.append(app)

        apps.sort(key=lambda a: _submission_sort_key(a.submissions()[0]) if a.submissions() else ("",), reverse=True)
        return FdaSearchResult(
            applications=apps[:limit],
            total=len(apps),
            scanned=len(raws),
            complete=len(raws) >= server_total,
            search=search,
        )

    @staticmethod
    def _sponsor_matches(app: FdaApplicationRecord, words: list[str]) -> bool:
        if _words_compatible(words, app.raw.get("sponsor_name") or ""):
            return True
        labelers = (app.raw.get("openfda") or {}).get("manufacturer_name") or []
        return any(_words_compatible(words, m) for m in labelers)


def matched_on(app: FdaApplicationRecord, sponsor: str) -> str:
    """Whether a sponsor search matched the application's sponsor or only its labeler name."""
    words = sponsor_words(sponsor)
    return "sponsor_name" if _words_compatible(words, app.raw.get("sponsor_name") or "") else "labeler"
