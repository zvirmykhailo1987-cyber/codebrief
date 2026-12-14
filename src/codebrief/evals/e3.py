# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""E3: token economy. The same navigation questions, four ways to fill a context, at equal token budgets.

Questions come from the ground truth of E1/E2, never from the static graph:
* "What calls Y?"            answer = Y's callers observed at runtime (E1)
* "What breaks if Z changes?" answer = tests that failed when Z was broken (E2)
* "Where is X defined?"      answer = X's own definition
An answer item counts as found when the context contains its name (as a word) and its file path. A question
is answered when all its items are found (where), or at least half of them (callers, breaks; at most 10
items are asked for). Policies, all cut to the same budget with the same token counter:
(a) grep+read: grep the name, then read the files with hits, definition files first (a scripted agent)
(b) Aider-style ranked repo map (re-implemented, see repomap.py)
(c) codebrief context pack
(d) Graphify's own query_graph text (graphifyy 0.9.126, its code graph needs no model)
"""

from __future__ import annotations

import json
import random
import re
import shutil
import subprocess  # nosec B404 - runs the pinned Graphify in its own venv
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from codebrief import pack, tokens
from codebrief.evals import repomap
from codebrief.evals.common import CACHE, SEED, corpora, ratio, source_dir, static_index
from codebrief.evals.e1 import load_ground, map_runtime
from codebrief.evals.e2 import _index_tests, load_mutants, test_node_for
from codebrief.evals.e5 import GRAPHIFY_PY, graphify_env
from codebrief.model import Graph

BUDGETS = [500, 1000, 2000, 4000, 8000]
PER_KIND = 10
MAX_ITEMS = 10
WORKER = Path(__file__).with_name("graphify_worker.py")


def tasks_for(entry: dict[str, Any], graph: Graph, linker: Any) -> list[dict[str, Any]]:
    rng = random.Random(SEED)  # nosec B311 - seeded sampling for reproducibility
    gt = load_ground(entry["name"])
    runtime, ran, _ = map_runtime(graph, linker, gt["edges"])
    callers: dict[str, set[str]] = defaultdict(set)
    for a, b in runtime:
        if graph.nodes[a].kind in ("function", "method"):
            callers[b].add(a)
    out: list[dict[str, Any]] = []
    cands = sorted(b for b, cs in callers.items() if not graph.nodes[b].is_test and "<locals>" not in graph.nodes[b].qual and len(cs) >= 1)
    for b in rng.sample(cands, min(PER_KIND, len(cands))):
        n = graph.nodes[b]
        items = sorted(callers[b])[:MAX_ITEMS]
        out.append({"kind": "callers", "question": f"What calls {n.name}?", "target": b,
                    "items": [[graph.nodes[i].name, graph.nodes[i].path] for i in items]})  # fmt: skip
    muts = load_mutants(entry["name"])
    idx = _index_tests(graph)
    for m in muts["mutants"]:
        failing = sorted({t for f in m["failing"] if (t := test_node_for(graph, f, idx))})
        if not failing:
            continue
        n = graph.nodes[m["symbol"]]
        out.append({"kind": "breaks", "question": f"What breaks if {n.name} changes?", "target": n.id,
                    "items": [[graph.nodes[i].name, graph.nodes[i].path] for i in failing[:MAX_ITEMS]]})  # fmt: skip
    funcs = sorted(
        i
        for i in ran
        if graph.nodes[i].kind in ("function", "method") and not graph.nodes[i].is_test and "<locals>" not in graph.nodes[i].qual
    )
    for f in rng.sample(funcs, min(PER_KIND, len(funcs))):
        n = graph.nodes[f]
        out.append({"kind": "where", "question": f"Where is {n.name} defined?", "target": f, "items": [[n.name, n.path]]})
    return out


def found(context: str, items: list[list[str]]) -> int:
    return sum(1 for name, path in items if path in context and re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", context))


def answered(kind: str, k: int, n: int) -> bool:
    return k == n if kind == "where" else k * 2 >= n


_NAME = re.compile(r"(?:calls|if|is) ([A-Za-z_][A-Za-z0-9_]*)")


def grep_policy(project: Path, files: list[str], question: str, budget: int, cache: dict[str, str]) -> str:
    m = _NAME.search(question)
    ident = m.group(1) if m else question.split()[-1]
    word = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(ident)}(?![A-Za-z0-9_])")
    hits: list[tuple[str, int, str]] = []
    per_file: dict[str, int] = defaultdict(int)
    defines: set[str] = set()
    for p in files:
        if p not in cache:
            cache[p] = (project / p).read_text(encoding="utf-8", errors="replace")
        for i, line in enumerate(cache[p].splitlines(), 1):
            if word.search(line):
                hits.append((p, i, line.strip()))
                per_file[p] += 1
                if re.match(rf"\s*(?:async\s+)?(?:def|class)\s+{re.escape(ident)}\b", line):
                    defines.add(p)
    text = f"$ grep -rn {ident}\n" + "".join(f"{p}:{i}:{t[:160]}\n" for p, i, t in hits[:30])
    for p in sorted(per_file, key=lambda p: (p not in defines, -per_file[p], p)):
        text += f"\n$ cat {p}\n{cache[p]}\n"
        if tokens.count(text) > budget:
            break
    return tokens.truncate(text, budget)


def ensure_graphify_graph(name: str) -> Path | None:
    if not GRAPHIFY_PY.exists():
        return None
    work = CACHE / "graphify-work" / name
    graph = work / "graphify-out" / "graph.json"
    if not graph.exists():
        if work.exists():
            shutil.rmtree(work)
        shutil.copytree(source_dir(name), work)
        subprocess.run([str(GRAPHIFY_PY), "-m", "graphify", "update", "."], cwd=work, env=graphify_env(), check=False,  # nosec B603
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800)  # fmt: skip
    return graph if graph.exists() else None


def graphify_answers(graph: Path, reqs: list[dict[str, Any]]) -> dict[str, str]:
    with tempfile.TemporaryDirectory() as tmp:
        rq, out = Path(tmp) / "req.json", Path(tmp) / "out.json"
        rq.write_text(json.dumps(reqs), encoding="utf-8", newline="\n")
        subprocess.run([str(GRAPHIFY_PY), str(WORKER), "query", str(graph), str(rq), str(out)], env=graphify_env(), check=True,  # nosec B603
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3600)  # fmt: skip
        data: dict[str, str] = json.loads(out.read_text(encoding="utf-8"))
    return data


def score_one(entry: dict[str, Any]) -> dict[str, Any]:
    project = source_dir(entry["name"])
    graph, linker, facts = static_index(project)
    tasks = tasks_for(entry, graph, linker)
    files = sorted(facts)
    gpath = ensure_graphify_graph(entry["name"])
    gf: dict[str, str] = {}
    if gpath is not None:
        gf = graphify_answers(
            gpath, [{"id": f"{i}|{b}", "question": t["question"], "budget": b} for i, t in enumerate(tasks) for b in BUDGETS]
        )
    policies = ["grep_read", "aider_style_repo_map", "codebrief_pack", "graphify_query"]
    stats: dict[str, dict[int, dict[str, Any]]] = {
        p: {b: {"answered": 0, "items_found": 0, "items": 0, "tokens": 0, "n": 0} for b in BUDGETS} for p in policies
    }
    by_kind: dict[str, dict[str, dict[int, list[int]]]] = {p: defaultdict(lambda: defaultdict(lambda: [0, 0])) for p in policies}
    cache: dict[str, str] = {}
    graphify_overflow = 0
    for i, t in enumerate(tasks):
        for b in BUDGETS:
            ctx = {
                "grep_read": grep_policy(project, files, t["question"], b, cache),
                "aider_style_repo_map": repomap.build(project, facts, t["question"], b),
                "codebrief_pack": pack.build(graph, project, t["question"], b).text,
            }
            if gf:
                g = gf.get(f"{i}|{b}", "")
                if tokens.count(g) > b:
                    graphify_overflow += 1
                ctx["graphify_query"] = tokens.truncate(g, b)
            for p, c in ctx.items():
                k = found(c, t["items"])
                ok = answered(t["kind"], k, len(t["items"]))
                s = stats[p][b]
                s["answered"] += int(ok)
                s["items_found"] += k
                s["items"] += len(t["items"])
                s["tokens"] += tokens.count(c)
                s["n"] += 1
                by_kind[p][t["kind"]][b][0] += int(ok)
                by_kind[p][t["kind"]][b][1] += 1
    result: dict[str, Any] = {
        "corpus": entry["name"],
        "tasks": len(tasks),
        "task_kinds": dict(_count(t["kind"] for t in tasks)),
        "policies": {},
    }
    for p in policies:
        if p == "graphify_query" and not gf:
            result["policies"][p] = {"error": "Graphify not available"}
            continue
        result["policies"][p] = {
            str(b): {
                "answered": ratio(s["answered"], s["n"]),
                "item_recall": ratio(s["items_found"], s["items"]),
                "mean_tokens_used": round(s["tokens"] / max(1, s["n"]), 1),
                "by_kind": {k: ratio(v[b][0], v[b][1]) for k, v in by_kind[p].items()},
            }
            for b, s in stats[p].items()
        }
    result["graphify_outputs_over_budget_then_cut"] = graphify_overflow
    result["examples"] = tasks[:3]
    return result


def _count(it: Any) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for x in it:
        out[x] += 1
    return out


def score(names: list[str] | None = None) -> dict[str, Any]:
    per = [score_one(e) for e in corpora() if not names or e["name"] in names]
    pooled: dict[str, Any] = {}
    for p in ["grep_read", "aider_style_repo_map", "codebrief_pack", "graphify_query"]:
        pooled[p] = {}
        for b in BUDGETS:
            rows = [c["policies"][p][str(b)] for c in per if "error" not in c["policies"][p]]
            if not rows:
                continue
            pooled[p][str(b)] = {
                "answered": ratio(sum(r["answered"]["k"] for r in rows), sum(r["answered"]["n"] for r in rows)),
                "item_recall": ratio(sum(r["item_recall"]["k"] for r in rows), sum(r["item_recall"]["n"] for r in rows)),
            }
    return {
        "eval": "E3 token economy: navigation questions answered within a token budget",
        "tokenizer": tokens.METHOD,
        "budgets": BUDGETS,
        "corpora": per,
        "pooled": pooled,
        "notes": [
            "Questions and answers come from runtime ground truth (E1, E2); the 'where' answers are definitions.",
            "Every policy's output is cut to the budget with the same counter; Graphify's own budget uses its own count.",
            "'Found' is a string check (name as a word + file path present); it does not judge whether a model would use it.",
            "The grep policy is a scripted heuristic agent, not a model: a real agent may grep smarter or worse.",
        ],
    }
