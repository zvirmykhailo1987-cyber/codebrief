# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The plugin's MCP server as Claude Code starts it: the command from ``plugin/.mcp.json``, over stdio,
driven by the official MCP client. Nothing here imports the server; it is a separate process."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from codebrief import tokens
from codebrief.indexer import index_repo
from codebrief.store import SQLiteStore

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"


def _server_params(db: Path, project: Path) -> StdioServerParameters:
    cfg = json.loads((PLUGIN / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["codebrief"]
    assert cfg["command"] == "codebrief" and cfg["args"] == ["mcp"]
    exe = shutil.which("codebrief")
    # the venv running the tests may not be on PATH; the module entry point is the same program
    command, args = (exe, cfg["args"]) if exe else (sys.executable, ["-m", "codebrief", *cfg["args"]])
    env = {**os.environ, **cfg.get("env", {}), "CODEBRIEF_DB": str(db), "CLAUDE_PROJECT_DIR": str(project)}
    return StdioServerParameters(command=command, args=args, env=env, cwd=str(project))


async def _session(params: StdioServerParameters, calls: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
        init = await s.initialize()
        tools = await s.list_tools()
        out: dict[str, Any] = {"server": init.server_info.name, "instructions": init.instructions or "", "tools": tools.tools, "calls": []}
        for name, args in calls:
            res = await s.call_tool(name, args)
            out["calls"].append((name, res.is_error, "".join(c.text for c in res.content if c.type == "text")))
        return out


def test_plugin_mcp_server_over_stdio(shop: Path, tmp_path: Path) -> None:
    db = tmp_path / "cb.db"
    st = SQLiteStore(db)
    index_repo(shop, st, "shop")
    st.close()
    calls = [
        ("symbol", {"name": "line_total"}),
        ("neighbors", {"name": "line_total", "direction": "callers"}),
        ("neighbors", {"name": "Cart.total", "direction": "callees", "depth": 9}),
        ("impact", {"name": "line_total"}),
        ("context", {"question": "how is a line total priced", "budget": 400}),
        ("impact", {"name": "no_such_symbol_anywhere"}),
        ("context", {"question": "x", "budget": -5}),
    ]
    got = asyncio.run(asyncio.wait_for(_session(_server_params(db, shop), calls), timeout=60))
    assert got["server"] == "codebrief" and "impact" in got["instructions"]
    names = sorted(t.name for t in got["tools"])
    assert names == ["context", "impact", "neighbors", "symbol"]
    assert all(t.annotations and t.annotations.read_only_hint for t in got["tools"])
    schema_tokens = tokens.count(json.dumps([t.model_dump(by_alias=True, exclude_none=True) for t in got["tools"]], separators=(",", ":")))
    assert schema_tokens <= 600
    res = {f"{i}:{n}": (err, text) for i, (n, err, text) in enumerate(got["calls"])}
    assert not any(err for err, _ in res.values())  # errors come back as answers, never as protocol errors
    sym = json.loads(res["0:symbol"][1])
    assert sym[0]["at"].startswith("src/shop/pricing.py:")
    assert json.loads(res["1:neighbors"][1]) and json.loads(res["2:neighbors"][1])
    imp = json.loads(res["3:impact"][1])
    assert imp["tests_total"] >= 1 and all(t["test"].startswith("tests/") for t in imp["tests"])
    ctx = res["4:context"][1]
    assert "pricing.py" in ctx and tokens.count(ctx) <= 400
    assert "error" in json.loads(res["5:impact"][1])
    assert tokens.count(res["6:context"][1]) <= 200  # a negative budget is clamped, not trusted


def test_plugin_mcp_server_reindexes_a_changed_project(shop: Path, tmp_path: Path) -> None:
    """The store is stale (a file was added after indexing): the first answer already sees the new code."""
    db = tmp_path / "cb.db"
    st = SQLiteStore(db)
    index_repo(shop, st, "shop")
    st.close()
    (shop / "src" / "shop" / "late.py").write_text("def added_after_indexing():\n    return 1\n", encoding="utf-8")
    got = asyncio.run(asyncio.wait_for(_session(_server_params(db, shop), [("symbol", {"name": "added_after_indexing"})]), timeout=60))
    assert json.loads(got["calls"][0][2])[0]["at"] == "src/shop/late.py:1"


def test_plugin_mcp_server_starts_with_an_empty_store(tmp_path: Path) -> None:
    project = tmp_path / "p"
    project.mkdir()
    got = asyncio.run(asyncio.wait_for(_session(_server_params(tmp_path / "empty.db", project), [("symbol", {"name": "x"})]), timeout=60))
    assert "nothing indexed" in got["calls"][0][2]
