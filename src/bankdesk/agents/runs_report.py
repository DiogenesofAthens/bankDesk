"""`bankdesk runs`: the baseline numbers from costs.csv (tie rate, cost per brief, time)."""

from __future__ import annotations

import csv
from statistics import mean, median

from bankdesk.settings import runs_dir


def _f(x: str) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def main(args) -> int:
    path = runs_dir() / "costs.csv"
    if not path.exists():
        print(f"No runs yet ({path}).")
        return 0
    rows = list(csv.DictReader(open(path)))
    if args.ticker:
        rows = [r for r in rows if r["ticker"].upper() == args.ticker.upper()]
    if args.sector:
        rows = [r for r in rows if r["sector"] == args.sector]
    rows = rows[-args.last:] if args.last else rows

    print("| started | ticker | passed | rounds | first tie | final tie | cost $ | wall s | tool calls | stop |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        print(
            f"| {r['started_at'][:16]} | {r['ticker']} | {r['passed']} | {r['rounds']} | {r['first_tie_rate']} "
            f"| {r['final_tie_rate']} | {r['list_cost_usd']} | {r['wall_seconds']} | {r['tool_calls']} | {r['stop_reason']} |"
        )

    def stat(key: str) -> str:
        vals = [v for v in (_f(r[key]) for r in rows) if v is not None]
        return f"mean {mean(vals):.3g}, median {median(vals):.3g}" if vals else "n/a"

    passed = sum(r["passed"] == "True" for r in rows)
    print(f"\n{len(rows)} run(s), {passed} passed. Cost: {stat('list_cost_usd')}. Wall time (s): {stat('wall_seconds')}.")
    print(f"First-submission tie rate: {stat('first_tie_rate')}. Final tie rate: {stat('final_tie_rate')}.")
    total = sum(v for v in (_f(r["list_cost_usd"]) for r in rows) if v)
    print(f"Total spend (list prices): ${total:.2f}")
    return 0
