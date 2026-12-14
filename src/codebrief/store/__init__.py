# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""One repository interface, two backends: SQLite (WAL, default) and PostgreSQL.

Both run the same SQL (placeholders are translated), the same numbered migrations and the same tests
(``tests/test_postgres.py`` runs against PostgreSQL when ``CODEBRIEF_TEST_PG`` points at one).

Tables: ``blobs`` is the content-addressed cache of per-file facts, keyed by (blob SHA, indexer version)
and shared by every repository; ``repos``/``files`` are the current snapshot of each repository;
``nodes``/``edges`` its linked graph; ``jobs`` the worker queue's durable state; ``audit`` an
append-only, hash-chained log.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codebrief.model import Edge, Graph, Node

MIGRATIONS: list[str] = [
    # 1: cache, snapshots, graph
    """
    CREATE TABLE IF NOT EXISTS blobs (blob TEXT NOT NULL, version TEXT NOT NULL, lang TEXT NOT NULL, facts TEXT NOT NULL,
                                      PRIMARY KEY (blob, version));
    CREATE TABLE IF NOT EXISTS repos (name TEXT PRIMARY KEY, root TEXT NOT NULL, snapshot TEXT NOT NULL, head TEXT NOT NULL,
                                      indexed_at DOUBLE PRECISION NOT NULL, stats TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS files (repo TEXT NOT NULL, path TEXT NOT NULL, blob TEXT NOT NULL, lang TEXT NOT NULL,
                                      PRIMARY KEY (repo, path));
    CREATE TABLE IF NOT EXISTS skipped (repo TEXT NOT NULL, path TEXT NOT NULL, reason TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS nodes (repo TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, qual TEXT NOT NULL,
                                      module TEXT NOT NULL, path TEXT NOT NULL, line INTEGER NOT NULL, end_line INTEGER NOT NULL,
                                      first_line INTEGER NOT NULL, sig TEXT NOT NULL, doc TEXT NOT NULL, lang TEXT NOT NULL,
                                      is_test INTEGER NOT NULL, PRIMARY KEY (repo, id));
    CREATE INDEX IF NOT EXISTS nodes_name ON nodes (repo, name);
    CREATE TABLE IF NOT EXISTS edges (repo TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL, kind TEXT NOT NULL, conf TEXT NOT NULL,
                                      reason TEXT NOT NULL, line INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS edges_src ON edges (repo, src);
    CREATE INDEX IF NOT EXISTS edges_dst ON edges (repo, dst);
    CREATE TABLE IF NOT EXISTS errors (repo TEXT NOT NULL, path TEXT NOT NULL, error TEXT NOT NULL);
    """,
    # 2: worker jobs and the audit log
    """
    CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, repo TEXT NOT NULL, root TEXT NOT NULL, state TEXT NOT NULL,
                                     attempts INTEGER NOT NULL, worker TEXT NOT NULL, lease_until DOUBLE PRECISION NOT NULL,
                                     created DOUBLE PRECISION NOT NULL, updated DOUBLE PRECISION NOT NULL, result TEXT NOT NULL,
                                     error TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY, ts DOUBLE PRECISION NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
                                      payload TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL);
    """,
]


@dataclass
class RepoInfo:
    name: str
    root: str
    snapshot: str
    head: str
    indexed_at: float
    stats: dict[str, Any]


