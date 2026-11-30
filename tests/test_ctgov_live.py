"""Live ClinicalTrials.gov checks (no credentials). Run with: uv run pytest -m live tests/test_ctgov_live.py

They read the registry fresh (max_age=0, as the checker does) and assert that field_value
returns canonical values for real records. Record contents change over time, so the asserts
are on form, plus a few facts that shouldn't change (sponsor, start date, historical types).
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest

from bankdesk.sources.ctgov import CTGOV_FIELDS, STATUSES, CtgovClient, CtgovRecord
from bankdesk.sources.http import PublicHTTP
from bankdesk.tools import ToolContext, run_tool

SECTOR = SimpleNamespace(meta=SimpleNamespace(sources=["ctgov"]))  # all run_tool reads

pytestmark = pytest.mark.live
FRESH = timedelta(0)
PHASE = re.compile(r"^(NA|EARLY_PHASE1|PHASE[1-4])(/(NA|EARLY_PHASE1|PHASE[1-4]))*$")
DATE = re.compile(r"^\d{4}-\d{2}(-\d{2})?$")


@pytest.fixture(scope="module")
def http(tmp_path_factory):
    with PublicHTTP(cache_dir=tmp_path_factory.mktemp("cache")) as h:
        yield h


@pytest.fixture(scope="module")
def client(http):
    return CtgovClient(http)


def assert_canonical(r: CtgovRecord) -> None:
    v = {f: r.field_value(f) for f in CTGOV_FIELDS}
    assert re.fullmatch(r"NCT\d{8}", r.nct_id)
    assert v["overall_status"] in STATUSES
    assert v["phase"] is None or PHASE.match(v["phase"]), v["phase"]
    assert v["enrollment"] is None or (isinstance(v["enrollment"], int) and not isinstance(v["enrollment"], bool))
    for f in ("start_date", "primary_completion_date", "completion_date"):
        assert v[f] is None or DATE.match(v[f]), (f, v[f])
    for f in ("enrollment_type", "primary_completion_date_type", "completion_date_type"):
        assert v[f] in (None, "ACTUAL", "ESTIMATED"), (f, v[f])
    assert r.field_value("start_date_type") in (None, "ACTUAL", "ESTIMATED")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", v["last_update_post_date"])
    for f in ("condition", "intervention"):
        assert v[f] is None or (isinstance(v[f], list) and all(isinstance(x, str) and x for x in v[f]))
    assert isinstance(v["lead_sponsor"], str) and v["lead_sponsor"]
    assert isinstance(v["brief_title"], str) and v["brief_title"]


def test_nurix_daybreak_study(client):
    r = client.study("NCT07221500", max_age=FRESH)
    assert_canonical(r)
    assert r.nct_id == "NCT07221500" and not r.partial
    assert r.field_value("lead_sponsor") == "Nurix Therapeutics, Inc."
    assert r.field_value("start_date") == "2025-10-15"
    assert r.field_value("start_date_type") == "ACTUAL"
    assert "PHASE2" in r.field_value("phase")
    assert "NX-5948" in r.field_value("intervention")
    assert "DAYBreak" in r.field_value("brief_title")


def test_disc_medicine_sponsor_search(client):
    res = client.search_detailed(sponsor="Disc Medicine", max_results=50, max_age=FRESH)
    assert res.sponsor_match == "phrase" and res.total and res.total >= 5
    assert len(res.records) == res.total  # paged through everything
    for r in res.records:
        assert_canonical(r)
        assert "Disc Medicine" in r.field_value("lead_sponsor")
    phases = {r.field_value("phase") for r in res.records}
    assert any(p and "/" in p for p in phases), phases  # combined phases, e.g. PHASE2/PHASE3
    assert None in phases  # Disc's expanded-access program has no phase
    types = {r.field_value("primary_completion_date_type") for r in res.records}
    assert {"ACTUAL", "ESTIMATED"} <= types


def test_praxis_sponsor_search_with_legal_suffix(client):
    """The registry has no "Inc" in Praxis's name; the raw string would match nothing."""
    res = client.search_detailed(sponsor="Praxis Precision Medicines, Inc.", max_results=100, max_age=FRESH)
    assert res.total and res.total >= 10
    assert {r.field_value("lead_sponsor") for r in res.records} == {"Praxis Precision Medicines"}
    for r in res.records:
        assert_canonical(r)
    dates = [r.field_value("last_update_post_date") for r in res.records]
    assert dates == sorted(dates, reverse=True)  # most recently updated first


def test_old_record_with_untyped_start_date(client):
    r = client.study("NCT01565850", max_age=FRESH)
    assert_canonical(r)
    assert r.field_value("start_date") == "2012-04"
    assert r.field_value("start_date_type") is None
    assert r.field_value("primary_completion_date_type") == "ACTUAL"


def test_pagination_across_pages(client):
    records = client.search(sponsor="Gilead Sciences", max_results=150, max_age=FRESH)
    assert len(records) == 150
    assert len({r.nct_id for r in records}) == 150
    for r in records[::10]:
        assert_canonical(r)


def test_statuses_filter(client):
    records = client.search(sponsor="Disc Medicine", statuses=["RECRUITING"], max_results=50, max_age=FRESH)
    assert records and {r.field_value("overall_status") for r in records} == {"RECRUITING"}


def test_tools_live(http):
    ctx = ToolContext(http, SECTOR)
    text, is_error = run_tool(ctx, "ctgov_study", {"nct_id": "NCT07221500"})
    assert not is_error, text
    assert json.loads(text)["fields"]["lead_sponsor"] == "Nurix Therapeutics, Inc."
    text, is_error = run_tool(ctx, "ctgov_search", {"sponsor": "Praxis Precision Medicines", "max_results": 100})
    assert not is_error, text
    out = json.loads(text)
    assert out["returned"] == out["total_matching"] and len(text) < 60_000
