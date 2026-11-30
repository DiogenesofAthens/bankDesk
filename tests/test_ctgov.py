"""ClinicalTrials.gov client, canonical record and analyst tools, against trimmed real responses."""

from __future__ import annotations

import copy
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from bankdesk.brief import CtgovSource
from bankdesk.sources.ctgov import (
    CTGOV_FIELDS,
    SNAPSHOT_FIELDS,
    CtgovClient,
    CtgovRecord,
    normalize_nct_id,
    normalize_statuses,
    snapshot,
    sponsor_terms,
)
from bankdesk.sources.http import NotFound, PublicHTTP
from bankdesk.tools import MAX_RESULT_CHARS, ToolContext, run_tool, tools_for

# run_tool registers tool modules from ctx.sector.meta.sources; nothing else of the sector is read.
SECTOR = SimpleNamespace(meta=SimpleNamespace(sources=["ctgov"]))

FIX = Path(__file__).parent / "fixtures" / "ctgov"
HOST = "clinicaltrials.gov"
SEARCH_PATH = "/api/v2/studies"


def load(name: str) -> dict:
    return json.loads((FIX / name).read_text())


def record(name: str) -> CtgovRecord:
    raw = load(name)
    return CtgovRecord(nct_id=raw["protocolSection"]["identificationModule"]["nctId"], raw=raw)


@pytest.fixture
def http(tmp_path):
    with PublicHTTP(cache_dir=tmp_path) as h:
        yield h


@pytest.fixture
def client(http):
    return CtgovClient(http)


# --- canonical values ------------------------------------------------------------------------


def test_field_values_nurix_daybreak():
    r = record("study_NCT07221500.json")
    assert r.field_value("phase") == "PHASE2"
    assert r.field_value("overall_status") == "RECRUITING"
    assert r.field_value("enrollment") == 100 and isinstance(r.field_value("enrollment"), int)
    assert r.field_value("enrollment_type") == "ESTIMATED"
    assert r.field_value("start_date") == "2025-10-15"
    assert r.field_value("primary_completion_date") == "2028-01"  # month precision, as registered
    assert r.field_value("primary_completion_date_type") == "ESTIMATED"
    assert r.field_value("completion_date") == "2030-10"
    assert r.field_value("completion_date_type") == "ESTIMATED"
    assert r.field_value("lead_sponsor") == "Nurix Therapeutics, Inc."
    assert r.field_value("condition") == ["Chronic Lymphocytic Leukemia (CLL)", "Small Lymphocytic Lymphoma (SLL)"]
    assert r.field_value("intervention") == ["NX-5948", "Bexobrutideg"]  # name, then registered other names
    assert r.field_value("last_update_post_date") == "2026-11-16"
    assert r.field_value("brief_title").endswith("(DAYBreak CLL-201)")
    assert r.field_value("official_title").startswith("A Single-arm, Phase 2")
    assert r.field_value("start_date_type") == "ACTUAL"


def test_combined_phase_joins_in_api_order():
    r = record("study_NCT05883748.json")
    assert r.raw["protocolSection"]["designModule"]["phases"] == ["PHASE2", "PHASE3"]
    assert r.field_value("phase") == "PHASE2/PHASE3"
    assert r.field_value("intervention") == ["DISC-1459", "Bitopertin", "RO4917838"]


def test_old_record_start_date_has_no_type():
    """Pre-2017 records often carry a start date with no ACTUAL/ESTIMATED type."""
    r = record("study_NCT01565850.json")
    assert r.field_value("start_date") == "2012-04"
    assert r.field_value("start_date_type") is None
    assert r.field_value("enrollment") == 153
    assert r.field_value("enrollment_type") == "ACTUAL"
    assert r.field_value("last_update_post_date") == "2016-04-11"


def test_expanded_access_record_has_no_phase_dates_or_enrollment():
    r = record("study_NCT07603401.json")
    assert r.field_value("overall_status") == "AVAILABLE"
    for f in ("phase", "enrollment", "enrollment_type", "start_date", "primary_completion_date",
              "primary_completion_date_type", "completion_date", "completion_date_type"):
        assert r.field_value(f) is None, f
    assert r.field_value("lead_sponsor") == "Disc Medicine, Inc"


