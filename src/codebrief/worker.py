# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Index-job worker service for many repositories.

The API enqueues ``(repo, root)``; a worker claims the job in the store (atomic, with a lease),
re-indexes incrementally, heartbeats while it works and records the result. The durable state is
the ``jobs`` table (PostgreSQL in the compose stack); Redis only carries job ids to wake workers up.

* Idempotent: the job id is derived from repo, root and the content snapshot, so enqueueing the same
  tree twice is one job; re-running a finished index is a no-op anyway (unchanged snapshot).
* Retries: a failed attempt is re-queued with backoff until ``max_attempts``, then marked failed.
* Crash recovery: a worker that dies stops heartbeating; once its lease expires any worker's reaper
  pushes the job back and another worker claims it (``tests/test_worker.py`` kills one mid-job).

    codebrief worker                     # CODEBRIEF_DB, CODEBRIEF_REDIS (without Redis: polls the store)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import socket
import threading
import time
from pathlib import Path
from typing import Protocol

from codebrief.indexer import index_repo
from codebrief.store import Store, open_store
from codebrief.walk import scan

QUEUE_KEY = "codebrief:jobs"
LEASE_S = float(os.environ.get("CODEBRIEF_LEASE_S", "30"))
MAX_ATTEMPTS = int(os.environ.get("CODEBRIEF_MAX_ATTEMPTS", "3"))


class Queue(Protocol):
    def push(self, job_id: str) -> None: ...
    def pop(self, timeout: float) -> str | None: ...


class StoreQueue:
    """No broker: poll the jobs table for queued work (fine for one machine, used in tests)."""

    def __init__(self, store: Store) -> None:
        self.store = store

    def push(self, job_id: str) -> None:
        return None  # the row in the jobs table is the queue entry

    def pop(self, timeout: float) -> str | None:
        deadline = time.monotonic() + timeout
        while True:
            queued = self.store.jobs(state="queued")
            if queued:
                return str(queued[0]["id"])
            if time.monotonic() >= deadline:
                return None
            time.sleep(min(0.2, timeout))


class RedisQueue:  # exercised by scripts/e2e_check.py against redis:7-alpine
    def __init__(self, url: str) -> None:
        import redis

        self.r = redis.Redis.from_url(url, socket_timeout=10, socket_connect_timeout=5)

    def push(self, job_id: str) -> None:
        self.r.lpush(QUEUE_KEY, job_id)

    def pop(self, timeout: float) -> str | None:
        got = self.r.brpop([QUEUE_KEY], timeout=max(1, int(timeout)))
        if not got:
            return None
        return got[1].decode() if isinstance(got[1], bytes) else str(got[1])


def make_queue(store: Store, redis_url: str | None) -> Queue:
    return RedisQueue(redis_url) if redis_url else StoreQueue(store)


def job_id_for(repo: str, root: Path) -> str:
    snap = scan(root)[0].snapshot
    return hashlib.sha1(f"{repo}|{root.resolve()}|{snap}".encode(), usedforsecurity=False).hexdigest()[:20]


def enqueue(store: Store, repo: str, root: Path, redis_url: str | None = None) -> tuple[str, bool]:
    """(job id, created). The same content enqueued twice is the same job."""
    job_id = job_id_for(repo, root)
    created = store.job_put(job_id, repo, str(root.resolve()))
    if created:
        make_queue(store, redis_url).push(job_id)
    return job_id, created


def retry(store: Store, job_id: str, redis_url: str | None = None) -> bool:
    """Give a ``failed`` job a fresh set of attempts (after fixing what made it fail). False: not failed."""
    if not store.job_retry(job_id):
        return False
    make_queue(store, redis_url).push(job_id)
    return True


