# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Repository hygiene the tools do not check: line endings and dead names."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEXT = {".py", ".md", ".json", ".toml", ".yml", ".yaml", ".html", ".css", ".ts", ".mjs", ".txt", ".lock", ".svg"}


def test_text_files_use_lf() -> None:
    """``.gitattributes`` says eol=lf; blob ids (and so cache keys) are computed from working-tree bytes."""
    bad = []
    for top in ("src", "tests", "scripts", "plugin", "docs", "evals", ".github"):
        for p in (ROOT / top).rglob("*"):
            skip = ".cache" in p.parts or "node_modules" in p.parts
            if p.is_file() and p.suffix in TEXT and not skip and b"\r\n" in p.read_bytes():
                bad.append(p.relative_to(ROOT).as_posix())
    assert not bad, bad
