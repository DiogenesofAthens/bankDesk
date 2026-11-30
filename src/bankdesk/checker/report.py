"""The check report: what the checker found, for the analyst who fixes the brief and the human
who reads it.

Every fact gets one status:

- tied: the source states exactly this value.
- mismatch: the source states a different value (the detail gives the source's value).
- not_found: the cited source, period, accession, quote or field doesn't exist.
- stale: the value ties, but the sector requires the latest period and a later one exists.
- superseded: the quote ties, but a newer company filing mentions the same subject with one
  of the metric's mention terms; cite that filing instead.
- rule_violation: the fact breaks the sector's rules (kind, metric, concept, field, format).
- error: the check couldn't finish (a source failed, or a derived fact's input didn't tie).

Issues are problems that aren't one fact's: structure, prose lint, banned phrases. Blocking
issues fail the brief; non-blocking ones (unused facts) are warnings.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

FactStatus = Literal["tied", "mismatch", "not_found", "stale", "superseded", "rule_violation", "error"]
STATUSES: tuple[str, ...] = ("tied", "mismatch", "not_found", "stale", "superseded", "rule_violation", "error")


class FactResult(BaseModel):
    fact_id: str
    kind: str
    status: FactStatus
    detail: str  # written for the analyst: what's wrong and what the source says
    label: str = ""
    metric: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)  # url, accession, matched text, values


class Issue(BaseModel):
    code: str  # e.g. unknown_slot, missing_section, bare_number, banned_phrase, unused_fact
    where: str  # "section 'pipeline', table row 2, column 'Phase'" or a fact id
    detail: str
    blocking: bool = True


class CheckReport(BaseModel):
    sector: str
    ticker: str
    company: str
    cik: int
    as_of: date
    passed: bool
    tie_rate: float  # facts tied / facts total (0.0 for a brief with no facts)
    facts_total: int
    facts_tied: int
    min_tie_rate: float
    counts: dict[str, int]  # facts by status, every status present
    fact_results: list[FactResult]
    issues: list[Issue]
    checked_at: datetime

    def failures(self) -> list[FactResult]:
        return [r for r in self.fact_results if r.status != "tied"]

    def blocking_issues(self) -> list[Issue]:
        return [i for i in self.issues if i.blocking]


def _one_line(s: str) -> str:
    return " ".join(s.split())


def format_report(report: CheckReport) -> str:
    """Markdown a human reads in 20 seconds: verdict, tie rate, then failures first."""
    verdict = "PASSED" if report.passed else "FAILED"
    failures = report.failures()
    blocking = report.blocking_issues()
    warnings = [i for i in report.issues if not i.blocking]
    lines = [
        f"# Check {verdict}: {report.ticker} ({report.company}), brief as of {report.as_of}",
        "",
        f"**Tie rate {report.facts_tied}/{report.facts_total} ({report.tie_rate:.0%})**, "
        f"publish needs {report.min_tie_rate:.0%} and every fact tied. "
        f"{len(failures)} fact{'s' if len(failures) != 1 else ''} failed, "
        f"{len(blocking)} blocking issue{'s' if len(blocking) != 1 else ''}, "
        f"{len(warnings)} warning{'s' if len(warnings) != 1 else ''}.",
    ]
    nonzero = ", ".join(f"{k} {v}" for k, v in report.counts.items() if v)
    if nonzero:
        lines.append(f"Facts by status: {nonzero}.")
    if failures:
        lines += ["", "## Facts that failed", ""]
        for r in failures:
            lines.append(f"- **{r.fact_id}** ({r.kind}, {r.status.replace('_', ' ')}): {_one_line(r.detail)}")
    if blocking:
        lines += ["", "## Blocking issues", ""]
        for i in blocking:
            lines.append(f"- `{i.code}` at {i.where}: {_one_line(i.detail)}")
    if warnings:
        lines += ["", "## Warnings", ""]
        for i in warnings:
            lines.append(f"- `{i.code}` at {i.where}: {_one_line(i.detail)}")
    tied = [r.fact_id for r in report.fact_results if r.status == "tied"]
    if tied:
        lines += ["", f"## Tied ({len(tied)})", "", ", ".join(tied)]
    lines += ["", f"_Checked {report.checked_at.isoformat(timespec='seconds')} against the {report.sector} rules._"]
    return "\n".join(lines) + "\n"