def reap(store: Store, queue: Queue, now: float | None = None, lease_s: float = LEASE_S) -> list[str]:
    """Recover work nobody is doing; returns the ids pushed back.

    * running with an expired lease (its worker died): back to ``queued`` and onto the queue, or ``failed``
      on the last attempt. Moving it to ``queued`` is what lets a table-polling ``StoreQueue`` see it.
    * queued for longer than a lease: its queue entry may be lost (Redis restarted, or a worker died between
      popping the id and claiming it, or during a retry backoff), so push the id again. Duplicates are
      harmless: claiming is atomic.
    """
    now = time.time() if now is None else now
    back = []
    for j in store.jobs(state="running"):
        if float(j["lease_until"]) >= now:
            continue
        if int(j["attempts"]) < MAX_ATTEMPTS:
            if store.job_release_expired(str(j["id"]), now):
                queue.push(str(j["id"]))
                back.append(str(j["id"]))
        else:
            store.job_finish(str(j["id"]), str(j["worker"]), "failed", error="lease expired on the last attempt")
    for j in store.jobs(state="queued"):
        if float(j["updated"]) < now - lease_s and str(j["id"]) not in back:
            queue.push(str(j["id"]))
            back.append(str(j["id"]))
    return back


class Worker:
    def __init__(
        self, store: Store, queue: Queue, name: str | None = None, lease_s: float = LEASE_S, max_attempts: int = MAX_ATTEMPTS
    ) -> None:
        self.store, self.queue, self.lease_s, self.max_attempts = store, queue, lease_s, max_attempts
        self.name = name or f"{socket.gethostname()}-{os.getpid()}"
        self.stop = threading.Event()
        self.done: list[str] = []

    def _heartbeat(self, job_id: str, finished: threading.Event) -> None:
        while not finished.wait(self.lease_s / 3):
            if not self.store.job_heartbeat(job_id, self.name, self.lease_s):
                return  # lost the lease (another worker took over): stop renewing

    def run_job(self, job_id: str) -> str | None:
        job = self.store.job_claim(job_id, self.name, self.lease_s, self.max_attempts)
        if job is None:
            return None  # finished, taken by a live worker, or out of attempts
        finished = threading.Event()
        hb = threading.Thread(target=self._heartbeat, args=(job_id, finished), daemon=True)
        hb.start()
        try:
            delay = float(os.environ.get("CODEBRIEF_JOB_DELAY", "0"))  # test hook: widen the crash window
            if delay:
                time.sleep(delay)
            rep = index_repo(Path(job["root"]), self.store, job["repo"])
            state = "done"
            self.store.job_finish(job_id, self.name, state, rep.as_dict())
        except Exception as exc:  # any failure is retried, then recorded
            state = "failed" if job["attempts"] >= self.max_attempts else "retry"
            if state == "failed":
                self.store.job_finish(job_id, self.name, "failed", error=f"{type(exc).__name__}: {exc}")
            elif self.store.job_requeue(job_id, self.name):  # False: the lease was lost and another worker owns the job
                time.sleep(min(2 ** job["attempts"] * 0.1, 5))
                self.queue.push(job_id)
        finally:
            finished.set()
            hb.join(timeout=1)
        self.done.append(job_id)
        return state

    def run(self, *, idle_exit: float | None = None, reap_every: float = 5.0) -> int:
        last_reap, idle_since = 0.0, time.monotonic()
        while not self.stop.is_set():
            if time.monotonic() - last_reap > reap_every:
                reap(self.store, self.queue, lease_s=self.lease_s)
                last_reap = time.monotonic()
            job_id = self.queue.pop(timeout=1.0)
            if job_id is None:
                if idle_exit is not None and time.monotonic() - idle_since > idle_exit:
                    break
                continue
            self.run_job(job_id)
            idle_since = time.monotonic()
        return len(self.done)


def main_loop(db: str, redis_url: str | None) -> int:  # pragma: no cover - process entry point
    store = open_store(db)
    w = Worker(store, make_queue(store, redis_url or None))
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sig, lambda *_: w.stop.set())
    idle = os.environ.get("CODEBRIEF_WORKER_IDLE_EXIT")
    n = w.run(idle_exit=float(idle) if idle else None)
    print(json.dumps({"worker": w.name, "jobs": n}))
    return 0
