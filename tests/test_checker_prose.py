"""Prose lint: bare numbers, dates, periods and phases outside slots, and banned phrases."""

from __future__ import annotations

import pytest

from bankdesk.brief import Brief
from bankdesk.checker.prose import (
    Text,
    company_tokens,
    is_identifier,
    lint_prose,
    lint_text,
)
from bankdesk.config import load_sector


def hits(text, allowed=frozenset()):
    return [(i.code, i.detail.split('"')[1]) for i in lint_text(Text("w", text), set(allowed))]


@pytest.mark.parametrize(
    "text",
    [
        "VK2735 is a dual GLP-1/GIP receptor agonist.",
        "Programs target CD19, IL-23, PD-L1, HER2, BCMA-CAR and 5-HT2A.",
        "The trial is registered as NCT07221500.",
        "mRNA-1273 and H5N1 vaccines; a T2D cohort.",
        "Cash was {F1} at {F2}, a runway of {F6}.",
        "A {F7} trial of VK2735 is {F8}; topline is expected in {F9}.",
        "Phase {F7}",
        "Per the 10-Q and the 8-K/A, the company filed an S-1.",
        "One of the programs is first-in-class in second-line therapy.",
        "Hundreds of patients enrolled across trials dosed twice daily.",
        "May be approved, the company says.",
        "the trial's phase is {F4}",
        "The company may march ahead.",
        "This is the first brief on the company.",
    ],
)
def test_allowed(text):
    assert hits(text) == []


@pytest.mark.parametrize(
    "text,expected",
    [
        ("The company has 3 programs.", [("bare_number", "3")]),
        ("A response rate of 45.5% in the trial.", [("bare_number", "45.5")]),
        ("Revenue of 1,234 units.", [("bare_number", "1,234")]),
        ("A Phase 3 trial.", [("bare_phase", "Phase 3")]),
        ("A Phase III trial.", [("bare_phase", "Phase III")]),
        ("A phase 2b study.", [("bare_phase", "phase 2b")]),
        ("A Phase 1/2 study.", [("bare_phase", "Phase 1/2")]),
        ("A Ph3 study.", [("bare_phase", "Ph3")]),
        ("Topline in Q4.", [("bare_period", "Q4")]),
        ("Topline in 4Q.", [("bare_period", "4Q")]),
        ("Topline in H1.", [("bare_period", "H1")]),
        ("Topline in 1H.", [("bare_period", "1H")]),
        ("Topline in Q4'26.", [("bare_period", "Q4'26")]),
        ("FY2026 results.", [("bare_period", "FY2026")]),
        ("Data in the first half of {F3}.", [("bare_period", "first half")]),
        ("Data in the fourth quarter.", [("bare_period", "fourth quarter")]),
        ("Data by year-end.", [("bare_period", "year-end")]),
        ("Data in early {F3}.", [("bare_period", "early {F3}")]),
        ("Data in mid-{F3}.", [("bare_period", "mid-{F3}")]),
        ("Data by the end of {F3}.", [("bare_period", "end of {F3}")]),
        ("Data in December.", [("bare_month", "December")]),
        ("Data in Dec. {F3}.", [("bare_month", "Dec.")]),
        ("The FDA may act in May.", [("bare_month", "May")]),
        ("May {F3} brings data.", [("bare_month", "May")]),
        ("The company runs two trials.", [("spelled_number", "two")]),
        ("An upfront payment of {F1} million.", [("spelled_number", "million")]),
        ("Type 2 diabetes.", [("bare_number", "2")]),
        ("Data in mid-2027.", [("bare_number", "mid-2027")]),
        ("A 10mg dose.", [("bare_number", "10mg")]),
        ("A 2nd trial.", [("bare_number", "2nd")]),
        ("The A Phase 3 trial reads out in Q4 2026.", [("bare_phase", "Phase 3"), ("bare_period", "Q4"), ("bare_number", "2026")]),
    ],
)
def test_flagged(text, expected):
    assert hits(text) == expected


@pytest.mark.parametrize(
    "token,ok",
    [
        ("VK2735", True), ("GLP-1", True), ("CD19", True), ("IL-23", True), ("NCT07221500", True), ("PD-L1/PD-1", True),
        ("COVID-19", True), ("10-K", True), ("8-K/A", True), ("S-1", True), ("5-HT2A", True),
        ("2026", False), ("1.5", False), ("2nd", False), ("10mg", False), ("mid-2027", False), ("covid-19", False), ("4D-150", False),
    ],
)
def test_is_identifier(token, ok):
    assert is_identifier(token) is ok