class Store:
    """Shared logic; subclasses provide a DB-API connection and the placeholder style."""

    placeholder = "?"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._graph_cache: dict[str, tuple[str, Graph]] = {}

    # backend hooks ------------------------------------------------------------------------------
    def _conn(self) -> Any:  # pragma: no cover - abstract
        raise NotImplementedError

    def _sql(self, sql: str) -> str:
        return sql if self.placeholder == "?" else sql.replace("?", self.placeholder)

    @contextmanager
    def tx(self) -> Iterator[Any]:
        with self._lock:
            conn = self._conn()
            cur = conn.cursor()
            try:
                yield cur
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                cur.close()

    def _exec(self, cur: Any, sql: str, args: Sequence[Any] = ()) -> Any:
        cur.execute(self._sql(sql), tuple(args))
        return cur

    def _many(self, cur: Any, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        cur.executemany(self._sql(sql), [tuple(r) for r in rows])

    def _serialize(self, cur: Any, key: int) -> None:
        """Serialise writers across processes (SQLite already does: one writer at a time)."""
        return None

    def migrate(self) -> int:
        with self.tx() as cur:
            self._serialize(cur, 4201)
            self._exec(cur, "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            row = self._exec(cur, "SELECT MAX(version) FROM schema_version").fetchone()
            current = int(row[0]) if row and row[0] is not None else 0
            for i, script in enumerate(MIGRATIONS[current:], start=current + 1):
                for stmt in [s.strip() for s in script.split(";") if s.strip()]:
                    self._exec(cur, stmt)
                self._exec(cur, "INSERT INTO schema_version (version) VALUES (?)", (i,))
            return len(MIGRATIONS)

    # blob cache ---------------------------------------------------------------------------------
    def get_facts(self, blobs: Iterable[str], version: str) -> dict[str, dict[str, Any]]:
        want = sorted(set(blobs))
        out: dict[str, dict[str, Any]] = {}
        with self.tx() as cur:
            for i in range(0, len(want), 500):
                chunk = want[i : i + 500]
                marks = ",".join("?" * len(chunk))
                for blob, facts in self._exec(
                    cur,
                    f"SELECT blob, facts FROM blobs WHERE version = ? AND blob IN ({marks})",  # noqa: S608  # nosec B608 - placeholders only
                    [version, *chunk],
                ):
                    out[blob] = json.loads(facts)
        return out

    def put_facts(self, items: Iterable[tuple[str, str, dict[str, Any]]], version: str) -> int:
        rows = [(blob, version, lang, json.dumps(facts, separators=(",", ":"))) for blob, lang, facts in items]
        with self.tx() as cur:
            self._many(cur, "INSERT INTO blobs (blob, version, lang, facts) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING", rows)
        return len(rows)

    def blob_count(self) -> int:
        with self.tx() as cur:
            return int(self._exec(cur, "SELECT COUNT(*) FROM blobs").fetchone()[0])

    # snapshots and graphs -----------------------------------------------------------------------
    def save_snapshot(
        self,
        repo: str,
        root: str,
        snapshot: str,
        head: str,
        files: Iterable[tuple[str, str, str]],
        skipped: Iterable[tuple[str, str]],
        graph: Graph,
        stats: dict[str, Any],
    ) -> None:
        with self.tx() as cur:
            for table in ("files", "skipped", "nodes", "edges", "errors"):
                self._exec(cur, f"DELETE FROM {table} WHERE repo = ?", (repo,))  # noqa: S608  # nosec B608 - fixed table names
            self._exec(cur, "DELETE FROM repos WHERE name = ?", (repo,))
            self._exec(
                cur,
                "INSERT INTO repos (name, root, snapshot, head, indexed_at, stats) VALUES (?, ?, ?, ?, ?, ?)",
                (repo, root, snapshot, head, time.time(), json.dumps(stats)),
            )
            self._many(cur, "INSERT INTO files (repo, path, blob, lang) VALUES (?, ?, ?, ?)", [(repo, *f) for f in files])
            self._many(cur, "INSERT INTO skipped (repo, path, reason) VALUES (?, ?, ?)", [(repo, *s) for s in skipped])
            self._many(
                cur,
                "INSERT INTO nodes (repo, id, kind, name, qual, module, path, line, end_line, first_line, sig, doc, lang, is_test)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (repo, n.id, n.kind, n.name, n.qual, n.module, n.path, n.line, n.end, n.first, n.sig, n.doc, n.lang, int(n.is_test))
                    for n in graph.nodes.values()
                ],
            )
            self._many(
                cur,
                "INSERT INTO edges (repo, src, dst, kind, conf, reason, line) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(repo, e.src, e.dst, e.kind, e.conf, e.reason, e.line) for e in graph.edges],
            )
            self._many(cur, "INSERT INTO errors (repo, path, error) VALUES (?, ?, ?)", [(repo, p, err) for p, err in graph.errors.items()])
        self._graph_cache[repo] = (snapshot, graph)

    def repos(self) -> list[RepoInfo]:
        with self.tx() as cur:
            rows = self._exec(cur, "SELECT name, root, snapshot, head, indexed_at, stats FROM repos ORDER BY name").fetchall()
        return [RepoInfo(r[0], r[1], r[2], r[3], float(r[4]), json.loads(r[5])) for r in rows]

    def repo(self, name: str) -> RepoInfo | None:
        return next((r for r in self.repos() if r.name == name), None)

    def files(self, repo: str) -> dict[str, tuple[str, str]]:
        with self.tx() as cur:
            rows = self._exec(cur, "SELECT path, blob, lang FROM files WHERE repo = ?", (repo,)).fetchall()
        return {r[0]: (r[1], r[2]) for r in rows}

    def skipped(self, repo: str) -> list[tuple[str, str]]:
        with self.tx() as cur:
            return [(r[0], r[1]) for r in self._exec(cur, "SELECT path, reason FROM skipped WHERE repo = ? ORDER BY path", (repo,))]

    def graph(self, repo: str) -> Graph:
        info = self.repo(repo)
        if info is None:
            raise KeyError(f"repository {repo!r} is not indexed")
        hit = self._graph_cache.get(repo)
        if hit is not None and hit[0] == info.snapshot:
            return hit[1]
        g = Graph()
        with self.tx() as cur:
            for r in self._exec(
                cur,
                "SELECT id, kind, name, qual, module, path, line, end_line, first_line, sig, doc, lang, is_test FROM nodes WHERE repo = ?",
                (repo,),
            ):
                g.add(Node(r[0], r[1], r[2], r[3], r[4], r[5], int(r[6]), int(r[7]), int(r[8]), r[9], r[10], r[11], bool(r[12])))
            g.edges = [
                Edge(r[0], r[1], r[2], r[3], r[4], int(r[5]))
                for r in self._exec(cur, "SELECT src, dst, kind, conf, reason, line FROM edges WHERE repo = ?", (repo,))
            ]
            g.errors = {r[0]: r[1] for r in self._exec(cur, "SELECT path, error FROM errors WHERE repo = ?", (repo,))}
        self._graph_cache[repo] = (info.snapshot, g)
        return g

    # jobs (durable state; the queue itself is Redis, see worker.py) -------------------------------
    def job_put(self, job_id: str, repo: str, root: str) -> bool:
        now = time.time()
        with self.tx() as cur:
            cur2 = self._exec(
                cur,
                "INSERT INTO jobs (id, repo, root, state, attempts, worker, lease_until, created, updated, result, error)"
                " VALUES (?, ?, ?, 'queued', 0, '', 0, ?, ?, '', '') ON CONFLICT DO NOTHING",
                (job_id, repo, root, now, now),
            )
            return bool(cur2.rowcount)

    def job_claim(self, job_id: str, worker: str, lease_s: float, max_attempts: int) -> dict[str, Any] | None:
        """Take a job if it is queued, or running with an expired lease (its worker died). Atomic."""
        now = time.time()
        with self.tx() as cur:
            cur2 = self._exec(
                cur,
                "UPDATE jobs SET state = 'running', worker = ?, lease_until = ?, attempts = attempts + 1, updated = ?"
                " WHERE id = ? AND attempts < ? AND (state = 'queued' OR (state = 'running' AND lease_until < ?))",
                (worker, now + lease_s, now, job_id, max_attempts, now),
            )
            if not cur2.rowcount:
                return None
            row = self._exec(cur, "SELECT id, repo, root, attempts FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return {"id": row[0], "repo": row[1], "root": row[2], "attempts": int(row[3])}

    def job_heartbeat(self, job_id: str, worker: str, lease_s: float) -> bool:
        with self.tx() as cur:
            cur2 = self._exec(
                cur,
                "UPDATE jobs SET lease_until = ?, updated = ? WHERE id = ? AND worker = ? AND state = 'running'",
                (time.time() + lease_s, time.time(), job_id, worker),
            )
            return bool(cur2.rowcount)

    def job_finish(self, job_id: str, worker: str, state: str, result: dict[str, Any] | None = None, error: str = "") -> bool:
        with self.tx() as cur:
            cur2 = self._exec(
                cur,
                "UPDATE jobs SET state = ?, result = ?, error = ?, updated = ? WHERE id = ? AND worker = ? AND state = 'running'",
                (state, json.dumps(result or {}), error[:500], time.time(), job_id, worker),
            )
            return bool(cur2.rowcount)

    def job_requeue(self, job_id: str, worker: str) -> bool:
        """Give a job back after a failed attempt; only its current holder can (a worker that lost its lease cannot)."""
        with self.tx() as cur:
            cur2 = self._exec(
                cur,
                "UPDATE jobs SET state = 'queued', worker = '', updated = ? WHERE id = ? AND worker = ? AND state = 'running'",
                (time.time(), job_id, worker),
            )
            return bool(cur2.rowcount)

    def job_release_expired(self, job_id: str, now: float) -> bool:
        """Put a running job whose lease expired (its worker died) back to ``queued``. Atomic."""
        with self.tx() as cur:
            cur2 = self._exec(
                cur,
                "UPDATE jobs SET state = 'queued', worker = '', updated = ? WHERE id = ? AND state = 'running' AND lease_until < ?",
                (time.time(), job_id, now),
            )
            return bool(cur2.rowcount)

    def job_retry(self, job_id: str) -> bool:
        """``failed`` -> ``queued`` with the attempt count reset; nothing else can be retried."""
        with self.tx() as cur:
            cur2 = self._exec(
                cur,
                "UPDATE jobs SET state = 'queued', attempts = 0, worker = '', error = '', updated = ? WHERE id = ? AND state = 'failed'",
                (time.time(), job_id),
            )
            return bool(cur2.rowcount)

    def jobs(self, *, state: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT id, repo, root, state, attempts, worker, lease_until, created, updated, result, error FROM jobs"
        args: tuple[Any, ...] = ()
        if state:
            sql += " WHERE state = ?"
            args = (state,)
        with self.tx() as cur:
            rows = self._exec(cur, sql + " ORDER BY created", args).fetchall()
        keys = ["id", "repo", "root", "state", "attempts", "worker", "lease_until", "created", "updated", "result", "error"]
        return [dict(zip(keys, r, strict=True)) for r in rows]

    # audit log ----------------------------------------------------------------------------------
    def audit(self, actor: str, action: str, payload: dict[str, Any]) -> str:
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self.tx() as cur:
            self._serialize(cur, 4202)
            row = self._exec(cur, "SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prev = (int(row[0]) + 1, row[1]) if row else (1, "0" * 64)
            ts = time.time()
            digest = hashlib.sha256(f"{prev}|{seq}|{ts:.6f}|{actor}|{action}|{body}".encode()).hexdigest()
            self._exec(cur, "INSERT INTO audit (seq, ts, actor, action, payload, prev, hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (seq, ts, actor, action, body, prev, digest))  # fmt: skip
        return digest

    def audit_log(self) -> list[dict[str, Any]]:
        with self.tx() as cur:
            rows = self._exec(cur, "SELECT seq, ts, actor, action, payload, prev, hash FROM audit ORDER BY seq").fetchall()
        return [
            {"seq": int(r[0]), "ts": float(r[1]), "actor": r[2], "action": r[3], "payload": r[4], "prev": r[5], "hash": r[6]} for r in rows
        ]

    def audit_verify(self) -> tuple[bool, int]:
        """(chain intact, number of entries); recomputes every hash."""
        prev = "0" * 64
        rows = self.audit_log()
        for r in rows:
            digest = hashlib.sha256(f"{prev}|{r['seq']}|{r['ts']:.6f}|{r['actor']}|{r['action']}|{r['payload']}".encode()).hexdigest()
            if r["prev"] != prev or r["hash"] != digest:
                return False, len(rows)
            prev = digest
        return True, len(rows)

    def close(self) -> None:  # pragma: no cover - overridden
        pass


class SQLiteStore(Store):
    def __init__(self, path: Path | str) -> None:
        super().__init__()
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._memory: sqlite3.Connection | None = None
        self.migrate()

    def _conn(self) -> sqlite3.Connection:
        if self.path == ":memory:":
            if self._memory is None:
                self._memory = sqlite3.connect(":memory:", check_same_thread=False)
            return self._memory
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def _serialize(self, cur: Any, key: int) -> None:
        if not cur.connection.in_transaction:
            cur.execute("BEGIN IMMEDIATE")  # take the write lock before reading the chain head

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
        if self._memory is not None:
            self._memory.close()
            self._memory = None


class PostgresStore(Store):
    placeholder = "%s"

    def __init__(self, dsn: str) -> None:
        super().__init__()
        import psycopg

        self._psycopg = psycopg
        self.dsn = dsn
        self._local = threading.local()
        self.migrate()

    def _conn(self) -> Any:
        conn = getattr(self._local, "conn", None)
        if conn is None or conn.closed:
            conn = self._psycopg.connect(self.dsn, connect_timeout=10)
            self._local.conn = conn
        return conn

    def _serialize(self, cur: Any, key: int) -> None:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (key,))  # API and workers migrate and audit concurrently

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


def open_store(url: str | None = None, *, home: Path | None = None) -> Store:
    """``postgresql://...`` -> PostgreSQL; anything else is a SQLite path (default ``.codebrief/codebrief.db``)."""
    if url and url.startswith(("postgresql://", "postgres://")):
        return PostgresStore(url)
    if url:
        return SQLiteStore(url)
    return SQLiteStore((home or Path.cwd()) / ".codebrief" / "codebrief.db")
