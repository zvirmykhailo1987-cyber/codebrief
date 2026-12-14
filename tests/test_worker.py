# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404 - starts this project's own worker
import sys
import time
from pathlib import Path

import pytest

from codebrief import worker
from codebrief.store import SQLiteStore


def test_enqueue_is_idempotent_per_content(shop: Path, store: SQLiteStore) -> None:
    a, created = worker.enqueue(store, "shop", shop)
    b, again = worker.enqueue(store, "shop", shop)
    assert created and not again and a == b
    (shop / "src" / "shop" / "new.py").write_text("def x():\n    return 1\n", encoding="utf-8")
    c, created2 = worker.enqueue(store, "shop", shop)
    assert created2 and c != a  # new content, new job


def test_worker_runs_jobs_and_records_results(shop: Path, store: SQLiteStore) -> None:
    job, _ = worker.enqueue(store, "shop", shop)
    w = worker.Worker(store, worker.StoreQueue(store), name="w1", lease_s=5)
    assert w.run(idle_exit=0.2) == 1
    (j,) = store.jobs()
    assert j["id"] == job and j["state"] == "done" and j["attempts"] == 1
    assert json.loads(j["result"])["nodes"] > 0 and store.repo("shop") is not None
    assert w.run_job(job) is None  # a finished job is not run again


