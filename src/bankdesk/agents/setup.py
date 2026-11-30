"""Control plane: the sandbox environment and the agent definitions, created once and reused.

Agents are persistent, versioned objects on Managed Agents. We create each one once, store its
ID in .bankdesk/state.json (gitignored), and update it in place (a new version) only when its
configuration changes. Sessions pin the exact version they ran on, which the run record keeps.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import anthropic

from bankdesk.agents.prompts import analyst_system_prompt
from bankdesk.agents.schema import inline_schema
from bankdesk.brief import Brief
from bankdesk.config import Sector
from bankdesk.settings import REPO_ROOT
from bankdesk.tools import Tool

STATE_PATH = REPO_ROOT / ".bankdesk" / "state.json"

SUBMIT_BRIEF_DESCRIPTION = """\
Submit the finished brief for checking. The input is the whole brief: sector, ticker, company, cik, as_of, sections and facts. The checker re-reads every cited source and returns a report: passed or failed, the tie rate, and for each failing fact what is wrong and what the source actually says. If it fails, fix what the report names and submit again. Only a brief that passes publishes."""


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True))


def _hash(spec: dict) -> str:
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:16]


def submit_brief_tool() -> dict:
    return {
        "type": "custom",
        "name": "submit_brief",
        "description": SUBMIT_BRIEF_DESCRIPTION,
        "input_schema": inline_schema(Brief.model_json_schema()),
    }


def analyst_spec(sector: Sector, tools: list[Tool]) -> dict:
    """The analyst agent's full configuration. Changing any of it creates a new agent version."""
    return {
        "name": f"bankdesk-{sector.key}-analyst",
        "description": (
            f"Analyst on the {sector.meta.name}. Researches one company from public sources "
            "and drafts a one-page, facts-only brief in which every fact is cited."
        ),
        "model": {"id": sector.meta.models.analyst, "effort": "high"},
        "system": analyst_system_prompt(sector),
        "tools": [
            # The sandbox has no internet and holds no secrets; bash is for arithmetic and
            # scratch files. Web tools are off: all data comes through the custom tools below.
            {
                "type": "agent_toolset_20260401",
                "default_config": {"enabled": False, "permission_policy": {"type": "always_allow"}},
                "configs": [{"name": n, "enabled": True} for n in ("bash", "read", "write")]
                + [{"name": n, "enabled": False} for n in ("web_fetch", "web_search")],
            },
            *[t.definition() for t in tools],
            submit_brief_tool(),
        ],
        "metadata": {"project": "bankdesk", "sector": sector.key, "role": "analyst"},
    }


def ensure_environment(client: anthropic.Anthropic) -> str:
    state = load_state()
    entry = state.get("environment")
    if entry:
        return entry["id"]
    env = client.beta.environments.create(
        name="bankdesk-sandbox",
        description="bankDesk agents: no internet access; all data comes through host-run tools.",
        config={"type": "cloud", "networking": {"type": "limited"}},
    )
    state["environment"] = {"id": env.id, "created_at": datetime.now(timezone.utc).isoformat()}
    save_state(state)
    return env.id


def ensure_agent(client: anthropic.Anthropic, key: str, spec: dict) -> tuple[str, int]:
    """Create the agent once; update it (a new version) only when its spec changes."""
    state = load_state()
    h = _hash(spec)
    entry = state.get(key)
    if entry and entry["hash"] == h:
        return entry["id"], entry["version"]
    if entry:
        agent = client.beta.agents.update(entry["id"], version=entry["version"], **spec)
    else:
        agent = client.beta.agents.create(**spec)
    state[key] = {
        "id": agent.id,
        "version": agent.version,
        "hash": h,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    save_state(state)
    return agent.id, agent.version


def ensure_analyst(client: anthropic.Anthropic, sector: Sector, tools: list[Tool]) -> tuple[str, int]:
    return ensure_agent(client, f"agent:{sector.key}:analyst", analyst_spec(sector, tools))
