# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from codebrief import hooks, mcp_server, tokens
from codebrief.indexer import index_repo
from codebrief.store import SQLiteStore


@pytest.fixture
def mcp_env(shop: Path, store: SQLiteStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[SQLiteStore]:
    index_repo(shop, store, "shop")
    monkeypatch.setattr(mcp_server, "_store", store)
    monkeypatch.setattr(mcp_server, "_checked", {})
    yield store


def test_tool_schemas_fit_the_token_budget() -> None:
    schemas = asyncio.run(mcp_server.tool_schemas())
    assert len(schemas) == 4
    text = json.dumps(schemas, separators=(",", ":"))
    assert tokens.count(text) <= 600
    assert '"title"' not in json.dumps([s["inputSchema"] for s in schemas])
    assert all(s["annotations"]["readOnlyHint"] for s in schemas)


def test_symbol_and_neighbors(mcp_env: SQLiteStore) -> None:
    got = json.loads(mcp_server.symbol("line_total"))
    assert got[0]["at"].startswith("src/shop/pricing.py:")
    callers = json.loads(mcp_server.neighbors("line_total", "callers", 9))
    assert any("pricing" in c["at"] or "cart" in c["at"] for c in callers)
    assert all(0 < c["conf"] <= 1 for c in callers)
    callees = json.loads(mcp_server.neighbors("Cart.total", "callees"))
    assert callees


def test_impact_lists_tests(mcp_env: SQLiteStore) -> None:
    got = json.loads(mcp_server.impact("line_total"))
    assert got["tests_total"] >= 1 and got["dependents"] >= 1
    assert all(t["test"].startswith("tests/") for t in got["tests"])


def test_context_respects_budget(mcp_env: SQLiteStore) -> None:
    text = mcp_server.context("how is the line total priced", budget=300)
    assert tokens.count(text) <= 300 and "pricing.py" in text


def test_errors_are_answers_not_exceptions(mcp_env: SQLiteStore, tmp_path: Path) -> None:
    assert "error" in json.loads(mcp_server.impact("no_such_symbol_xyz"))
    assert "error" in json.loads(mcp_server.symbol("x", repo="nope"))
    empty = SQLiteStore(tmp_path / "empty.db")
    mcp_server._store = empty
    assert "nothing indexed" in mcp_server.symbol("x")
    empty.close()


def test_secrets_never_leave_through_mcp(mcp_env: SQLiteStore, shop: Path) -> None:
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    (shop / "src" / "shop" / "pricing.py").write_text(
        (shop / "src" / "shop" / "pricing.py").read_text(encoding="utf-8") + f'\nAWS_KEY = "{key}"\n', encoding="utf-8"
    )
    text = mcp_server.context("line total pricing AWS_KEY", budget=4000)
    assert key not in text


def test_freshness_reindexes_changed_files(mcp_env: SQLiteStore, shop: Path) -> None:
    (shop / "src" / "shop" / "extra.py").write_text("def brand_new_helper():\n    return 1\n", encoding="utf-8")
    assert json.loads(mcp_server.symbol("brand_new_helper"))


# --- hooks ---------------------------------------------------------------------------------------


def _run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], event: str, payload: object) -> str:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert hooks.main([event]) == 0
    return capsys.readouterr().out