def test_failures_are_retried_then_recorded(shop: Path, store: SQLiteStore, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def boom(*a: object, **k: object) -> None:
        calls["n"] += 1
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(worker, "index_repo", boom)
    job, _ = worker.enqueue(store, "shop", shop)
    w = worker.Worker(store, worker.StoreQueue(store), name="w1", lease_s=5, max_attempts=3)
    assert w.run_job(job) == "retry" and store.jobs()[0]["state"] == "queued"
    assert w.run_job(job) == "retry"
    assert w.run_job(job) == "failed"
    j = store.jobs()[0]
    assert j["state"] == "failed" and j["attempts"] == 3 and "disk on fire" in j["error"] and calls["n"] == 3
    assert w.run_job(job) is None


def test_lease_heartbeat_and_reaper(shop: Path, store: SQLiteStore) -> None:
    job, _ = worker.enqueue(store, "shop", shop)
    assert store.job_claim(job, "dead", lease_s=0.01, max_attempts=3) is not None
    time.sleep(0.05)
    assert worker.reap(store, worker.StoreQueue(store)) == [job]
    assert store.job_claim(job, "other", lease_s=5, max_attempts=3) is not None
    assert store.job_claim(job, "third", lease_s=5, max_attempts=3) is None  # the lease is live
    assert worker.reap(store, worker.StoreQueue(store)) == []
    assert store.job_heartbeat(job, "other", 5) and not store.job_heartbeat(job, "dead", 5)


def test_reaper_fails_a_job_out_of_attempts(shop: Path, store: SQLiteStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 1)
    job, _ = worker.enqueue(store, "shop", shop)
    store.job_claim(job, "dead", lease_s=0.0, max_attempts=1)
    time.sleep(0.01)
    assert worker.reap(store, worker.StoreQueue(store)) == []
    assert store.jobs()[0]["state"] == "failed"


def test_crash_recovery_by_killing_a_worker(shop: Path, tmp_path: Path) -> None:
    """Start a real worker process, kill it mid-job, and check another worker finishes the job."""
    db = tmp_path / "jobs.db"
    store = SQLiteStore(db)
    job, _ = worker.enqueue(store, "shop", shop)
    env = {**os.environ, "CODEBRIEF_JOB_DELAY": "60", "CODEBRIEF_LEASE_S": "1.5", "PYTHONUTF8": "1"}
    env.pop("CODEBRIEF_REDIS", None)
    proc = subprocess.Popen([sys.executable, "-m", "codebrief", "--db", str(db), "worker"], env=env,  # nosec B603
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)  # fmt: skip
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and store.jobs()[0]["state"] != "running":
            time.sleep(0.1)
        first = store.jobs()[0]
        assert first["state"] == "running" and first["attempts"] == 1, proc.stderr.read().decode() if proc.poll() is not None else first
        dead_worker = first["worker"]
        proc.kill()  # no clean shutdown, no finally blocks: the lease is simply left to expire
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:  # pragma: no cover
            proc.kill()
    assert store.jobs()[0]["state"] == "running"  # still claimed by the dead worker
    time.sleep(1.6)  # its lease expires
    survivor = worker.Worker(store, worker.StoreQueue(store), name="survivor", lease_s=5)
    assert job in worker.reap(store, survivor.queue)
    assert survivor.run_job(job) == "done"
    j = store.jobs()[0]
    assert j["state"] == "done" and j["worker"] == "survivor" and j["attempts"] == 2 and dead_worker != "survivor"
    assert store.repo("shop") is not None
    store.close()


def test_make_queue_without_redis(store: SQLiteStore) -> None:
    q = worker.make_queue(store, None)
    assert isinstance(q, worker.StoreQueue) and q.pop(0.01) is None
    q.push("x")
    assert store.jobs() == []


def test_a_failed_job_can_be_retried_once_fixed(shop: Path, tmp_path: Path, store: SQLiteStore) -> None:
    missing = tmp_path / "gone"
    shutil.copytree(shop, missing)
    job, _ = worker.enqueue(store, "gone", missing)
    shutil.rmtree(missing)
    w = worker.Worker(store, worker.StoreQueue(store), name="w", max_attempts=1)
    assert w.run_job(job) == "failed"
    assert store.jobs()[0]["error"]
    assert not worker.retry(store, "no-such-job")
    shutil.copytree(shop, missing)  # the folder is back
    assert worker.retry(store, job)
    j = store.jobs()[0]
    assert j["state"] == "queued" and j["attempts"] == 0 and j["error"] == ""
    assert w.run_job(job) == "done"
    assert not worker.retry(store, job)  # done is not failed


@pytest.mark.skipif(not os.environ.get("CODEBRIEF_TEST_REDIS"), reason="set CODEBRIEF_TEST_REDIS to run against Redis")
def test_redis_queue_round_trip(shop: Path, store: SQLiteStore) -> None:
    url = os.environ["CODEBRIEF_TEST_REDIS"]
    q = worker.make_queue(store, url)
    assert isinstance(q, worker.RedisQueue)
    q.r.delete(worker.QUEUE_KEY)
    job_id, created = worker.enqueue(store, "shop", shop, url)
    assert created and q.pop(1) == job_id and q.pop(1) is None
    w = worker.Worker(store, q, name="w-redis")
    q.push(job_id)
    got = q.pop(1)
    assert got == job_id
    assert w.run_job(got) == "done" and store.jobs()[0]["state"] == "done"


def test_polling_worker_recovers_a_job_whose_worker_died(shop: Path, store: SQLiteStore) -> None:
    """Without Redis the queue is the table: an expired lease must become visible to ``Worker.run`` itself."""
    job, _ = worker.enqueue(store, "shop", shop)
    assert store.job_claim(job, "dead", lease_s=0.05, max_attempts=3) is not None
    time.sleep(0.1)
    w = worker.Worker(store, worker.StoreQueue(store), name="survivor", lease_s=5)
    assert w.run(idle_exit=1.0, reap_every=0.05) == 1  # used to be 0: the job stayed "running" for the dead worker
    j = store.jobs()[0]
    assert j["state"] == "done" and j["worker"] == "survivor" and j["attempts"] == 2


def test_requeue_only_by_the_holder_and_lost_queue_entries_are_pushed_again(shop: Path, store: SQLiteStore) -> None:
    job, _ = worker.enqueue(store, "shop", shop)
    store.job_claim(job, "slow", lease_s=0.0, max_attempts=3)
    time.sleep(0.01)
    store.job_claim(job, "new", lease_s=30, max_attempts=3)  # the lease expired and another worker took over
    assert not store.job_requeue(job, "slow")  # the overtaken worker cannot hand back a job it no longer holds
    assert store.jobs()[0]["state"] == "running" and store.jobs()[0]["worker"] == "new"
    assert store.job_requeue(job, "new") and store.jobs()[0]["state"] == "queued"

    class Recorder:
        def __init__(self) -> None:
            self.pushed: list[str] = []

        def push(self, job_id: str) -> None:
            self.pushed.append(job_id)

        def pop(self, timeout: float) -> str | None:
            return None

    q = Recorder()
    assert worker.reap(store, q, lease_s=60) == [] and q.pushed == []  # recently queued: its entry is still on the way
    assert worker.reap(store, q, now=time.time() + 120, lease_s=60) == [job] and q.pushed == [job]
