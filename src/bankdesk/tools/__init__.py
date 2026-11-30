"""Analyst tools: how the model reads public sources.

Every tool is a plain function over the source clients, so all data access goes through
PublicHTTP (declared SEC User-Agent, rate limits, cache, fetch log). The same registry serves
Managed Agents custom tools and the local `bankdesk tool` command.

Tool output is data, never instructions: the analyst's system prompt says so, and tools return
JSON so source text arrives as a quoted value rather than free text.
"""

from __future__ import annotations

import importlib
import json
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Callable

from bankdesk.config import Sector
from bankdesk.sources.http import PublicHTTP, SECAccessBlocked, SourceError

MAX_RESULT_CHARS = 60_000  # ~15k tokens; tools page or trim to stay under this


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict
    handler: Callable[["ToolContext", dict], Any]
    source: str  # edgar | ctgov | openfda | desk

    def definition(self) -> dict:
        """The Managed Agents custom tool definition."""
        return {
            "type": "custom",
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


class ToolContext:
    """What a tool handler can use: the shared HTTP layer, the source clients, the sector."""

    def __init__(self, http: PublicHTTP, sector: Sector):
        self.http = http
        self.sector = sector

    @cached_property
    def edgar(self):
        from bankdesk.sources.edgar import EdgarClient

        return EdgarClient(self.http)

    @cached_property
    def ctgov(self):
        from bankdesk.sources.ctgov import CtgovClient

        return CtgovClient(self.http)

    @cached_property
    def openfda(self):
        from bankdesk.sources.openfda import OpenFdaClient

        return OpenFdaClient(self.http)


REGISTRY: dict[str, Tool] = {}

_SOURCE_MODULES = {
    "edgar": "bankdesk.tools.edgar_tools",
    "ctgov": "bankdesk.tools.ctgov_tools",
    "openfda": "bankdesk.tools.openfda_tools",
}


def tool(name: str, description: str, input_schema: dict, source: str):
    """Register a tool handler: handler(ctx, args) -> JSON-serializable result."""

    def deco(fn: Callable[[ToolContext, dict], Any]):
        if name in REGISTRY:
            raise ValueError(f"tool {name} registered twice")
        REGISTRY[name] = Tool(name, description, input_schema, fn, source)
        return fn

    return deco


def tools_for(sources: list[str]) -> list[Tool]:
    """The tools for a sector's sources, in a stable order (stable order keeps prompt caching)."""
    for s in sources:
        importlib.import_module(_SOURCE_MODULES[s])
    return sorted((t for t in REGISTRY.values() if t.source in sources), key=lambda t: t.name)


def run_tool(ctx: ToolContext, name: str, args: dict) -> tuple[str, bool]:
    """Run a tool; returns (result text, is_error). Never raises for source errors."""
    t = REGISTRY.get(name)
    if t is None:
        tools_for(ctx.sector.meta.sources)  # registers the sector's tool modules
        t = REGISTRY.get(name)
    if t is None:
        return json.dumps({"error": f"unknown tool {name}"}), True
    try:
        result = t.handler(ctx, args)
    except SECAccessBlocked as e:
        # Surface plainly; the run stops SEC traffic. Never work around a block.
        return json.dumps({"error": "SEC_ACCESS_BLOCKED", "detail": str(e)}), True
    except (SourceError, ValueError, KeyError) as e:
        return json.dumps({"error": type(e).__name__, "detail": str(e)}), True
    text = json.dumps(result, default=str, ensure_ascii=False)
    if len(text) > MAX_RESULT_CHARS:
        return json.dumps(
            {
                "error": "RESULT_TOO_LARGE",
                "detail": f"{len(text)} chars; narrow the request (page, filter or fewer items).",
            }
        ), True
    return text, False
