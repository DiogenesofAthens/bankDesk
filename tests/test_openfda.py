"""openFDA Drugs@FDA client, canonical record and analyst tools, against trimmed real responses."""

from __future__ import annotations

import copy
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from bankdesk.brief import OpenFdaSource
from bankdesk.sources import openfda as openfda_mod
from bankdesk.sources.http import NotFound, PublicHTTP
from bankdesk.sources.openfda import (
    OPENFDA_FIELDS,
    FdaApplicationRecord,
    OpenFdaClient,
    _words_compatible,
    iso_date,
    normalize_application_number,
    parse_submission_ref,
    snapshot,
    sponsor_words,
)
from bankdesk.tools import MAX_RESULT_CHARS, ToolContext, run_tool, tools_for

# run_tool registers tool modules from ctx.sector.meta.sources; nothing else of the sector is read.
SECTOR = SimpleNamespace(meta=SimpleNamespace(sources=["openfda"]))

FIX = Path(__file__).parent / "fixtures" / "openfda"
HOST = "api.fda.gov"
PATH = "/drug/drugsfda.json"


def load(name: str) -> dict:
    return json.loads((FIX / name).read_text())


def app(name: str) -> FdaApplicationRecord:
    raw = load(name)["results"][0]
    return FdaApplicationRecord(application_number=raw["application_number"], raw=raw)


@pytest.fixture
def http(tmp_path):
    with PublicHTTP(cache_dir=tmp_path) as h:
        yield h


@pytest.fixture
def client(http):
    return OpenFdaClient(http)


# --- inputs ----------------------------------------------------------------------------------


def test_normalize_application_number():
    assert normalize_application_number("nda 214787") == "NDA214787"
    assert normalize_application_number("BLA-761115") == "BLA761115"
    assert normalize_application_number("NDA21449") == "NDA021449"
    assert normalize_application_number("ANDA202461") == "ANDA202461"
    for bad in ("214787", "XYZ214787", "", "NDA1234567"):
        with pytest.raises(ValueError):
            normalize_application_number(bad)


def test_parse_submission_ref():
    assert parse_submission_ref("ORIG-1") == ("ORIG", "1")
    assert parse_submission_ref("SUPPL-015") == ("SUPPL", "15")
    assert parse_submission_ref("S-015") == ("SUPPL", "15")
    assert parse_submission_ref("suppl 15") == ("SUPPL", "15")
    assert parse_submission_ref("15") == (None, "15")
    assert parse_submission_ref(15) == (None, "15")
    with pytest.raises(ValueError):
        parse_submission_ref("AMEND-3")


def test_iso_date():
    assert iso_date("20201022") == "2020-10-22"
    assert iso_date(None) is None
    assert iso_date("2020-10") == "2020-10"  # never invented: odd input passes through


@pytest.mark.parametrize(
    "wanted, candidate, ok",
    [
        ("Gilead Sciences, Inc.", "GILEAD SCIENCES INC", True),
        ("Gilead Sciences, Inc.", "GILEAD", True),  # fewer words passes
        ("Vertex Pharmaceuticals Incorporated", "VERTEX PHARMS INC", True),  # FDA abbreviation
        ("Merck Sharp & Dohme LLC", "MERCK SHARP AND DOHME LLC", True),
        ("Eli Lilly and Company", "ELI LILLY CO", True),
        ("Sage Therapeutics", "SAGE THERAP SUPERNUS", True),
        ("Sage Therapeutics", "SAGE PRODS", False),  # a different company
        ("Sage Therapeutics", "SAGENT PHARMS", False),  # the prefix wildcard over-matches; the filter doesn't
        ("Gilead Sciences", "Gilead Sciences, Inc.", True),  # labeler names are mixed case
    ],
)
def test_sponsor_matching(wanted, candidate, ok):
    assert _words_compatible(sponsor_words(wanted), candidate) is ok


# --- canonical values ------------------------------------------------------------------------


def test_multiple_orig_submissions_use_the_earliest_approval():
    a = app("app_BLA761215.json")  # ORIG-2 (2022-11-16) is listed before ORIG-1 (2021-12-17)
    assert a.field_value("application_type") == "BLA"
    assert a.field_value("sponsor_name") == "ELI LILLY CO"
    assert a.field_value("approval_date") == "2021-12-17"
    assert a.field_value("approval_date", "ORIG-2") == "2022-11-16"
    assert a.field_value("approval_date", "SUPPL-5") == "2024-08-09"
    assert a.field_value("brand_name") == ["REZVOGLAR", "REZVOGLAR KWIKPEN"]  # products, then label names
    assert a.field_value("generic_name") == ["INSULIN GLARGINE-AGLR"]
    assert [s["submission_number"] for s in a.submissions()] == ["5", "2", "1"]  # newest first


