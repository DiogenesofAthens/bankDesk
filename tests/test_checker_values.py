"""values.py: reading dates, periods and numbers out of quotes (table-driven)."""

from __future__ import annotations

import pytest

from bankdesk.checker.values import (
    canonical_date,
    canonical_period,
    parse,
    value_in_quote,
)


def values_of(text, kind, ref_year=None):
    return [m.value for m in parse(text, ref_year) if m.kind == kind]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("The PDUFA target action date is December 27, 2026.", "2026-12-27"),
        ("a PDUFA date of Dec. 27, 2026", "2026-12-27"),
        ("a PDUFA date of Dec 27, 2026", "2026-12-27"),
        ("a PDUFA date of December 27th, 2026", "2026-12-27"),
        ("on 27 December 2026", "2026-12-27"),
        ("on 12/27/2026", "2026-12-27"),
        ("on 2026-12-27", "2026-12-27"),
        ("ON DECEMBER 27, 2026", "2026-12-27"),
        ("expected in December 2026", "2026-12"),
        ("expected in Sept. 2026", "2026-09"),
        ("expected in May 2027", "2027-05"),
    ],
)
def test_dates(text, expected):
    assert values_of(text, "date") == [expected]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("topline data in the first half of 2027", "2027-H1"),
        ("topline data in 1H 2027", "2027-H1"),
        ("topline data in H1 2027", "2027-H1"),
        ("topline data in 1H27", "2027-H1"),
        ("topline data in the second half of 2026", "2026-H2"),
        ("topline data in the second half of fiscal 2026", "2026-H2"),
        ("in the fourth quarter of 2026", "2026-Q4"),
        ("in the fourth quarter of fiscal 2026", "2026-Q4"),
        ("in Q4 2026", "2026-Q4"),
        ("in 4Q 2026", "2026-Q4"),
        ("in Q4'26", "2026-Q4"),
        ("in 4Q26", "2026-Q4"),
        ("by year-end 2026", "2026-YE"),
        ("by the end of 2026", "2026-YE"),
        ("at the end of 2026", "2026-YE"),
        ("data expected mid-2027", "2027-MID"),
        ("data expected in mid 2027", "2027-MID"),
        ("data expected in the middle of 2027", "2027-MID"),
        ("we plan to file in 2027", "2027"),
        ("results for FY2026", "2026"),
        ("expected in December 2026", "2026-12"),
    ],
)
def test_periods(text, expected):
    assert values_of(text, "period") == [expected]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("data are expected in the second half", "2026-H2"),
        ("data are expected in the second half of this year", "2026-H2"),
        ("data are expected in the first half of next year", "2027-H1"),
        ("a filing by year-end", "2026-YE"),
        ("a filing by the end of the year", "2026-YE"),
        ("readout in the fourth quarter", "2026-Q4"),
        ("data at mid-year", "2026-MID"),
        ("we expect to file next year", "2027"),
    ],
)
def test_yearless_periods_read_against_the_filing_year(text, expected):
    assert values_of(text, "period", ref_year=2026) == [expected]
    # Without a filing year they're vague, never guessed.
    assert values_of(text, "period") == [] and [m.kind for m in parse(text)] == ["vague"]


@pytest.mark.parametrize("text", ["early 2027", "late 2026", "the beginning of 2027", "later this year", "early next year"])
def test_vague_timing_has_no_period(text):
    ms = parse(text, ref_year=2026)
    assert [m.kind for m in ms] == ["vague"]


def test_a_year_inside_a_phrase_is_not_read_again():
    assert values_of("first half of 2027", "period") == ["2027-H1"]
    assert values_of("December 27, 2026", "period") == []
    assert values_of("We completed enrollment in 2026 and expect data in the first half of 2027", "period") == ["2026", "2027-H1"]


@pytest.mark.parametrize(
    "text,amount,decimals",
    [
        ("an upfront payment of $7.8 billion", 7_800_000_000, 1),
        ("net proceeds of $350.2 million", 350_200_000, 1),
        ("approximately $1,234,000", 1_234_000, 0),
        ("12,500 shares of common stock", 12_500, 0),
        ("$45 million", 45_000_000, 0),
        ("$1.2B in milestones", 1_200_000_000, 1),
        ("US$2.5 bn", 2_500_000_000, 1),
        ("a 45.5% response rate", 45.5, 1),
        ("450 participants", 450, 0),
    ],
)
def test_numbers(text, amount, decimals):
    nums = [m for m in parse(text) if m.kind == "number"]
    assert len(nums) == 1
    assert float(nums[0].amount) == amount and nums[0].decimals == decimals


