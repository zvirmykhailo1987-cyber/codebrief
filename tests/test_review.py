# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404 - test helper, fixed argv
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from codebrief import llm, review
from codebrief.cli import main as cli_main
from codebrief.model import Graph
from codebrief.store import SQLiteStore

DIFF = """diff --git a/src/shop/pricing.py b/src/shop/pricing.py
--- a/src/shop/pricing.py
+++ b/src/shop/pricing.py
@@ -14 +14 @@ def line_total(qty, price):
-    return qty * price
+    return round(qty * price, 2)
@@ -17,0 +18,2 @@ def _unused():
+    # a new comment
+    pass
diff --git a/src/shop/new_mod.py b/src/shop/new_mod.py
new file mode 100644
--- /dev/null
+++ b/src/shop/new_mod.py
@@ -0,0 +1,2 @@
+def fresh():
+    return 1
diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -1 +1 @@
-old
+new
"""


def test_parse_diff_new_side_lines() -> None:
    files = review.parse_diff(DIFF)
    assert [f.path for f in files] == ["src/shop/pricing.py", "src/shop/new_mod.py", "README.md"]
    assert files[0].added == [14, 18, 19] and files[0].removed == 1
    assert files[1].status == "added" and files[1].added == [1, 2]


def test_parse_diff_deletions_and_quoted_paths() -> None:
    text = '--- "a/x y.py"\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n\\ No newline at end of file\n'
    (f,) = review.parse_diff(text)
    assert f.path == "x y.py" and f.status == "deleted" and f.removed == 2


@settings(max_examples=60, deadline=None)
@given(st.text(max_size=400))
def test_parse_diff_never_crashes(text: str) -> None:
    for f in review.parse_diff(text):
        assert all(n >= 0 for n in f.added)


def test_pipeline_on_fixture(graph: Graph, shop: Path) -> None:
    r = review.review_diff(graph, DIFF, "t", root=shop)
    ids = r.plan.symbols
    assert "shop.pricing:line_total" in ids and "shop.pricing:_unused" in ids
    assert r.plan.untracked_files == ["src/shop/new_mod.py"]
    by = {i.id: i for i in r.impacts}
    assert by["shop.pricing:line_total"].tests, "line_total is reached by the cart tests"
    assert "shop.pricing:_unused" in r.gaps
    assert r.risk in ("medium", "high") and "rules only" in r.summary
    kinds = {p.kind for p in r.proposals}
    assert {"run-tests", "add-test"} <= kinds
    text = review.render_text(r.as_dict())
    assert "Test gaps" in text and "Run first" in text


def test_clean_change_is_low_risk(graph: Graph) -> None:
    diff = "--- a/src/shop/pricing.py\n+++ b/src/shop/pricing.py\n@@ -14 +14 @@\n-    return qty * price\n+    return price * qty\n"
    r = review.review_diff(graph, diff)
    assert r.gaps == [] and r.risk == "low" and r.tests_to_run


def test_diff_size_limit(graph: Graph) -> None:
    with pytest.raises(ValueError, match="too large"):
        review.review_diff(graph, "+" * (review.MAX_DIFF_BYTES + 1))


