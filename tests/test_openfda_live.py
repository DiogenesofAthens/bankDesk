"""Live openFDA Drugs@FDA checks (no key). Run with: uv run pytest -m live tests/test_openfda_live.py

About 10 requests against openFDA's 1,000/day keyless quota. They read fresh (max_age=0, as
the checker does) and assert canonical forms plus historical facts that shouldn't change
(original approval dates, sponsors of record).
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest

from bankdesk.sources.http import NotFound, PublicHTTP
from bankdesk.sources.openfda import FdaApplicationRecord, OpenFdaClient, matched_on
from bankdesk.tools import ToolContext, run_tool

SECTOR = SimpleNamespace(meta=SimpleNamespace(sources=["openfda"]))  # all run_tool reads

pytestmark = pytest.mark.live
FRESH = timedelta(0)
ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@pytest.fixture(scope="module")
def http(tmp_path_factory):
    with PublicHTTP(cache_dir=tmp_path_factory.mktemp("cache")) as h:
        yield h


@pytest.fixture(scope="module")
def client(http):
    return OpenFdaClient(http)


def assert_canonical(a: FdaApplicationRecord) -> None:
    assert re.fullmatch(r"(NDA|ANDA|BLA)\d{6}", a.application_number)
    assert a.field_value("application_type") in ("NDA", "ANDA", "BLA")
    assert isinstance(a.field_value("sponsor_name"), str)
    for f in ("brand_name", "generic_name"):
        v = a.field_value(f)
        assert v is None or (isinstance(v, list) and all(isinstance(x, str) and x for x in v))
    d = a.field_value("approval_date")
    assert d is None or ISO.match(d)
    for s in a.submissions():
        ref = f"{s['submission_type']}-{s['submission_number']}"
        assert a.field_value("submission_type", ref) in ("ORIG", "SUPPL")
        sd = a.field_value("submission_status_date", ref)
        assert sd is None or ISO.match(sd), sd


def test_gilead_sponsor_search(client):
    res = client.search_detailed(sponsor="GILEAD", limit=100, max_age=FRESH)
    assert res.complete and res.total >= 20
    numbers = {a.application_number for a in res.applications}
    assert "BLA761115" in numbers  # Trodelvy: sponsor of record is still IMMUNOMEDICS INC
    for a in res.applications:
        assert_canonical(a)
        assert a.field_value("application_type") in ("NDA", "BLA")  # ANDAs excluded by default
        if a.field_value("sponsor_name").startswith("GILEAD"):
            assert matched_on(a, "GILEAD") == "sponsor_name"
        else:
            assert matched_on(a, "GILEAD") == "labeler"
    trodelvy = next(a for a in res.applications if a.application_number == "BLA761115")
    assert trodelvy.field_value("sponsor_name") == "IMMUNOMEDICS INC"


def test_known_bla_keytruda(client):
    a = client.application("BLA125514", max_age=FRESH)
    assert_canonical(a)
    assert a.field_value("application_type") == "BLA"
    assert a.field_value("sponsor_name") == "MERCK SHARP DOHME"
    assert "KEYTRUDA" in a.field_value("brand_name")
    assert "PEMBROLIZUMAB" in a.field_value("generic_name")
    assert a.field_value("approval_date") == "2014-09-04"
    assert a.field_value("submission_status", "ORIG-1") == "AP"
    assert a.field_value("submission_status_date", "ORIG-1") == "2014-09-04"
    assert len(a.submissions()) > 100


def test_known_bla_trodelvy_by_brand(client):
    apps = client.search_applications(brand="Trodelvy", max_age=FRESH)
    assert [a.application_number for a in apps] == ["BLA761115"]
    a = apps[0]
    assert a.field_value("approval_date") == "2020-04-22"
    assert "SACITUZUMAB GOVITECAN-HZIY" in a.field_value("generic_name")


def test_orig_and_suppl_number_collision(client):
    a = client.application("NDA203100", max_age=FRESH)  # STRIBILD
    with pytest.raises(ValueError, match="ambiguous"):
        a.field_value("submission_status", "1")
    assert a.field_value("approval_date") == "2012-08-27"
    assert a.field_value("submission_type", "SUPPL-1") == "SUPPL"


def test_multiple_orig_submissions(client):
    a = client.application("BLA761215", max_age=FRESH)  # REZVOGLAR
    assert a.field_value("approval_date") == "2021-12-17"
    assert a.field_value("approval_date", "ORIG-2") == "2022-11-16"


def test_no_match(client):
    assert client.search_applications(brand="Zzqx Nonexistent Brand", max_age=FRESH) == []
    with pytest.raises(NotFound):
        client.application("NDA215939", max_age=FRESH)


def test_tools_live(http):
    ctx = ToolContext(http, SECTOR)
    text, is_error = run_tool(ctx, "openfda_application", {"application_number": "BLA125514"})
    assert not is_error, text
    out = json.loads(text)
    assert out["approval_date"] == "2014-09-04" and out["submission_count"] > 100
    assert len(out["submissions"]) == 40 and len(text) < 60_000
    text, is_error = run_tool(ctx, "openfda_search_applications", {"sponsor": "Gilead Sciences", "limit": 50})
    assert not is_error, text
    assert len(text) < 60_000
