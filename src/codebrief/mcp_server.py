# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""MCP server: four read-only tools, small on purpose (their schemas ride along on every turn; see E5).

    codebrief mcp            (stdio; the store is CODEBRIEF_DB or ~/.codebrief/codebrief.db)

Each answer is re-indexed first when the files changed (only changed blobs are parsed), carries
file:line for every symbol, and passes through secret redaction. Nothing here writes to a repository
or opens a network connection.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from codebrief.indexer import index_repo
from codebrief.pack import build as build_pack
from codebrief.query import Engine
from codebrief.redact import redact
from codebrief.store import RepoInfo, Store, open_store

READ_ONLY = ToolAnnotations(read_only_hint=True)  # the one hint a client acts on; others cost tokens on every turn
FRESH_TTL_S = float(os.environ.get("CODEBRIEF_FRESH_TTL", "20"))

server = MCPServer(
    name="codebrief",
    instructions=(
        "Code graph of the indexed repo. Prefer these over grep/read for: where a symbol is defined (symbol), "
        "who calls it (neighbors), what breaks and which tests to run before an edit (impact), and the relevant "
        "code for a question under a token budget (context). Edges say resolved or heuristic: verify heuristic ones."
    ),
)
_store: Store | None = None
_checked: dict[str, float] = {}


def store() -> Store:
    global _store
    if _store is None:
        _store = open_store(os.environ.get("CODEBRIEF_DB") or str(Path.home() / ".codebrief" / "codebrief.db"))
    return _store


def _repo_here(repos: list[RepoInfo]) -> RepoInfo | None:
    """The indexed repository that contains the project Claude Code started this server in, if any.

    The SessionStart hook indexes every project into one store, so "the only repository" stops being an
    answer after the second project; the project directory still is.
    """
    here = str(Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve())
    inside = [r for r in repos if here == r.root or here.startswith(r.root + os.sep)]
    return max(inside, key=lambda r: len(r.root)) if inside else None


def _repo(name: str) -> tuple[str, Engine, Path]:
    st = store()
    repos = st.repos()
    if not repos:
        raise ValueError("nothing indexed: run `codebrief index PATH`")
    info = next((r for r in repos if r.name == name), None) if name else (repos[0] if len(repos) == 1 else _repo_here(repos))
    if info is None:
        raise ValueError("pass repo, one of: " + ", ".join(r.name for r in repos))
    now = time.monotonic()
    if now - _checked.get(info.name, -1e9) > FRESH_TTL_S and Path(info.root).is_dir():
        index_repo(Path(info.root), st, info.name)  # re-parses only blobs that changed
        _checked[info.name] = now
    return info.name, Engine(st.graph(info.name)), Path(info.root)


def _out(obj: Any) -> str:
    return redact(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))[0]


def _err(exc: Exception) -> str:
    return _out({"error": str(exc.args[0]) if exc.args else type(exc).__name__})


@server.tool(annotations=READ_ONLY, structured_output=False)
def symbol(name: str, repo: str = "") -> str:
    """Where a function/class/method is defined: file:line, signature, docstring."""
    try:
        _, eng, _ = _repo(repo)
        return _out(
            [{"id": n.id, "kind": n.kind, "at": f"{n.path}:{n.line}", "sig": n.sig, "doc": n.doc} for n in eng.find(name, limit=10)]
        )
    except (ValueError, KeyError) as exc:
        return _err(exc)


@server.tool(annotations=READ_ONLY, structured_output=False)
def neighbors(name: str, direction: str = "callers", depth: int = 1, repo: str = "") -> str:
    """Callers or callees of a symbol, depth 1-4, with edge confidence."""
    try:
        _, eng, _ = _repo(repo)
        d = max(1, min(int(depth), 4))
        hits = eng.callers(name, d) if direction != "callees" else eng.callees(name, d)
        return _out([{"id": h.node.id, "at": f"{h.node.path}:{h.node.line}", "depth": h.depth, "conf": round(h.conf, 2),
                      "edge": h.via[-1].reason if h.via else ""} for h in hits[:60]])  # fmt: skip
    except (ValueError, KeyError) as exc:
        return _err(exc)


@server.tool(annotations=READ_ONLY, structured_output=False)
def impact(name: str, repo: str = "") -> str:
    """Before editing a symbol: the tests that reach it (run these) and how many symbols depend on it."""
    try:
        _, eng, _ = _repo(repo)
        res = eng.impact(name)
        tests, impacted = res["tests"], res["impacted"]
        assert isinstance(tests, list) and isinstance(impacted, list)
        ids = eng.test_ids(tests)  # pytest ids: a test inherited from a mixin runs under each subclass
        return _out(
            {
                "target": res["target"].id,  # type: ignore[attr-defined]
                "dependents": len(impacted),
                "tests": [{"test": tid, "conf": round(c, 2)} for tid, c in ids[:80]],
                "tests_total": len(ids),
            }
        )
    except (ValueError, KeyError) as exc:
        return _err(exc)


@server.tool(annotations=READ_ONLY, structured_output=False)
def context(question: str, budget: int = 3000, repo: str = "") -> str:
    """The most relevant code for a question, ranked, cited path:line, within budget tokens (clamped to 200..20000)."""
    try:
        _, eng, root = _repo(repo)
        p = build_pack(eng.g, root, question, max(200, min(int(budget), 20000)))
        return p.text
    except (ValueError, KeyError) as exc:
        return _err(exc)


def _strip_titles(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {k: _strip_titles(v) for k, v in schema.items() if k != "title"}
    if isinstance(schema, list):
        return [_strip_titles(v) for v in schema]
    return schema


def _compact_schemas() -> None:
    """Drop the auto-generated "title" keys from input schemas: they repeat the parameter names (E5 budget)."""
    for name in ("symbol", "neighbors", "impact", "context"):
        tool = server._tool_manager.get_tool(name)
        if tool is not None:
            tool.parameters = _strip_titles(tool.parameters)


_compact_schemas()


async def tool_schemas() -> list[dict[str, Any]]:
    """The exact tool list a client receives (used by E5 and the tests)."""
    tools = await server.list_tools()
    return [t.model_dump(by_alias=True, exclude_none=True) for t in tools]


def main() -> None:  # pragma: no cover
    server.run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
