"""Turn a pydantic JSON schema into a plain, self-contained schema for a custom tool."""

from __future__ import annotations

from typing import Any


def inline_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline $ref/$defs and drop pydantic-only keywords (discriminator, string titles)."""
    defs = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(x) for x in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            target = walk(defs[node["$ref"].split("/")[-1]])
            extra = {k: walk(v) for k, v in node.items() if k != "$ref"}
            return {**target, **extra}
        out = {}
        for k, v in node.items():
            if k in ("$defs", "discriminator"):
                continue
            if k == "title" and isinstance(v, str):
                continue
            out[k] = walk(v)
        return out

    return walk(schema)
