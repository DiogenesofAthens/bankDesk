"""The brief and its facts: the contract between analysts, the checker and the renderer.

How a brief carries its evidence, in plain terms:

- The analyst writes **sentences with slots**: "Cash and investments were {F1} at {F2}."
- Every slot points to a **fact**, and every fact names **exactly where it came from**: an XBRL
  value in a specific filing, a field of a ClinicalTrials.gov record, a verbatim quote from a
  filing on sec.gov, an openFDA application record, or arithmetic over other facts.
- The **checker** (code, not a model) re-reads each source live and compares. Prose may not
  contain a bare number or date outside a slot, so nothing factual slips past uncited.
- The **renderer** fills the slots from the structured values, so the published text can't
  drift from what was checked.

Value formats (value_type):
- number: an int or float in the fact's unit (USD amounts in dollars, not millions).
- date: ISO "YYYY-MM-DD", or "YYYY-MM" when the source gives only a month.
- period: "YYYY" (a year), "YYYY-Hn" (half), "YYYY-Qn" (quarter), "YYYY-MM" (month),
  "YYYY-YE" (year-end / end of the year), "YYYY-MID" (mid-year).
- text: a short string that must appear in (document) or equal (ctgov/openfda) the source.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

FACT_ID = re.compile(r"^F\d{1,4}$")
SLOT = re.compile(r"\{(F\d{1,4})\}")
ACCESSION = re.compile(r"^\d{10}-\d{2}-\d{6}$")
NCT_ID = re.compile(r"^NCT\d{8}$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- sources: where a fact came from -------------------------------------------------------


class XbrlSource(_Strict):
    """A value from SEC's XBRL company facts (data.sec.gov/api/xbrl/companyfacts)."""

    type: Literal["xbrl"] = "xbrl"
    cik: int
    taxonomy: Literal["us-gaap", "dei", "ifrs-full", "srt"] = "us-gaap"
    concept: str
    unit: str = "USD"
    period_start: date | None = None  # duration facts (cash flow, income); None for instants
    period_end: date
    accession: str  # the filing that reported this value, e.g. 0001628171-26-000045
    form: str | None = None

    @field_validator("accession")
    @classmethod
    def _accession(cls, v: str) -> str:
        if not ACCESSION.match(v):
            raise ValueError(f"accession must look like 0001234567-26-000123, got {v!r}")
        return v


CtgovField = Literal[
    "brief_title",
    "official_title",
    "overall_status",
    "phase",
    "enrollment",
    "enrollment_type",
    "start_date",
    "start_date_type",
    "primary_completion_date",
    "primary_completion_date_type",
    "completion_date",
    "completion_date_type",
    "lead_sponsor",
    "condition",
    "intervention",
    "last_update_post_date",
]


class CtgovSource(_Strict):
    """One field of a ClinicalTrials.gov study record (API v2)."""

    type: Literal["ctgov"] = "ctgov"
    nct_id: str
    field: CtgovField

    @field_validator("nct_id")
    @classmethod
    def _nct(cls, v: str) -> str:
        if not NCT_ID.match(v):
            raise ValueError(f"nct_id must look like NCT01234567, got {v!r}")
        return v


class DocumentSource(_Strict):
    """A verbatim quote from a company filing on sec.gov (press releases: the 8-K's EX-99.1)."""

    type: Literal["document"] = "document"
    url: str
    cik: int  # the filer: usually the company, or the acquirer once a target stops filing
    accession: str
    form: str
    filed: date
    quote: str = Field(min_length=12, max_length=800)

    @field_validator("accession")
    @classmethod
    def _accession(cls, v: str) -> str:
        if not ACCESSION.match(v):
            raise ValueError(f"accession must look like 0001234567-26-000123, got {v!r}")
        return v


OpenFdaField = Literal[
    "sponsor_name",
    "brand_name",
    "generic_name",
    "application_type",
    "submission_type",
    "submission_status",
    "submission_status_date",
    "approval_date",
]


class OpenFdaSource(_Strict):
    """A field of an openFDA Drugs@FDA application (and optionally one of its submissions)."""

    type: Literal["openfda"] = "openfda"
    application_number: str  # e.g. BLA761115
    field: OpenFdaField
    # Submission-level fields need it, as openfda_application shows it: "ORIG-1" or "SUPPL-15".
    # (Bare numbers are ambiguous: many applications have both an ORIG-1 and a SUPPL-1.)
    submission_number: str | None = None


class DerivedSource(_Strict):
    """Arithmetic over other facts, e.g. runway = cash / quarterly burn.

    expr uses fact ids, numbers, + - * / and parentheses: "F1 / -(F3 - F4)". The checker
    recomputes it from the inputs (which must tie themselves) and rounds to `decimals`.
    """

    type: Literal["derived"] = "derived"
    expr: str
    decimals: int = Field(default=1, ge=0, le=6)

    def inputs(self) -> list[str]:
        return sorted(set(re.findall(r"\bF\d{1,4}\b", self.expr)))


Source = Annotated[
    Union[XbrlSource, CtgovSource, DocumentSource, OpenFdaSource, DerivedSource],
    Field(discriminator="type"),
]


# --- facts and the brief --------------------------------------------------------------------


class Fact(_Strict):
    id: str
    label: str = Field(min_length=3, max_length=200)  # what this is, in words
    metric: str | None = None  # a metric named in the sector's rules.yaml
    subject: str | None = None  # the asset, trial, deal or program the fact is about
    value: int | float | str
    value_type: Literal["number", "date", "period", "text"]
    unit: str | None = None  # USD, shares, quarters, participants ...
    source: Source

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not FACT_ID.match(v):
            raise ValueError(f"fact id must look like F1, got {v!r}")
        return v

    @model_validator(mode="after")
    def _value_matches_type(self) -> "Fact":
        if self.value_type == "number" and not isinstance(self.value, (int, float)):
            raise ValueError(f"{self.id}: value_type number needs a numeric value")
        if self.value_type != "number" and not isinstance(self.value, str):
            raise ValueError(f"{self.id}: value_type {self.value_type} needs a string value")
        return self

    @property
    def kind(self) -> str:
        return self.source.type


class Table(_Strict):
    columns: list[str]
    rows: list[list[str]]  # cells are text with {F#} slots

    @model_validator(mode="after")
    def _shape(self) -> "Table":
        for i, row in enumerate(self.rows):
            if len(row) != len(self.columns):
                raise ValueError(f"table row {i} has {len(row)} cells, expected {len(self.columns)}")
        return self


class Section(_Strict):
    key: str  # a section key from the sector's template.yaml
    paragraphs: list[str] = []  # text with {F#} slots
    table: Table | None = None

    def texts(self) -> list[str]:
        out = list(self.paragraphs)
        if self.table:
            out += [cell for row in self.table.rows for cell in row]
        return out


class Brief(_Strict):
    schema_version: Literal[1] = 1
    sector: str
    ticker: str
    company: str
    cik: int
    as_of: date
    sections: list[Section]
    facts: list[Fact]

    def fact_map(self) -> dict[str, Fact]:
        return {f.id: f for f in self.facts}

    def slots_used(self) -> set[str]:
        return {m for s in self.sections for t in s.texts() for m in SLOT.findall(t)}

    @model_validator(mode="after")
    def _ids_unique(self) -> "Brief":
        seen: set[str] = set()
        for f in self.facts:
            if f.id in seen:
                raise ValueError(f"duplicate fact id {f.id}")
            seen.add(f.id)
        return self


def brief_json_schema() -> dict:
    """The JSON schema the analyst's submit_brief tool takes."""
    return Brief.model_json_schema()
