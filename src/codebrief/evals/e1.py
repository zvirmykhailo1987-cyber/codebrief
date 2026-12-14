# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""E1: the static call graph against call edges observed at runtime while the project's own tests run.

Ground truth (``collect``): every (caller, callee) pair of project functions that executed, recorded by
``trace_plugin`` and committed gzipped under ``evals/ground_truth/``. Scoring (``score``) re-indexes the
pinned source and compares, so CI re-checks the numbers without re-running anyone's tests.

* recall    = observed edges the static graph also has / observed edges
* precision = static edges observed / static edges whose caller ran (a lower bound: a correct edge on a
  branch the tests never take counts as wrong); the raw precision over all static edges is reported too.
Both are split by confidence (resolved / heuristic) and by reason, with Wilson intervals. Missed runtime
edges are put into classes (implicit dunder, property, receiver unknown, override, reflection, no call
site naming the callee: callbacks, wrappers, decorators).

Naive baseline: link every call site to every project function or method with the same name.
"""

from __future__ import annotations

import gzip
import json
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from codebrief.evals.common import ROOT, corpora, ratio, run_pytest, source_dir, static_index
from codebrief.link import Linker, module_id, sym_id
from codebrief.model import CALLS, REFS, Graph

GROUND = ROOT / "evals" / "ground_truth"
STATIC_KINDS = (CALLS,)


def _named(qual: str) -> str | None:
    """Fold lambdas / comprehensions into their function; None when the code is anonymous at top level."""
    parts = qual.split(".")
    while parts and parts[-1].startswith("<") and parts[-1] != "<module>":
        parts.pop()
        if parts and parts[-1] == "<locals>":
            parts.pop()
    return ".".join(parts) if parts else None


def map_runtime(graph: Graph, linker: Linker, rows: list[list[Any]]) -> tuple[set[tuple[str, str]], set[str], Counter[str]]:
    by_key: dict[tuple[str, str], str] = {}
    by_line: dict[tuple[str, int], str] = {}
    for n in graph.nodes.values():
        if n.kind == "module":
            by_key[(n.path, "<module>")] = n.id
        else:
            by_key[(n.path, n.qual)] = n.id
            by_line[(n.path, n.first)] = n.id
    edges: set[tuple[str, str]] = set()
    ran: set[str] = set()
    stats: Counter[str] = Counter()

    def look(path: str, qual: str, line: int) -> str | None:
        q = _named(qual)
        if q is None:
            return None
        return by_key.get((path, q)) or (by_line.get((path, line)) if q == qual else None)

    for cpath, cqual, cline, dpath, dqual, dline, _n in rows:
        if dqual.split(".")[-1].startswith("<"):
            stats["callee anonymous (lambda/genexpr)"] += 1
            src = look(cpath, cqual, cline)
            if src:
                ran.add(src)
            continue
        src, dst = look(cpath, cqual, cline), look(dpath, dqual, dline)
        if src is None or dst is None:
            stats["unmapped (code not indexed: exec, generated)"] += 1
            continue
        ran.update((src, dst))
        if graph.nodes[dst].kind == "class":
            stats["class body executed (a definition, not a call; not scored)"] += 1
            continue
        if src == dst:
            stats["recursion (self edge, not scored)"] += 1
            continue
        edges.add((src, dst))
        stats["mapped"] += 1
    return edges, ran, stats


def naive_edges(graph: Graph, linker: Linker) -> set[tuple[str, str]]:
    by_name: dict[str, list[str]] = defaultdict(list)
    for n in graph.nodes.values():
        if n.kind in ("function", "method"):
            by_name[n.name].append(n.id)
    out: set[tuple[str, str]] = set()
    for path, facts in linker.files.items():
        mod = linker.mod_of[path]
        for c in facts["calls"]:
            src = sym_id(mod, c["s"]) if c["s"] else module_id(mod)
            for dst in by_name.get(c["p"][-1], []):
                if dst != src:
                    out.add((src, dst))
    return out


def classify_miss(graph: Graph, linker: Linker, static_by_src: dict[str, set[str]], src: str, dst: str) -> str:
    s, d = graph.nodes[src], graph.nodes[dst]
    if s.kind in ("module", "class"):
        return "import-time code (module or class body)"
    dsym = linker._sym(dst) or {}
    name = d.name
    if name.startswith("__") and name.endswith("__"):
        return "implicit dunder (__init__/__iter__/__eq__... reached by syntax)"
    decs = {x[-1] for x in dsym.get("dec", []) if x}
    if decs & {"property", "setter", "getter", "deleter", "cached_property"}:
        return "property access"
    mod, qual = linker._split(src)
    sites = [c for c in linker.files[linker.path_of[mod]]["calls"] if c["s"] == qual]
    same = [c for c in sites if c["p"][-1] == name]
    if same:
        others = {graph.nodes[x].name for x in static_by_src.get(src, set()) if x in graph.nodes}
        if name in others:
            return "resolved to another class's method of that name (override / duck typing)"
        return "call site names it, receiver type unknown"
    if any(c["p"][-1] in ("getattr", "methodcaller", "attrgetter") for c in sites):
        return "reflection (getattr / operator.methodcaller)"
    return "no call site names the callee (callback, wrapper, decorator, call through a variable)"


def collect(names: list[str] | None = None) -> None:
    GROUND.mkdir(parents=True, exist_ok=True)
    for entry in corpora():
        if names and entry["name"] not in names:
            continue
        project = source_dir(entry["name"])
        with tempfile.TemporaryDirectory() as tmp:
            trace, outcomes = Path(tmp) / "trace.json", Path(tmp) / "outcomes.json"
            secs = run_pytest(project, entry, trace_out=trace, outcomes_out=outcomes)
            data = json.loads(trace.read_text(encoding="utf-8"))
            outs = json.loads(outcomes.read_text(encoding="utf-8"))
        payload = {"corpus": entry["name"], "tag": entry["tag"], "sha256": entry["sha256"], "traced_seconds": round(secs, 1),
                   "edges": data["edges"], "outcomes": outs}  # fmt: skip
        with gzip.open(GROUND / f"{entry['name']}.runtime.json.gz", "wt", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"), sort_keys=True)
        print(f"{entry['name']}: {len(data['edges'])} runtime edges, {len(outs)} test outcomes, {secs:.0f}s traced")


def load_ground(name: str) -> dict[str, Any]:
    with gzip.open(GROUND / f"{name}.runtime.json.gz", "rt", encoding="utf-8") as fh:
        data: dict[str, Any] = json.load(fh)
    return data


def score_one(entry: dict[str, Any]) -> dict[str, Any]:
    project = source_dir(entry["name"])
    graph, linker, _facts = static_index(project)
    gt = load_ground(entry["name"])
    runtime, ran, map_stats = map_runtime(graph, linker, gt["edges"])
    static = [e for e in graph.edges if e.kind in STATIC_KINDS and e.src != e.dst]
    static_pairs: dict[tuple[str, str], Any] = {}
    for e in static:
        k = (e.src, e.dst)
        if k not in static_pairs or (static_pairs[k].conf == "heuristic" and e.conf == "resolved"):
            static_pairs[k] = e
    static_by_src: dict[str, set[str]] = defaultdict(set)
    for a, b in static_pairs:
        static_by_src[a].add(b)

    def pr(pairs: dict[tuple[str, str], Any] | set[tuple[str, str]], truth: set[tuple[str, str]]) -> dict[str, Any]:
        keys = set(pairs)
        exec_keys = {k for k in keys if k[0] in ran}
        return {
            "recall": ratio(len(keys & truth), len(truth)),
            "precision_executed_callers": ratio(len(exec_keys & truth), len(exec_keys)),
            "precision_all": ratio(len(keys & truth), len(keys)),
            "static_edges": len(keys),
        }

    out: dict[str, Any] = {
        "corpus": entry["name"],
        "tag": entry["tag"],
        "runtime_edges": len(runtime),
        "functions_that_ran": len(ran),
        "runtime_mapping": dict(map_stats),
        "codebrief": pr(static_pairs, runtime),
        "naive_name_match": pr(naive_edges(graph, linker), runtime),
    }
    refs = {(e.src, e.dst) for e in graph.edges if e.kind == REFS and e.src != e.dst}
    out["refs_passed_as_value"] = {
        "note": "a function passed as a value (map(f, xs), key=f) is not counted as a call edge; shown here for comparison",
        "edges": len(refs),
        "observed_as_call_from_the_passer": ratio(len(refs & runtime), len(refs)),
        "recall_if_counted_as_calls": ratio(len((set(static_pairs) | refs) & runtime), len(runtime)),
    }
    by_conf: dict[str, Any] = {}
    for conf in ("resolved", "heuristic"):
        sub = {k: v for k, v in static_pairs.items() if v.conf == conf}
        keys = set(sub)
        ex = {k for k in keys if k[0] in ran}
        by_conf[conf] = {
            "precision_executed_callers": ratio(len(ex & runtime), len(ex)),
            "share_of_recall": ratio(len(keys & runtime), len(runtime)),
            "static_edges": len(keys),
        }
    out["by_confidence"] = by_conf
    by_reason: dict[str, Any] = {}
    reasons = sorted({v.reason for v in static_pairs.values()})
    for r in reasons:
        keys = {k for k, v in static_pairs.items() if v.reason == r}
        ex = {k for k in keys if k[0] in ran}
        by_reason[r] = {"static_edges": len(keys), "precision_executed_callers": ratio(len(ex & runtime), len(ex)),
                        "observed": len(keys & runtime)}  # fmt: skip
    out["by_reason"] = by_reason
    misses: dict[str, list[str]] = defaultdict(list)
    for a, b in sorted(runtime - set(static_pairs)):
        misses[classify_miss(graph, linker, static_by_src, a, b)].append(f"{a} -> {b}")
    out["missed_runtime_edges"] = {
        cls: {"count": len(v), "share": round(len(v) / max(1, len(runtime)), 4), "examples": v[:4]}
        for cls, v in sorted(misses.items(), key=lambda kv: -len(kv[1]))
    }
    wrong: list[str] = []
    for (a, b), e in sorted(static_pairs.items()):
        if a in ran and (a, b) not in runtime and b in ran and e.conf == "resolved" and len(wrong) < 6:
            wrong.append(f"{a} -> {b} ({e.reason}, line {e.line})")
    out["examples_resolved_not_observed"] = wrong
    return out


def score(names: list[str] | None = None) -> dict[str, Any]:
    per = [score_one(e) for e in corpora() if not names or e["name"] in names]

    def pooled(key: str, metric: str) -> dict[str, Any]:
        k = sum(p[key][metric]["k"] for p in per)
        n = sum(p[key][metric]["n"] for p in per)
        return ratio(k, n)

    return {
        "eval": "E1 static call graph vs runtime call edges",
        "ground_truth": "call edges observed with sys.monitoring while each project's own pytest suite ran (evals/ground_truth/*.runtime.json.gz)",
        "corpora": per,
        "pooled": {
            "codebrief": {m: pooled("codebrief", m) for m in ("recall", "precision_executed_callers", "precision_all")},
            "naive_name_match": {m: pooled("naive_name_match", m) for m in ("recall", "precision_executed_callers", "precision_all")},
        },
        "notes": [
            "precision_executed_callers is a lower bound: a correct static edge on a branch no test takes counts as a false positive.",
            "Recursion (self edges) and calls into lambdas/genexprs are not scored; see runtime_mapping for counts.",
            "Only edges between functions of the project itself are scored; calls into the standard library or dependencies are out of scope.",
        ],
    }
