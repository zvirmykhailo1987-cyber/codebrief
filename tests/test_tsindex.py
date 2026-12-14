# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""TypeScript indexer. Needs the tree-sitter native extension; skipped where it cannot load
(this repository's Windows build machine blocks it by policy, so these run in CI and in Docker)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from codebrief import tsindex
from codebrief.indexer import index_repo
from codebrief.model import CALLS, INHERITS, OVERRIDES
from codebrief.query import Engine
from codebrief.store import SQLiteStore

TSAPP = Path(__file__).parent / "fixtures" / "tsapp"
needs_ts = pytest.mark.skipif(tsindex._parser("typescript") is None, reason="tree-sitter native extension not loadable here")


@pytest.fixture
def ts_engine(tmp_path: Path) -> Engine:
    shutil.copytree(TSAPP, tmp_path / "tsapp")
    st = SQLiteStore(tmp_path / "ts.db")
    index_repo(tmp_path / "tsapp", st, "tsapp")
    return Engine(st.graph("tsapp"))


def edges(eng: Engine, kind: str = CALLS) -> set[tuple[str, str, str]]:
    return {(e.src, e.dst, e.reason) for e in eng.g.edges if e.kind == kind}


@needs_ts
def test_symbols_and_exports() -> None:
    f = tsindex.extract((TSAPP / "src/util/money.ts").read_bytes(), "src/util/money.ts", "typescript")
    names = {s["qual"]: s for s in f["symbols"]}
    assert set(names) == {"round2", "withVat", "internalHelper", "formatEUR"}
    assert names["round2"]["exported"] and not names["internalHelper"]["exported"]
    assert {"name": "formatEUR", "as": "default", "from": None} in f["exports"]
    assert f["error"] is None and "partial" not in f


@needs_ts
def test_imports_reexports_and_calls_resolve(ts_engine: Engine) -> None:
    e = edges(ts_engine)
    assert ("src/cart:Cart.total", "src/util/money:withVat", "ts-import") in e  # aliased named import
    assert ("src/cart:Cart.label", "src/util/money:formatEUR", "ts-import") in e  # default import
    assert ("src/cart:Cart.rounded", "src/util/money:round2", "module-attr") in e  # namespace import, .js -> .ts
    assert ("src/cart:Cart.label", "src/cart:Cart.total", "ts-this-method") in e
    assert ("src/cart:Cart.label", "src/cart:Base.describe", "ts-this-method") in e  # inherited
    assert ("src/cart:Cart.rounded", "src/cart:Base.total", "ts-this-method") in e  # super.total()
    assert ("src/cart:Cart.empty", "src/cart:Cart", "constructor") in e
    assert ("src/util/money:withVat", "src/util/money:round2", "ts-local") in e
    assert ("src/index:checkout", "src/cart:Cart.empty", "ts-local") in e  # static method via alias
    assert ("src/cart:Cart", "src/cart:Base", "ts-local") in edges(ts_engine, INHERITS)
    assert ("src/cart:Cart.total", "src/cart:Base.total", "override") in edges(ts_engine, OVERRIDES)


@needs_ts
def test_tests_are_symbols_and_reach_code(ts_engine: Engine) -> None:
    tests = {n.qual for n in ts_engine.tests()}
    assert tests == {"Cart > adds VAT to the total", "Cart > checkout labels in EUR", "rounds"}
    e = edges(ts_engine)
    assert ("tests/cart.test:rounds", "src/util/money:round2", "ts-import") in e  # through `export *` in index.ts
    reach = {h.node.qual for h in ts_engine.impact("src/util/money:round2")["tests"]}  # type: ignore[union-attr]
    assert {"rounds", "Cart > checkout labels in EUR"} <= reach
    assert ts_engine.callers("src/cart:Cart.add")  # obj.add() on an unknown receiver: a name match


@needs_ts
def test_partial_parse_is_kept() -> None:
    f = tsindex.extract(b"export function ok() { return 1 }\nfunction broken( {\n", "a.ts", "typescript")
    assert f.get("partial") and any(s["qual"] == "ok" for s in f["symbols"])


def test_unavailable_parser_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(tsindex._parsers, "javascript", None)
    f = tsindex.extract(b"function a() {}", "a.js", "javascript")
    assert f["error"].startswith("tree-sitter is not available") and f["symbols"] == []


def test_test_path_rules() -> None:
    assert tsindex.is_test_path("src/a.test.ts") and tsindex.is_test_path("src/__tests__/a.ts") and tsindex.is_test_path("x/b.spec.mjs")
    assert not tsindex.is_test_path("src/testing.ts")
