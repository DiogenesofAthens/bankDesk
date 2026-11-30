from bankdesk.brief import Brief
from bankdesk.config import load_sector
from bankdesk.render import format_value, render_markdown


def _brief() -> Brief:
    return Brief.model_validate(
        {
            "sector": "biotech",
            "ticker": "IRON",
            "company": "Disc Medicine, Inc.",
            "cik": 1816736,
            "as_of": "2026-11-30",
            "sections": [
                {"key": "cash_runway", "paragraphs": ["Cash was {F1} at {F2}; runway {F3}."]},
                {
                    "key": "pipeline",
                    "table": {
                        "columns": ["Asset", "Indication", "Phase", "Trial status", "Next readout"],
                        "rows": [["bitopertin", "EPP", "{F4}", "{F5}", "{F6}"]],
                    },
                },
            ],
            "facts": [
                {"id": "F1", "label": "Cash", "value": 512345000, "value_type": "number", "unit": "USD",
                 "source": {"type": "xbrl", "cik": 1816736, "concept": "CashAndCashEquivalentsAtCarryingValue",
                            "period_end": "2026-09-30", "accession": "0001816736-26-000042", "form": "10-Q"}},
                {"id": "F2", "label": "Balance date", "value": "2026-09-30", "value_type": "date",
                 "source": {"type": "xbrl", "cik": 1816736, "concept": "CashAndCashEquivalentsAtCarryingValue",
                            "period_end": "2026-09-30", "accession": "0001816736-26-000042"}},
                {"id": "F3", "label": "Runway", "value": 7.3, "value_type": "number", "unit": "quarters",
                 "source": {"type": "derived", "expr": "F1 / 70000000", "decimals": 1}},
                {"id": "F4", "label": "Phase", "value": "PHASE2/PHASE3", "value_type": "text",
                 "source": {"type": "ctgov", "nct_id": "NCT05123456", "field": "phase"}},
                {"id": "F5", "label": "Status", "value": "ACTIVE_NOT_RECRUITING", "value_type": "text",
                 "source": {"type": "ctgov", "nct_id": "NCT05123456", "field": "overall_status"}},
                {"id": "F6", "label": "Readout", "value": "2026-Q4", "value_type": "period",
                 "source": {"type": "document", "url": "https://www.sec.gov/Archives/edgar/data/1816736/000181673626000042/x.htm",
                            "cik": 1816736, "accession": "0001816736-26-000042", "form": "10-Q",
                            "filed": "2026-11-05", "quote": "topline data in the fourth quarter of 2026"}},
            ],
        }
    )


def test_format_values():
    f = _brief().fact_map()
    assert format_value(f["F1"]) == "$512.3 million"
    assert format_value(f["F2"]) == "Sep 30, 2026"
    assert format_value(f["F3"]) == "7.3 quarters"
    assert format_value(f["F4"]) == "Phase 2/3"
    assert format_value(f["F5"]) == "Active, not recruiting"
    assert format_value(f["F6"]) == "Q4 2026"


def test_render_fills_slots_and_lists_sources():
    md = render_markdown(_brief(), load_sector("biotech"), checked_at="Nov 30, 2026")
    assert "{F" not in md
    assert "Cash was $512.3 million[^F1] at Sep 30, 2026[^F2]" in md
    assert "| bitopertin | EPP | Phase 2/3[^F4] |" in md
    assert "[^F6]: Readout. 10-Q filed 2026-11-05" in md
    assert md.index("## Cash and runway") < md.index("## Pipeline") < md.index("## Sources")