def test_identifiers_are_not_numbers():
    assert parse("VK2735, GLP-1, CD19, IL-23 and NCT07221500") == []


@pytest.mark.parametrize(
    "value,quote,ok",
    [
        (7_800_000_000, "$7.8 billion", True),
        (7_800_000_000.000001, "$7.8 billion", True),  # float noise within 1e-9 relative
        (7.8e9, "$7.8 billion", True),
        (7_812_000_000, "$7.8 billion", False),  # more precise than the quote: would publish an unstated figure
        (7_750_000_000, "$7.8 billion", False),
        (7_900_000_000, "$7.8 billion", False),
        (1_200_000_000, "up to $1.2B in milestones", True),
        (350_200_000, "$350.2 million", True),
        (350_200_000.0, "$350.2 million", True),
        (350_000_000, "$350.2 million", False),
        (1_234_000, "approximately $1,234,000", True),
        (1_234_001, "approximately $1,234,000", False),
        (12_500, "12,500 shares", True),
        (-45_200_000, "a net loss of $45.2 million", True),  # magnitude: the sign is in the words
        (2026, "in December 2026", False),  # a year inside a date phrase isn't a number
    ],
)
def test_number_ties_exactly(value, quote, ok):
    assert value_in_quote(value, "number", quote).ok is ok


@pytest.mark.parametrize(
    "value,value_type,quote,ok",
    [
        ("2026-12-27", "date", "a PDUFA target action date of December 27, 2026", True),
        ("2026-12", "date", "a PDUFA target action date of December 27, 2026", False),  # less precise than the quote
        ("2026-12", "date", "expected in December 2026", True),
        ("2026-12-27", "date", "expected in December 2026", False),
        ("2027-H1", "period", "in the first half of 2027", True),
        ("2027-h1", "period", "in the first half of 2027", True),
        ("2027", "period", "in the first half of 2027", False),
        ("2027-H2", "period", "in the first half of 2027", False),
        ("2026-YE", "period", "by the end of 2026", True),
        ("2027-MID", "period", "mid-2027", True),
        ("2026-12", "period", "expected in December 2026", True),
        ("early 2027", "text", "We expect data in early 2027.", True),
        ("EARLY 2027", "text", "We expect data in early 2027.", True),
        ("late 2027", "text", "We expect data in early 2027.", False),
    ],
)
def test_value_in_quote(value, value_type, quote, ok):
    assert value_in_quote(value, value_type, quote).ok is ok


def test_value_in_quote_reports_what_the_quote_says():
    tie = value_in_quote("2026-H2", "period", "Topline is expected in the first half of 2027, not early 2028.")
    assert not tie.ok
    assert [m.value for m in tie.candidates] == ["2027-H1"]
    assert [m.text for m in tie.vague] == ["early 2028"]


def test_ref_year_reads_relative_phrases():
    assert value_in_quote("2026-H2", "period", "data in the second half of this year", ref_year=2026).ok
    assert not value_in_quote("2026-H2", "period", "data in the second half of this year").ok


@pytest.mark.parametrize(
    "value,ok",
    [("2026-12-27", True), ("2026-12", True), ("2026-02-30", False), ("2026-13", False), ("Dec 2026", False), ("2026/12/27", False)],
)
def test_canonical_date(value, ok):
    assert (canonical_date(value) is not None) is ok


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2027", "2027"), ("2027-H1", "2027-H1"), ("2027-h2", "2027-H2"), ("2026-Q4", "2026-Q4"), ("2026-YE", "2026-YE"),
        ("2027-mid", "2027-MID"), ("2026-12", "2026-12"), ("2026-13", None), ("2026-Q5", None), ("H1 2027", None), ("2027-1H", None),
    ],
)
def test_canonical_period(value, expected):
    assert canonical_period(value) == expected
