# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""E5: what an MCP server costs on every turn - the tokens of its tool list (names, descriptions, schemas).

Both lists are taken the way a client sees them: our tools from the SDK's ``list_tools``; Graphify's by
starting its own MCP server (pinned version, isolated venv) over stdio and asking ``tools/list``.
Counted with :mod:`codebrief.tokens` (an approximation, the same for both; see its docstring).
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from codebrief import mcp_server, tokens
from codebrief.evals.common import CACHE

GRAPHIFY_PY = CACHE / "graphify-venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
GRAPHIFY_HOME = CACHE / "graphify-home"


def graphify_env() -> dict[str, str]:
    """Graphify's CLI refreshes skill files in the user's home; point every home variable inside the cache."""
    h = str(GRAPHIFY_HOME)
    GRAPHIFY_HOME.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.endswith(("API_KEY", "_TOKEN"))}
    env.update({"HOME": h, "USERPROFILE": h, "APPDATA": h, "LOCALAPPDATA": h, "PYTHONUTF8": "1", "PYTHONHASHSEED": "0"})
    return env


async def _graphify_tools(graph_json: Path) -> list[dict[str, Any]]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=str(GRAPHIFY_PY), args=["-m", "graphify.serve", str(graph_json)], env=graphify_env())
    async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        res = await session.list_tools()
        return [t.model_dump(by_alias=True, exclude_none=True) for t in res.tools]


def measure(tools: list[dict[str, Any]]) -> dict[str, Any]:
    compact = json.dumps(tools, separators=(",", ":"), ensure_ascii=False)
    return {
        "tools": len(tools),
        "names": [t["name"] for t in tools],
        "tokens": tokens.count(compact),
        "chars": len(compact),
        "per_tool": {t["name"]: tokens.count(json.dumps(t, separators=(",", ":"))) for t in tools},
    }


def run(graph_json: Path | None = None) -> dict[str, Any]:
    ours = asyncio.run(mcp_server.tool_schemas())
    out: dict[str, Any] = {
        "eval": "E5 MCP tool-list footprint (tokens added to every turn)",
        "tokenizer": tokens.METHOD,
        "codebrief": {**measure(ours), "server_instructions_tokens": tokens.count(mcp_server.server.instructions or "")},
        "target_tokens": 600,
    }
    if graph_json is not None and GRAPHIFY_PY.exists():
        try:
            theirs = asyncio.run(_graphify_tools(graph_json))
            out["graphify"] = {**measure(theirs), "version": "graphifyy 0.9.126"}
        except Exception as exc:  # pragma: no cover - reported, not hidden
            out["graphify"] = {"error": f"{type(exc).__name__}: {exc}"}
    else:
        out["graphify"] = {"error": "Graphify venv or graph not present; run scripts/setup_graphify.py"}
    return out
