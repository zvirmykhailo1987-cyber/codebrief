# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Questions over the graph: where is X, who calls X, what does X call, what breaks if X changes, how A reaches B.

Confidence along a path is the product of edge weights (``model.REASON_WEIGHT``); an impacted test keeps
the best path that reaches it, so every answer can show *why* it is there.
"""

from __future__ import annotations

import heapq
from collections import defaultdict, deque
from dataclasses import dataclass, field

from codebrief.link import is_test_path
from codebrief.model import CALL_KINDS, CONTAINS, INHERITS, OVERRIDES, Edge, Graph, Node

_FAR = 1 << 30  # "not expanded yet"


@dataclass
class Hit:
    node: Node
    depth: int
    conf: float
    via: list[Edge] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        n = self.node
        return {
            "id": n.id,
            "kind": n.kind,
            "where": f"{n.path}:{n.line}",
            "sig": n.sig,
            "depth": self.depth,
            "confidence": round(self.conf, 3),
            "via": [f"{e.src} -[{e.kind}:{e.conf}:{e.reason}]-> {e.dst}" for e in self.via],
        }


class Engine:
    def __init__(self, graph: Graph) -> None:
        self.g = graph
        self.out: dict[str, list[Edge]] = defaultdict(list)
        self.inc: dict[str, list[Edge]] = defaultdict(list)
        self.overridden_by: dict[str, list[str]] = defaultdict(list)  # base method -> overriding methods
        self.overrides: dict[str, list[str]] = defaultdict(list)  # method -> base methods it overrides
        self.by_name: dict[str, list[str]] = defaultdict(list)
        self.bases: dict[str, list[str]] = defaultdict(list)  # class -> in-repo base classes
        self.subs: dict[str, list[str]] = defaultdict(list)  # class -> direct subclasses
        for e in graph.edges:
            if e.kind == INHERITS:
                self.bases[e.src].append(e.dst)
                self.subs[e.dst].append(e.src)
            if e.kind in CALL_KINDS:
                self.out[e.src].append(e)
                self.inc[e.dst].append(e)
            elif e.kind == OVERRIDES:
                self.overrides[e.src].append(e.dst)
                self.overridden_by[e.dst].append(e.src)
        for n in graph.nodes.values():
            self.by_name[n.name].append(n.id)

    # ── finding symbols ─────────────────────────────────────────────────────────────────────
    def find(self, name: str, *, limit: int = 20) -> list[Node]:
        """Exact id, then ``module.qual`` / ``qual`` / ``name``, then a suffix match on the qualified name."""
        name = name.strip()
        if not name:
            return []
        if name in self.g.nodes:
            return [self.g.nodes[name]]
        dotted = name.replace(":", ".")
        exact = [n for n in self.g.nodes.values() if n.qual and (f"{n.module}.{n.qual}" == dotted or n.qual == dotted)]
        if not exact:
            exact = [n for n in self.g.nodes.values() if n.kind == "module" and n.module == dotted]
        if not exact:
            exact = [self.g.nodes[i] for i in self.by_name.get(name, [])]
        if not exact and "." in dotted:
            exact = [n for n in self.g.nodes.values() if f"{n.module}.{n.qual}".endswith("." + dotted)]
        rank = {"class": 0, "function": 1, "method": 2, "module": 3}
        exact.sort(key=lambda n: (n.is_test, rank.get(n.kind, 4), len(n.id), n.id))
        return exact[:limit]

    def resolve(self, name: str) -> Node:
        found = self.find(name, limit=2)
        if not found:
            raise KeyError(f"no symbol named {name!r}")
        return found[0]

    # ── neighbourhoods ──────────────────────────────────────────────────────────────────────
    def _walk(self, start: str, depth: int, forward: bool, *, overrides: bool) -> list[Hit]:
        # Best-first on confidence. States pop in falling confidence, so a node popped again is worth
        # expanding only if it is now fewer steps away: a weaker but shorter path can still reach nodes
        # that the stronger, longer one cannot within ``depth``.
        best: dict[str, Hit] = {}
        expanded_at: dict[str, int] = {}  # smallest depth at which each node was expanded
        tick = 0
        heap: list[tuple[float, int, int, str, list[Edge]]] = [(-1.0, 0, tick, start, [])]
        while heap:
            negc, d, _, cur, via = heapq.heappop(heap)
            conf = -negc
            if expanded_at.get(cur, _FAR) <= d:
                continue
            expanded_at[cur] = d
            if cur != start and cur not in best:
                best[cur] = Hit(self.g.nodes[cur], d, conf, via)
            if d >= depth:
                continue
            edges = self.out[cur] if forward else self.inc[cur]
            nxt = [(e.dst if forward else e.src, e) for e in edges]
            if overrides and not forward:  # a change to an override reaches callers of the base method
                for base in self.overrides.get(cur, []):
                    nxt.extend((e.src, e) for e in self.inc[base])
            for nid, e in nxt:
                if nid == start or nid not in self.g.nodes or self.g.nodes[nid].kind == "module":
                    continue
                c = conf * e.weight
                if expanded_at.get(nid, _FAR) > d + 1:
                    tick += 1
                    heapq.heappush(heap, (-c, d + 1, tick, nid, [*via, e]))
        return sorted(best.values(), key=lambda h: (h.depth, -h.conf, h.node.id))

    def callers(self, name: str, depth: int = 1) -> list[Hit]:
        return self._walk(self.resolve(name).id, max(1, depth), forward=False, overrides=True)

    def callees(self, name: str, depth: int = 1) -> list[Hit]:
        return self._walk(self.resolve(name).id, max(1, depth), forward=True, overrides=False)

    def impact(self, name: str, *, min_conf: float = 0.0, max_depth: int = 50) -> dict[str, object]:
        """Everything that can reach ``name`` through calls (reverse closure), and the tests among it."""
        target = self.resolve(name)
        starts = [target.id]
        if target.kind == "class":  # a class changes through its methods
            starts += [e.dst for e in self.g.edges if e.kind == CONTAINS and e.src == target.id]
        merged: dict[str, Hit] = {}
        for s in starts:
            for h in self._walk(s, max_depth, forward=False, overrides=True):
                if h.conf >= min_conf and (h.node.id not in merged or h.conf > merged[h.node.id].conf):
                    merged[h.node.id] = h
        tests = sorted((h for h in merged.values() if h.node.is_test), key=lambda h: (-h.conf, h.node.id))
        if target.is_test:
            tests.insert(0, Hit(target, 0, 1.0))
        return {
            "target": target,
            "tests": tests,
            "impacted": sorted(merged.values(), key=lambda h: (-h.conf, h.node.id)),
        }

    def path(self, a: str, b: str, *, max_len: int = 12) -> list[Edge] | None:
        """Shortest call path from ``a`` to ``b`` (calls forward); None when there is none."""
        src, dst = self.resolve(a).id, self.resolve(b).id
        if src == dst:
            return []
        prev: dict[str, Edge] = {}
        q = deque([(src, 0)])
        seen = {src}
        while q:
            cur, d = q.popleft()
            if d >= max_len:
                continue
            for e in sorted(self.out[cur], key=lambda e: (-e.weight, e.dst)):
                if e.dst in seen:
                    continue
                seen.add(e.dst)
                prev[e.dst] = e
                if e.dst == dst:
                    out = []
                    node = dst
                    while node != src:
                        out.append(prev[node])
                        node = prev[node].src
                    return out[::-1]
                q.append((e.dst, d + 1))
        return None

    def subclasses(self, cid: str) -> list[str]:
        return sorted(self.subs.get(cid, []))

    # ── pytest ids ──────────────────────────────────────────────────────────────────────────
    def _is_testcase(self, cid: str, seen: set[str]) -> bool:
        """A unittest-style class: some base, in the repository or not, is named ``...TestCase``."""
        n = self.g.nodes.get(cid)
        if n is None or cid in seen:
            return False
        seen.add(cid)
        inner = n.sig.split("(", 1)[1].rsplit(")", 1)[0] if "(" in n.sig else ""
        if any(b.strip().split("[")[0].split(".")[-1].endswith("TestCase") for b in inner.split(",")):
            return True
        return any(self._is_testcase(b, seen) for b in self.bases.get(cid, []))

    def collectable(self, cls: Node) -> bool:
        """Would pytest collect this class with default settings? ``Test*`` names, or unittest TestCase subclasses."""
        return cls.name.startswith("Test") or self._is_testcase(cls.id, set())

    def pytest_ids(self, n: Node) -> list[str]:
        """The pytest node ids that run test ``n``.

        A test method defined on a base class or a mixin runs once per collected subclass that does not
        override it (``tests/t.py::DictTest::test_x``, ``tests/t.py::LRUTest::test_x``), and not at all under
        a mixin pytest does not collect. Functions and classes without such subclasses map to one id.
        """
        plain = f"{n.path}::{n.qual.replace('.', '::')}"
        if n.lang != "python" or n.kind != "method" or "<locals>" in n.qual:
            return [plain]
        cls_id, meth = n.id.rsplit(".", 1)
        if cls_id not in self.g.nodes:
            return [plain]
        out: list[str] = []
        stack, seen = [cls_id], set()
        while stack:
            cid = stack.pop()
            if cid in seen:
                continue
            seen.add(cid)
            if cid != cls_id and f"{cid}.{meth}" in self.g.nodes:
                continue  # overridden here: that method is a test of its own, and so are its subclasses' copies
            c = self.g.nodes[cid]
            if is_test_path(c.path) and self.collectable(c):
                out.append(f"{c.path}::{c.qual.replace('.', '::')}::{meth}")
            stack.extend(self.subs.get(cid, []))
        return sorted(out) or [plain]

    def test_ids(self, tests: list[Hit]) -> list[tuple[str, float]]:
        """``impact``'s tests as pytest ids (inherited tests expanded), best confidence first."""
        best: dict[str, float] = {}
        for h in tests:
            for tid in self.pytest_ids(h.node):
                best[tid] = max(best.get(tid, 0.0), h.conf)
        return sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))

    def tests(self) -> list[Node]:
        return sorted((n for n in self.g.nodes.values() if n.is_test), key=lambda n: n.id)
