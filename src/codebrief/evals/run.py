# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""``codebrief eval``: collect ground truth, score, or verify the committed results.

codebrief eval collect e1|e2 [--only NAME]   run the corpora's tests (slow; writes evals/ground_truth/)
codebrief eval score [e1 e2 e3 e4 e5 ts]      recompute and write evals/results/*.json (ts needs tree-sitter: Linux)
codebrief eval --verify                       recompute E1, E2, E3, E5 and E4's counts; fail on any difference
codebrief eval holdout FOLDER                 score an outside question set (evals/HOLDOUT_FORMAT.md)
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from codebrief.evals.common import RESULTS, write_result

FILES = {"e1": "e1-callgraph.json", "e2": "e2-mutation-impact.json", "e3": "e3-token-economy.json", "e4": "e4-incremental.json",
         "e5": "e5-mcp-footprint.json", "ts": "ts-index.json"}  # fmt: skip


def compute(which: str) -> dict[str, Any]:
    if which == "e1":
        from codebrief.evals import e1

        return e1.score()
    if which == "e2":
        from codebrief.evals import e2

        return e2.score()
    if which == "e3":
        from codebrief.evals import e3

        return e3.score()
    if which == "e4":
        from codebrief.evals import e4

        return e4.run()
    if which == "ts":
        from codebrief.evals import ts

        return ts.score()
    from codebrief.evals import e3 as _e3
    from codebrief.evals import e5

    return e5.run(_e3.ensure_graphify_graph("toolz"))


def _counts_e4(d: dict[str, Any]) -> list[tuple[str, int, int, int]]:
    return [(s["step"], s["files"], s["parsed"], s["reused"]) for s in d["steps"]]


def verify(which: list[str]) -> int:
    bad = 0
    for w in which:
        path = RESULTS / FILES[w]
        committed = json.loads(path.read_text(encoding="utf-8"))
        fresh = json.loads(json.dumps(compute(w)))
        same = _counts_e4(fresh) == _counts_e4(committed) if w == "e4" else fresh == committed
        print(f"{w}: {'matches' if same else 'DIFFERS from'} {path.name}")
        bad += 0 if same else 1
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "holdout":  # holdout has its own options (--out); hand them over untouched
        from codebrief.evals import holdout

        return holdout.main(argv[1:])
    ap = argparse.ArgumentParser(prog="codebrief eval")
    ap.add_argument("what", nargs="*", default=[])
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--only")
    a = ap.parse_args(argv)
    if a.verify:
        return verify([w for w in (a.what or ["e1", "e2", "e3", "e5", "e4"]) if w in FILES])
    if a.what and a.what[0] == "collect":
        names = a.only.split(",") if a.only else None
        for w in a.what[1:]:
            if w == "e1":
                from codebrief.evals import e1

                e1.collect(names)
            elif w == "e2":
                from codebrief.evals import e2

                e2.collect(names)
        return 0
    if a.what and a.what[0] == "holdout":
        from codebrief.evals import holdout

        return holdout.main(a.what[1:])
    targets = a.what[1:] if a.what and a.what[0] == "score" else a.what
    for w in targets or list(FILES):
        p = write_result(FILES[w], compute(w))
        print(f"{w}: wrote {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