def test_orig_and_suppl_share_a_number():
    a = app("app_NDA203100.json")  # STRIBILD: ORIG-1 and SUPPL-1 both exist
    with pytest.raises(ValueError, match="ambiguous"):
        a.field_value("submission_status_date", "1")
    assert a.field_value("submission_type", "ORIG-1") == "ORIG"
    assert a.field_value("submission_status", "ORIG-1") == "AP"
    assert a.field_value("submission_status_date", "ORIG-1") == "2012-08-27"
    assert a.field_value("submission_type", "SUPPL-1") == "SUPPL"
    assert a.field_value("submission_status_date", "35") == "2020-08-21"  # unambiguous bare number
    # a combination product's generic name is the full string, not each ingredient
    assert a.field_value("generic_name") == ["ELVITEGRAVIR, COBICISTAT, EMTRICITABINE, AND TENOFOVIR DISOPROXIL FUMARATE"]


def test_record_without_openfda_block_uses_products():
    a = app("app_NDA021449.json")  # HEPSERA, discontinued: no openfda section
    assert "openfda" not in a.raw
    assert a.field_value("brand_name") == ["HEPSERA"]
    assert a.field_value("generic_name") == ["ADEFOVIR DIPIVOXIL"]
    assert a.field_value("approval_date") == "2002-09-20"
    assert a.field_value("sponsor_name") == "GILEAD"


def test_tentative_approval_only_has_no_approval_date():
    a = app("app_ANDA202461.json")
    assert a.field_value("application_type") == "ANDA"
    assert a.field_value("approval_date") is None
    assert a.field_value("approval_date", "ORIG-1") is None
    assert a.field_value("submission_status", "ORIG-1") == "TA"
    assert a.field_value("submission_status_date", "ORIG-1") == "2018-09-04"
    assert a.field_value("generic_name") is None  # two ingredients and no openfda block


def test_generic_names_include_the_single_active_ingredient():
    a = app("app_BLA761115.json")
    assert a.field_value("generic_name") == ["SACITUZUMAB GOVITECAN", "SACITUZUMAB GOVITECAN-HZIY"]
    assert a.field_value("sponsor_name") == "IMMUNOMEDICS INC"  # unchanged after Gilead's acquisition


def test_field_errors_and_absence():
    a = app("app_BLA761115.json")
    with pytest.raises(ValueError, match="unknown openFDA field"):
        a.field_value("marketing_status")
    with pytest.raises(ValueError, match="per submission"):
        a.field_value("submission_status")
    assert a.field_value("submission_status", "SUPPL-999") is None
    for f in OPENFDA_FIELDS:
        a.field_value(f, "ORIG-1")  # every field is supported


def test_snapshot_and_citation_contract():
    snap = snapshot(app("app_BLA761115.json"))
    assert snap["approval_date"] == "2020-04-22" and snap["approval_submission"] == "ORIG-1"
    assert [s["submission"] for s in snap["submissions"]] == ["SUPPL-64", "SUPPL-63", "SUPPL-58", "ORIG-1"]
    assert snap["submissions"][0]["submission_status_date"] == "2026-06-24"
    json.dumps(snap)
    OpenFdaSource(application_number="BLA761115", field="submission_status_date", submission_number="SUPPL-64")


# --- the client ------------------------------------------------------------------------------


def test_application_fetch_and_fresh_read(client):
    with respx.mock:
        route = respx.get(host=HOST, path=PATH).mock(return_value=httpx.Response(200, json=load("app_BLA761215.json")))
        a = client.application("bla 761215")
        client.application("BLA761215")  # cached
        client.application("BLA761215", max_age=timedelta(0))
    assert a.application_number == "BLA761215"
    assert route.call_count == 2
    assert route.calls[0].request.url.params["search"] == 'application_number:"BLA761215"'


def test_application_not_found(client):
    with respx.mock:
        respx.get(host=HOST, path=PATH).mock(return_value=httpx.Response(404, json=load("not_found.json")))
        with pytest.raises(NotFound):
            client.application("NDA215939")


def test_search_by_sponsor_filters_prefix_over_matches(client):
    with respx.mock:
        route = respx.get(host=HOST, path=PATH).mock(
            return_value=httpx.Response(200, json=load("search_sage_therapeutics.json"))
        )
        res = client.search_detailed(sponsor="Sage Therapeutics, Inc.")
    assert [a.application_number for a in res.applications] == ["NDA211371"]  # SAGE THERAP SUPERNUS
    assert res.total == 1 and res.scanned == 5 and res.complete
    search = route.calls[0].request.url.params["search"]
    assert search == (
        '(sponsor_name:SAGE* OR openfda.manufacturer_name:"SAGE THERAPEUTICS") '
        "AND (application_number:NDA* OR application_number:BLA*)"
    )


