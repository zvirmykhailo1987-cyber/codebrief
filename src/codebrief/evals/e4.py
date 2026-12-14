# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""E4: incremental indexing. Full build vs re-index after no change, a one-file edit, and a branch switch.

The branch switch is real code: the working copy changes from click 8.5.1 to 8.4.2 (both pinned) and back,
in one folder, as ``git switch`` would leave it. Per-file facts are keyed by blob SHA, so only blobs the
store has never seen are parsed; linking is always global. Each step is timed (best of 3) on a fresh copy;
peak Python heap is measured in a separate pass with tracemalloc (it slows the code it measures).
Timings depend on the machine; ``--verify`` re-checks the counts (files parsed / reused), not the times.
"""

from __future__ import annotations

import os
import platform
import shutil
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

from codebrief.evals.common import CACHE, source_dir
from codebrief.indexer import index_repo
from codebrief.store import SQLiteStore


def _mirror(src: Path, dst: Path) -> None:
    """Make ``dst`` look like ``src`` (what a checkout does to a working tree)."""
    for p in sorted(dst.rglob("*"), reverse=True):
        rel = p.relative_to(dst)
        if not (src / rel).exists():
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
    for p in src.rglob("*"):
        target = dst / p.relative_to(src)
        if p.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif not target.exists() or target.read_bytes() != p.read_bytes():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)


def _scenario() -> list[dict[str, Any]]:
    a, b = source_dir("click"), source_dir("click-8.4.2")
    steps: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
        work, db = Path(tmp) / "repo", Path(tmp) / "cb.db"
        shutil.copytree(a, work)
        store = SQLiteStore(db)

        def step(name: str) -> None:
            t0 = time.perf_counter()
            rep = index_repo(work, store, "click")
            wall = (time.perf_counter() - t0) * 1000
            steps.append({"step": name, "files": rep.files, "parsed": rep.parsed, "reused": rep.reused, "ms_total": round(wall, 1),
                          "ms": rep.ms})  # fmt: skip

        step("full build (empty cache)")
        step("re-index, nothing changed")
        f = work / "src" / "click" / "utils.py"
        f.write_text(
            f.read_text(encoding="utf-8") + "\n\ndef _codebrief_e4_probe():\n    return echo('x')\n", encoding="utf-8", newline="\n"
        )
        step("re-index after editing one file")
        _mirror(b, work)
        step("branch switch 8.5.1 -> 8.4.2")
        _mirror(a, work)
        step("branch switch back 8.4.2 -> 8.5.1")
        store.close()
        cold_db = Path(tmp) / "cold.db"
        cold = SQLiteStore(cold_db)
        t0 = time.perf_counter()
        rep = index_repo(b, cold, "click-cold")
        steps.append({"step": "full build of 8.4.2 (empty cache), for comparison", "files": rep.files, "parsed": rep.parsed,
                      "reused": rep.reused, "ms_total": round((time.perf_counter() - t0) * 1000, 1), "ms": rep.ms})  # fmt: skip
        cold.close()
    return steps


def run(repeats: int = 3) -> dict[str, Any]:
    runs = [_scenario() for _ in range(repeats)]
    best = []
    for i, s in enumerate(runs[0]):
        times = [r[i]["ms_total"] for r in runs]
        best.append({**s, "ms_total": min(times), "ms_all_runs": times})
    with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
        mstore = SQLiteStore(Path(tmp) / "m.db")
        tracemalloc.start()
        index_repo(source_dir("click"), mstore, "click")
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        mstore.close()
    full = best[0]["ms_total"]
    return {
        "eval": "E4 incremental re-indexing (click, real branch switch between two pinned versions)",
        "machine": {"python": platform.python_version(), "os": platform.system(), "cpus": os.cpu_count()},
        "repeats": repeats,
        "steps": best,
        "speedup_vs_full": {s["step"]: round(full / s["ms_total"], 2) for s in best[1:5]},
        "peak_python_heap_mb_full_build": round(peak / 1e6, 1),
        "notes": [
            "Linking is global (every file's facts are read from memory); parsing is what the blob cache saves.",
            "Times are wall clock on the machine above, best of the repeats; --verify checks counts only.",
        ],
    }
