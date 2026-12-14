# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Shared pieces of the evaluations: corpora, Wilson intervals, running a project's own tests."""

from __future__ import annotations

import json
import math
import os
import subprocess  # nosec B404 - runs the pinned corpora's own test suites
import sys
import time
from pathlib import Path
from typing import Any

from codebrief.link import Linker
from codebrief.model import Graph
from codebrief.walk import scan

ROOT = Path(__file__).resolve().parents[3]
CACHE = ROOT / "evals" / ".cache"
RESULTS = ROOT / "evals" / "results"
CONFIG = ROOT / "evals" / "corpus" / "corpora.json"
SEED = 1205


def corpora(group: str = "python") -> list[dict[str, Any]]:
    data: dict[str, list[dict[str, Any]]] = json.loads(CONFIG.read_text(encoding="utf-8"))
    return data[group]


def source_dir(name: str) -> Path:
    d = CACHE / "src" / name
    if not d.is_dir():
        raise SystemExit(f"corpus {name} is not fetched; run: python scripts/fetch_corpus.py")
    return d


def wilson(k: int, n: int, z: float = 1.96) -> list[float] | None:
    """95% Wilson score interval for k successes out of n (None when n == 0)."""
    if n == 0:
        return None
    p = k / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def ratio(k: int, n: int) -> dict[str, Any]:
    return {"k": k, "n": n, "value": round(k / n, 4) if n else None, "ci95": wilson(k, n)}


def static_index(root: Path) -> tuple[Graph, Linker, dict[str, dict[str, Any]]]:
    """Index a corpus in memory (no store): the facts, the linker (for miss analysis) and the graph."""
    from codebrief import pyindex

    sc, data = scan(root)
    facts = {f.path: pyindex.extract(data[f.path], f.path) for f in sc.files if f.lang == "python"}
    linker = Linker(facts)
    graph = linker.build()
    return graph, linker, facts


def run_pytest(
    project: Path, entry: dict[str, Any], *, trace_out: Path | None = None, outcomes_out: Path | None = None, timeout: int = 1800
) -> float:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CODEBRIEF_", "PYTEST_"))}
    paths = [str(project / p) for p in entry["pythonpath"]] + [str(ROOT / "src")]
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONHASHSEED"] = "0"
    if trace_out is not None:
        env["CODEBRIEF_TRACE_ROOT"] = str(project)
        env["CODEBRIEF_TRACE_OUT"] = str(trace_out)
    if outcomes_out is not None:
        env["CODEBRIEF_OUTCOMES_OUT"] = str(outcomes_out)
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "codebrief.evals.trace_plugin",
           "--no-header", "-c", str(ROOT / "evals" / "corpus" / "pytest-isolated.ini"), f"--rootdir={project}", *entry["tests"]]  # fmt: skip
    if entry["name"] == "click":
        cmd += ["-m", "not stress", "-p", "no:warnings"]
    t0 = time.perf_counter()
    try:
        subprocess.run(cmd, cwd=project, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, check=False)  # nosec B603
    except subprocess.TimeoutExpired:
        return -1.0
    return time.perf_counter() - t0


def write_result(name: str, data: dict[str, Any]) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / name
    path.write_text(json.dumps(data, indent=1, sort_keys=False, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return path
