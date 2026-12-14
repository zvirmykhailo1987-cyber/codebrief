# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Runs INSIDE the isolated Graphify venv (evals/.cache/graphify-venv), never imported by codebrief.

    python graphify_worker.py query  GRAPH_JSON REQUESTS_JSON OUT_JSON
    python graphify_worker.py affected GRAPH_JSON REQUESTS_JSON OUT_JSON

``query`` answers each {"id", "question", "budget"} with Graphify's own query_graph text (BFS, depth 3, the
defaults of its MCP tool). ``affected`` answers {"id", "target"} with Graphify's reverse traversal.
"""

from __future__ import annotations

import json
import sys
from typing import Any


def main() -> int:
    mode, graph_path, req_path, out_path = sys.argv[1:5]
    from graphify import serve

    graph = serve._load_graph(graph_path)
    reqs: list[dict[str, Any]] = json.load(open(req_path, encoding="utf-8"))  # noqa: SIM115
    out: dict[str, Any] = {}
    for r in reqs:
        try:
            if mode == "query":
                out[r["id"]] = serve._query_graph_text(graph, r["question"], token_budget=int(r["budget"]), graph_path=graph_path)
            else:
                from graphify import affected

                out[r["id"]] = sorted(str(x) for x in affected.affected_nodes(graph, r["target"]))  # pragma: no cover
        except Exception as exc:  # report, never crash the batch
            out[r["id"]] = f"ERROR {type(exc).__name__}: {exc}"
    json.dump(out, open(out_path, "w", encoding="utf-8"))  # noqa: SIM115
    return 0


if __name__ == "__main__":
    sys.exit(main())
