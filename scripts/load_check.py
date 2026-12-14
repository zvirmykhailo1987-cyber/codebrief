# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Load and concurrency check against a live server process.

    python scripts/load_check.py [--repo PATH] [--clients 24] [--seconds 20] [--write]

Indexes a real repository (the pinned click corpus if fetched, else the demo repository), starts
``codebrief serve`` as a separate process, and for ``--seconds`` runs ``--clients`` threads that mix the
read endpoints (symbols, neighbors, impact, pack). Meanwhile another process re-indexes the same
repository after touching a file, every two seconds: readers must keep getting answers (SQLite WAL, one
snapshot replaced atomically) and never see a half-written graph or "database is locked".

Prints PASS/FAIL lines and latency percentiles; exit code = number of failures. ``--write`` stores the
numbers in evals/results/load-check.json. The pass criteria are about correctness under load (every
request answered, re-indexing never fails, readers see the last snapshot); latency depends on the machine
and is reported, with only a loose sanity bound (p95 under 10 s), not tuned to pass.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from codebrief import demo
from codebrief.indexer import index_repo
from codebrief.store import SQLiteStore

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILS.append(name)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", help="repository to index (default: pinned click corpus, else the demo repository)")
    ap.add_argument("--clients", type=int, default=8)
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()

    work = Path(tempfile.mkdtemp(prefix="cb-load-"))
    src = Path(a.repo) if a.repo else ROOT / "evals" / ".cache" / "src" / "click"
    if not src.is_dir():
        src = demo.synth(work / "ledger", seed=3)
    repo = work / "repo"
    import shutil

    shutil.copytree(src, repo, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
    db = work / "cb.db"
    st = SQLiteStore(db)
    t0 = time.perf_counter()
    rep = index_repo(repo, st, "load")
    index_s = time.perf_counter() - t0
    g = st.graph("load")
    st.close()
    names = sorted({n.qual for n in g.nodes.values() if n.kind in ("function", "method") and not n.is_test})
    check("indexed", rep.nodes > 0, f"{rep.files} files, {rep.nodes} symbols, {rep.edges} edges in {index_s:.1f}s")

    port = free_port()
    env = {**os.environ, "CODEBRIEF_DB": str(db), "CODEBRIEF_RATE_PER_MIN": "1000000", "PYTHONUTF8": "1"}
    env.pop("CODEBRIEF_DEMO", None)
    env.pop("CODEBRIEF_TOKEN", None)
    srv = subprocess.Popen(
        [sys.executable, "-m", "codebrief", "--db", str(db), "serve", "--port", str(port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=str(work),
    )  # fmt: skip
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(base + "/healthz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        check("server up", httpx.get(base + "/healthz", timeout=2).status_code == 200)

        stop = threading.Event()
        lat: dict[str, list[float]] = {"symbols": [], "neighbors": [], "impact": [], "pack": []}
        errors: list[str] = []
        lock = threading.Lock()

        def client(seed: int) -> None:
            rnd = random.Random(seed)
            with httpx.Client(base_url=base, timeout=30) as c:
                while not stop.is_set():
                    kind = rnd.choice(("symbols", "neighbors", "impact", "pack"))
                    name = rnd.choice(names)
                    t = time.perf_counter()
                    try:
                        if kind == "symbols":
                            r = c.get("/api/repos/load/symbols", params={"q": name.split(".")[-1]})
                        elif kind == "neighbors":
                            r = c.get("/api/repos/load/neighbors", params={"name": name, "depth": 2})
                        elif kind == "impact":
                            r = c.get("/api/repos/load/impact", params={"name": name})
                        else:
                            r = c.post("/api/repos/load/pack", json={"question": f"how does {name} work", "budget": 1500})
                        ok = r.status_code in (200, 404)  # 404: a name the re-index briefly renamed; still an answer
                        detail = f"{kind} {r.status_code} {r.text[:120]}"
                    except httpx.HTTPError as exc:
                        ok, detail = False, f"{kind} {type(exc).__name__}"
                    ms = (time.perf_counter() - t) * 1000
                    with lock:
                        lat[kind].append(ms)
                        if not ok:
                            errors.append(detail)

        reindexes: list[float] = []
        reindex_errors: list[str] = []

        def writer() -> None:
            target = next(p for p in sorted(repo.rglob("*.py")) if "test" not in p.name)
            i = 0
            while not stop.is_set():
                i += 1
                target.write_text(target.read_text(encoding="utf-8") + f"\n\ndef _load_probe_{i}():\n    return {i}\n", encoding="utf-8")
                t = time.perf_counter()
                r = subprocess.run([sys.executable, "-m", "codebrief", "--db", str(db), "index", str(repo), "--repo", "load"],
                                   env=env, capture_output=True, text=True, timeout=120)  # fmt: skip
                reindexes.append(time.perf_counter() - t)
                if r.returncode != 0:
                    reindex_errors.append(r.stderr[-300:])
                stop.wait(2)

        threads = [threading.Thread(target=client, args=(i,), daemon=True) for i in range(a.clients)]
        w = threading.Thread(target=writer, daemon=True)
        for t in threads:
            t.start()
        w.start()
        time.sleep(a.seconds)
        stop.set()
        for t in threads:
            t.join(timeout=60)
        w.join(timeout=150)

        total = sum(len(v) for v in lat.values())
        allms = [x for v in lat.values() for x in v]
        check("requests answered", total > a.clients * 5, f"{total} requests, {total / a.seconds:.0f}/s")
        check("no failed or broken responses", not errors, "; ".join(errors[:3]))
        check(
            "re-index while serving never failed",
            bool(reindexes) and not reindex_errors,
            f"{len(reindexes)} re-indexes; " + "; ".join(reindex_errors[:1]),
        )
        check("p95 latency under 10 s (sanity bound)", pct(allms, 0.95) < 10_000, f"p50 {pct(allms, 0.5)} ms, p95 {pct(allms, 0.95)} ms")
        final = httpx.get(base + "/api/repos/load/symbols", params={"q": f"_load_probe_{len(reindexes)}"}, timeout=10).json()
        check("the last re-index is what readers see", bool(final), str(final[:1]))
        result: dict[str, Any] = {
            "check": "scripts/load_check.py",
            "machine": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
            "repo": {"files": rep.files, "symbols": rep.nodes, "edges": rep.edges, "full_index_s": round(index_s, 2)},
            "clients": a.clients,
            "seconds": a.seconds,
            "requests": total,
            "errors": len(errors),
            "reindexes_while_serving": len(reindexes),
            "reindex_s_median": round(statistics.median(reindexes), 2) if reindexes else None,
            "latency_ms": {k: {"n": len(v), "p50": pct(v, 0.5), "p95": pct(v, 0.95), "max": pct(v, 1.0)} for k, v in lat.items()},
            "failures": FAILS,
        }
        print(json.dumps(result, indent=1))
        if a.write:
            out = ROOT / "evals" / "results" / "load-check.json"
            out.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8", newline="\n")
            print(f"wrote {out}")
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=10)
        except subprocess.TimeoutExpired:
            srv.kill()
        shutil.rmtree(work, ignore_errors=True)
    return len(FAILS)


if __name__ == "__main__":
    raise SystemExit(main())
