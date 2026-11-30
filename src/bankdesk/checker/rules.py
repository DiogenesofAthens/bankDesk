"""Per-fact rules from the sector's rules.yaml: allowed kinds, metric definitions, formats.

A fact that breaks a rule gets status rule_violation and isn't tied to its source: the
analyst has to change what the fact is (its kind, concept, field or metric) before a source
check means anything.
"""

from __future__ import annotations

from bankdesk.brief import Brief, Fact
from bankdesk.config import Rules

from .values import canonical_date, canonical_period, parse

CTGOV_VALUE_TYPES = {
    "enrollment": "number",
    "start_date": "date",
    "primary_completion_date": "date",
    "completion_date": "date",
    "last_update_post_date": "date",
}
OPENFDA_VALUE_TYPES = {"submission_status_date": "date", "approval_date": "date"}
OPENFDA_SUBMISSION_FIELDS = {"submission_type", "submission_status", "submission_status_date"}


def _suggest(value: str, kind: str) -> str:
    """' Did you mean 2027-H1?' when the value reads as exactly one date or period."""
    found = [m.value for m in parse(value) if m.kind == kind and m.value]
    return f" Did you mean {found[0]!r}?" if len(set(found)) == 1 else ""


def _expected_value_type(fact: Fact) -> str | None:
    src = fact.source
    if src.type in ("xbrl", "derived"):
        return "number"
    if src.type == "ctgov":
        return CTGOV_VALUE_TYPES.get(src.field, "text")
    if src.type == "openfda":
        return OPENFDA_VALUE_TYPES.get(src.field, "text")
    return None  # document: any type, as long as the quote states it


def rule_violations(fact: Fact, brief: Brief, rules: Rules) -> list[str]:
    """Every rule the fact breaks, each as one sentence the analyst can act on."""
    out: list[str] = []
    src = fact.source
    kind = src.type

    if kind not in rules.facts.allowed_kinds:
        out.append(f"source kind '{kind}' isn't allowed in this sector (allowed: {', '.join(rules.facts.allowed_kinds)}).")

    want = _expected_value_type(fact)
    if want and fact.value_type != want:
        what = f"{kind} field {src.field}" if kind in ("ctgov", "openfda") else f"a {kind} fact"
        out.append(f"{what} must have value_type {want}, not {fact.value_type}.")
    if fact.value_type == "date" and isinstance(fact.value, str) and canonical_date(fact.value) is None:
        out.append(f"value {fact.value!r} isn't a date in the form YYYY-MM-DD or YYYY-MM.{_suggest(fact.value, 'date')}")
    if fact.value_type == "period" and isinstance(fact.value, str) and canonical_period(fact.value) is None:
        out.append(
            f"value {fact.value!r} isn't a period form: use YYYY, YYYY-H1/H2, YYYY-Q1..Q4, YYYY-MM, "
            "YYYY-YE (year-end) or YYYY-MID (mid-year). Vaguer timing ('early 2027') must be "
            f"value_type text quoted from a document.{_suggest(fact.value, 'period')}"
        )
    if kind == "xbrl" and fact.unit and fact.unit.casefold() != src.unit.casefold():
        out.append(f"the fact's unit {fact.unit!r} differs from its XBRL unit {src.unit!r}; make them the same.")
    if kind == "openfda" and src.field in OPENFDA_SUBMISSION_FIELDS and not src.submission_number:
        out.append(f"openFDA field {src.field} is per submission: give submission_number as openfda_application shows it, e.g. \"ORIG-1\" or \"SUPPL-15\".")

    if fact.metric is None:
        return out
    metric = rules.metrics.get(fact.metric)
    if metric is None:
        out.append(f"metric '{fact.metric}' isn't defined in this sector's rules (defined: {', '.join(sorted(rules.metrics))}).")
        return out
    if kind not in metric.kinds:
        out.append(f"metric '{fact.metric}' may come only from {', '.join(metric.kinds)}, not {kind}.")
    if kind == "xbrl" and metric.concepts:
        concept = f"{src.taxonomy}:{src.concept}"
        if concept not in metric.concepts:
            out.append(f"metric '{fact.metric}' allows only these XBRL concepts: {', '.join(metric.concepts)}; got {concept}.")
    if kind in ("ctgov", "openfda") and metric.fields and src.field not in metric.fields:
        out.append(f"metric '{fact.metric}' allows only these {kind} fields: {', '.join(metric.fields)}; got {src.field}.")
    if kind == "derived" and metric.derived_input_metrics:
        facts = brief.fact_map()
        for fid in src.inputs():
            f = facts.get(fid)
            if f is None:
                continue  # reported by the derived check
            if f.metric not in metric.derived_input_metrics:
                out.append(
                    f"input {fid} has metric {f.metric!r}; metric '{fact.metric}' takes inputs with metrics "
                    f"{', '.join(metric.derived_input_metrics)}. Set {fid}'s metric (and source) accordingly."
                )
    if metric.require_latest_mention and kind == "document" and not (fact.subject or "").strip():
        out.append(
            f"metric '{fact.metric}' requires a subject (the drug, trial or program the fact is about), "
            "so the checker can confirm this is the latest filing that mentions it."
        )
    return out
