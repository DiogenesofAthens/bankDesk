"""ClinicalTrials.gov (API v2, no key): the trial client and the canonical trial record.

How it works, in plain terms:

- `CtgovClient.study(nct_id)` fetches one full study record. `search(...)` finds studies by
  sponsor and/or free-text query, newest-updated first, paging until max_results.
- `CtgovRecord.field_value(field)` turns the raw JSON into the canonical values defined in
  bankdesk/sources/__init__.py. The analyst tools show these values and the checker compares
  against them, so both sides read the same function.
- `snapshot(record)` is every canonical field in one dict, for diffing a trial between runs.

Sponsor search: the registry spells sponsors its own way ("Disc Medicine, Inc", "Nurix
Therapeutics, Inc.") and its search ANDs every word, so "Praxis Precision Medicines, Inc."
finds nothing (the registry name has no "Inc"). We strip punctuation and legal-form suffixes,
search the lead sponsor for the cleaned name as a phrase, and fall back to the bare words if
the phrase finds nothing. Collaborator matches are opt-in: for a large sponsor they're mostly
investigator-led studies (Gilead: 697 lead-sponsored studies, 1,254 including collaborations).

All requests go through PublicHTTP (rate limit, cache, fetch log).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, get_args

from bankdesk.brief import CtgovField
from bankdesk.sources.http import PublicHTTP

BASE_URL = "https://clinicaltrials.gov/api/v2/studies"
STUDY_PAGE_URL = "https://clinicaltrials.gov/study/{nct_id}"
DEFAULT_MAX_AGE = timedelta(hours=6)

NCT_ID = re.compile(r"^NCT\d{8}$")

# The API's Status enum (GET /api/v2/studies/enums, verified 2026-11-30).
STATUSES = frozenset(
    {
        "ACTIVE_NOT_RECRUITING",
        "COMPLETED",
        "ENROLLING_BY_INVITATION",
        "NOT_YET_RECRUITING",
        "RECRUITING",
        "SUSPENDED",
        "TERMINATED",
        "WITHDRAWN",
        "AVAILABLE",
        "NO_LONGER_AVAILABLE",
        "TEMPORARILY_NOT_AVAILABLE",
        "APPROVED_FOR_MARKETING",
        "WITHHELD",
        "UNKNOWN",
    }
)

# Search pages carry only the protocol modules the canonical fields need. Full records can
# include results sections and site lists hundreds of KB long.
SEARCH_FIELDS = "|".join(
    [
        "IdentificationModule",
        "StatusModule",
        "SponsorCollaboratorsModule",
        "ConditionsModule",
        "DesignModule",
        "ArmsInterventionsModule",
    ]
)
PAGE_SIZE = 100
MAX_RESULTS_CAP = 1000

# The citable fields (brief.CtgovField), in their declared order.
CTGOV_FIELDS: tuple[str, ...] = get_args(CtgovField)
# Not citable yet (not in CtgovField), but snapshots keep it: a start date flipping from
# ESTIMATED to ACTUAL is how the registry says a trial started.
EXTRA_FIELDS: tuple[str, ...] = ("start_date_type",)
SNAPSHOT_FIELDS: tuple[str, ...] = CTGOV_FIELDS + EXTRA_FIELDS

# Legal-form words dropped from the end of a sponsor name before searching.
_LEGAL_SUFFIXES = frozenset(
    {
        "INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED",
        "LLC", "LLP", "LP", "PLC", "AG", "SA", "SE", "NV", "BV", "GMBH", "KK", "PTY",
        "SPA", "AB", "AS", "ASA", "OY", "OYJ", "SARL", "SAS", "ULC",
    }
)
# Search operators in the registry's query language; never sent as sponsor words.
_OPERATOR_WORDS = frozenset({"AND", "OR", "NOT"})


# --- identifiers and inputs -----------------------------------------------------------------


def normalize_nct_id(nct_id: str) -> str:
    """Upper-cased, stripped NCT ID; ValueError unless it is NCT plus exactly 8 digits.

    Checked here because the API zero-pads short IDs: "NCT0722150" returns NCT00722150, a
    different study, with HTTP 200.
    """
    s = (nct_id or "").strip().upper()
    if not NCT_ID.match(s):
        raise ValueError(f"nct_id must look like NCT01234567 (NCT plus 8 digits), got {nct_id!r}")
    return s


def normalize_statuses(statuses: list[str] | str | None) -> list[str]:
    """Map "Active, not recruiting" / "recruiting" to the API enum; ValueError on unknowns."""
    if not statuses:
        return []
    if isinstance(statuses, str):
        statuses = [statuses]
    out: list[str] = []
    for s in statuses:
        key = re.sub(r"[^A-Z0-9]+", "_", str(s).upper()).strip("_")
        if key not in STATUSES:
            raise ValueError(f"unknown overall status {s!r}; use one of {sorted(STATUSES)}")
        if key not in out:
            out.append(key)
    return out


def sponsor_terms(name: str) -> list[str]:
    """A sponsor name cleaned for registry search: words only, legal-form suffix dropped.

    "Praxis Precision Medicines, Inc." -> ["Praxis", "Precision", "Medicines"]
    "Eli Lilly and Company"            -> ["Eli", "Lilly"]
    "Hoffmann-La Roche"                -> ["Hoffmann", "La", "Roche"]
    """
    s = (name or "").replace(".", "")  # "L.L.C." -> "LLC", "S.A." -> "SA"
    words = [w for w in re.split(r"[^\w]+", s) if w]
    words = [w for w in words if w.upper() not in _OPERATOR_WORDS]
    while len(words) > 1 and words[-1].upper() in _LEGAL_SUFFIXES:
        words.pop()
    return words


# --- the record ------------------------------------------------------------------------------


def _get(d: Any, *path: str) -> Any:
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        if not isinstance(v, str) or not v.strip():
            continue
        k = v.strip().casefold()
        if k not in seen:
            seen.add(k)
            out.append(v)
    return out


@dataclass
class CtgovRecord:
    """One ClinicalTrials.gov study (implements sources.TrialRecord).

    raw is the API JSON. Search results hold only the protocol modules the canonical fields
    need (partial=True); study() returns the full record.
    """

    nct_id: str
    raw: dict[str, Any]
    url: str = ""
    partial: bool = False
    requested_id: str | None = field(default=None, repr=False)  # set when the registry resolved an alias

    @property
    def protocol(self) -> dict[str, Any]:
        return self.raw.get("protocolSection") or {}

    def _status(self, *path: str) -> Any:
        return _get(self.protocol, "statusModule", *path)

    def field_value(self, field: str) -> Any:
        """The canonical value of a CtgovField (see bankdesk/sources/__init__.py); None if absent.

        Raises ValueError for a field name that isn't a CtgovField (or start_date_type).
        """
        getter = _GETTERS.get(field)
        if getter is None:
            raise ValueError(f"unknown ClinicalTrials.gov field {field!r}; known: {list(SNAPSHOT_FIELDS)}")
        return getter(self)

    # The individual fields ----------------------------------------------------------------

    def _phase(self) -> str | None:
        phases = _get(self.protocol, "designModule", "phases")
        if not phases:
            return None  # observational and expanded-access studies have no phase
        return "/".join(str(p) for p in phases)

    def _enrollment(self) -> int | None:
        count = _get(self.protocol, "designModule", "enrollmentInfo", "count")
        if count is None or isinstance(count, bool):
            return None
        return int(count)

    def _conditions(self) -> list[str] | None:
        conds = _dedupe(_get(self.protocol, "conditionsModule", "conditions") or [])
        return conds or None

    def _interventions(self) -> list[str] | None:
        """Intervention names, then their registered other names (e.g. NX-5948, Bexobrutideg)."""
        ivs = _get(self.protocol, "armsInterventionsModule", "interventions") or []
        names = [iv.get("name") for iv in ivs if isinstance(iv, dict)]
        others = [o for iv in ivs if isinstance(iv, dict) for o in (iv.get("otherNames") or [])]
        out = _dedupe(names + others)
        return out or None


def _date_getter(struct: str):
    return lambda r: r._status(struct, "date")


def _date_type_getter(struct: str):
    return lambda r: r._status(struct, "type")


_GETTERS = {
    "brief_title": lambda r: _get(r.protocol, "identificationModule", "briefTitle"),
    "official_title": lambda r: _get(r.protocol, "identificationModule", "officialTitle"),
    "overall_status": lambda r: r._status("overallStatus"),
    "phase": CtgovRecord._phase,
    "enrollment": CtgovRecord._enrollment,
    "enrollment_type": lambda r: _get(r.protocol, "designModule", "enrollmentInfo", "type"),
    "start_date": _date_getter("startDateStruct"),
    "start_date_type": _date_type_getter("startDateStruct"),
    "primary_completion_date": _date_getter("primaryCompletionDateStruct"),
    "primary_completion_date_type": _date_type_getter("primaryCompletionDateStruct"),
    "completion_date": _date_getter("completionDateStruct"),
    "completion_date_type": _date_type_getter("completionDateStruct"),
    "lead_sponsor": lambda r: _get(r.protocol, "sponsorCollaboratorsModule", "leadSponsor", "name"),
    "condition": CtgovRecord._conditions,
    "intervention": CtgovRecord._interventions,
    "last_update_post_date": _date_getter("lastUpdatePostDateStruct"),
}
assert set(_GETTERS) == set(SNAPSHOT_FIELDS), "every CtgovField needs a getter"


def snapshot(record: CtgovRecord) -> dict[str, Any]:
    """Every canonical field of a trial, for diffing a trial record between runs."""
    out: dict[str, Any] = {"nct_id": record.nct_id}
    for f in SNAPSHOT_FIELDS:
        out[f] = record.field_value(f)
    return out


def _record_from(study: dict[str, Any], url: str, partial: bool, requested: str | None = None) -> CtgovRecord:
    nct = _get(study, "protocolSection", "identificationModule", "nctId")
    if not nct:
        raise ValueError("ClinicalTrials.gov returned a study with no nctId")
    return CtgovRecord(
        nct_id=nct,
        raw=study,
        url=url or STUDY_PAGE_URL.format(nct_id=nct),
        partial=partial,
        requested_id=requested if requested and requested != nct else None,
    )


# --- the client ------------------------------------------------------------------------------


@dataclass
class CtgovSearchResult:
    records: list[CtgovRecord]
    total: int | None  # all studies matching the search (the API's totalCount)
    sponsor_role: str | None = None  # "lead" | "lead_or_collaborator"
    sponsor_match: str | None = None  # "phrase" | "words": how the sponsor name matched
    sponsor_query: str | None = None  # what we sent for the sponsor


class CtgovClient:
    """ClinicalTrials.gov API v2 (implements sources.Ctgov)."""

    def __init__(self, http: PublicHTTP):
        self.http = http

    def study(self, nct_id: str, max_age: timedelta | None = DEFAULT_MAX_AGE) -> CtgovRecord:
        """One full study record. Raises NotFound (404) for an unknown NCT ID."""
        nct = normalize_nct_id(nct_id)
        fetched = self.http.get(f"{BASE_URL}/{nct}", max_age=max_age)
        return _record_from(fetched.json(), STUDY_PAGE_URL.format(nct_id=nct), partial=False, requested=nct)

    def search(
        self,
        sponsor: str | None = None,
        query: str | None = None,
        statuses: list[str] | None = None,
        max_results: int = 50,
        max_age: timedelta | None = DEFAULT_MAX_AGE,
        *,
        include_collaborators: bool = False,
    ) -> list[CtgovRecord]:
        """Studies matching a sponsor and/or query, most recently updated first."""
        return self.search_detailed(
            sponsor=sponsor,
            query=query,
            statuses=statuses,
            max_results=max_results,
            max_age=max_age,
            include_collaborators=include_collaborators,
        ).records

    def search_detailed(
        self,
        sponsor: str | None = None,
        query: str | None = None,
        statuses: list[str] | None = None,
        max_results: int = 50,
        max_age: timedelta | None = DEFAULT_MAX_AGE,
        *,
        include_collaborators: bool = False,
    ) -> CtgovSearchResult:
        """search(), plus the total match count and how the sponsor name matched."""
        sponsor = (sponsor or "").strip() or None
        query = (query or "").strip() or None
        if not sponsor and not query:
            raise ValueError("give a sponsor, a query, or both")
        status_filter = normalize_statuses(statuses)
        max_results = max(1, min(int(max_results), MAX_RESULTS_CAP))

        base: dict[str, str] = {
            "format": "json",
            "fields": SEARCH_FIELDS,
            "sort": "LastUpdatePostDate:desc",
            "countTotal": "true",
        }
        if query:
            base["query.term"] = query
        if status_filter:
            base["filter.overallStatus"] = "|".join(status_filter)

        if not sponsor:
            records, total = self._paginate(base, max_results, max_age)
            return CtgovSearchResult(records, total)

        words = sponsor_terms(sponsor)
        if not words:
            raise ValueError(f"sponsor {sponsor!r} has no searchable words")
        role = "lead_or_collaborator" if include_collaborators else "lead"
        param = "query.spons" if include_collaborators else "query.lead"
        # A quoted phrase is precise ("Johnson & Johnson" doesn't match "Mead Johnson"); the
        # bare words are the fallback when the registry's spelling breaks the phrase.
        attempts = [("phrase", '"' + " ".join(words) + '"'), ("words", " ".join(words))]
        if len(words) == 1:
            attempts = [("words", words[0])]
        result = CtgovSearchResult([], 0, role)
        for mode, value in attempts:
            records, total = self._paginate({**base, param: value}, max_results, max_age)
            result = CtgovSearchResult(records, total, role, mode, value)
            if records:
                break
        return result

    def _paginate(
        self, params: dict[str, str], max_results: int, max_age: timedelta | None
    ) -> tuple[list[CtgovRecord], int | None]:
        out: list[CtgovRecord] = []
        seen: set[str] = set()
        total: int | None = None
        token: str | None = None
        while len(out) < max_results:
            page_params = {**params, "pageSize": str(min(PAGE_SIZE, max_results - len(out)))}
            if token:
                page_params["pageToken"] = token
            data = self.http.get(BASE_URL, params=page_params, max_age=max_age).json()
            if total is None and isinstance(data.get("totalCount"), int):
                total = data["totalCount"]
            for study in data.get("studies") or []:
                rec = _record_from(study, "", partial=True)
                if rec.nct_id in seen:
                    continue
                seen.add(rec.nct_id)
                out.append(rec)
                if len(out) >= max_results:
                    break
            token = data.get("nextPageToken")
            if not token or not data.get("studies"):
                break
        return out, total