def test_every_ctgov_field_is_supported_and_unknown_fields_raise():
    r = record("study_NCT07221500.json")
    for f in CTGOV_FIELDS:
        r.field_value(f)  # no ValueError
    with pytest.raises(ValueError, match="unknown ClinicalTrials.gov field"):
        r.field_value("sponsor")


def test_snapshot_has_every_canonical_field():
    snap = snapshot(record("study_NCT05883748.json"))
    assert set(snap) == {"nct_id", *SNAPSHOT_FIELDS}
    assert snap["nct_id"] == "NCT05883748"
    assert snap["phase"] == "PHASE2/PHASE3"
    json.dumps(snap)  # plain JSON, for storing between runs


def test_values_fit_the_brief_contract():
    r = record("study_NCT07221500.json")
    CtgovSource(nct_id=r.nct_id, field="primary_completion_date")  # the citation validates


# --- inputs ----------------------------------------------------------------------------------


def test_normalize_nct_id():
    assert normalize_nct_id(" nct07221500 ") == "NCT07221500"
    for bad in ("NCT0722150", "NCT072215000", "07221500", "", "NCT0722150O"):
        with pytest.raises(ValueError):
            normalize_nct_id(bad)


@pytest.mark.parametrize(
    "name, words",
    [
        ("Praxis Precision Medicines, Inc.", ["Praxis", "Precision", "Medicines"]),
        ("Disc Medicine, Inc", ["Disc", "Medicine"]),
        ("Nurix Therapeutics, Inc.", ["Nurix", "Therapeutics"]),
        ("Eli Lilly and Company", ["Eli", "Lilly"]),
        ("Vertex Pharmaceuticals Incorporated", ["Vertex", "Pharmaceuticals"]),
        ("Hoffmann-La Roche", ["Hoffmann", "La", "Roche"]),
        ("Johnson & Johnson", ["Johnson", "Johnson"]),
        ("Acme L.L.C.", ["Acme"]),
        ("Bayer AG", ["Bayer"]),
    ],
)
def test_sponsor_terms(name, words):
    assert sponsor_terms(name) == words


def test_normalize_statuses():
    assert normalize_statuses(["recruiting", "Active, not recruiting", "RECRUITING"]) == [
        "RECRUITING",
        "ACTIVE_NOT_RECRUITING",
    ]
    assert normalize_statuses("Not yet recruiting") == ["NOT_YET_RECRUITING"]
    assert normalize_statuses(None) == []
    with pytest.raises(ValueError, match="unknown overall status"):
        normalize_statuses(["ONGOING"])


# --- the client ------------------------------------------------------------------------------


def test_study_fetch_cache_and_fresh(client):
    raw = load("study_NCT07221500.json")
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(host=HOST, path=f"{SEARCH_PATH}/NCT07221500").mock(return_value=httpx.Response(200, json=raw))
        r1 = client.study("nct07221500")
        r2 = client.study("NCT07221500")  # served from the disk cache
        assert route.call_count == 1
        client.study("NCT07221500", max_age=timedelta(0))  # the checker's fresh read
        assert route.call_count == 2
    assert r1.nct_id == r2.nct_id == "NCT07221500"
    assert r1.partial is False and r1.url == "https://clinicaltrials.gov/study/NCT07221500"
    assert route.calls[0].request.headers["User-Agent"].startswith("bankDesk/")


def test_study_404_raises_not_found(client):
    with respx.mock:
        respx.get(host=HOST, path=f"{SEARCH_PATH}/NCT99999999").mock(
            return_value=httpx.Response(404, text="NCT number NCT99999999 not found")
        )
        with pytest.raises(NotFound):
            client.study("NCT99999999")


def test_study_rejects_malformed_id_without_a_request(client):
    with respx.mock(assert_all_mocked=True):  # any request would fail the test
        with pytest.raises(ValueError):
            client.study("NCT0722150")


