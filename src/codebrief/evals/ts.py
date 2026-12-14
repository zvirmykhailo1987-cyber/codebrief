# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""TS indexer on the pinned TypeScript corpus: what it finds and how much of it is resolved.

There is no runtime ground truth for TypeScript here (running the corpus's jest suite needs its npm
dependencies), so this is a structural report, not an accuracy measurement: counts of symbols,
call edges by how they were resolved, and how many exported functions some test reaches. Needs the
tree-sitter native extension (run it on Linux or in the Docker image).
"""

from __future__ import annotations

import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from codebrief import tsindex
from codebrief.evals.common import corpora, ratio, source_dir
from codebrief.indexer import index_repo
from codebrief.model import CALL_KINDS, INHERITS, RESOLVED
from codebrief.query import Engine
from codebrief.store import SQLiteStore


def score() -> dict[str, Any]:
    if tsindex._parser("typescript") is None:
        raise SystemExit("tree-sitter is not loadable on this machine; run `codebrief eval score ts` on Linux or in the image")
    out = []
    for c in corpora("typescript"):
        root = source_dir(c["name"])
        with tempfile.TemporaryDirectory() as tmp:
            st = SQLiteStore(Path(tmp) / "ts.db")
            rep = index_repo(root, st, c["name"])
            g = st.graph(c["name"])
            st.close()
        eng = Engine(g)
        ts_nodes = [n for n in g.nodes.values() if n.lang in ("typescript", "tsx", "javascript") and n.kind != "module"]
        calls = [e for e in g.edges if e.kind in CALL_KINDS and g.nodes[e.src].lang != "python"]
        reasons = Counter(e.reason for e in calls)
        src_funcs = [
            n for n in ts_nodes if not n.is_test and n.kind in ("function", "method") and not n.path.startswith(("tests/", "test/"))
        ]
        reached = sum(1 for n in src_funcs if eng.impact(n.id, max_depth=20)["tests"])
        out.append({
            "corpus": c["name"], "tag": c["tag"], "files": rep.files, "parse_errors": rep.parse_errors,
            "symbols": Counter(n.kind for n in ts_nodes), "tests": sum(1 for n in ts_nodes if n.is_test),
            "call_edges": len(calls), "resolved": ratio(sum(1 for e in calls if e.conf == RESOLVED), len(calls)),
            "by_reason": dict(reasons.most_common()), "inherits": sum(1 for e in g.edges if e.kind == INHERITS),
            "source_functions_reached_by_a_test": ratio(reached, len(src_funcs)),
        })  # fmt: skip
    return {
        "eval": "TS indexer, structural report (no runtime ground truth)",
        "corpora": out,
        "notes": ["Not an accuracy measurement: nothing here is compared with executed calls.",
                  "Run on Linux (Docker image) because the tree-sitter extension is blocked on the Windows build machine."],
    }  # fmt: skip
