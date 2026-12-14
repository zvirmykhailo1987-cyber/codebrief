# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The holdout scorer reads only the documented format (evals/HOLDOUT_FORMAT.md)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from codebrief.evals import holdout

SHOP = Path(__file__).parent / "fixtures" / "shop"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    shutil.copytree(SHOP, tmp_path / "shop")
    qs = [
        {"repo": "shop", "kind": "definition", "symbol": "src/shop/pricing.py::line_total", "expected": ["src/shop/pricing.py:13"]},
        {
            "repo": "shop",
            "kind": "callers",
            "symbol": "src/shop/pricing.py::line_total",
            "expected": ["src/shop/pricing.py::total", "src/shop/pricing.py::_unused"],
        },
        {
            "repo": "shop",
            "kind": "tests",
            "symbol": "src/shop/pricing.py::line_total",
            "expected": ["tests/test_cart.py::test_total[1-2]", "tests/test_cart.py::test_nope"],
        },
        {"repo": "shop", "kind": "callees", "symbol": "src/shop/nothing.py::ghost", "expected": ["x.py::y"]},
    ]
    (tmp_path / "questions.jsonl").write_text("# comment\n\n" + "\n".join(json.dumps(q) for q in qs), encoding="utf-8")
    return tmp_path


def test_scores_by_kind(folder: Path, tmp_path: Path) -> None:
    out = tmp_path / "r.json"
    assert holdout.main([str(folder), "--out", str(out)]) == 0
    res = json.loads(out.read_text(encoding="utf-8"))
    by = res["by_kind"]
    assert by["definition"]["exact"]["value"] == 1.0
    assert by["callers"]["recall"]["k"] >= 1
    assert by["callees"]["symbol_not_found"] == 1
    assert res["questions"] == 4 and len(res["per_question"]) == 4


def test_rejects_bad_input(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (folder / "questions.jsonl").write_text('{"repo": "shop", "kind": "vibes", "symbol": "a", "expected": []}\n', encoding="utf-8")
    assert holdout.main([str(folder)]) == 2
    (folder / "questions.jsonl").write_text(
        '{"repo": "../outside", "kind": "callers", "symbol": "a::b", "expected": []}\n', encoding="utf-8"
    )
    assert holdout.main([str(folder)]) == 2
    (folder / "questions.jsonl").write_text('{"repo": "missing", "kind": "callers", "symbol": "a::b", "expected": []}\n', encoding="utf-8")
    assert holdout.main([str(folder)]) == 2
    assert "holdout:" in capsys.readouterr().err


def test_stdout_mode(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert holdout.main([str(folder)]) == 0
    assert json.loads(capsys.readouterr().out)["questions"] == 4


def test_test_method_callers_use_dotted_qualname(tmp_path: Path) -> None:
    """Regression: callers in a test class were reported as ``Class::method`` and never matched the format."""
    repo = tmp_path / "mini"
    (repo / "tests").mkdir(parents=True)
    (repo / "lib.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (repo / "tests" / "test_lib.py").write_text(
        "from lib import f\n\n\nclass TestF:\n    def test_one(self):\n        assert f() == 1\n", encoding="utf-8"
    )
    q = {"repo": "mini", "kind": "callers", "symbol": "lib.py::f", "expected": ["tests/test_lib.py::TestF.test_one"]}
    (tmp_path / "questions.jsonl").write_text(json.dumps(q) + "\n", encoding="utf-8")
    out = tmp_path / "r.json"
    from codebrief.cli import main as cli_main

    assert cli_main(["eval", "holdout", str(tmp_path), "--out", str(out)]) == 0  # --out reaches the scorer
    row = json.loads(out.read_text(encoding="utf-8"))["per_question"][0]
    assert row["tp"] == 1 and row["extra"] == [], row


def test_norm() -> None:
    assert holdout.norm("./tests\\t.py::TestA::test_b[x-1]") == "tests/t.py::TestA::test_b"
