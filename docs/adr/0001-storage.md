# ADR 0001: SQLite (WAL) on a laptop, PostgreSQL for the shared service, one schema

Status: accepted

## Context

codebrief runs in two shapes. On a developer machine it is a CLI, an MCP server and hooks that start
and stop many times a day; nothing should need to be installed or kept running. In a team it is an
API with workers that index many repositories, where several processes write at once.

## Decision

One `Store` class with a single SQL schema and two backends (`src/codebrief/store/__init__.py`):

* `SQLiteStore` (default, `~/.codebrief/codebrief.db`): WAL journal, `BEGIN IMMEDIATE` for the few
  read-modify-write sections, so a hook and the MCP server can read while an index is written.
* `PostgresStore` (`CODEBRIEF_DB=postgresql://...`, psycopg 3): the same statements with `?` mapped
  to `%s`; transaction-scoped advisory locks (`pg_advisory_xact_lock`) serialise schema migration
  and audit-chain appends across processes.

The store lives outside the repository being indexed, so indexing never writes into the code it reads.
A snapshot (files, nodes, edges, errors) is replaced in one transaction; readers see the old graph or
the new one, never half of each.

## Consequences

* The same tests run against both (`tests/test_postgres.py` is skipped unless `CODEBRIEF_TEST_PG` is set;
  CI runs it with a PostgreSQL service).
* No ORM and no migrations framework: `CREATE TABLE IF NOT EXISTS` plus a schema version row. Fine at
  this size; a real migration tool is needed once the schema changes after release.
* The whole graph of a repository is loaded into memory for queries (tens of MB for ~100k edges). A
  repository much larger than that needs paged queries in SQL instead.
