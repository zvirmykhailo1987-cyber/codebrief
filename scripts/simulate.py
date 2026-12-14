# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Simulate a month of a five-person team using codebrief on one shared store.

Twenty working days. Every day each developer checks out their branch (a branch switch), makes a few
edits (change a body, add a function that calls existing code, add a module, delete something they
added), re-indexes, asks impact/callers/pack questions and runs ``review`` on their branch against
main. At the end of each day one developer merges into main.

The point is not speed alone. After a sample of incremental re-indexes the graph is compared with
a full index of the same tree in an empty store: any difference is a correctness bug in the cache
or the linker. Edits are synthetic (seeded), so this measures mechanics, not usefulness.

    python scripts/simulate.py [--days 20] [--seed 7] [--write]

Uses the pinned toolz corpus if it was fetched (scripts/fetch_corpus.py), else the demo repository.
Writes evals/results/simulation.json with --write.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import json
import platform
import random
import shutil
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from codebrief import demo, review
from codebrief.indexer import index_repo
from codebrief.pack import build as build_pack
from codebrief.query import Engine
from codebrief.store import SQLiteStore

DEVS = ["ana", "bo", "chen", "dara", "eli"]


def pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return round(s[min(len(s) - 1, int(q * len(s)))], 2)


def summary(xs: list[float]) -> dict[str, float]:
    return {"n": len(xs), "p50": pct(xs, 0.5), "p95": pct(xs, 0.95), "max": round(max(xs), 2) if xs else 0.0}


def functions(text: str) -> list[ast.FunctionDef]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    return [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.body and n.end_lineno]


class Team:
    def __init__(self, repo: Path, rnd: random.Random) -> None:
        self.rnd = rnd
        self.main: dict[str, str] = {p.relative_to(repo).as_posix(): p.read_text(encoding="utf-8") for p in repo.rglob("*.py")}
        self.branches: dict[str, dict[str, str | None]] = {d: {} for d in DEVS}  # path -> text (None = deleted)
        self.added: dict[str, list[tuple[str, str]]] = {d: [] for d in DEVS}
        self.counter = 0

    def tree(self, dev: str) -> dict[str, str]:
        t = dict(self.main)
        for p, text in self.branches[dev].items():
            if text is None:
                t.pop(p, None)
            else:
                t[p] = text
        return t

    def edit(self, dev: str) -> str:
        t = self.tree(dev)
        src = [p for p in t if "test" not in p]
        kind = self.rnd.choices(["body", "add-fn", "add-module", "delete"], [6, 3, 1, 1 if self.added[dev] else 0])[0]
        self.counter += 1
        if kind == "body":
            for _ in range(10):
                p = self.rnd.choice(src)
                fns = functions(t[p])
                if fns:
                    fn = self.rnd.choice(fns)
                    lines = t[p].splitlines(keepends=True)
                    first = fn.body[0]
                    at = first.end_lineno or first.lineno  # after the first statement (keeps a docstring first)
                    indent = " " * first.col_offset
                    lines.insert(at, f"{indent}_sim_{self.counter} = {self.counter}  # edit by {dev}\n")
                    self.branches[dev][p] = "".join(lines)
                    return kind
            kind = "add-fn"
        if kind == "add-fn":
            p = self.rnd.choice(src)
            fns = functions(t[p])
            callee = self.rnd.choice(fns).name if fns else "len"
            name = f"sim_{dev}_{self.counter}"
            self.branches[dev][p] = t[p].rstrip("\n") + f"\n\n\ndef {name}(x=None):\n    return {callee}(x) if x else None\n"
            self.added[dev].append((p, name))
            return kind
        if kind == "add-module":
            p = self.rnd.choice(src)
            mod = p[:-3].replace("/", ".").removesuffix(".__init__")
            fns = functions(t[p])
            new = str(Path(p).parent.as_posix() + f"/sim_{dev}_{self.counter}.py").lstrip("./")
            body = (
                f"from {mod} import {fns[0].name}\n\n\ndef helper_{self.counter}(x):\n    return {fns[0].name}(x)\n"
                if fns and "." in mod
                else f"def helper_{self.counter}(x):\n    return x\n"
            )
            self.branches[dev][new] = body
            return kind
        p, name = self.added[dev].pop()
        text = t.get(p)
        if text and f"\n\n\ndef {name}(" in text:
            start = text.index(f"\n\n\ndef {name}(")
            nxt = text.find("\n\n\ndef ", start + 1)
            self.branches[dev][p] = text[:start] + ("\n" if nxt == -1 else text[nxt:])
        return "delete"

    def diff(self, dev: str) -> str:
        out = []
        for p, text in sorted(self.branches[dev].items()):
            old = self.main.get(p)
            a = (old or "").splitlines(keepends=True)
            b = (text or "").splitlines(keepends=True)
            out.extend(difflib.unified_diff(a, b, "/dev/null" if old is None else f"a/{p}", "/dev/null" if text is None else f"b/{p}", n=0))
        return "".join(x if x.endswith("\n") else x + "\n" for x in out)

    def merge(self, dev: str) -> None:
        self.main = self.tree(dev)
        self.branches[dev] = {}
        self.added[dev] = []
        for other in DEVS:  # others rebase: their own changes win, unchanged paths follow main
            self.branches[other] = {p: t for p, t in self.branches[other].items() if self.main.get(p) != t}


def write_tree(work: Path, tree: dict[str, str]) -> None:
    present = {p.relative_to(work).as_posix() for p in work.rglob("*.py")}
    for p in present - set(tree):
        (work / p).unlink()
    for p, text in tree.items():
        f = work / p
        if not f.exists() or f.read_text(encoding="utf-8") != text:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8", newline="")


