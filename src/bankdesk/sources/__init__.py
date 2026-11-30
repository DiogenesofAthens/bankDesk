"""Public data sources. Each client takes the shared PublicHTTP and nothing else.

These Protocols are the contract between the source clients (which fetch), the analyst tools
(which show sources to the model) and the checker (which re-reads them to verify facts).
The checker calls them with max_age=timedelta(0) so it always reads the live source.

Canonical values: the analyst tools present, and the checker compares, field values in these
forms (also stated in bankdesk/brief.py):

ClinicalTrials.gov (TrialRecord.field_value):
  phase                  "PHASE1" | "PHASE2" | "PHASE3" | "PHASE4" | "EARLY_PHASE1" | "NA",
                         combined with "/" in API order, e.g. "PHASE2/PHASE3"
  overall_status         the API enum, e.g. "RECRUITING", "ACTIVE_NOT_RECRUITING", "COMPLETED"
  *_date                 as the record gives it: "YYYY-MM" or "YYYY-MM-DD"
  *_date_type (incl. start_date_type), enrollment_type   "ACTUAL" | "ESTIMATED"
  enrollment             int
  lead_sponsor, brief_title, official_title   str
  condition, intervention   list[str] (a fact's value must equal one entry, case-insensitive)
  last_update_post_date  "YYYY-MM-DD"

openFDA Drugs@FDA (FdaApplication.field_value):
  sponsor_name, application_type ("NDA" | "BLA" | "ANDA")   str
  brand_name, generic_name   list[str] (a fact's value must equal one entry, case-insensitive)
  submission_type ("ORIG" | "SUPPL"), submission_status (e.g. "AP")   str, per submission
  submission_status_date   "YYYY-MM-DD", per submission
  approval_date          "YYYY-MM-DD": the earliest approved ORIG submission, unless a
                         submission number ("ORIG-1", "SUPPL-15") is given
  field_value raises ValueError for an unknown field, a submission-level field without a
  submission number, or an ambiguous bare number; None means the record lacks the value.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Protocol


@dataclass(frozen=True)
class Filing:
    cik: int
    accession: str  # 0001234567-26-000123
    form: str  # 10-Q, 10-K, 8-K, 8-K/A ...
    filed: date
    report_date: date | None
    primary_document: str  # file name within the filing folder
    url: str  # https://www.sec.gov/Archives/edgar/data/<cik>/<accession no dashes>/<primary_document>
    items: str = ""  # 8-K item numbers, e.g. "2.02,9.01"
    description: str = ""


@dataclass(frozen=True)
class FtsHit:
    """One EDGAR full-text-search hit: a document inside a filing."""

    accession: str
    ciks: tuple[int, ...]
    form: str
    filed: date
    url: str  # the matching document's URL on www.sec.gov
    document: str  # file name of the matching document (may be an exhibit)


class Edgar(Protocol):
    def cik_for_ticker(self, ticker: str) -> int | None: ...

    def submissions(self, cik: int, max_age: timedelta | None = ...) -> dict[str, Any]:
        """Raw data.sec.gov/submissions/CIK##########.json."""

    def filings(
        self,
        cik: int,
        forms: set[str] | None = None,
        since: date | None = None,
        max_age: timedelta | None = ...,
    ) -> list[Filing]:
        """Filings newest first, merged across the recent list and older pages."""

    def company_facts(self, cik: int, max_age: timedelta | None = ...) -> dict[str, Any]:
        """Raw data.sec.gov/api/xbrl/companyfacts/CIK##########.json."""

    def filing_documents(self, cik: int, accession: str, max_age: timedelta | None = ...) -> list[dict]:
        """Documents in a filing (name, type e.g. EX-99.1, description, url), from its index."""

    def document_text(self, url: str, max_age: timedelta | None = ...) -> str:
        """Visible text of a www.sec.gov document via bankdesk.text.html_to_text (plain .txt as-is)."""

    def full_text_search(
        self,
        query: str,
        ciks: list[int] | None = None,
        forms: list[str] | None = None,
        start: date | None = None,
        end: date | None = None,
        max_age: timedelta | None = ...,
    ) -> list[FtsHit]:
        """EDGAR full-text search (efts.sec.gov), newest first."""


class TrialRecord(Protocol):
    nct_id: str
    raw: dict[str, Any]

    def field_value(self, field: str) -> Any:
        """The canonical value of a CtgovField (see module docstring); None if absent."""


class Ctgov(Protocol):
    def study(self, nct_id: str, max_age: timedelta | None = ...) -> TrialRecord: ...

    def search(
        self,
        sponsor: str | None = None,
        query: str | None = None,
        statuses: list[str] | None = None,
        max_results: int = 50,
        max_age: timedelta | None = ...,
    ) -> list[TrialRecord]: ...


class FdaApplication(Protocol):
    application_number: str
    raw: dict[str, Any]

    def field_value(self, field: str, submission_number: str | None = None) -> Any:
        """The canonical value of an OpenFdaField (see module docstring); None if absent."""


class OpenFda(Protocol):
    def application(self, application_number: str, max_age: timedelta | None = ...) -> FdaApplication: ...

    def search_applications(
        self,
        sponsor: str | None = None,
        brand: str | None = None,
        generic: str | None = None,
        limit: int = 25,
        max_age: timedelta | None = ...,
    ) -> list[FdaApplication]: ...
