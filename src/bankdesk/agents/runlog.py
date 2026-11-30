"""Run records: everything a run did, what it cost, and how long it took.

Each run gets a folder under BANKDESK_RUNS_DIR (default runs/, gitignored; point it at a
private folder, since run records include costs):

  <date>/<TICKER>-<HHMMSS>/
    run.json            summary: session, agent version, cost, tokens, time, rounds, tie rates
    events.jsonl        every session event, in order
    tool_calls.jsonl    every custom tool call: name, input, result size, error, seconds
    fetches.jsonl       every source fetch: url, time, sha256 (evidence)
    brief.roundN.json   each submitted brief
    check.roundN.json   each check report
    brief.md            the published brief (only if it passed)

and one row per run is appended to costs.csv in the runs folder.
"""

from __future__ import annotations

import csv
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bankdesk.settings import runs_dir

COST_COLUMNS = [
    "started_at", "sector", "ticker", "kind", "session_id", "agent_version", "model",
    "budget_usd", "list_cost_usd", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_write_tokens", "active_seconds", "wall_seconds", "tool_calls", "fetches", "rounds",
    "first_tie_rate", "final_tie_rate", "passed", "stop_reason",
]


class RunRecord:
    def __init__(self, sector: str, ticker: str, kind: str = "analyst"):
        self.started = datetime.now(timezone.utc)
        self.dir = runs_dir() / self.started.strftime("%Y-%m-%d") / f"{ticker}-{self.started.strftime('%H%M%S')}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.summary: dict[str, Any] = {
            "started_at": self.started.isoformat(),
            "sector": sector,
            "ticker": ticker,
            "kind": kind,
        }
        self._lock = threading.Lock()

    def append(self, name: str, obj: dict) -> None:
        with self._lock, open(self.dir / name, "a") as f:
            f.write(json.dumps(obj, default=str, ensure_ascii=False) + "\n")

    def write_json(self, name: str, obj: Any) -> Path:
        p = self.dir / name
        p.write_text(json.dumps(obj, indent=2, default=str, ensure_ascii=False))
        return p

    def write_text(self, name: str, text: str) -> Path:
        p = self.dir / name
        p.write_text(text)
        return p

    def finish(self, **fields: Any) -> dict:
        ended = datetime.now(timezone.utc)
        self.summary.update(fields)
        self.summary["ended_at"] = ended.isoformat()
        self.summary["wall_seconds"] = round((ended - self.started).total_seconds(), 1)
        self.write_json("run.json", self.summary)
        costs = runs_dir() / "costs.csv"
        new = not costs.exists()
        with open(costs, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COST_COLUMNS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow({k: self.summary.get(k, "") for k in COST_COLUMNS})
        return self.summary