def test_session_start_indexes_and_explains(
    shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CODEBRIEF_DB", str(tmp_path / "h.db"))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(shop))
    out = json.loads(_run(monkeypatch, capsys, "session-start", {"cwd": str(shop)}))
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart" and "indexed" in ctx
    again = json.loads(_run(monkeypatch, capsys, "session-start", {}))
    assert "unchanged" in again["hookSpecificOutput"]["additionalContext"]


def test_pre_tool_hints_never_decide(
    shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CODEBRIEF_DB", str(tmp_path / "h.db"))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(shop))
    _run(monkeypatch, capsys, "session-start", {})
    grep = _run(monkeypatch, capsys, "pre-tool", {"cwd": str(shop), "tool_name": "Grep", "tool_input": {"pattern": r"def\s+line_total"}})
    out = json.loads(grep)["hookSpecificOutput"]
    assert "permissionDecision" not in out and "line_total" in out["additionalContext"]
    read = _run(
        monkeypatch,
        capsys,
        "pre-tool",
        {"cwd": str(shop), "tool_name": "Read", "tool_input": {"file_path": str(shop / "src/shop/cart.py")}},
    )
    assert "cart.py defines" in read
    glob = _run(monkeypatch, capsys, "pre-tool", {"cwd": str(shop), "tool_name": "Glob", "tool_input": {"pattern": "src/shop/*.py"}})
    assert "indexed modules match" in glob
    # no hint: regex pattern, file outside the repo, other tools, unknown cwd, switched off
    assert _run(monkeypatch, capsys, "pre-tool", {"cwd": str(shop), "tool_name": "Grep", "tool_input": {"pattern": "foo.*bar"}}) == ""
    assert (
        _run(monkeypatch, capsys, "pre-tool", {"cwd": str(shop), "tool_name": "Read", "tool_input": {"file_path": str(tmp_path / "x.py")}})
        == ""
    )
    assert _run(monkeypatch, capsys, "pre-tool", {"cwd": str(shop), "tool_name": "Bash", "tool_input": {}}) == ""
    assert _run(monkeypatch, capsys, "pre-tool", {"cwd": str(tmp_path), "tool_name": "Grep", "tool_input": {"pattern": "line_total"}}) == ""
    monkeypatch.setenv("CODEBRIEF_HINTS", "off")
    assert _run(monkeypatch, capsys, "pre-tool", {"cwd": str(shop), "tool_name": "Grep", "tool_input": {"pattern": "line_total"}}) == ""


def test_hook_survives_garbage(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    monkeypatch.setenv("CODEBRIEF_DB", str(tmp_path / "h.db"))
    monkeypatch.setattr("sys.stdin", io.StringIO("{not json"))
    assert hooks.main(["pre-tool"]) == 0
    assert "skipped" in capsys.readouterr().err


def test_mcp_output_is_redacted_even_outside_packs(mcp_env: SQLiteStore, shop: Path) -> None:
    key = "AKIA" + "QRSTUVWXYZ123456"
    p = shop / "src" / "shop" / "pricing.py"
    p.write_text(p.read_text(encoding="utf-8") + f'\n\ndef leaky():\n    """Uses {key} for uploads."""\n    return 1\n', encoding="utf-8")
    out = mcp_server.symbol("leaky")
    assert "leaky" in out and key not in out and "redacted" in out


def test_mcp_picks_the_project_it_was_started_in(mcp_env: SQLiteStore, shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The SessionStart hook indexes every project into one store; a second project must not break `repo`-less calls."""
    other = tmp_path / "other"
    other.mkdir()
    (other / "lib.py").write_text("def only_here():\n    return 1\n", encoding="utf-8")
    index_repo(other, mcp_env, "other")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(shop / "src"))
    assert json.loads(mcp_server.symbol("line_total"))[0]["at"].startswith("src/shop/pricing.py:")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(other))
    assert json.loads(mcp_server.symbol("only_here"))[0]["at"] == "lib.py:1"
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))  # neither: ask for the name, as before
    assert "pass repo" in json.loads(mcp_server.symbol("line_total"))["error"]


def test_session_start_refuses_home_and_non_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Claude Code started in ~ (or a folder of downloads) must not walk every file into the store."""
    monkeypatch.setenv("CODEBRIEF_DB", str(tmp_path / "h.db"))
    loose = tmp_path / "downloads"
    loose.mkdir()
    (loose / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(loose))
    ctx = json.loads(_run(monkeypatch, capsys, "session-start", {}))["hookSpecificOutput"]["additionalContext"]
    assert "not indexing" in ctx and "project marker" in ctx
    monkeypatch.setattr(Path, "home", lambda: loose)
    (loose / ".git").mkdir()
    ctx = json.loads(_run(monkeypatch, capsys, "session-start", {}))["hookSpecificOutput"]["additionalContext"]
    assert "home folder" in ctx
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "elsewhere")
    monkeypatch.setenv("CODEBRIEF_AUTO_INDEX", "off")
    assert "AUTO_INDEX=off" in _run(monkeypatch, capsys, "session-start", {})
    monkeypatch.delenv("CODEBRIEF_AUTO_INDEX")
    assert "indexed" in _run(monkeypatch, capsys, "session-start", {})
    st = SQLiteStore(tmp_path / "h.db")
    assert st.repos()[0].root == str(loose.resolve())
    st.close()