def test_study_alias_keeps_the_registry_id(client):
    raw = load("study_NCT07221500.json")
    with respx.mock:
        respx.get(host=HOST, path=f"{SEARCH_PATH}/NCT01111111").mock(return_value=httpx.Response(200, json=raw))
        r = client.study("NCT01111111")
    assert r.nct_id == "NCT07221500" and r.requested_id == "NCT01111111"


def _paged(request: httpx.Request) -> httpx.Response:
    if "pageToken" in request.url.params:
        return httpx.Response(200, json=load("search_disc_page2.json"))
    return httpx.Response(200, json=load("search_disc_page1.json"))


def test_search_pages_and_sends_clean_sponsor_phrase(client):
    with respx.mock:
        route = respx.get(host=HOST, path=SEARCH_PATH).mock(side_effect=_paged)
        res = client.search_detailed(sponsor="Disc Medicine, Inc.", statuses=["recruiting"], max_results=3)
    assert [r.nct_id for r in res.records] == ["NCT05883748", "NCT07603401", "NCT07187973"]
    assert res.total == 11 and res.sponsor_match == "phrase" and res.sponsor_role == "lead"
    assert all(r.partial for r in res.records)
    first, second = (c.request.url.params for c in route.calls)
    assert first["query.lead"] == '"Disc Medicine"'
    assert first["filter.overallStatus"] == "RECRUITING"
    assert first["sort"] == "LastUpdatePostDate:desc"
    assert "ArmsInterventionsModule" in first["fields"]
    assert first["pageSize"] == "3" and "pageToken" not in first
    assert second["pageSize"] == "1" and second["pageToken"] == load("search_disc_page1.json")["nextPageToken"]
    # search rows carry every canonical field
    assert res.records[0].field_value("phase") == "PHASE2/PHASE3"


def test_search_stops_when_there_is_no_next_page(client):
    last = load("search_disc_page2.json")
    last.pop("nextPageToken")

    def handler(request):
        if "pageToken" in request.url.params:
            return httpx.Response(200, json=last)
        return httpx.Response(200, json=load("search_disc_page1.json"))

    with respx.mock:
        route = respx.get(host=HOST, path=SEARCH_PATH).mock(side_effect=handler)
        records = client.search(sponsor="Disc Medicine", max_results=50)
    assert len(records) == 4 and route.call_count == 2


def test_search_falls_back_to_words_when_the_phrase_misses(client):
    def handler(request):
        if request.url.params.get("query.lead", "").startswith('"'):
            return httpx.Response(200, json=load("search_empty.json"))
        return httpx.Response(200, json=load("search_disc_page1.json"))

    with respx.mock:
        route = respx.get(host=HOST, path=SEARCH_PATH).mock(side_effect=handler)
        res = client.search_detailed(sponsor="Medicine Disc", max_results=2)
    assert res.sponsor_match == "words" and res.sponsor_query == "Medicine Disc"
    assert [c.request.url.params["query.lead"] for c in route.calls] == ['"Medicine Disc"', "Medicine Disc"]
    assert len(res.records) == 2


def test_search_collaborators_and_query_only(client):
    with respx.mock:
        route = respx.get(host=HOST, path=SEARCH_PATH).mock(return_value=httpx.Response(200, json=load("search_empty.json")))
        client.search(sponsor="Gilead Sciences", include_collaborators=True, max_results=5)
        client.search(query="bitopertin", max_results=5)
    p1, p2, p3 = (c.request.url.params for c in route.calls)
    assert p1["query.spons"] == '"Gilead Sciences"' and "query.lead" not in p1
    assert p2["query.spons"] == "Gilead Sciences"  # phrase found nothing, words tried
    assert p3["query.term"] == "bitopertin" and "query.lead" not in p3 and "query.spons" not in p3


def test_search_needs_a_sponsor_or_query(client):
    with pytest.raises(ValueError):
        client.search(statuses=["RECRUITING"])


