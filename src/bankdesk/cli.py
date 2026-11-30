"""bankdesk command line. Each subcommand lives in its own module and is imported lazily."""

from __future__ import annotations

import argparse
import importlib
import sys


def _dispatch(target: str):
    module, func = target.split(":")

    def run(args: argparse.Namespace) -> int:
        return importlib.import_module(module).__getattribute__(func)(args) or 0

    return run


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bankdesk", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    vc = sub.add_parser("verify-coverage", help="Check every covered company against SEC (CIK, filer status, latest 10-Q).")
    vc.add_argument("--sector", default="biotech")
    vc.add_argument("--coverage", help="coverage.yaml to verify (default: the sector's)")
    vc.add_argument("--out", help="write the report (Markdown) here as well as stdout")
    vc.set_defaults(run=_dispatch("bankdesk.coverage_check:main"))

    ck = sub.add_parser("check", help="Check a brief JSON against its sources and the sector's rules.")
    ck.add_argument("brief", help="path to brief JSON")
    ck.add_argument("--sector", default=None, help="default: the brief's sector")
    ck.add_argument("--out", help="write the check report JSON here")
    ck.set_defaults(run=_dispatch("bankdesk.checker.cli:main"))

    rd = sub.add_parser("render", help="Render a brief JSON to Markdown.")
    rd.add_argument("brief")
    rd.add_argument("--out")
    rd.set_defaults(run=_dispatch("bankdesk.render:main"))

    tl = sub.add_parser("tool", help="Run an analyst tool locally (debugging).")
    tl.add_argument("name", nargs="?", help="tool name; omit to list tools")
    tl.add_argument("--args", default="{}", help="tool input as JSON")
    tl.add_argument("--sector", default="biotech")
    tl.set_defaults(run=_dispatch("bankdesk.tools.cli:main"))

    br = sub.add_parser("brief", help="Run one analyst on one company (phase 1 baseline).")
    br.add_argument("ticker")
    br.add_argument("--sector", default="biotech")
    br.add_argument("--budget-usd", type=float, default=None, help="session cap (default: the sector's)")
    br.add_argument("--dry-run", action="store_true", help="build the prompt and tools, start no session")
    br.set_defaults(run=_dispatch("bankdesk.agents.analyst_run:main"))

    rn = sub.add_parser("runs", help="Baseline numbers from the run log: tie rate, cost per brief, time.")
    rn.add_argument("--ticker")
    rn.add_argument("--sector")
    rn.add_argument("--last", type=int, default=0, help="only the last N runs")
    rn.set_defaults(run=_dispatch("bankdesk.agents.runs_report:main"))

    args = p.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
