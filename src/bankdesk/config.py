"""Load a sector's configuration from sectors/<sector>/.

A sector is five files: sector.yaml (sources, models, budgets), coverage.yaml (companies),
rules.yaml (checker rules), template.yaml (brief sections) and analyst.md (desk notes for the
analysts). Nothing sector-specific lives in code.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from bankdesk.settings import SECTORS_DIR


class _Cfg(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Models(_Cfg):
    lead: str
    analyst: str


class Budgets(_Cfg):
    analyst_session_usd: float = Field(gt=0)
    desk_session_usd: float = Field(gt=0)


class SectorMeta(_Cfg):
    sector: str
    name: str
    description: str = ""
    sources: list[str]
    models: Models
    budgets: Budgets
    max_check_rounds: int = 3


class Company(BaseModel):
    model_config = ConfigDict(extra="allow")  # coverage notes (why, catalysts, test) pass through
    ticker: str
    name: str
    cik: int | None = None
    tier: str | None = None
    test: str | None = None


class Coverage(_Cfg):
    sector: str
    companies: list[Company] = []
    alternates: list[dict] = []


class MetricRule(_Cfg):
    kinds: list[str]
    concepts: list[str] = []  # "taxonomy:Concept" for xbrl
    fields: list[str] = []  # ctgov / openfda fields
    derived_input_metrics: list[str] = []
    require_latest_mention: bool = False
    mention_terms: list[str] = []


class DocumentRules(_Cfg):
    allowed_hosts: list[str] = ["www.sec.gov"]


class XbrlRules(_Cfg):
    require_latest_period: list[str] = []


class FactRules(_Cfg):
    allowed_kinds: list[str]
    document: DocumentRules = DocumentRules()
    xbrl: XbrlRules = XbrlRules()


class ProseRules(_Cfg):
    forbid_bare_numbers: bool = True
    banned_patterns: list[str] = []
    # Phrases with digits that are names, not facts (e.g. "type 2 diabetes"); case-insensitive,
    # exempt from the bare-number lint.
    allowed_phrases: list[str] = []


class PublishRules(_Cfg):
    min_tie_rate: float = 1.0


class Rules(_Cfg):
    publish: PublishRules = PublishRules()
    facts: FactRules
    metrics: dict[str, MetricRule] = {}
    prose: ProseRules = ProseRules()


class TemplateSection(_Cfg):
    key: str
    title: str
    required: bool = True
    guidance: str = ""
    table_columns: list[str] | None = None


class Template(_Cfg):
    sections: list[TemplateSection]

    def section(self, key: str) -> TemplateSection | None:
        return next((s for s in self.sections if s.key == key), None)


class Sector(_Cfg):
    meta: SectorMeta
    coverage: Coverage
    rules: Rules
    template: Template
    analyst_notes: str
    path: Path

    @property
    def key(self) -> str:
        return self.meta.sector


def _yaml(p: Path) -> dict:
    with open(p) as f:
        return yaml.safe_load(f) or {}


def load_sector(sector: str, coverage_path: Path | None = None, sectors_dir: Path | None = None) -> Sector:
    """Load sectors/<sector>/. coverage_path overrides coverage.yaml (e.g. a private draft)."""
    root = (sectors_dir or SECTORS_DIR) / sector
    if not root.is_dir():
        raise FileNotFoundError(f"no sector config at {root}")
    notes = root / "analyst.md"
    return Sector(
        meta=SectorMeta(**_yaml(root / "sector.yaml")),
        coverage=Coverage(**_yaml(coverage_path or root / "coverage.yaml")),
        rules=Rules(**_yaml(root / "rules.yaml")),
        template=Template(**_yaml(root / "template.yaml")),
        analyst_notes=notes.read_text() if notes.exists() else "",
        path=root,
    )
