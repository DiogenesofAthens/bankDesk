"""check_brief: run every check on a brief and decide whether it may publish.

The order, in plain terms:

1. Structure (slots, sections, tables) and prose lint (bare numbers, banned phrases) produce
   issues.
2. Each fact is checked against the sector's rules, then tied to its live source. Facts
   other than derived ones go first; derived facts follow in dependency order, because a
   derived fact ties only if all its inputs tied.
3. The brief passes when every fact tied, no blocking issue exists and the tie rate meets
   rules.publish.min_tie_rate.

Sources are read through a per-check memo: each distinct call (one company_facts per CIK, one
document per URL, one study per NCT ID, one search per query) is made once per check_brief
call, so a brief with thirty XBRL facts downloads its company facts once. Reads are still
fresh (max_age defaults to zero); the memo only lasts for one check.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from bankdesk.brief import Brief, Fact
from bankdesk.config import Sector
from bankdesk.sources import Ctgov, Edgar, OpenFda
from bankdesk.sources.http import NotFound, SECAccessBlocked

from . import derived as dv
from .prose import lint_prose
from .report import STATUSES, CheckReport, FactResult, Issue
from .rules import rule_violations
from .structure import check_structure
from .ties import (
    Ctx,
    _result,
    check_ctgov,
    check_document,
    check_openfda,
    check_xbrl,
    fmt_num,
)


def _freeze(v: Any) -> Any:
    if isinstance(v, dict):
        return tuple(sorted((k, _freeze(x)) for k, x in v.items()))
    if isinstance(v, (list, tuple)):
        return tuple(_freeze(x) for x in v)
    if isinstance(v, set):
        return frozenset(_freeze(x) for x in v)
    return v


class Memo:
    """Wraps a source client so each distinct call runs once; results and exceptions are kept."""

    def __init__(self, inner: Any):
        self._inner = inner
        self._cache: dict[tuple, tuple[bool, Any]] = {}

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._inner, name)
        if not callable(target):
            return target

        def call(*args: Any, **kwargs: Any) -> Any:
            key = (name, _freeze(args), _freeze(kwargs))
            if key in self._cache:
                ok, val = self._cache[key]
                if ok:
                    return val
                raise val
            try:
                val = target(*args, **kwargs)
            except Exception as e:
                self._cache[key] = (False, e)
                raise
            self._cache[key] = (True, val)
            return val

        return call


def _ytd_partners(brief: Brief) -> dict[str, str]:
    """XBRL inputs that are the earlier operand of a same-fiscal-year difference.

    Quarterly burn from year-to-date cash flow is YTD(this quarter) - YTD(last quarter). The
    earlier YTD is, by design, not the latest period, so the latest-period rule would call it
    stale. It is exempt when a derived fact also takes a later value of the same concept, unit
    and period_start (the same fiscal year, reported further).
    """
    facts = brief.fact_map()
    out: dict[str, str] = {}
    for f in brief.facts:
        if f.source.type != "derived":
            continue
        xs = [facts[i] for i in f.source.inputs() if i in facts and facts[i].source.type == "xbrl"]
        for a in xs:
            sa = a.source
            if sa.period_start is None:
                continue
            for b in xs:
                sb = b.source
                if (
                    b.id != a.id
                    and (sb.cik, sb.taxonomy, sb.concept, sb.unit, sb.period_start) == (sa.cik, sa.taxonomy, sa.concept, sa.unit, sa.period_start)
                    and sb.period_end > sa.period_end
                ):
                    out.setdefault(a.id, b.id)
    return out


def _derived_order(brief: Brief) -> tuple[list[Fact], set[str]]:
    """Derived facts in dependency order, and the ids caught in a cycle."""
    derived = {f.id: f for f in brief.facts if f.source.type == "derived"}
    order: list[Fact] = []
    state: dict[str, int] = {}  # 1 visiting, 2 done
    cyclic: set[str] = set()

    def visit(fid: str, stack: list[str]) -> None:
        if state.get(fid) == 2:
            return
        if state.get(fid) == 1:
            cyclic.update(stack[stack.index(fid):])
            return
        state[fid] = 1
        for dep in derived[fid].source.inputs():
            if dep in derived:
                visit(dep, stack + [dep])
        state[fid] = 2
        order.append(derived[fid])

    for fid in derived:
        visit(fid, [fid])
    return order, cyclic


def check_derived(ctx: Ctx, fact: Fact) -> FactResult:
    src = fact.source
    facts = ctx.brief.fact_map()
    try:
        tree = dv.parse_expr(src.expr)
    except dv.ExprError as e:
        return _result(fact, "rule_violation", str(e), expr=src.expr)
    ids = dv.names(tree)
    ev: dict[str, Any] = {"expr": src.expr, "decimals": src.decimals}
    missing = [i for i in ids if i not in facts]
    if missing:
        return _result(fact, "rule_violation", f"expr {src.expr!r} uses {', '.join(missing)}, which isn't a fact in this brief.", **ev)
    if fact.id in ids:
        return _result(fact, "rule_violation", f"expr {src.expr!r} uses {fact.id} itself.", **ev)

    values = {}
    for i in ids:
        f = facts[i]
        if f.value_type != "number" or isinstance(f.value, str):
            return _result(fact, "error", f"input {i} is value_type {f.value_type}; derived inputs must be number facts.", **ev)
        r = ctx.results.get(i)
        if r is None or r.status != "tied":
            why = f" ({r.status}: fix {i} first)" if r is not None else ""
            return _result(fact, "error", f"input {i} did not tie{why}, so {fact.id} can't be checked.", **ev)
        values[i] = dv.to_decimal(f.value)
    ev["inputs"] = {i: facts[i].value for i in ids}
    try:
        computed = dv.evaluate(tree, values)
    except ZeroDivisionError as e:
        return _result(fact, "error", f"expr {src.expr!r} divides by zero ({e} is 0).", **ev)
    got = dv.round_to(computed, src.decimals)
    mine = dv.round_to(dv.to_decimal(fact.value), src.decimals)
    ev.update(computed=str(computed), rounded=str(got))
    shown = ", ".join(f"{i} = {fmt_num(facts[i].value)}" for i in ids)
    places = f"{src.decimals} decimal place{'s' if src.decimals != 1 else ''}"
    exact = dv.round_to(computed, src.decimals + 4).normalize()
    if got == mine:
        return _result(fact, "tied", f"{src.expr} with {shown} = {got} (rounded to {places}).", **ev)
    return _result(
        fact,
        "mismatch",
        f"{fact.id} says {fmt_num(fact.value)}, but {src.expr} with {shown} = {exact:f}, "
        f"which rounds to {got} at {places}. Use {got}.",
        **ev,
    )


_CHECKS: dict[str, Callable[[Ctx, Fact], FactResult]] = {
    "xbrl": check_xbrl,
    "ctgov": check_ctgov,
    "openfda": check_openfda,
    "document": check_document,
    "derived": check_derived,
}


def _check_fact(ctx: Ctx, fact: Fact) -> FactResult:
    problems = rule_violations(fact, ctx.brief, ctx.rules)
    if problems:
        return _result(fact, "rule_violation", " ".join(problems))
    try:
        return _CHECKS[fact.kind](ctx, fact)
    except NotFound as e:
        return _result(fact, "not_found", f"the source returned not found: {e}")
    except SECAccessBlocked as e:
        if not any(i.code == "sec_blocked" for i in ctx.issues):
            ctx.issues.append(
                Issue(
                    code="sec_blocked",
                    where="EDGAR",
                    detail=f"SEC refused a request ({e}). All SEC traffic stopped for this run. Report it; don't work around it.",
                )
            )
        return _result(fact, "error", f"SEC refused the request, so this fact couldn't be checked: {e}")
    except Exception as e:  # noqa: BLE001 - one fact's failure never crashes the check
        return _result(fact, "error", f"the check couldn't finish ({type(e).__name__}: {e}). Retry; if it persists, cite a different source.")


def check_brief(
    brief: Brief,
    sector: Sector,
    *,
    edgar: Edgar,
    ctgov: Ctgov,
    openfda: OpenFda,
    max_age: timedelta = timedelta(0),
) -> CheckReport:
    """Check every fact and rule in a brief against its live sources and the sector's rules."""
    rules = sector.rules
    ctx = Ctx(
        brief=brief,
        rules=rules,
        edgar=Memo(edgar),
        ctgov=Memo(ctgov),
        openfda=Memo(openfda),
        max_age=max_age,
        ytd_partners=_ytd_partners(brief),
    )
    derived_inputs = {i for f in brief.facts if f.source.type == "derived" for i in f.source.inputs()}

    issues: list[Issue] = []
    if brief.sector != sector.key:
        issues.append(
            Issue(
                code="sector_mismatch",
                where="brief.sector",
                detail=f"the brief says sector {brief.sector!r} but was checked against {sector.key!r} rules.",
                blocking=False,
            )
        )
    issues += check_structure(brief, sector.template, derived_inputs)
    issues += lint_prose(brief, rules.prose)
    if not brief.facts:
        issues.append(Issue(code="no_facts", where="brief.facts", detail="the brief has no facts; every brief needs cited facts."))

    derived_order, cyclic = _derived_order(brief)
    for fact in brief.facts:
        if fact.kind != "derived":
            ctx.results[fact.id] = _check_fact(ctx, fact)
    for fact in derived_order:
        if fact.id in cyclic:
            ctx.results[fact.id] = _result(
                fact, "rule_violation", f"derived fact {fact.id} depends on itself through {', '.join(sorted(cyclic))}."
            )
        else:
            ctx.results[fact.id] = _check_fact(ctx, fact)
    issues += ctx.issues

    results = [ctx.results[f.id] for f in brief.facts]
    counts = {s: 0 for s in STATUSES}
    for r in results:
        counts[r.status] += 1
    total = len(results)
    tied = counts["tied"]
    tie_rate = tied / total if total else 0.0
    min_rate = rules.publish.min_tie_rate
    passed = total > 0 and tied == total and not any(i.blocking for i in issues) and tie_rate >= min_rate
    return CheckReport(
        sector=sector.key,
        ticker=brief.ticker,
        company=brief.company,
        cik=brief.cik,
        as_of=brief.as_of,
        passed=passed,
        tie_rate=tie_rate,
        facts_total=total,
        facts_tied=tied,
        min_tie_rate=min_rate,
        counts=counts,
        fact_results=results,
        issues=issues,
        checked_at=datetime.now(timezone.utc),
    )
