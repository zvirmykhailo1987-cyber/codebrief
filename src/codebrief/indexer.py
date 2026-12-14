# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Index a repository: scan -> reuse cached facts by blob SHA -> parse only new blobs -> link -> store.

The link step is global (it reads every file's facts from memory) and cheap; parsing is what the cache
saves. ``IndexReport`` keeps the timings that E4 publishes.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from codebrief import INDEXER_VERSION, pyindex
from codebrief.link import link
from codebrief.model import Graph
from codebrief.store import Store
from codebrief.walk import scan


@dataclass
class IndexReport:
    repo: str
    snapshot: str
    files: int
    parsed: int
    reused: int
    skipped: int
    parse_errors: int
    nodes: int
    edges: int
    call_sites: dict[str, int] = field(default_factory=dict)
    unchanged: bool = False
    ms: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_file(lang: str, raw: bytes, path: str) -> dict[str, Any]:
    if lang == "python":
        return pyindex.extract(raw, path)
    from codebrief import tsindex

    return tsindex.extract(raw, path, lang)


def build_graph(facts: dict[str, dict[str, Any]]) -> tuple[Graph, dict[str, int]]:
    g, stats = link(facts)
    ts_files = {p: f for p, f in facts.items() if f.get("lang") != "python"}
    if ts_files:
        from codebrief import tsindex

        tsindex.link_into(g, ts_files)
    return g, dict(stats.call_sites)


def default_name(store: Store, root: Path) -> str:
    """The folder name, unless a different folder with that name is already indexed (``~/work/api`` and
    ``~/oss/api``): then the name plus a short hash of the path, so one never replaces the other's graph."""
    prev = store.repo(root.name)
    if prev is None or prev.root == str(root):
        return root.name
    return f"{root.name}-{hashlib.sha1(str(root).encode(), usedforsecurity=False).hexdigest()[:6]}"


def index_repo(root: Path, store: Store, repo: str | None = None, *, max_bytes: int | None = None) -> IndexReport:
    t0 = time.perf_counter()
    sc, data = scan(root, max_bytes=max_bytes) if max_bytes else scan(root)
    t1 = time.perf_counter()
    name = repo or default_name(store, sc.root)
    prev = store.repo(name)
    if prev is not None and prev.snapshot == sc.snapshot and prev.root == str(sc.root) and prev.stats.get("indexer") == INDEXER_VERSION:
        # same blobs at the same paths: the stored graph is exact, nothing to parse, link or write
        st = prev.stats
        rep = IndexReport(name, sc.snapshot, len(sc.files), 0, len(sc.files), len(sc.skipped), int(st.get("parse_errors", 0)),
                          int(st.get("nodes", 0)), int(st.get("edges", 0)), dict(st.get("call_sites", {})), unchanged=True)  # fmt: skip
        rep.ms = {"scan": round((t1 - t0) * 1000, 1), "total": round((time.perf_counter() - t0) * 1000, 1)}
        return rep
    cached = store.get_facts((f.blob for f in sc.files), INDEXER_VERSION)
    t2 = time.perf_counter()
    new: list[tuple[str, str, dict[str, Any]]] = []
    facts: dict[str, dict[str, Any]] = {}
    seen_new: dict[tuple[str, str], dict[str, Any]] = {}
    for f in sc.files:
        hit = cached.get(f.blob)
        if hit is not None and hit.get("lang") != f.lang:
            hit = None  # the same bytes in another language (an empty __init__.py and an empty index.ts): not these facts
        if hit is None:
            hit = seen_new.get((f.blob, f.lang))
        if hit is None:
            hit = parse_file(f.lang, data[f.path], f.path)
            seen_new[(f.blob, f.lang)] = hit
            new.append((f.blob, f.lang, hit))
        facts[f.path] = hit
    t3 = time.perf_counter()
    if new:
        store.put_facts(new, INDEXER_VERSION)
    t4 = time.perf_counter()
    graph, call_sites = build_graph(facts)
    t5 = time.perf_counter()
    report = IndexReport(
        repo=name,
        snapshot=sc.snapshot,
        files=len(sc.files),
        parsed=len(new),
        reused=len(sc.files) - sum(1 for f in sc.files if (f.blob, f.lang) in seen_new),
        skipped=len(sc.skipped),
        parse_errors=len(graph.errors),
        nodes=len(graph.nodes),
        edges=len(graph.edges),
        call_sites=call_sites,
    )
    store.save_snapshot(
        name, str(sc.root), sc.snapshot, sc.head, [(f.path, f.blob, f.lang) for f in sc.files], sc.skipped, graph,
        {**{k: v for k, v in report.as_dict().items() if k not in ("ms",)}, "indexer": INDEXER_VERSION},
    )  # fmt: skip
    t6 = time.perf_counter()
    report.ms = {
        "scan": round((t1 - t0) * 1000, 1),
        "cache_lookup": round((t2 - t1) * 1000, 1),
        "parse": round((t3 - t2) * 1000, 1),
        "cache_write": round((t4 - t3) * 1000, 1),
        "link": round((t5 - t4) * 1000, 1),
        "save": round((t6 - t5) * 1000, 1),
        "total": round((t6 - t0) * 1000, 1),
    }
    return report
