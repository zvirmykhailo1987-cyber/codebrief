# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The graph: symbols and labelled edges. Plain dataclasses, stored by :mod:`codebrief.store`."""

from __future__ import annotations

from dataclasses import dataclass, field

# Edge kinds. "calls" and "refs" are the call graph; the rest is structure.
CALLS, REFS, IMPORTS, INHERITS, CONTAINS, OVERRIDES, FIXTURE, INSTANTIATES = (
    "calls",
    "refs",
    "imports",
    "inherits",
    "contains",
    "overrides",
    "fixture",
    "instantiates",
)
CALL_KINDS = frozenset({CALLS, REFS, FIXTURE})
RESOLVED, HEURISTIC = "resolved", "heuristic"

# Weight of an edge when confidence is multiplied along a path (impact, ranking). Fixed by design in
# docs/adr/0003-edge-confidence.md, not tuned on the evaluation corpora.
REASON_WEIGHT = {
    "local-def": 1.0,
    "import": 1.0,
    "module-attr": 1.0,
    "self-method": 1.0,
    "cls-method": 1.0,
    "class-attr": 1.0,
    "super": 1.0,
    "constructor": 1.0,
    "attr-type": 0.9,
    "local-type": 0.9,
    "return-type": 0.85,
    "pytest-fixture": 0.9,
    "decorator": 1.0,
    "property": 1.0,
    "protocol": 0.9,
    "passed-as-value": 0.5,
    "unique-name": 0.5,
    "ambiguous-name": 0.25,
    "global-name": 0.4,
    "override": 0.7,
    "ts-import": 1.0,
    "ts-local": 1.0,
    "ts-this-method": 0.9,
    "ts-unique-name": 0.5,
    "ts-ambiguous-name": 0.25,
}


@dataclass
class Node:
    id: str
    kind: str  # module | class | function | method
    name: str
    qual: str
    module: str
    path: str
    line: int
    end: int
    first: int
    sig: str = ""
    doc: str = ""
    lang: str = "python"
    is_test: bool = False


@dataclass(frozen=True)
class Edge:
    src: str
    dst: str
    kind: str
    conf: str
    reason: str
    line: int = 0

    @property
    def weight(self) -> float:
        return REASON_WEIGHT.get(self.reason, 1.0 if self.conf == RESOLVED else 0.3)


@dataclass
class Graph:
    nodes: dict[str, Node] = field(default_factory=dict)
    edges: list[Edge] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)  # path -> parse error

    def add(self, n: Node) -> None:
        self.nodes[n.id] = n

    def call_edges(self) -> list[Edge]:
        return [e for e in self.edges if e.kind in CALL_KINDS]
