"""AnalystDesk: the host-side gate between submit_brief and publishing (checker stubbed)."""

import json
import sys
import types

import pytest

from bankdesk.agents.analyst_run import AnalystDesk
from bankdesk.config import load_sector
from tests.test_render import _brief


class Run:
    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.files = {}

    def append(self, name, obj):
        self.files.setdefault(name, []).append(obj)

    def write_json(self, name, obj):
        self.files[name] = obj

    def write_text(self, name, text):
        self.files[name] = text


class Report:
    def __init__(self, passed, tie_rate):
        self.passed, self.tie_rate = passed, tie_rate

    def model_dump(self, mode="json"):
        return {"passed": self.passed, "tie_rate": self.tie_rate}


@pytest.fixture
def checker(monkeypatch):
    outcomes = []
    mod = types.ModuleType("bankdesk.checker")
    mod.check_brief = lambda brief, sector, **kw: outcomes.pop(0)
    mod.format_report = lambda r: f"tie rate {r.tie_rate}"
    monkeypatch.setitem(sys.modules, "bankdesk.checker", mod)
    return outcomes


def desk(tmp_path):
    ctx = types.SimpleNamespace(edgar=None, ctgov=None, openfda=None)
    return AnalystDesk(ctx, load_sector("biotech"), Run(tmp_path), "IRON", 1816736)


def test_fail_then_pass_publishes_once(tmp_path, checker):
    checker += [Report(False, 0.8), Report(True, 1.0)]
    d = desk(tmp_path)
    brief = _brief().model_dump(mode="json")
    text, err = d.handle("submit_brief", brief)
    assert err and "2 checked submission(s) left" in text and not d.passed
    text, err = d.handle("submit_brief", brief)
    assert not err and text.startswith("PASSED") and d.passed
    assert d.tie_rates == [0.8, 1.0]
    assert "brief.md" in d.run.files and "{F" not in d.run.files["brief.md"]
    assert d.on_idle("end_turn") is None


def test_never_publishes_a_failing_brief_and_caps_rounds(tmp_path, checker):
    checker += [Report(False, 0.5)] * 3
    d = desk(tmp_path)
    brief = _brief().model_dump(mode="json")
    for _ in range(3):
        d.handle("submit_brief", brief)
    text, err = d.handle("submit_brief", brief)
    assert err and "No checked submissions left" in text
    assert d.rounds == 3 and not d.passed and "brief.md" not in d.run.files


def test_schema_errors_are_reported_and_do_not_use_a_round(tmp_path, checker):
    d = desk(tmp_path)
    text, err = d.handle("submit_brief", {"sector": "biotech"})
    assert err and json.loads(text)["error"] == "INVALID_BRIEF" and d.rounds == 0


def test_wrong_company_rejected(tmp_path, checker):
    d = desk(tmp_path)
    b = _brief().model_dump(mode="json")
    b["cik"] = 1
    text, err = d.handle("submit_brief", b)
    assert err and "WRONG_COMPANY" in text and d.rounds == 0


def test_nudges_once_if_turn_ends_without_passing(tmp_path, checker):
    d = desk(tmp_path)
    assert d.on_idle("end_turn")[0]["type"] == "user.message"
    assert d.on_idle("end_turn") is None
    assert d.on_idle("budget_reached") is None