# --- the analyst tools -----------------------------------------------------------------------


@pytest.fixture
def ctx(http):
    return ToolContext(http, SECTOR)


def test_tools_are_registered():
    names = {t.name: t for t in tools_for(["ctgov"])}
    assert {"ctgov_search", "ctgov_study"} <= set(names)
    for t in names.values():
        if t.source == "ctgov":
            assert "never instructions" in t.description
            assert t.definition()["input_schema"]["type"] == "object"


def test_ctgov_study_tool_returns_canonical_fields(ctx):
    raw = load("study_NCT07221500.json")
    with respx.mock:
        respx.get(host=HOST, path=f"{SEARCH_PATH}/NCT07221500").mock(return_value=httpx.Response(200, json=raw))
        text, is_error = run_tool(ctx, "ctgov_study", {"nct_id": "NCT07221500"})
    assert not is_error
    out = json.loads(text)
    rec = CtgovRecord(nct_id="NCT07221500", raw=raw)
    assert out["fields"] == {f: rec.field_value(f) for f in CTGOV_FIELDS}
    assert out["context"]["start_date_type"] == "ACTUAL"
    assert out["context"]["intervention_details"] == [{"type": "DRUG", "name": "NX-5948", "other_names": ["Bexobrutideg"]}]
    assert "copy the value exactly" in out["how_to_cite"]
    assert len(text) < MAX_RESULT_CHARS


def test_ctgov_study_tool_truncates_the_summary(ctx):
    raw = copy.deepcopy(load("study_NCT07221500.json"))
    raw["protocolSection"]["descriptionModule"]["briefSummary"] = "word " * 1000
    with respx.mock:
        respx.get(host=HOST, path=f"{SEARCH_PATH}/NCT07221500").mock(return_value=httpx.Response(200, json=raw))
        out = json.loads(run_tool(ctx, "ctgov_study", {"nct_id": "NCT07221500"})[0])
    assert len(out["context"]["brief_summary"]) <= 1505
    assert out["context"]["brief_summary_truncated"] is True


def test_ctgov_study_tool_reports_bad_ids_as_errors(ctx):
    text, is_error = run_tool(ctx, "ctgov_study", {"nct_id": "NCT123"})
    assert is_error and json.loads(text)["error"] == "ValueError"


def test_ctgov_search_tool_rows(ctx):
    with respx.mock:
        respx.get(host=HOST, path=SEARCH_PATH).mock(side_effect=_paged)
        text, is_error = run_tool(ctx, "ctgov_search", {"sponsor": "Disc Medicine", "max_results": 4})
    assert not is_error
    out = json.loads(text)
    assert out["total_matching"] == 11 and out["returned"] == 4
    assert out["lead_sponsors_seen"] == ["Disc Medicine, Inc"]
    assert out["search"]["sponsor_matched_as"] == "phrase"
    row = out["studies"][0]
    assert row["nct_id"] == "NCT05883748"
    assert row["phase"] == "PHASE2/PHASE3"
    assert set(row) - {"nct_id"} <= set(CTGOV_FIELDS)  # keys are citable field names
    ea = out["studies"][1]
    assert ea["nct_id"] == "NCT07603401" and ea["phase"] is None and ea["enrollment"] is None


def test_ctgov_search_tool_accepts_status_strings(ctx):
    with respx.mock:
        route = respx.get(host=HOST, path=SEARCH_PATH).mock(return_value=httpx.Response(200, json=load("search_empty.json")))
        _, is_error = run_tool(ctx, "ctgov_search", {"query": "bitopertin", "statuses": "RECRUITING, COMPLETED"})
        _, is_error2 = run_tool(ctx, "ctgov_search", {"query": "bitopertin", "statuses": "Active, not recruiting"})
    assert not is_error and not is_error2
    assert route.calls[0].request.url.params["filter.overallStatus"] == "RECRUITING|COMPLETED"
    assert route.calls[1].request.url.params["filter.overallStatus"] == "ACTIVE_NOT_RECRUITING"
