"""Structure checks: slots resolve, sections match the template, tables have its columns."""

from __future__ import annotations

import re

from bankdesk.brief import SLOT, Brief
from bankdesk.config import Template

from .prose import section_texts
from .report import Issue

_BRACES = re.compile(r"\{[^{}]*\}?|\}")


def check_structure(brief: Brief, template: Template, derived_inputs: set[str]) -> list[Issue]:
    issues: list[Issue] = []
    facts = brief.fact_map()
    keys = [s.key for s in template.sections]

    seen: set[str] = set()
    for section in brief.sections:
        tmpl = template.section(section.key)
        where = f"section '{section.key}'"
        if tmpl is None:
            issues.append(
                Issue(
                    code="unknown_section",
                    where=where,
                    detail=f"'{section.key}' isn't a section of this sector's template. Use one of: {', '.join(keys)}.",
                )
            )
        if section.key in seen:
            issues.append(
                Issue(code="duplicate_section", where=where, detail=f"section '{section.key}' appears more than once; merge them.")
            )
        seen.add(section.key)
        if not section.paragraphs and section.table is None:
            issues.append(
                Issue(
                    code="empty_section",
                    where=where,
                    detail="the section has no paragraphs and no table. If there's nothing to report, say so plainly in one paragraph.",
                )
            )
        if tmpl is not None:
            want = tmpl.table_columns
            if want is not None:
                if section.table is None:
                    issues.append(
                        Issue(
                            code="missing_table",
                            where=where,
                            detail=f"this section needs a table with columns {want}. If there are no rows, give the table with no rows and say why in a paragraph.",
                        )
                    )
                elif section.table.columns != want:
                    issues.append(
                        Issue(
                            code="table_columns",
                            where=where,
                            detail=f"table columns are {section.table.columns}; the template requires exactly {want}, in that order.",
                        )
                    )
            elif section.table is not None:
                issues.append(
                    Issue(
                        code="unexpected_table",
                        where=where,
                        detail="the template defines no table for this section; put the content in paragraphs.",
                    )
                )

        for t in section_texts(section):
            for m in SLOT.finditer(t.text):
                if m.group(1) not in facts:
                    issues.append(
                        Issue(
                            code="unknown_slot",
                            where=t.where,
                            detail=f"slot {{{m.group(1)}}} has no fact with id {m.group(1)}. Add the fact or remove the slot.",
                        )
                    )
            for m in _BRACES.finditer(t.text):
                if not SLOT.fullmatch(m.group(0)):
                    issues.append(
                        Issue(
                            code="malformed_slot",
                            where=t.where,
                            detail=f"'{m.group(0)}' isn't a valid slot. Slots look like {{F1}}: braces, a capital F and digits, nothing else.",
                        )
                    )

    for tmpl in template.sections:
        if tmpl.required and tmpl.key not in seen:
            issues.append(
                Issue(
                    code="missing_section",
                    where=f"section '{tmpl.key}'",
                    detail=f"required section '{tmpl.key}' ({tmpl.title}) is missing. Template guidance: {tmpl.guidance}",
                )
            )

    used = brief.slots_used()
    for f in brief.facts:
        if f.id not in used and f.id not in derived_inputs:
            issues.append(
                Issue(
                    code="unused_fact",
                    where=f.id,
                    detail=f"{f.id} ({f.label}) isn't used by any slot or derived fact. It is still checked; remove it if it isn't needed.",
                    blocking=False,
                )
            )
    return issues