def graph_key(store: SQLiteStore, repo: str) -> tuple[set[tuple[str, int]], set[tuple[str, str, str, str]]]:
    g = store.graph(repo)
    return {(n.id, n.line) for n in g.nodes.values()}, {(e.src, e.dst, e.kind, e.reason) for e in g.edges}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--check-every", type=int, default=4, help="compare with a full index every N re-indexes")
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    rnd = random.Random(a.seed)  # nosec B311 - seeded synthetic workload
    corpus = ROOT / "evals" / ".cache" / "src" / "toolz"
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "base"
        if (corpus / "toolz").is_dir():
            shutil.copytree(corpus / "toolz", base / "toolz")
            source = "toolz (pinned corpus), package directory only"
        else:
            demo.synth(base, a.seed)
            source = "demo repository (codebrief.demo.synth)"
        team = Team(base, rnd)
        work = Path(tmp) / "work"
        shutil.copytree(base, work)
        store = SQLiteStore(Path(tmp) / "team.db")
        t0 = time.perf_counter()
        first = index_repo(work, store, "team")
        ms: dict[str, list[float]] = {"switch": [], "edit-reindex": [], "impact": [], "callers": [], "pack": [], "review": []}
        parsed = Counter[str]()
        reused = Counter[str]()
        edits = Counter[str]()
        risks = Counter[str]()
        checks = mismatches = errors = reindexes = 0
        mismatch_examples: list[str] = []

        def reindex(kind: str) -> None:
            nonlocal reindexes, checks, mismatches
            rep = index_repo(work, store, "team")
            ms[kind].append(rep.ms.get("total", 0.0))
            parsed[kind] += rep.parsed
            reused[kind] += rep.reused
            reindexes += 1
            if reindexes % a.check_every == 0:
                fresh = SQLiteStore(Path(tmp) / f"fresh{reindexes}.db")
                index_repo(work, fresh, "team")
                checks += 1
                inc, full = graph_key(store, "team"), graph_key(fresh, "team")
                if inc != full:
                    mismatches += 1
                    if len(mismatch_examples) < 5:
                        mismatch_examples.append(
                            f"day reindex {reindexes}: nodes +{len(inc[0] - full[0])}/-{len(full[0] - inc[0])}, edges +{len(inc[1] - full[1])}/-{len(full[1] - inc[1])}"
                        )
                fresh.close()

        for day in range(1, a.days + 1):
            for dev in DEVS:
                write_tree(work, team.tree(dev))
                reindex("switch")
                for _ in range(rnd.randint(1, 4)):
                    edits[team.edit(dev)] += 1
                    write_tree(work, team.tree(dev))
                    reindex("edit-reindex")
                eng = Engine(store.graph("team"))
                fns = [n for n in eng.g.nodes.values() if n.kind == "function" and not n.is_test]
                for _ in range(3):
                    target = rnd.choice(fns)
                    for what in ("impact", "callers"):
                        q0 = time.perf_counter()
                        try:
                            eng.impact(target.id) if what == "impact" else eng.callers(target.id, 2)
                        except Exception:
                            errors += 1
                        ms[what].append((time.perf_counter() - q0) * 1000)
                q0 = time.perf_counter()
                build_pack(eng.g, work, f"how does {target.name} work", 3000)
                ms["pack"].append((time.perf_counter() - q0) * 1000)
                d = team.diff(dev)
                if d:
                    q0 = time.perf_counter()
                    try:
                        res = review.review_diff(eng.g, d, f"{dev}-day{day}")
                        risks[res.risk] += 1
                    except Exception:
                        errors += 1
                    ms["review"].append((time.perf_counter() - q0) * 1000)
            team.merge(DEVS[(day - 1) % len(DEVS)])
        wall = time.perf_counter() - t0
        blobs = store.blob_count()
        store.close()
        db_kb = round((Path(tmp) / "team.db").stat().st_size / 1024)
    result: dict[str, Any] = {
        "simulation": "a month of a five-person team on one shared store (scripts/simulate.py)",
        "source": source,
        "seed": a.seed,
        "days": a.days,
        "machine": {"python": platform.python_version(), "os": platform.system()},
        "initial_index": {"files": first.files, "symbols": first.nodes, "edges": first.edges, "ms": round(first.ms["total"], 1)},
        "edits": dict(edits),
        "reindex_ms": {k: summary(ms[k]) for k in ("switch", "edit-reindex")},
        "files_parsed_vs_reused": {k: {"parsed": parsed[k], "reused": reused[k]} for k in ("switch", "edit-reindex")},
        "query_ms": {k: summary(ms[k]) for k in ("impact", "callers", "pack", "review")},
        "review_risk": dict(risks),
        "incremental_equals_full_index": {"checks": checks, "mismatches": mismatches, "examples": mismatch_examples},
        "errors": errors,
        "cache": {"blobs": blobs, "db_kb": db_kb},
        "wall_s": round(wall, 1),
        "notes": ["Edits are synthetic and seeded; this measures mechanics (cache reuse, consistency, latency), not usefulness.",
                  "Timings are from one machine with other work running; compare counts, not milliseconds."],
    }  # fmt: skip
    print(json.dumps(result, indent=1))
    if a.write:
        out = ROOT / "evals" / "results" / "simulation.json"
        out.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8", newline="\n")
        print(f"wrote {out}", file=sys.stderr)
    return 1 if mismatches or errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
