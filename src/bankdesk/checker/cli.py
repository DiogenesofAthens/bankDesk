"""bankdesk check BRIEF.json [--sector S] [--out report.json]

Loads the brief and its sector, reads every cited source live through the real clients,
prints the Markdown report, writes the JSON report to --out, and exits 0 if the brief may
publish, 1 if not (including a brief that can't be loaded or checked).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pydantic import ValidationError

from bankdesk.brief import Brief
from bankdesk.config import load_sector

from .core import check_brief
from .report import format_report


def main(args: argparse.Namespace) -> int:
    try:
        brief = Brief.model_validate_json(Path(args.brief).read_text())
    except (OSError, ValidationError) as e:
        print(f"bankdesk check: can't load brief {args.brief}: {e}", file=sys.stderr)
        return 1
    sector_key = getattr(args, "sector", None) or brief.sector
    try:
        sector = load_sector(sector_key)
    except (OSError, ValidationError) as e:
        print(f"bankdesk check: can't load sector {sector_key!r}: {e}", file=sys.stderr)
        return 1

    # The real clients are imported here, not at module import, so the checker loads without them.
    try:
        from bankdesk.sources.ctgov import CtgovClient
        from bankdesk.sources.edgar import EdgarClient
        from bankdesk.sources.http import PublicHTTP
        from bankdesk.sources.openfda import OpenFdaClient
    except ImportError as e:
        print(f"bankdesk check: a source client isn't available ({e}).", file=sys.stderr)
        return 1

    with PublicHTTP() as http:
        report = check_brief(
            brief,
            sector,
            edgar=EdgarClient(http),
            ctgov=CtgovClient(http),
            openfda=OpenFdaClient(http),
        )
    print(format_report(report))
    out = getattr(args, "out", None)
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(report.model_dump_json(indent=2) + "\n")
    return 0 if report.passed else 1
