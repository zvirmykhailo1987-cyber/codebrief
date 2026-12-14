# ADR 0005: Cache per-file facts by git blob id and indexer version

Status: accepted

## Context

Re-indexing after a small edit or a branch switch should cost little. Timestamps lie (checkouts touch
files, clocks differ between machines); paths are not identity (the same file exists on two branches).

## Decision

* Each file's key is its **git blob id**, `sha1("blob <size>\0" + bytes)`, computed in Python (no git
  process; works on any folder). The same content anywhere, on any branch, in any repository on the
  machine, has the same key.
* The cache stores the parser's output (facts), keyed by `(blob, INDEXER_VERSION)`. Changing the parser
  changes `INDEXER_VERSION` and old facts are ignored, never misread.
* A **snapshot id** hashes the sorted `(path, blob)` list; an unchanged snapshot returns at once.
* Linking (cross-file resolution) always runs over all files' facts in memory: it is the part that a
  one-file change can affect anywhere, and it is fast compared with parsing.

## Consequences

* E4 (`evals/results/e4-incremental.json`): a branch switch to a version seen before parses nothing.
* `scripts/simulate.py` compares every fourth incremental re-index with a full index in an empty store;
  any difference would be a cache or linker bug (`evals/results/simulation.json`).
* The cache only grows; there is no eviction yet.
