"""`bankdesk tool [NAME] --args JSON`: run an analyst tool locally, exactly as an agent would."""

from __future__ import annotations

import json

from bankdesk.config import load_sector
from bankdesk.sources.http import PublicHTTP
from bankdesk.tools import ToolContext, run_tool, tools_for


def main(args) -> int:
    sector = load_sector(args.sector)
    tools = tools_for(sector.meta.sources)
    if not args.name:
        for t in tools:
            print(f"{t.name:32} [{t.source}] {t.description.splitlines()[0][:90]}")
        return 0
    with PublicHTTP() as http:
        text, is_error = run_tool(ToolContext(http, sector), args.name, json.loads(args.args))
        try:
            print(json.dumps(json.loads(text), indent=2, ensure_ascii=False))
        except json.JSONDecodeError:
            print(text)
        print(f"\n-- {len(text):,} chars, {len(http.fetch_log)} fetches, error={is_error}")
    return 1 if is_error else 0
