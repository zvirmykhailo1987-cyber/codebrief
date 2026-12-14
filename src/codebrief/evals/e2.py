# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""E2: a mutation-impact oracle. Break a function, run the tests, and the tests that fail are the true impact.

``collect``: for N functions per project (seeded sample among non-test functions that ran under the tests),
insert ``raise RuntimeError`` as the first statement, run the project's whole suite, and record the tests
that passed before and fail now. Committed to ``evals/ground_truth/<name>.mutants.json``.

``score``: the tests ``codebrief impact`` predicts for that function, against the true set.

* recall (micro, over all (mutant, failing test) pairs) - missing a test that would break is the costly error
* caught = at least one truly failing test is in the prediction (the break would be seen in CI)
* precision, and the share of the suite you could skip by running only the prediction
Baselines: run everything; tests in the file named after the module (``test_<module>.py``); tests whose
source mentions the function's name (grep).
"""

from __future__ import annotations

import ast
import json
import random
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from codebrief.evals.common import CACHE, ROOT, SEED, corpora, ratio, run_pytest, source_dir, static_index
from codebrief.evals.e1 import load_ground, map_runtime
from codebrief.model import Graph, Node
from codebrief.query import Engine

GROUND = ROOT / "evals" / "ground_truth"
N_MUTANTS = 20
WORKERS = 4
MUTANT_TIMEOUT_S = 300
MARK = "codebrief-mutant"


def test_node_for(graph: Graph, nodeid: str, by_path_qual: dict[tuple[str, str], str]) -> str | None:
    """pytest node id -> test symbol id (parameters stripped; inherited unittest methods followed)."""
    base = nodeid.split("[", 1)[0]
    parts = base.split("::")
    if len(parts) < 2:
        return None
    path, names = parts[0], parts[1:]
    qual = ".".join(names)
    hit = by_path_qual.get((path, qual))
    if hit:
        return hit
    if len(names) == 2:  # SubClass::test_inherited -> Base.test_inherited
        cls = by_path_qual.get((path, names[0]))
        seen: set[str] = set()
        stack = [cls] if cls else []
        while stack:
            c = stack.pop()
            if c in seen:
                continue
            seen.add(c)
            m = f"{c}.{names[1]}"
            if m in graph.nodes:
                return m
            stack.extend(e.dst for e in graph.edges if e.kind == "inherits" and e.src == c)
    return None


def _index_tests(graph: Graph) -> dict[tuple[str, str], str]:
    return {(n.path, n.qual): n.id for n in graph.nodes.values() if n.kind != "module"}


def candidates(graph: Graph, ran: set[str], project: Path) -> list[Node]:
    out = []
    trees: dict[str, ast.Module] = {}
    for n in sorted(graph.nodes.values(), key=lambda n: n.id):
        if n.kind not in ("function", "method") or n.id not in ran or "<locals>" in n.qual or n.path.startswith(("tests/", "test/")):
            continue
        if "/tests/" in n.path or n.path.split("/")[-1].startswith("test_") or n.path.endswith("conftest.py"):
            continue
        if n.path not in trees:
            trees[n.path] = ast.parse((project / n.path).read_bytes())
        if _insert_point(trees[n.path], n) is not None:
            out.append(n)
    return out


def _insert_point(tree: ast.Module, n: Node) -> tuple[int, int] | None:
    """(line, indent) to insert the raise before: after the docstring; None for one-line defs."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno == n.line and node.name == n.name:
            body = node.body
            first = body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                if len(body) == 1:
                    return (first.end_lineno or first.lineno) + 1, first.col_offset
                first = body[1]
            if first.lineno == node.lineno:
                return None
            return first.lineno, first.col_offset
    return None


def mutate(text: str, line: int, indent: int) -> str:
    lines = text.splitlines(keepends=True)
    lines.insert(line - 1, " " * indent + f'raise RuntimeError("{MARK}")\n')
    return "".join(lines)


