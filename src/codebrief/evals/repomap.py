# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""An Aider-style ranked repository map, re-implemented here as a baseline (it is NOT Aider's code).

As in Aider's repo map: "tags" are definitions and references by identifier name (no resolution); files
form a graph where a file that references an identifier points to the files defining it; identifiers the
question mentions weigh 10x; PageRank ranks files; the map lists each top file's definition lines (the raw
source line of each def/class) until the token budget is spent.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from codebrief import tokens

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def build(project: Path, facts: dict[str, dict[str, Any]], question: str, budget: int) -> str:
    defines: dict[str, set[str]] = defaultdict(set)
    refs: dict[str, Counter[str]] = defaultdict(Counter)
    lines_of: dict[str, list[str]] = {}
    for path, f in facts.items():
        for s in f["symbols"]:
            defines[s["q"].rsplit(".", 1)[-1]].add(path)
        for c in f["calls"]:
            refs[path][c["p"][-1]] += 1
        for a in f.get("attrs", []):
            refs[path][a["p"][-1]] += 1
    mentioned = set(_IDENT.findall(question))
    edges: dict[str, Counter[str]] = defaultdict(Counter)
    for path, cnt in refs.items():
        for ident, n in cnt.items():
            for d in defines.get(ident, ()):
                if d != path:
                    w = (10.0 if ident in mentioned else 1.0) * math.sqrt(n)
                    if ident.startswith("_"):
                        w *= 0.1
                    edges[path][d] += w  # type: ignore[assignment]
    files = sorted(facts)
    pers = {p: (10.0 if any(p in defines.get(m, ()) for m in mentioned) else 1.0) for p in files}
    tot = sum(pers.values()) or 1.0
    pers = {p: v / tot for p, v in pers.items()}
    rank = dict(pers)
    for _ in range(30):
        nxt: dict[str, float] = defaultdict(float)
        for p, r in rank.items():
            out = edges.get(p)
            if not out:
                for q, v in pers.items():
                    nxt[q] += 0.85 * r * v
                continue
            s = sum(out.values())
            for q, w in out.items():
                nxt[q] += 0.85 * r * w / s
        for q, v in pers.items():
            nxt[q] += 0.15 * v
        rank = dict(nxt)
    parts: list[str] = []
    used = 0
    for path in sorted(files, key=lambda p: (-rank.get(p, 0.0), p)):
        if path not in lines_of:
            try:
                lines_of[path] = (project / path).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
        src = lines_of[path]
        syms = sorted(facts[path]["symbols"], key=lambda s: (0 if s["q"].rsplit(".", 1)[-1] in mentioned else 1, s["l"]))
        block = [f"{path}:"]
        for s in syms:
            if 0 < s["l"] <= len(src):
                block.append("│" + src[s["l"] - 1].rstrip())
        text = "\n".join(block) + "\n"
        c = tokens.count(text)
        if used + c > budget:
            rest = tokens.truncate(text, budget - used)
            if rest:
                parts.append(rest)
            break
        parts.append(text)
        used += c
    return "".join(parts)
