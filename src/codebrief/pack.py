# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""A context pack: the code most relevant to a question, under a hard token budget, every line cited.

1. Seeds: symbols named in the question (exact name, then dotted suffix), else identifiers that match.
2. Personalised PageRank from the seeds over the call/structure graph (edges in both directions,
   weighted by confidence), so callers, callees and siblings of the seeds rank high.
3. Fill the budget: one line per symbol (``path:line  signature``) in rank order, up to 35% of the budget,
   then whole bodies in rank order while they fit. Never more than the budget.
4. Every body is passed through :func:`codebrief.redact.redact`.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from codebrief import tokens
from codebrief.model import CALL_KINDS, CONTAINS, INHERITS, OVERRIDES, Graph, Node
from codebrief.redact import redact
from codebrief.walk import UnsafePath, safe_join

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_STOP = frozenset(
    [
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "be",
        "to",
        "of",
        "in",
        "on",
        "for",
        "and",
        "or",
        "not",
        "what",
        "where",
        "which",
        "who",
        "how",
        "does",
        "do",
        "did",
        "if",
        "it",
        "this",
        "that",
        "with",
        "from",
        "by",
        "as",
        "at",
        "calls",
        "call",
        "called",
        "handled",
        "handle",
        "defined",
        "define",
        "break",
        "breaks",
        "change",
        "changes",
        "changed",
        "function",
        "method",
        "class",
        "file",
        "code",
    ]
)
SIGNATURE_SHARE = 0.35


@dataclass
class Pack:
    text: str
    tokens: int
    budget: int
    seeds: list[str]
    symbols: list[str] = field(default_factory=list)  # ids whose signature is in the pack
    bodies: list[str] = field(default_factory=list)  # ids whose body is in the pack
    redactions: int = 0


def seeds_for(graph: Graph, question: str) -> list[str]:
    by_name: dict[str, list[Node]] = defaultdict(list)
    for n in graph.nodes.values():
        by_name[n.name].append(n)
    out: list[str] = []
    for word in _IDENT.findall(question):
        if word.lower() in _STOP:
            continue
        last = word.split(".")[-1]
        cands = by_name.get(last, [])
        if "." in word:
            narrowed = [n for n in cands if f"{n.module}.{n.qual}".endswith(word) or n.qual.endswith(word)]
            cands = narrowed or cands
        for n in sorted(cands, key=lambda n: (n.is_test, n.kind == "module", n.id))[:5]:
            if n.id not in out:
                out.append(n.id)
    return out


def _adjacency(graph: Graph) -> tuple[list[str], dict[str, int], list[list[tuple[int, float]]], list[float]]:
    """Undirected weighted adjacency and per-node weight totals, built once per graph and kept on it.

    Every pack used to rebuild this from all edges (most of a pack's CPU time on a 6k-edge repository);
    the graph a server holds does not change, and a mutated graph (different counts) rebuilds it.
    """
    key = (len(graph.nodes), len(graph.edges))
    cached = graph.__dict__.get("_pr_adjacency")
    if cached is not None and cached[0] == key:
        return cached[1], cached[2], cached[3], cached[4]
    adj: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for e in graph.edges:
        if e.src not in graph.nodes or e.dst not in graph.nodes:
            continue
        if e.kind in CALL_KINDS:
            w = e.weight
        elif e.kind in (CONTAINS, INHERITS, OVERRIDES):
            w = 0.3
        else:
            continue
        adj[e.src].append((e.dst, w))
        adj[e.dst].append((e.src, w))
    total = {n: sum(w for _, w in adj[n]) for n in graph.nodes}
    ids = list(graph.nodes)
    pos = {n: i for i, n in enumerate(ids)}
    adj_i = [[(pos[m], w) for m, w in adj.get(n, [])] for n in ids]
    tot_i = [total[n] for n in ids]
    graph.__dict__["_pr_adjacency"] = (key, ids, pos, adj_i, tot_i)
    return ids, pos, adj_i, tot_i