def test_company_name_tokens_are_allowed():
    b = Brief.model_validate(
        {"sector": "biotech", "ticker": "FDMT", "company": "4D Molecular Therapeutics, Inc.", "cik": 1, "as_of": "2026-11-30",
         "sections": [], "facts": []}
    )
    allowed = company_tokens(b)
    assert allowed == {"4d"}
    assert hits("4D-150 is the lead program of 4D Molecular Therapeutics.", allowed) == []
    assert hits("4D reported 3 programs.", allowed) == [("bare_number", "3")]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("A trial in type 2 diabetes.", []),
        ("A trial in Type 1 Diabetes.", []),
        ("Adults with type 2 and obesity.", []),
        ("A COVID-19 vaccine.", []),
        ("Patients with 22q11.2 deletion syndrome.", []),
        ("A 505(b)(2) NDA and a 351(k) biosimilar were submitted.", []),
        ("A trial in type 3 diabetes.", [("bare_number", "3")]),  # not listed
        ("A trial in type 22 diabetes.", [("bare_number", "22")]),  # whole words only
        ("Type 2 diabetes in 2 cohorts.", [("bare_number", "2")]),  # the rest of the text is still linted
    ],
)
def test_sector_allowed_phrases(text, expected):
    phrases = load_sector("biotech").rules.prose.allowed_phrases
    assert "type 2 diabetes" in phrases
    found = [(i.code, i.detail.split('"')[1]) for i in lint_text(Text("w", text), set(), phrases)]
    assert found == expected


def test_allowed_phrases_reach_lint_prose_from_rules():
    rules = load_sector("biotech").rules.prose
    b = Brief.model_validate(
        {"sector": "biotech", "ticker": "X", "company": "X", "cik": 1, "as_of": "2026-11-30",
         "sections": [{"key": "pipeline", "paragraphs": ["An oral agent for type 2 diabetes and 22q11.2 deletion syndrome."]}],
         "facts": []}
    )
    assert lint_prose(b, rules) == []
    assert [i.code for i in lint_prose(b, rules.model_copy(update={"allowed_phrases": []}))] == ["bare_number", "bare_number"]


def test_banned_patterns_run_case_insensitively_and_each_hit_is_blocking():
    rules = load_sector("biotech").rules.prose
    b = Brief.model_validate(
        {
            "sector": "biotech", "ticker": "EXBO", "company": "Example Bio", "cik": 1, "as_of": "2026-11-30",
            "sections": [
                {"key": "catalysts", "paragraphs": ["We Believe the data are PROMISING and the shares look Undervalued."]},
                {"key": "pipeline", "table": {"columns": ["Asset", "Indication", "Phase", "Trial status", "Next readout"],
                                              "rows": [["X", "Y", "{F1}", "Likely to succeed", "a Price Target"]]}},
            ],
            "facts": [],
        }
    )
    issues = [i for i in lint_prose(b, rules) if i.code == "banned_phrase"]
    assert len(issues) == 5 and all(i.blocking for i in issues)
    assert {i.where for i in issues} == {
        "section 'catalysts', paragraph 1",
        "section 'pipeline', table row 1, column 'Trial status'",
        "section 'pipeline', table row 1, column 'Next readout'",
    }
    assert any('"We Believe"' in i.detail for i in issues)


def test_bad_banned_pattern_is_reported_not_raised():
    rules = load_sector("biotech").rules.prose.model_copy(update={"banned_patterns": ["(unclosed"]})
    b = Brief.model_validate(
        {"sector": "biotech", "ticker": "X", "company": "X", "cik": 1, "as_of": "2026-11-30", "sections": [], "facts": []}
    )
    assert [i.code for i in lint_prose(b, rules)] == ["bad_banned_pattern"]


def test_forbid_bare_numbers_off_still_runs_banned_patterns():
    rules = load_sector("biotech").rules.prose.model_copy(update={"forbid_bare_numbers": False})
    b = Brief.model_validate(
        {"sector": "biotech", "ticker": "X", "company": "X", "cik": 1, "as_of": "2026-11-30",
         "sections": [{"key": "changes", "paragraphs": ["3 programs; a price target."]}], "facts": []}
    )
    assert [i.code for i in lint_prose(b, rules)] == ["banned_phrase"]