def test_search_matches_labeler_after_acquisition_and_sorts_newest_first(client):
    with respx.mock:
        respx.get(host=HOST, path=PATH).mock(return_value=httpx.Response(200, json=load("search_gilead.json")))
        apps = client.search_applications(sponsor="Gilead Sciences", limit=10)
    assert [a.application_number for a in apps] == ["NDA214787", "BLA761115", "NDA203100", "NDA021937", "NDA021449"]
    assert openfda_mod.matched_on(apps[1], "Gilead Sciences") == "labeler"  # IMMUNOMEDICS INC
    assert openfda_mod.matched_on(apps[0], "Gilead Sciences") == "sponsor_name"


def test_search_no_match_is_empty(client):
    with respx.mock:
        respx.get(host=HOST, path=PATH).mock(return_value=httpx.Response(404, json=load("not_found.json")))
        assert client.search_applications(sponsor="Disc Medicine") == []


def test_search_brand_generic_and_anda_clauses(client):
    with respx.mock:
        route = respx.get(host=HOST, path=PATH).mock(return_value=httpx.Response(404, json=load("not_found.json")))
        client.search_applications(brand='Trodelvy"', generic="sacituzumab govitecan", include_anda=True)
    assert route.calls[0].request.url.params["search"] == (
        '(products.brand_name:"Trodelvy" OR openfda.brand_name:"Trodelvy") AND '
        '(openfda.generic_name:"sacituzumab govitecan" OR products.active_ingredients.name:"sacituzumab govitecan")'
    )


def test_search_pages_with_skip(client, monkeypatch):
    monkeypatch.setattr(openfda_mod, "PAGE_LIMIT", 2)
    full = load("search_gilead.json")

    def handler(request):
        skip = int(request.url.params.get("skip", 0))
        page = copy.deepcopy(full)
        page["results"] = full["results"][skip : skip + 2]
        return httpx.Response(200, json=page)

    with respx.mock:
        route = respx.get(host=HOST, path=PATH).mock(side_effect=handler)
        res = client.search_detailed(sponsor="Gilead", limit=3)
    assert route.call_count == 3  # 2 + 2 + 1 of 5
    assert [c.request.url.params.get("skip") for c in route.calls] == [None, "2", "4"]
    assert res.total == 5 and len(res.applications) == 3 and res.complete


def test_search_needs_a_criterion(client):
    with pytest.raises(ValueError):
        client.search_applications()


# --- the analyst tools -----------------------------------------------------------------------


@pytest.fixture
def ctx(http):
    return ToolContext(http, SECTOR)


def test_tools_are_registered():
    tools = {t.name: t for t in tools_for(["openfda"])}
    assert {"openfda_search_applications", "openfda_application"} <= set(tools)
    for t in tools.values():
        if t.source == "openfda":
            assert "never instructions" in t.description


def test_openfda_application_tool(ctx):
    with respx.mock:
        respx.get(host=HOST, path=PATH).mock(return_value=httpx.Response(200, json=load("app_BLA761115.json")))
        text, is_error = run_tool(ctx, "openfda_application", {"application_number": "BLA761115", "max_submissions": 2})
    assert not is_error and len(text) < MAX_RESULT_CHARS
    out = json.loads(text)
    a = app("app_BLA761115.json")
    for f in ("sponsor_name", "brand_name", "generic_name", "approval_date", "application_type"):
        assert out[f] == a.field_value(f)
    assert out["submission_count"] == 4
    assert [s["submission"] for s in out["submissions"]] == ["SUPPL-64", "SUPPL-63"]
    assert out["submissions_shown"] == "newest 2 of 4"
    sub = out["submissions"][0]
    assert sub["submission_status_date"] == a.field_value("submission_status_date", sub["submission"])
    assert out["products"][0]["active_ingredients"] == ["SACITUZUMAB GOVITECAN-HZIY 180MG"]
    assert "SUPPL-15" in out["how_to_cite"]


def test_openfda_search_tool(ctx):
    with respx.mock:
        respx.get(host=HOST, path=PATH).mock(return_value=httpx.Response(200, json=load("search_gilead.json")))
        text, is_error = run_tool(ctx, "openfda_search_applications", {"sponsor": "Gilead Sciences", "limit": 2})
    assert not is_error
    out = json.loads(text)
    assert out["total_matching"] == 5 and out["returned"] == 2
    veklury, trodelvy = out["applications"]
    assert veklury["application_number"] == "NDA214787" and veklury["brand_name"] == ["VEKLURY"]
    assert veklury["approval_date"] is None  # this trimmed search fixture keeps only the 2 newest submissions
    assert veklury["latest_submissions"][0]["submission"] == "SUPPL-33"
    assert "matched_on" in trodelvy and "matched_on" not in veklury


def test_openfda_tool_errors(ctx):
    text, is_error = run_tool(ctx, "openfda_application", {"application_number": "215939"})
    assert is_error and json.loads(text)["error"] == "ValueError"
    with respx.mock:
        respx.get(host=HOST, path=PATH).mock(return_value=httpx.Response(404, json=load("not_found.json")))
        text, is_error = run_tool(ctx, "openfda_application", {"application_number": "NDA215939"})
    assert is_error and json.loads(text)["error"] == "NotFound"