def collect(names: list[str] | None = None, n: int = N_MUTANTS) -> None:
    GROUND.mkdir(parents=True, exist_ok=True)
    for entry in corpora():
        if names and entry["name"] not in names:
            continue
        project = source_dir(entry["name"])
        graph, linker, _ = static_index(project)
        gt = load_ground(entry["name"])
        _, ran, _ = map_runtime(graph, linker, gt["edges"])
        cands = candidates(graph, ran, project)
        rng = random.Random(SEED)  # nosec B311 - seeded sampling for reproducibility
        picked = sorted(rng.sample(cands, min(n, len(cands))), key=lambda x: x.id)
        passed_before = sorted(k for k, v in gt["outcomes"].items() if v == "passed")
        work = CACHE / "work"
        copies = []
        for i in range(WORKERS):
            d = work / f"{entry['name']}-{i}"
            if d.exists():
                shutil.rmtree(d)
            shutil.copytree(project, d)
            copies.append(d)
        trees = {p: ast.parse((project / p).read_bytes()) for p in {x.path for x in picked}}

        def run(job: tuple[int, Node]) -> dict[str, Any]:
            i, node = job
            d = copies[i % WORKERS]
            point = _insert_point(trees[node.path], node)
            assert point is not None
            target = d / node.path
            original = target.read_bytes()
            try:
                target.write_text(mutate(original.decode("utf-8"), *point), encoding="utf-8", newline="")
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "outcomes.json"
                    secs = run_pytest(d, entry, outcomes_out=out, timeout=MUTANT_TIMEOUT_S)
                    outcomes = json.loads(out.read_text(encoding="utf-8")) if out.exists() and secs >= 0 else {}
            finally:
                target.write_bytes(original)
            failing = sorted(k for k in passed_before if outcomes.get(k) not in (None, "passed", "skipped"))
            print(f"  {node.id}: {len(failing)} failing, {secs:.0f}s", flush=True)
            return {"symbol": node.id, "path": node.path, "def_line": node.line, "insert_line": point[0], "failing": failing,
                    "timed_out": secs < 0, "seconds": round(secs, 1)}  # fmt: skip

        # one job per copy at a time: jobs i, i+W, i+2W... share copy i, so they run sequentially per copy
        groups = [[(i, x) for i, x in enumerate(picked) if i % WORKERS == w] for w in range(WORKERS)]
        results: list[dict[str, Any]] = []
        with ThreadPoolExecutor(WORKERS) as pool:
            for chunk in pool.map(lambda g: [run(j) for j in g], groups):
                results.extend(chunk)
        results.sort(key=lambda r: r["symbol"])
        payload = {"corpus": entry["name"], "tag": entry["tag"], "seed": SEED, "candidates": len(cands), "passed_before": passed_before,
                   "mutants": results}  # fmt: skip
        (GROUND / f"{entry['name']}.mutants.json").write_text(
            json.dumps(payload, indent=0, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
        )
        for d in copies:
            shutil.rmtree(d, ignore_errors=True)
        killed = sum(1 for r in results if r["failing"])
        print(f"{entry['name']}: {len(results)} mutants, {killed} broke at least one test")


def load_mutants(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((GROUND / f"{name}.mutants.json").read_text(encoding="utf-8"))
    return data


def _module_file_baseline(graph: Graph, target: Node, universe: set[str]) -> set[str]:
    base = target.path.rsplit("/", 1)[-1].removesuffix(".py").lstrip("_")
    return {t for t in universe if graph.nodes[t].path.rsplit("/", 1)[-1] in (f"test_{base}.py", f"{base}_test.py")}


def _grep_baseline(graph: Graph, target: Node, universe: set[str], project: Path, cache: dict[str, list[str]]) -> set[str]:
    out = set()
    for t in universe:
        n = graph.nodes[t]
        if n.path not in cache:
            cache[n.path] = (project / n.path).read_text(encoding="utf-8", errors="replace").splitlines()
        body = "\n".join(cache[n.path][n.first - 1 : n.end])
        if target.name in body:
            out.add(t)
    return out


def score_one(entry: dict[str, Any]) -> dict[str, Any]:
    project = source_dir(entry["name"])
    graph, _linker, _ = static_index(project)
    eng = Engine(graph)
    data = load_mutants(entry["name"])
    idx = _index_tests(graph)
    mapped = {nid: test_node_for(graph, nid, idx) for nid in data["passed_before"]}
    universe = {v for v in mapped.values() if v}
    unmapped = sum(1 for v in mapped.values() if v is None)
    policies = ["codebrief", "codebrief_min_conf_0.5", "module_test_file", "grep_name", "run_everything"]
    tot: dict[str, dict[str, float]] = {p: {"tp": 0, "fn": 0, "pred": 0, "caught": 0, "skip": 0.0} for p in policies}
    rows = []
    scored = 0
    no_test_fails = 0
    timed_out = 0
    grep_cache: dict[str, list[str]] = {}
    for m in data["mutants"]:
        truth = {mapped[f] for f in m["failing"] if mapped.get(f)}
        if m.get("timed_out"):
            timed_out += 1
            continue
        if not truth:
            no_test_fails += 1
            continue
        scored += 1
        target = graph.nodes[m["symbol"]]
        imp = eng.impact(target.id)
        tests_hit = imp["tests"]
        assert isinstance(tests_hit, list)
        preds = {
            "codebrief": {h.node.id for h in tests_hit} & universe,
            "codebrief_min_conf_0.5": {h.node.id for h in tests_hit if h.conf >= 0.5} & universe,
            "module_test_file": _module_file_baseline(graph, target, universe),
            "grep_name": _grep_baseline(graph, target, universe, project, grep_cache),
            "run_everything": set(universe),
        }
        row: dict[str, Any] = {"symbol": m["symbol"], "failing_tests": len(truth)}
        for p, pred in preds.items():
            tp = len(pred & truth)
            t = tot[p]
            t["tp"] += tp
            t["fn"] += len(truth) - tp
            t["pred"] += len(pred)
            t["caught"] += 1 if tp else 0
            t["skip"] += 1 - len(pred) / max(1, len(universe))
            row[p] = {"predicted": len(pred), "true_positive": tp}
        rows.append(row)

    def summary(p: str) -> dict[str, Any]:
        t = tot[p]
        tp, fn, pred = int(t["tp"]), int(t["fn"]), int(t["pred"])
        return {
            "recall_micro": ratio(tp, tp + fn),
            "caught": ratio(int(t["caught"]), scored),
            "precision_micro": ratio(tp, pred),
            "mean_share_of_suite_skipped": round(t["skip"] / scored, 4) if scored else None,
        }

    return {
        "corpus": entry["name"],
        "tag": entry["tag"],
        "mutants": len(data["mutants"]),
        "mutants_scored": scored,
        "mutants_no_test_failed": no_test_fails,
        "mutants_timed_out": timed_out,
        "tests_in_universe": len(universe),
        "passing_test_ids_not_mapped_to_a_symbol": unmapped,
        "policies": {p: summary(p) for p in policies},
        "per_mutant": rows,
    }


def score(names: list[str] | None = None) -> dict[str, Any]:
    per = [score_one(e) for e in corpora() if not names or e["name"] in names]
    pooled: dict[str, Any] = {}
    for p in per[0]["policies"] if per else []:
        tp = sum(c["policies"][p]["recall_micro"]["k"] for c in per)
        n = sum(c["policies"][p]["recall_micro"]["n"] for c in per)
        ck = sum(c["policies"][p]["caught"]["k"] for c in per)
        cn = sum(c["policies"][p]["caught"]["n"] for c in per)
        pk = sum(c["policies"][p]["precision_micro"]["k"] for c in per)
        pn = sum(c["policies"][p]["precision_micro"]["n"] for c in per)
        skip = [c["policies"][p]["mean_share_of_suite_skipped"] for c in per if c["policies"][p]["mean_share_of_suite_skipped"] is not None]
        pooled[p] = {"recall_micro": ratio(tp, n), "caught": ratio(ck, cn), "precision_micro": ratio(pk, pn),
                     "mean_share_of_suite_skipped_avg_over_corpora": round(sum(skip) / len(skip), 4) if skip else None}  # fmt: skip
    return {
        "eval": "E2 mutation-impact oracle",
        "ground_truth": "insert `raise RuntimeError` at the top of a sampled function, run the whole suite; newly failing tests = true impact",
        "sample": f"{N_MUTANTS} functions per corpus, seed {SEED}, among non-test functions that ran under the tests",
        "corpora": per,
        "pooled": pooled,
        "notes": [
            "Doctest and other test ids that are not a Python test function are left out (count per corpus).",
            "A mutant that breaks no test cannot be scored for recall; it is counted, not hidden.",
            "codebrief_min_conf_0.5 is a fixed second operating point, not a tuned one.",
        ],
    }
