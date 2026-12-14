# Demo

Everything below was run on 2026-12-05 against toolz 1.2.0 (fetched by `scripts/fetch_corpus.py`) on
Windows, Python 3.12. Output is copied as printed; long lines are cut where marked `...`.

## Index, twice

```text
$ codebrief index evals/.cache/src/toolz --repo toolz
toolz: 51 files (50 parsed, 0 reused from cache, 0 skipped, 0 with syntax errors) -> 570 symbols, 1294 edges in 154 ms
$ codebrief index evals/.cache/src/toolz --repo toolz
toolz: 51 files (0 parsed, 51 reused from cache, 0 skipped, 0 with syntax errors) -> 570 symbols, 1294 edges in 23 ms
```

## Who calls it, and how sure is that

```text
$ codebrief query callers merge_with --repo toolz
{"id": "toolz.curried.exceptions:merge_with", "kind": "function", "where": "toolz/curried/exceptions.py:8", ...
 "confidence": 1.0, "via": ["toolz.curried.exceptions:merge_with -[calls:resolved:module-attr]-> toolz.dicttoolz:merge_with"]}
{"id": "toolz.tests.test_dicttoolz:TestDict.test_merge_with", "kind": "method", "where": "toolz/tests/test_dicttoolz.py:37", ...
 "confidence": 1.0, "via": ["toolz.tests.test_dicttoolz:TestDict.test_merge_with -[calls:resolved:import]-> toolz.dicttoolz:merge_with"]}
...
$ codebrief query path toolz.tests.test_dicttoolz:TestDict.test_merge_with --to merge_with --repo toolz
toolz.tests.test_dicttoolz:TestDict.test_merge_with -[resolved:import] line 40-> toolz.dicttoolz:merge_with
```

## What to run after changing it

```text
$ codebrief impact toolz.dicttoolz:merge_with --repo toolz --limit 5
toolz.dicttoolz:merge_with: 6 tests reach it, 7 symbols in its reverse closure
  1.00  toolz/tests/test_curried.py:80  test_curried_namespace
  1.00  toolz/tests/test_curried.py:24  test_merge_with
  1.00  toolz/tests/test_curried.py:28  test_merge_with_list
  1.00  toolz/tests/test_dicttoolz.py:37  TestDict.test_merge_with
  1.00  toolz/tests/test_dicttoolz.py:49  TestDict.test_merge_with_iterable_arg
  ... 1 more (--limit)
```

`--json` adds `pytest_args` (`path::Class::test`) ready to pass to pytest.

## A context pack under a budget

```text
$ codebrief pack "how does curry handle keyword arguments" --budget 300 --repo toolz
# codebrief context pack - question: how does curry handle keyword arguments
# budget 300 tokens; every entry is path:line

## signatures (ranked)
toolz/functoolz.py:169  class curry
toolz/functoolz.py:197  def __init__(self, *args, **kwargs)
toolz/functoolz.py:120  def instanceproperty(fget=None, fset=None, fdel=None, doc=None, classval=None)

## bodies (ranked)
# toolz/functoolz.py:303-309
    def __call__(self, *args, **kwargs):
        try:
            return self._partial(*args, **kwargs)
        except TypeError as exc:
            if self._should_curry(args, kwargs, exc):
                return self.bind(*args, **kwargs)
            raise
...
```

## The hint Claude Code sees before a Grep

The `PreToolUse` hook, given the JSON Claude Code sends for `Grep` with pattern `def merge_with`:

```json
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "codebrief: `merge_with` is defined at
toolz/dicttoolz.py:43 (def merge_with(func, *dicts, **kwargs)); 5 direct callers (merge_with, test_curried_namespace,
TestDict.test_merge_with); 6 tests reach it. `merge_with` is defined at toolz/curried/exceptions.py:8 (...); 2 direct
callers (test_merge_with, test_merge_with_list); 2 tests reach it. MCP `neighbors`/`impact` give the full lists."}}
```

No `permissionDecision`: the Grep runs as asked. This was produced by piping the payload into
`codebrief hook pre-tool`, not inside a live Claude Code session.

## Console

```bash
codebrief serve                      # http://127.0.0.1:8165, the repositories in CODEBRIEF_DB
CODEBRIEF_DEMO=1 codebrief serve     # each visitor gets a synthetic "ledger" repository of their own
```

Pages: repositories; a repository's hubs, test reach and edge reasons; search; a symbol with its
caller/callee graph (solid = resolved, dashed = guessed; slider filters by confidence); context pack;
review (paste a diff or upload a .diff; approve or reject each proposal); audit log with chain check.
In demo mode a visitor can also upload a zip of Python/TS sources (2 MB, 5 per session).

## Review of a change

```bash
codebrief review main..HEAD          # or a path to a unified diff file
```

Rules only: changed symbols, impacted symbols with their best test path, changed symbols no test
reaches, symbols reached only through guessed edges, risk (low/medium/high) and proposals (run these
tests, add a test for X, check callers of Y). `--model` asks the optional model about the unsure
symbols, from the recorded cassette unless `CODEBRIEF_MODEL=live`.

## The service

```bash
docker compose up -d --build --scale worker=2
curl -s -X POST localhost:8165/api/jobs -H 'content-type: application/json' -d '{"path": "/repos/shop", "repo": "shop"}'
curl -s localhost:8165/api/jobs
python scripts/e2e_check.py --compose   # does the above, kills the worker holding the job, checks recovery
docker compose down -v
```

Repositories are mounted read-only from `CODEBRIEF_REPOS` (default `./tests/fixtures`).
