# Holdout format

The holdout **questions are not in this repository** (they belong to their author; only the scored
result is, in `evals/results/holdout-blind.json`). The corpora in `evals/` are a development set: the indexer
was improved while looking at their misses (see README, Limits). A fair test needs questions written
by someone who has not read codebrief's code. This page is everything that person needs.

## What to write

A folder with this layout:

```
my-holdout/
  questions.jsonl          one question per line (UTF-8, JSON Lines; blank lines and lines starting with # are ignored)
  projectA/                the source of a Python project, as it is (any layout: src/, flat, packages)
  projectB/
```

Each line of `questions.jsonl`:

```json
{"id": "a1", "repo": "projectA", "kind": "callers", "symbol": "src/pkg/core.py::Engine.run", "expected": ["src/pkg/cli.py::main", "src/pkg/api.py::Handler.post"]}
```

| field      | required | meaning |
|------------|----------|---------|
| `repo`     | yes | name of the sub-folder that holds the project |
| `kind`     | yes | `definition`, `callers`, `callees` or `tests` |
| `symbol`   | yes | the symbol asked about: `path::qualname`, path relative to the project folder with `/`, qualname as Python's `__qualname__` without `<locals>` noise for top-level code (`func`, `Class.method`, `outer.<locals>.inner`) |
| `expected` | yes | the true answer (see below); may be empty |
| `id`       | no  | your label for the question (default `q<line>`) |
| `depth`    | no  | for `callers` / `callees`: how many call steps (default 1) |
| `min_conf` | no  | for `tests`: drop answers below this confidence (default 0) |

`expected` by kind:

- `definition`: `["path:line"]`, the line of the `def` / `class` keyword (not a decorator).
- `callers`: the functions or methods that call `symbol` directly (depth 1), as `path::qualname`.
  A call from module level counts as nothing (there is no caller function).
- `callees`: the functions or methods of the same project that `symbol` calls directly.
  Calls into the standard library or third-party packages are not expected.
- `tests`: the pytest test ids whose run executes `symbol`, as `path::test_name` or
  `path::TestClass::test_name`. A parametrised id (`test_x[1-2]`) is counted once as `test_x`.

How to get honest answers: run the project's tests under a tracer (for example `sys.monitoring`
or `coverage --context=test`), or read the code by hand. Do not run codebrief to produce them.

## How it is scored

```
codebrief eval holdout path/to/my-holdout --out results.json
```

The command indexes each project into a temporary database (nothing is downloaded, no project code
is executed), answers every question and compares sets of `path::qualname` strings:

- per kind: recall (expected items found), precision (answered items that were expected), exact
  match rate, each with counts and 95% Wilson intervals;
- `symbol_not_found`: questions whose `symbol` codebrief could not locate (counted as all missed);
- `per_question`: what was missed and what was extra, up to 20 of each.

Exit code 0 on success, 2 when the folder does not follow this format (the message says which line).

## What makes a good holdout

- Projects codebrief has not seen (not more-itertools, toolz, click or neverthrow), permissively licensed.
- A mix of plain calls, methods through `self`, inheritance, decorators, callbacks and properties.
- Questions chosen before looking at codebrief's output, and kept even when they look hard.
- At least 50 questions per kind if you want intervals narrower than about ±0.14.
