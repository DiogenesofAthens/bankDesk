"""The checker: deterministic code that ties every fact in a brief to its public source.

    from bankdesk.checker import check_brief, format_report
    report = check_brief(brief, sector, edgar=..., ctgov=..., openfda=...)
    report.passed, report.tie_rate, report.model_dump(mode="json"), format_report(report)

Modules: core (check_brief and the per-check source memo), ties (xbrl, ctgov, openfda and
document ties), derived (the safe expression evaluator), rules (per-fact sector rules),
structure (slots, sections, tables), prose (bare-number lint and banned phrases), values
(reading dates, periods and numbers out of quotes), report (CheckReport and format_report),
cli (bankdesk check).
"""

from .core import check_brief
from .report import STATUSES, CheckReport, FactResult, FactStatus, Issue, format_report

__all__ = ["STATUSES", "CheckReport", "FactResult", "FactStatus", "Issue", "check_brief", "format_report"]
