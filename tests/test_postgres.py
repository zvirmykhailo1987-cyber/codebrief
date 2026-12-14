# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The same store contract on PostgreSQL. Runs only with CODEBRIEF_TEST_PG=postgresql://... (CI starts
postgres:17-alpine; locally: scripts/e2e_check.py --pg starts and removes a container)."""

from __future__ import annotations

import os
import threading
import uuid
from pathlib import Path

import pytest

from codebrief import worker
from codebrief.indexer import index_repo
from codebrief.query import Engine
from codebrief.store import SQLiteStore, open_store

DSN = os.environ.get("CODEBRIEF_TEST_PG", "")
pytestmark = pytest.mark.skipif(not DSN, reason="set CODEBRIEF_TEST_PG to run against PostgreSQL")


@pytest.fixture
def pg() -> object:
    st = open_store(DSN)
    with st.tx() as cur:  # a clean slate per test
        for t in ("blobs", "repos", "files", "skipped", "nodes", "edges", "errors", "jobs", "audit"):
            cur.execute(f"DELETE FROM {t}")  # nosec B608 - fixed table names
    yield st
    st.close()  # type: ignore[attr-defined]


def test_same_graph_as_sqlite(pg: object, shop: Path, tmp_path: Path) -> None:
    lite = SQLiteStore(tmp_path / "x.db")
    a = index_repo(shop, lite, "shop")
    b = index_repo(shop, pg, "shop")  # type: ignore[arg-type]
    assert (a.nodes, a.edges, a.snapshot) == (b.nodes, b.edges, b.snapshot)
    ga, gb = lite.graph("shop"), pg.graph("shop")  # type: ignore[attr-defined]
    assert set(ga.nodes) == set(gb.nodes) and sorted(map(repr, ga.edges)) == sorted(map(repr, gb.edges))
    assert Engine(gb).impact("line_total")["tests"]
    again = index_repo(shop, pg, "shop")  # type: ignore[arg-type]
    assert again.unchanged and again.parsed == 0
    lite.close()


def test_jobs_and_audit_on_postgres(pg: object, shop: Path) -> None:
    job, created = worker.enqueue(pg, "shop", shop)  # type: ignore[arg-type]
    assert created and not worker.enqueue(pg, "shop", shop)[1]  # type: ignore[arg-type]
    w = worker.Worker(pg, worker.StoreQueue(pg), name="pg-w", lease_s=5)  # type: ignore[arg-type]
    assert w.run_job(job) == "done"
    for i in range(3):
        pg.audit("t", "x", {"i": i})  # type: ignore[attr-defined]
    assert pg.audit_verify() == (True, 3)  # type: ignore[attr-defined]


def test_concurrent_audit_writers_keep_one_chain(pg: object) -> None:
    errors: list[BaseException] = []

    def write(n: int) -> None:
        st = open_store(DSN)
        try:
            for i in range(10):
                st.audit(f"w{n}", "x", {"i": i, "u": uuid.uuid4().hex})
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            st.close()

    threads = [threading.Thread(target=write, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and pg.audit_verify() == (True, 40)  # type: ignore[attr-defined]
