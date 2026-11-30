import json

from bankdesk.agents.prompts import analyst_system_prompt, kickoff_message
from bankdesk.agents.schema import inline_schema
from bankdesk.agents.setup import _hash, analyst_spec, submit_brief_tool
from bankdesk.brief import Brief
from bankdesk.config import load_sector


def test_submit_brief_schema_is_self_contained():
    schema = submit_brief_tool()["input_schema"]
    text = json.dumps(schema)
    assert "$ref" not in text and "$defs" not in text and "discriminator" not in text
    assert schema["type"] == "object"
    assert set(schema["required"]) >= {"sector", "ticker", "cik", "as_of", "sections", "facts"}
    # every source kind is offered to the model
    for kind in ("xbrl", "ctgov", "document", "openfda", "derived"):
        assert f'"const": "{kind}"' in text or f'"{kind}"' in text


def test_inline_schema_keeps_property_named_title():
    s = inline_schema({"type": "object", "title": "X", "properties": {"title": {"type": "string", "title": "T"}}})
    assert s == {"type": "object", "properties": {"title": {"type": "string"}}}


def test_system_prompt_covers_config_and_is_date_free():
    sector = load_sector("biotech")
    p = analyst_system_prompt(sector)
    for s in sector.template.sections:
        assert s.key in p
    for m in sector.rules.metrics:
        assert f"- {m}:" in p
    assert "{" not in p.replace("{F1}", "")  # no unfilled template fields
    from datetime import date

    assert date.today().isoformat() not in p  # stable across runs, so prompt caching holds
    assert analyst_system_prompt(load_sector("biotech")) == p


def test_kickoff_names_company_and_date():
    from datetime import date

    k = kickoff_message("Disc Medicine, Inc.", "IRON", 1816736, date(2026, 12, 1))
    assert "IRON" in k and "1816736" in k and "2026-12-01" in k and "first brief" in k


def test_analyst_spec_is_stable_and_has_no_web():
    sector = load_sector("biotech")
    a, b = analyst_spec(sector, []), analyst_spec(sector, [])
    assert _hash(a) == _hash(b)
    toolset = a["tools"][0]
    off = {c["name"] for c in toolset["configs"] if not c["enabled"]}
    assert {"web_fetch", "web_search"} <= off
    assert a["model"]["id"] == "claude-sonnet-5-5"
    assert a["tools"][-1]["name"] == "submit_brief"
