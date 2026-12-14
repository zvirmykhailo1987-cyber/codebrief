# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The command line, run in-process against the sample repository."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from codebrief import cli


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def db(tmp_path: Path, shop: Path, capsys: pytest.CaptureFixture[str]) -> str:
    path = str(tmp_path / "cli.db")
    code, out, _ = run(capsys, "--db", path, "index", str(shop), "--repo", "shop")
    assert code == 0 and out.startswith("shop: ") and "symbols" in out
    return path


def test_index_twice_reuses_cache(db: str, shop: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--db", db, "index", str(shop), "--repo", "shop", "--json")
    d = json.loads(out)
    assert code == 0 and d["parsed"] == 0 and d["reused"] == d["files"]


def test_query_variants(db: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--db", db, "query", "def", "line_total", "--repo", "shop", "--json")
    assert code == 0 and json.loads(out)[0]["id"].endswith("pricing:line_total")
    code, out, _ = run(capsys, "--db", db, "query", "callers", "line_total", "--repo", "shop")
    assert code == 0 and "pricing:total" in out
    code, out, _ = run(capsys, "--db", db, "query", "callees", "shop.pricing:total", "--repo", "shop", "--depth", "2")
    assert code == 0 and "line_total" in out
    code, out, _ = run(capsys, "--db", db, "query", "path", "shop.cart:Cart.total", "--to", "line_total", "--repo", "shop")
    assert code == 0 and "->" in out
    code, out, _ = run(capsys, "--db", db, "query", "path", "line_total", "--to", "shop.cart:Cart.total", "--repo", "shop")
    assert code == 0 and "no path" in out
    with pytest.raises(SystemExit, match="--to"):
        cli.main(["--db", db, "query", "path", "line_total", "--repo", "shop"])
    code, _, err = run(capsys, "--db", db, "query", "def", "does_not_exist_anywhere", "--repo", "shop")
    assert code == 0
    code, _, err = run(capsys, "--db", db, "query", "callers", "does_not_exist_anywhere", "--repo", "shop")
    assert code == 2 and err.startswith("error:")


def test_impact_text_and_json(db: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--db", db, "impact", "line_total", "--repo", "shop", "--json")
    d = json.loads(out)
    assert code == 0 and d["tests"] and all("::" in t for t in d["pytest_args"])
    code, out, _ = run(capsys, "--db", db, "impact", "line_total", "--repo", "shop", "--limit", "1")
    assert code == 0 and "tests reach it" in out
    if len(d["tests"]) > 1:
        assert "more (--limit)" in out
    code, _, err = run(capsys, "--db", db, "impact", "nope_nope", "--repo", "shop")
    assert code == 2 and "error" in err


def test_pack_text_and_json(db: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--db", db, "pack", "how is the cart total computed", "--budget", "600", "--repo", "shop", "--json")
    d = json.loads(out)
    assert code == 0 and d["tokens"] <= 600 and d["seeds"]
    code, out, _ = run(capsys, "--db", db, "pack", "cart total", "--budget", "600", "--repo", "shop")
    assert code == 0 and out.strip()


def test_review_of_a_diff_file(db: str, shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lines = (shop / "src/shop/pricing.py").read_text(encoding="utf-8").splitlines()
    n = next(i for i, ln in enumerate(lines, 1) if ln.startswith("def line_total"))
    diff = (
        "diff --git a/src/shop/pricing.py b/src/shop/pricing.py\n--- a/src/shop/pricing.py\n+++ b/src/shop/pricing.py\n"
        f"@@ -{n + 1},1 +{n + 1},1 @@\n-{lines[n]}\n+    return 0\n"
    )
    p = tmp_path / "change.diff"
    p.write_text(diff, encoding="utf-8")
    code, out, _ = run(capsys, "--db", db, "review", str(p), "--repo", "shop", "--json")
    d = json.loads(out)
    assert code == 0 and any(s["id"].endswith("line_total") for s in d["impacts"])
    code, out, _ = run(capsys, "--db", db, "review", str(p), "--repo", "shop")
    assert code == 0 and "rules only" in out


def test_repo_selection(tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    db = str(tmp_path / "sel.db")
    with pytest.raises(SystemExit, match="nothing indexed"):
        cli.main(["--db", db, "query", "def", "x"])
    run(capsys, "--db", db, "index", str(shop))
    code, out, _ = run(capsys, "--db", db, "query", "def", "line_total")  # the only repo
    assert code == 0 and "line_total" in out
    with pytest.raises(SystemExit, match="not indexed"):
        cli.main(["--db", db, "query", "def", "x", "--repo", "other"])
    other = tmp_path / "other"
    (other / "pkg").mkdir(parents=True)
    (other / "pkg" / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    run(capsys, "--db", db, "index", str(other))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="several repositories"):
        cli.main(["--db", db, "query", "def", "f"])
    monkeypatch.chdir(other / "pkg")  # inside a repository's root picks it
    code, out, _ = run(capsys, "--db", db, "query", "def", "f")
    assert code == 0 and "pkg/m.py:1" in out


def test_hook_entry_point_never_fails(db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    code, out, _ = run(capsys, "--db", db, "hook", "pre-tool")
    assert code == 0 and out == ""


def test_print_shapes(capsys: pytest.CaptureFixture[str]) -> None:
    cli._print(["a", {"b": 1}], False)
    cli._print({"k": "v"}, False)
    cli._print(3, False)
    out = capsys.readouterr().out
    assert out.splitlines() == ["a", '{"b": 1}', "k: v", "3"]


def test_default_db(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEBRIEF_DB", "x.db")
    assert cli.default_db() == "x.db"
    monkeypatch.delenv("CODEBRIEF_DB")
    assert cli.default_db().endswith("codebrief.db")


def test_unknown_options_are_rejected_except_for_eval(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit):
        cli.main(["query", "def", "x", "--bogus"])
    seen: list[list[str]] = []
    monkeypatch.setattr("codebrief.evals.run.main", lambda rest: seen.append(rest) or 0)
    assert cli.main(["eval", "--verify", "e1"]) == 0 and sorted(seen[0]) == ["--verify", "e1"]


def test_doctor_reports_each_check(
    db: str, shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(shop)
    assert cli.main(["--db", db, "doctor", "--json"]) == 0
    rows = {r["check"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["store opens"]["ok"] and rows["MCP tools load"]["ok"]
    assert rows["this folder is indexed"]["ok"] and rows["index is fresh"]["ok"]
    (shop / "src" / "shop" / "new.py").write_text("def x():\n    return 1\n", encoding="utf-8")
    assert cli.main(["--db", db, "doctor"]) == 0
    assert "FAIL  index is fresh" in capsys.readouterr().out
    monkeypatch.chdir(tmp_path)
    assert cli.main(["--db", str(tmp_path / "x" / "y.db"), "doctor"]) == 0
    assert "this folder is indexed" in capsys.readouterr().out
    bad = tmp_path / "not-a-db"
    bad.mkdir()
    assert cli.main(["--db", str(bad), "doctor"]) == 1  # a folder is not a store: hard failure


def test_serve_refuses_open_binding_without_token(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for var in ("CODEBRIEF_TOKEN", "CODEBRIEF_DEMO"):
        monkeypatch.delenv(var, raising=False)
    assert cli.main(["serve", "--host", "0.0.0.0"]) == 2
    assert "CODEBRIEF_TOKEN" in capsys.readouterr().err
    assert cli.serve_refusal("127.0.0.1") is None
    monkeypatch.setenv("CODEBRIEF_TOKEN", "x" * 24)
    assert cli.serve_refusal("0.0.0.0") is None