@pytest.mark.parametrize("bad", ["--output=x..HEAD", "HEAD", "a..--exec", "a b..c", "$(x)..HEAD"])
def test_git_range_is_validated(bad: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        review.git_diff(tmp_path, bad)


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}  # fmt: skip
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()  # nosec B603 B607


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_range_end_to_end(shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Commits are made with plumbing (write-tree / commit-tree): no hooks, no user config involved.
    _git(shop, "init", "-q")
    _git(shop, "add", "-A")
    c1 = _git(shop, "commit-tree", _git(shop, "write-tree"), "-m", "one")
    p = shop / "src" / "shop" / "pricing.py"
    p.write_bytes(p.read_bytes().replace(b"return qty * price", b"return round(qty * price, 2)"))
    _git(shop, "add", "-A")
    c2 = _git(shop, "commit-tree", _git(shop, "write-tree"), "-p", c1, "-m", "two")
    # a hostile repository config must not run anything
    with (shop / ".git" / "config").open("a", encoding="utf-8") as fh:
        fh.write(
            f'[diff]\n\texternal = "{(tmp_path / "evil.sh").as_posix()}"\n[core]\n\tfsmonitor = "{(tmp_path / "evil.sh").as_posix()}"\n'
        )
    text = review.git_diff(shop, f"{c1}..{c2}")
    assert "+    return round(qty * price, 2)" in text and not (tmp_path / "pwned").exists()
    db = str(tmp_path / "r.db")
    assert cli_main(["--db", db, "index", str(shop), "--repo", "shop"]) == 0
    capsys.readouterr()
    assert cli_main(["--db", db, "review", f"{c1}..{c2}", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["plan"]["symbols"] == ["shop.pricing:line_total"] and out["tests_to_run"]
    with pytest.raises(ValueError, match="git diff failed"):
        review.git_diff(shop, "nope1..nope2")


# --- model layer (fakes and cassette only) -------------------------------------------------------


def _unsure_graph(graph: Graph) -> Graph:
    """Make every edge into line_total heuristic so the rules become unsure."""
    from dataclasses import replace

    graph.edges = [replace(e, conf="heuristic", reason="ambiguous-name") if e.dst.endswith(":line_total") else e for e in graph.edges]
    return graph


DIFF_LT = "--- a/src/shop/pricing.py\n+++ b/src/shop/pricing.py\n@@ -14 +14 @@\n-    return qty * price\n+    return price * qty\n"


def test_model_answer_kept_only_with_real_citations(graph: Graph, shop: Path) -> None:
    g = _unsure_graph(graph)
    good = llm.FakeProvider(lambda u: {"verdict": "covered", "citations": ["src/shop/pricing.py:13"], "note": "ok"})
    r = review.review_diff(g, DIFF_LT, root=shop, provider=good)
    assert r.unsure == ["shop.pricing:line_total"]
    assert r.model["kept"] == 1 and r.model["answers"][0]["verdict"] == "covered"
    for cites in (["src/shop/pricing.py:9999"], ["../secret.py:1"], ["nope.py:1"], [], ["src/shop/pricing.py"]):
        bad = llm.FakeProvider(lambda u, c=cites: {"verdict": "covered", "citations": c, "note": "x"})
        r = review.review_diff(g, DIFF_LT, root=shop, provider=bad)
        assert r.model["kept"] == 0 and r.model["dropped"] == 1, cites
    junk = llm.FakeProvider(lambda u: {"verdict": "maybe", "citations": "x", "note": 1})
    assert review.review_diff(g, DIFF_LT, root=shop, provider=junk).model["kept"] == 0


def test_model_not_asked_when_rules_are_sure(graph: Graph, shop: Path) -> None:
    fake = llm.FakeProvider(lambda u: {"verdict": "covered", "citations": [], "note": ""})
    r = review.review_diff(graph, DIFF_LT, root=shop, provider=fake)
    assert fake.calls == 0 and r.model == {"used": False}


def test_cassette_replay_and_record(graph: Graph, shop: Path, tmp_path: Path) -> None:
    g = _unsure_graph(graph)
    empty = llm.CassetteProvider(tmp_path / "cas")
    r = review.review_diff(g, DIFF_LT, root=shop, provider=empty)
    assert r.model["kept"] == 0 and "no cassette entry" in r.model["dropped_detail"][0]["reason"]
    rec = llm.CassetteProvider(
        tmp_path / "cas", inner=llm.FakeProvider(lambda u: {"verdict": "not_covered", "citations": ["src/shop/pricing.py:14"], "note": "n"})
    )
    review.review_diff(g, DIFF_LT, root=shop, provider=rec)
    replay = llm.CassetteProvider(tmp_path / "cas")
    r = review.review_diff(g, DIFF_LT, root=shop, provider=replay)
    assert r.model["kept"] == 1 and r.model["answers"][0]["verdict"] == "not_covered"


def test_spend_cap_stops_calls(graph: Graph, shop: Path) -> None:
    g = _unsure_graph(graph)

    class Pricey(llm.FakeProvider):
        pass

    fake = Pricey(lambda u: {"verdict": "covered", "citations": ["src/shop/pricing.py:13"], "note": ""}, model="claude-sonnet-5-5")
    impacts = [i for i in review.review_diff(g, DIFF_LT).impacts]
    out = llm.ask_unsure(fake, shop, g, impacts, max_usd=0.0)
    assert fake.calls == 0 and "spend cap" in out["dropped_detail"][0]["reason"]
    cap = llm.SpendCap(1.0)
    cap.charge("claude-sonnet-5-5", 1_000_000, 0)
    assert cap.spent == pytest.approx(2.0)


def test_provider_from_env_defaults_to_replay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CODEBRIEF_CASSETTE", str(tmp_path))
    monkeypatch.delenv("CODEBRIEF_MODEL", raising=False)
    p = llm.provider_from_env()
    assert isinstance(p, llm.CassetteProvider) and p.inner is None


def test_review_cli_with_diff_file(shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEBRIEF_CASSETTE", str(tmp_path / "cas"))
    db = str(tmp_path / "r.db")
    cli_main(["--db", db, "index", str(shop)])
    d = tmp_path / "c.diff"
    d.write_text(DIFF, encoding="utf-8")
    capsys.readouterr()
    assert cli_main(["--db", db, "review", str(d), "--model"]) == 0
    out = capsys.readouterr().out
    assert "Risk" in out and "rules only" in out


def _store_graph(store: SQLiteStore) -> Any:
    return store


def test_wide_blast_radius_raises_risk(tmp_path: Path) -> None:
    from codebrief.indexer import index_repo

    root = tmp_path / "wide"
    (root / "pkg").mkdir(parents=True)
    callers = "".join(f"def user_{i}():\n    return core()\n\n\n" for i in range(review.WIDE + 5))
    (root / "pkg" / "lib.py").write_text("def core():\n    return 1\n\n\n" + callers, encoding="utf-8")
    st = SQLiteStore(tmp_path / "wide.db")
    index_repo(root, st, "wide")
    g = st.graph("wide")
    st.close()
    diff = "--- a/pkg/lib.py\n+++ b/pkg/lib.py\n@@ -2 +2 @@\n-    return 1\n+    return 2\n"
    res = review.review_diff(g, diff)
    assert res.risk == "high"  # no test reaches core() and it has more than WIDE dependents
    assert f"more than {review.WIDE} dependents" in res.summary


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_range_from_a_package_inside_a_bigger_repository(shop: Path, tmp_path: Path) -> None:
    """The indexed folder is a sub-folder of the git repository: paths must match the graph's, outside changes must not count."""
    top = shop.parent
    (top / "other").mkdir()
    (top / "other" / "x.py").write_text("def x():\n    return 1\n", encoding="utf-8")
    _git(top, "init", "-q")
    _git(top, "add", "-A")
    c1 = _git(top, "commit-tree", _git(top, "write-tree"), "-m", "one")
    p = shop / "src" / "shop" / "pricing.py"
    p.write_bytes(p.read_bytes().replace(b"return qty * price", b"return round(qty * price, 2)"))
    (top / "other" / "x.py").write_text("def x():\n    return 2\n", encoding="utf-8")
    _git(top, "add", "-A")
    c2 = _git(top, "commit-tree", _git(top, "write-tree"), "-p", c1, "-m", "two")
    files = review.parse_diff(review.git_diff(shop, f"{c1}..{c2}"))
    assert [f.path for f in files] == ["src/shop/pricing.py"]
