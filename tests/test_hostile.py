# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Hostile repositories: symlink loops, path traversal, huge/binary/broken/non-UTF-8 files; and no network, ever."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from codebrief import pack
from codebrief.indexer import index_repo
from codebrief.store import SQLiteStore
from codebrief.walk import MAX_FILE_BYTES, UnsafePath, read_head, safe_join, scan


def _symlink(target: Path, link: Path, *, is_dir: bool = False) -> bool:
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError):
        return False
    return True


def test_hostile_repo_is_indexed_without_escaping(tmp_path: Path, store: SQLiteStore) -> None:
    repo = tmp_path / "evil"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "ok.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (repo / "pkg" / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    (repo / "pkg" / "latin.py").write_bytes(b"def f():\n    return '\xe9\xff'\n")
    (repo / "pkg" / "binary.py").write_bytes(b"\x00\x01\x02 not python")
    (repo / "pkg" / "huge.py").write_bytes(b"x = 1\n" * (MAX_FILE_BYTES // 6 + 10))
    (repo / "pkg" / "deep.py").write_text("x = " + "(" * 2000 + ")" * 2000 + "\n", encoding="utf-8")
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "dep.js").write_text("function x(){}", encoding="utf-8")
    outside = tmp_path / "secret_outside"
    outside.mkdir()
    (outside / "stolen.py").write_text("def stolen():\n    pass\n", encoding="utf-8")
    linked = _symlink(outside, repo / "pkg" / "escape", is_dir=True)
    _symlink(repo, repo / "pkg" / "loop", is_dir=True)
    _symlink(outside / "stolen.py", repo / "pkg" / "stolen_link.py")
    rep = index_repo(repo, store, "evil")
    g = store.graph("evil")
    paths = {n.path for n in g.nodes.values()}
    assert "pkg/ok.py" in paths
    assert not any("stolen" in p or "escape" in p or "loop" in p for p in paths)
    reasons = dict(store.skipped("evil"))
    assert reasons["pkg/binary.py"] == "binary"
    assert reasons["pkg/huge.py"].startswith("larger than")
    if linked:
        assert reasons["pkg/escape"] == "symlink"
    assert "pkg/broken.py" in g.errors
    assert rep.parse_errors >= 2  # broken + undecodable latin-1 without a coding cookie (+ maybe deep nesting)
    assert not any(n.path.startswith("node_modules") for n in g.nodes.values())


def test_safe_join_rejects_traversal(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    assert safe_join(tmp_path, "a/b.py") == tmp_path.resolve() / "a" / "b.py"
    for bad in ["../x.py", "/etc/passwd", "a/../../x", "C:/Windows/x", "", "a\0b"]:
        with pytest.raises(UnsafePath):
            safe_join(tmp_path, bad)
    if _symlink(tmp_path, tmp_path / "a" / "up", is_dir=True):
        with pytest.raises(UnsafePath):
            safe_join(tmp_path, "a/up/x.py")


def test_scan_errors_and_head(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError):
        scan(tmp_path / "missing")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert read_head(tmp_path) == "refs/heads/main"
    assert read_head(tmp_path / "nothing") == ""
    sc, data = scan(tmp_path, max_bytes=10)
    assert sc.files == [] and data == {}


def test_pack_never_reads_outside_the_root(graph: object, shop: Path, tmp_path: Path) -> None:
    from codebrief.model import Graph, Node

    g = Graph()
    g.add(Node("x:evil", "function", "evil", "evil", "x", "../../etc/passwd", 1, 3, 1, "def evil()"))
    p = pack.build(g, shop, "evil", 2000)
    assert p.bodies == [] and "root:" not in p.text


def test_indexing_opens_no_socket(shop: Path, store: SQLiteStore, no_network: list[tuple[object, ...]]) -> None:
    index_repo(shop, store, "shop")
    from codebrief.query import Engine

    eng = Engine(store.graph("shop"))
    eng.impact("line_total")
    pack.build(store.graph("shop"), shop, "what calls line_total", 1500)
    assert no_network == []