def pagerank(graph: Graph, seeds: list[str], *, damping: float = 0.85, iters: int = 40) -> dict[str, float]:
    """Personalised PageRank from ``seeds`` over the undirected weighted graph.

    Integer-indexed lists instead of string-keyed dicts (several times faster), but the same additions in
    the same order as the dict version: a node's sum is accumulated in the order its contributors were
    first reached, so the floats - and every ranking built on them - are bit-for-bit the same.
    """
    if not graph.nodes:
        return {}
    ids, pos, adj, tot = _adjacency(graph)
    valid = [pos[s] for s in seeds if s in pos]
    # a dict, like the original: a repeated seed keeps its first position and the 1/len(seeds) share
    restart = list(({i: 1.0 / len(valid) for i in valid} if valid else {i: 1.0 / len(ids) for i in range(len(ids))}).items())
    rank = [0.0] * len(ids)
    order = [i for i, _ in restart]
    for i, p in restart:
        rank[i] = p
    for _ in range(iters):
        nxt = [0.0] * len(ids)
        seen = bytearray(len(ids))
        order2: list[int] = []
        dangling = 0.0
        for n in order:
            r = rank[n]
            t = tot[n]
            if t <= 0:
                dangling += r
                continue
            dr = damping * r  # same operations in the same order as damping * r * w / t
            for m, w in adj[n]:
                if not seen[m]:
                    seen[m] = 1
                    order2.append(m)
                nxt[m] += dr * w / t
        jump = 1 - damping + damping * dangling
        for s, p in restart:
            if not seen[s]:
                seen[s] = 1
                order2.append(s)
            nxt[s] += jump * p
        rank, order = nxt, order2
    return {ids[i]: rank[i] for i in order}


def _body(root: Path, n: Node, cache: dict[str, list[str] | None]) -> str | None:
    if n.path not in cache:
        try:
            cache[n.path] = safe_join(root, n.path).read_text(encoding="utf-8", errors="replace").splitlines()
        except (OSError, UnsafePath):
            cache[n.path] = None
    lines = cache[n.path]
    if lines is None:
        return None
    start, end = max(1, n.first), min(len(lines), max(n.end, n.first))
    return "\n".join(lines[start - 1 : end])


def build(graph: Graph, root: Path, question: str, budget: int, *, seeds: list[str] | None = None) -> Pack:
    budget = max(0, int(budget))
    seed_ids = seeds if seeds is not None else seeds_for(graph, question)
    rank = pagerank(graph, seed_ids)
    order = sorted(
        (graph.nodes[n] for n in rank if n in graph.nodes and graph.nodes[n].kind != "module"),
        key=lambda n: (-rank[n.id], n.id),
    )
    head = f"# codebrief context pack - question: {question.strip()[:200]}\n# budget {budget} tokens; every entry is path:line\n"
    head = redact(head)[0]
    if tokens.count(head) > budget:
        return Pack("", 0, budget, seed_ids)
    parts = [head]
    used = tokens.count(head)
    sig_budget = int(budget * SIGNATURE_SHARE)
    pack = Pack("", 0, budget, seed_ids)
    sig_header = "\n## signatures (ranked)\n"
    if used + tokens.count(sig_header) <= budget:
        parts.append(sig_header)
        used += tokens.count(sig_header)
        for n in order:
            line = f"{n.path}:{n.line}  {n.sig or n.qual}\n"
            line = redact(line)[0]
            c = tokens.count(line)
            if used + c > min(budget, tokens.count(head) + sig_budget):
                break
            parts.append(line)
            used += c
            pack.symbols.append(n.id)
    body_header = "\n## bodies (ranked)\n"
    files: dict[str, list[str] | None] = {}
    if used + tokens.count(body_header) < budget:
        parts.append(body_header)
        used += tokens.count(body_header)
        for n in order[:400]:
            if n.kind == "class" and n.end - n.first > 60:
                continue  # a long class is cited by its methods instead
            text = _body(root, n, files)
            if text is None:
                continue
            text, k = redact(text)
            block = f"# {n.path}:{n.first}-{n.end}\n{text}\n"
            c = tokens.count(block)
            if used + c > budget:
                continue
            parts.append(block)
            used += c
            pack.bodies.append(n.id)
            pack.redactions += k
            if budget - used < 20:
                break
    pack.text = "".join(parts)
    pack.tokens = tokens.count(pack.text)
    return pack
