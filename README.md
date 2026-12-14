# codebrief

**A code graph for Claude Code that measures how often it is right.** Before an edit it answers *what
calls this, what can break, which tests to run* and hands the agent a cited context pack under a token
budget; every edge says whether it was resolved or guessed, and the evals score it against what the
code actually did at runtime.

Local-first: a CLI, a 4-tool MCP server, a Claude Code plugin (skills, subagents, hooks), a web
console, and an optional multi-repository service (API + workers + PostgreSQL + Redis). Python via
`ast`, TypeScript/JavaScript via tree-sitter. Nothing leaves the machine; no model is needed.

## Results

Three real Python projects, pinned by tag and tarball sha256
([`evals/corpus/corpora.json`](evals/corpus/corpora.json)): more-itertools v11.2.1, toolz 1.2.0,
click 8.5.1. Ground truth comes from running each project's own test suite, not from another static
tool. 95% Wilson intervals in brackets. Every number below is in the linked file. CI recomputes E1-E5
from the committed ground truth (`codebrief eval --verify`); the blind holdout is not recomputed in CI,
because its questions belong to their author and are not in this repository.

**Read this first:** these three projects are a *development* set. The indexer was improved while
looking at them, so the numbers are optimistic for unseen code. The two blind holdouts below are the
fairer number.

### Blind holdout: unseen projects, questions by an independent author ([`holdout-blind.json`](evals/results/holdout-blind.json))

273 questions on cachetools 8.0.5 and tabulate 0.10.0 (MIT), written in the
[`HOLDOUT_FORMAT.md`](evals/HOLDOUT_FORMAT.md) format by an author who saw only that file, never this
code. Answers come from tracing each project's test suite plus reading the call sites by hand. The
indexer was **not** changed after seeing these results. One scorer bug was fixed: callers inside test
classes were written as `Class::method` instead of the documented `Class.method`, so correct answers
counted as misses (callers recall was 32.2% before that fix, 54.1% after; the regression test is
`tests/test_holdout.py::test_test_method_callers_use_dotted_qualname`).

| kind | questions | recall | precision | exact answer |
|---|---|---|---|---|
| definition | 64 | 100% [94.3-100] | 100% [94.3-100] | 64/64 |
| callers | 72 | 54.1% [49.2-58.8] (220/407) | 75.1% [69.8-79.7] | 38/72 |
| callees | 82 | 61.2% [54.6-67.3] (137/224) | 88.4% [82.4-92.5] | 49/82 |
| tests that run it | 55 | 36.7% [33.6-40.0] (316/861) | 15.9% [14.3-17.5] | 2/55 |

What it says: definitions are exact; call answers are usually right when given but miss about 40-45%
of the true edges (dynamic dispatch through cache subclasses, callbacks, properties: the author's
conventions in its notes count these as calls); the "which tests run this" answer is the weak spot on
unseen code, finding about a third of the tests while also listing many that do not.

**After reading these misses** one real bug was fixed: a test method defined on a mixin or base class
runs under each collected subclass (`tests/test_cached.py::DictTest::test_decorator_typed`), but
codebrief named the mixin, which pytest never collects. `impact` now returns pytest ids with inherited
tests expanded (`tests/test_query.py::test_inherited_test_methods_expand_to_collected_subclasses`).
Rescored ([`holdout-v1-rescored.json`](evals/results/holdout-v1-rescored.json), **no longer blind**
because the fix came from looking at it): tests recall 36.7% -> 37.3%, precision 15.9% -> 15.8%; other
kinds unchanged. Most of the gap is not ids: static reachability lists every test that *could* reach a
function through a central entry point (`tabulate()` reaches `_padboth` from 274 tests; 27 execute it).

### Second blind holdout: two more unseen projects ([`holdout-v2-blind.json`](evals/results/holdout-v2-blind.json))

225 questions on marshmallow 4.4.0 (MIT; metaclass, field hierarchy, decorator hooks) and mistune 3.4.0
(BSD-3-Clause; renderer and plugin registries dispatched by name), written later by a new author under
the same rules, who again saw only the format file. Scored once, with the code as it was after the v1
rescoring; nothing was changed after seeing it.

| kind | questions | recall | precision | exact answer |
|---|---|---|---|---|
| definition | 52 | 100% [93.1-100] | 100% [93.1-100] | 52/52 |
| callers | 62 | 81.4% [75.5-86.1] (166/204) | 93.3% [88.6-96.1] | 41/62 |
| callees | 61 | 41.7% [36.1-47.4] (120/288) | 82.8% [75.8-88.0] | 31/61 |
| tests that run it | 50 | 28.3% [25.5-31.3] (255/901) | 9.0% [8.0-10.1] | 5/50 |

It confirms the shape of v1 and is worse where code dispatches at runtime. Callees miss more than half
the true edges (marshmallow 33% recall: fields and hooks are called through the schema's metaclass
tables and `getattr`). The tests answer splits by project: marshmallow 59% recall but 9% precision
(central `Schema.load` reaches almost everything), mistune 4% recall, because its test methods are
created at import time with `setattr` from fixture files, so no static reader sees them. Treat the
test-impact list as "tests that can reach this", not "tests that run it".

### E1: static call edges vs calls observed at runtime ([`e1-callgraph.json`](evals/results/e1-callgraph.json))

Runtime edges recorded with `sys.monitoring` while each suite ran. Precision is over edges whose caller ran.

| | more-itertools | toolz | click | pooled |
|---|---|---|---|---|
| **codebrief** recall | 75.4% [73.0-77.6] | 51.0% [47.1-54.9] | 53.1% [51.6-54.7] | **57.9%** [56.7-59.2] |
| **codebrief** precision | 93.2% [91.5-94.6] | 81.7% [77.5-85.2] | 93.7% [92.6-94.6] | **92.3%** [91.4-93.1] |
| naive name match, recall | 63.6% | 43.1% | 52.4% | 53.9% [52.7-55.2] |
| naive name match, precision | 78.0% | 33.7% | 25.3% | 31.7% [30.8-32.6] |

About 4 in 10 runtime call edges are missed: dynamic dispatch (callbacks, dict lookups, objects passed
in untyped) is invisible to a static reader. Runtime edges into lambdas and class bodies are not
scored (counted in the file).

### E2: which tests break when a function breaks ([`e2-mutation-impact.json`](evals/results/e2-mutation-impact.json))

20 sampled functions per project; `raise RuntimeError` inserted at the top of each, the whole suite
run; tests that newly fail are the true impact. Of 60 mutants, 54 broke at least one test and are
scored; 4 broke none and 2 timed out.

| pooled, 54 mutants | recall (failing tests found) | precision | mutants with ≥1 failing test selected | share of suite skipped |
|---|---|---|---|---|
| **codebrief impact** | **23.2%** [20.8-25.8] (252/1087) | **34.6%** [31.2-38.1] | **72.2%** [59.1-82.4] | 97.0% |
| codebrief, `min_conf=0.5` | 22.2% | 48.1% | 70.4% | 97.9% |
| tests in the module's test file | 19.4% | 2.2% | 72.2% | 70.0% |
| tests that mention the name (grep) | 12.2% | 32.7% | 66.7% | 98.4% |
| run everything | 100% | 4.1% | 100% | 0% |

Per project the picture differs a lot: more-itertools 83.6% recall at 90.3% precision, toolz 71.4% /
65.8%, **click 10.2% / 17.1%**. click's tests drive commands through a test runner and decorators that
register callbacks at runtime; static impact barely sees that. The pooled number is dominated by
click's 883 failing tests. Do not use codebrief's test list as the only gate on a project like click;
use it to order tests, and run the rest later.

### E3: navigation questions answered within a token budget ([`e3-token-economy.json`](evals/results/e3-token-economy.json))

114 questions built from the runtime ground truth (who calls X, what breaks if X changes, where is X);
each policy's output is cut to the budget with the same counter; *answered* = the expected names and
files appear in it.

| pooled, 114 questions | 1 000 tokens | 2 000 tokens | 4 000 tokens |
|---|---|---|---|
| **codebrief context pack** | **70.2%** [61.2-77.8] | **75.4%** [66.8-82.4] | **79.8%** [71.5-86.2] |
| Graphify `query_graph` (graphifyy 0.9.126) | 44.7% | 50.9% | 51.7% |
| scripted grep-then-read agent | 29.8% | 30.7% | 32.5% |
| aider-style repo map (signatures ranked by PageRank) | 15.8% | 17.5% | 33.3% |

The grep agent is a script, not a model; the check is a string match, not a judgement of whether a
model would use what it was given. Partly circular: the "where" questions are answered by definitions,
which codebrief indexes by construction. The check counts recall only, not how much noise came with
it. The grep agent is a weak baseline: an independent review found that a simple graph-free listing
(grep the name, then list every symbol with `path:line` in the matching files) scores in the
Graphify range under this check. That baseline is not yet in the results file; until it is, read the
gap to Graphify and to grep as an upper bound. At 8 000 tokens (in the file) the repo map reaches 62%
against codebrief's 82%.

### E4: re-indexing cost (click, real branch switch) ([`e4-incremental.json`](evals/results/e4-incremental.json))

| step (91 files) | files parsed | reused from cache | best of 3, ms |
|---|---|---|---|
| full build, empty cache | 87 | 0 | 513 |
| nothing changed | 0 | 91 | 35 |
| one file edited | 1 | 90 | 235 |
| switch 8.5.1 -> 8.4.2 (63 files) | 27 | 36 | 431 |
| switch back to 8.5.1 | 0 | 91 | 255 |

Timings on one Windows laptop with other work running (the three runs per step differ up to 2.8x;
all are in the file). CI compares the parsed/reused counts, not the milliseconds. Linking is global,
so an edit still costs a link pass. Files whose bytes repeat another file in the same run (empty
`__init__.py` files, for example) are counted neither as parsed nor as reused, which is why 87 + 0 is
less than 91 in the first row.

### E5: what the MCP server adds to every turn ([`e5-mcp-footprint.json`](evals/results/e5-mcp-footprint.json))

| | tools | tool-list tokens |
|---|---|---|
| **codebrief** | 4 | **575** (budget 600, enforced by a test) |
| Graphify MCP server | 13 | 3 200 |

### Also measured

* **TypeScript indexer** ([`ts-index.json`](evals/results/ts-index.json)), neverthrow v8.2.0: 12 files,
  0 parse errors, 212 symbols, 117 jest tests found as symbols; 32.7% of 966 call edges resolved
  exactly; the rest are name matches (631 to several same-named candidates, 19 to a unique name),
  because codebrief infers no TypeScript types for method receivers; 47 of 69 source functions reached by at least one test. **Structural only: there is
  no runtime ground truth for TypeScript here.**
* **A month of a five-person team** ([`simulation.json`](evals/results/simulation.json)), synthetic
  seeded edits on toolz: 241 edits, 100 branch switches, 100 reviews; 85 incremental re-indexes
  compared with a full index of the same tree: **0 differences**, 0 errors. Branch switches parsed 0
  files (3 800 reused).
* **Under load** ([`load-check.json`](evals/results/load-check.json), `scripts/load_check.py`): a live
  server process on click (2 046 symbols), 8 clients mixing symbols/neighbors/impact/pack for 20 s while
  another process re-indexed the repository every 2 s: 298 requests, **0 errors**, 6 re-indexes, readers
  always saw the newest snapshot; p50 211 ms, p95 2.6 s (context packs dominate; one busy laptop, so
  read the latency as an order of magnitude). PageRank was made 2-2.4x faster for this, with the same
  floats bit for bit (`tests/test_query.py::test_fast_pagerank_is_bit_for_bit_the_reference`).
* **Injected bugs** ([`mutation-check.json`](evals/results/mutation-check.json)): 32 deliberate bugs
  in codebrief itself (budget overrun, missing redaction, CSRF off, zip links accepted, retry forever,
  ...), **32 caught** by the test suite. The first run caught 24; the 8 holes were closed with new tests.

## Compared with other approaches

| | codebrief | Graphify | repo map (aider-style) | grep + read |
|---|---|---|---|---|
| answered at 2 000 tokens (E3) | **75.4%** | 50.9% | 17.5% | 30.7% |
| says which edges are guesses | yes, per edge | no | n/a | n/a |
| impact -> tests, scored against real failures | yes (E2) | not measured here | no | grep baseline in E2 |
| MCP tool-list tokens (E5) | **575** | 3 200 | n/a | n/a |
| incremental re-index | per-file blob cache | its own `update` | rebuilt | nothing to build |
| needs a model | no | no (for code) | no | the agent |

Graphify does more than this table shows (documents, communities, PR triage); only the overlap was
measured, on its code graph with no model. Its own token budget is applied by Graphify, then cut with
the same counter as everyone else.

## Use it with Claude Code

```bash
pip install -e .                                   # puts `codebrief` on PATH (Python 3.12+)
codebrief index /path/to/repo                      # ~0.5 s for ~100 files; later runs reuse the cache
codebrief doctor                                   # PATH, store, this folder's index and freshness, MCP tools
```

Inside Claude Code:

```
/plugin marketplace add /path/to/codebrief
/plugin install codebrief@codebrief
```

The plugin brings:

* **MCP server** (`codebrief mcp`): `symbol`, `neighbors`, `impact`, `context`, all read-only, re-indexing
  changed files before answering.
* **Skills**: `impact-check` (before editing a symbol), `safe-refactor` (plan, impact, minimal tests,
  edit, verify), `architecture-brief` (an ADR-style map from the graph).
* **Subagents**: `impact-reviewer`, `test-gap-finder`, `architect`. Their instructions are read-only,
  but they have `Bash` (to call the `codebrief` CLI), so nothing technically stops a write.
* **Hooks**: `SessionStart` re-indexes the project, but only a folder that looks like one (`.git`,
  `pyproject.toml`, `package.json`, ...; never the home folder or a drive root; `CODEBRIEF_AUTO_INDEX=off`
  turns it off). `PreToolUse` on Grep/Glob/Read adds a one-line hint ("`merge_with` is defined at
  toolz/dicttoolz.py:43 ...; 5 direct callers ...; 6 tests reach it") as extra context. It never blocks or
  rewrites a tool call and always exits 0; `CODEBRIEF_HINTS=off` silences it. If `codebrief` is not on
  PATH the hooks say so once at session start and otherwise do nothing.
* **Test ids you can run**: `impact` answers with pytest node ids; a test inherited from a mixin is listed
  under every subclass pytest collects.

How this is tested: the MCP server is started exactly as `plugin/.mcp.json` says and driven over stdio
by the official MCP client (`tests/test_mcp_stdio.py`); the hook commands from `hooks.json` run in a real
POSIX shell with and without `codebrief` on PATH (`tests/test_plugin.py`). It has **not** been run inside
a live Claude Code session.

## Quickstart without Claude Code

```bash
codebrief query callers merge_with                 # with confidence and the edge that proves it
codebrief impact toolz.dicttoolz:merge_with        # tests that reach it, best path first
codebrief pack "how does curry handle keyword arguments" --budget 2000
codebrief review main..HEAD                        # rules-only: plan, impact, test gaps, risk
codebrief serve                                    # console on http://127.0.0.1:8165
CODEBRIEF_TOKEN=... codebrief serve --host 0.0.0.0 # shared: sign-in form, API wants a Bearer token
CODEBRIEF_DEMO=1 codebrief serve                   # demo: a synthetic repo per visitor
docker compose up -d --build --scale worker=2      # API + workers + PostgreSQL + Redis
```

Real output on toolz is in [`docs/DEMO.md`](docs/DEMO.md).

## Architecture

```
scan (blob ids) -> cache by (blob, indexer version) -> parse per file (ast | tree-sitter)
  -> link globally (every edge: resolved|heuristic + reason) -> store (SQLite WAL | PostgreSQL)
  -> query / impact / pack / review -> CLI, MCP, hooks, console, JSON API, workers
```

Details: [`docs/DESIGN.md`](docs/DESIGN.md). Decisions: [`docs/adr/`](docs/adr/) (storage, parsers, edge
confidence, job queue, cache keys, MCP tool budget, model layer).

## Reproduce

```bash
pip install -c requirements.lock -e ".[dev]"
python scripts/fetch_corpus.py && python scripts/setup_graphify.py
codebrief eval --verify e1 e2 e3 e5 e4            # recompute from committed ground truth, compare
codebrief eval collect e1 e2                       # re-record ground truth (runs the suites; slow)
python scripts/mutation_check.py                   # every injected bug must fail a test
python scripts/simulate.py                         # month of a team; incremental == full index
python scripts/e2e_check.py [--compose]            # live server / compose stack with a worker killed
python scripts/load_check.py [--write]             # 8 clients + re-index every 2 s against a live server
```

## Limits

* **Dev set numbers are optimistic.** On two blind holdouts (see Results) call recall is 42-81% and
  the test-impact answer finds 28-37% of the tests with 9-16% precision; tests generated at runtime
  (`setattr`, fixture files) are invisible.
* **Static only.** Callbacks, registries, `getattr`, dependency injection and untyped objects passed
  around are missed or guessed. E2 on click shows how badly that can go.
* **Heuristic edges are guesses**, weighted 0.5 (unique name) or 0.25 (ambiguous name). The weights were
  set by reasoning, not fitted ([ADR 0003](docs/adr/0003-edge-confidence.md)); they are not probabilities.
* **Token counts are approximate** (`tokens.py`: a fixed rule, not a real tokenizer); every policy is
  counted the same way, but absolute numbers were not checked against a real tokenizer.
* **TypeScript**: no type inference, no `node_modules`, no path aliases from `tsconfig`. Measured
  structurally only. The TS tests run on Windows and in the Docker image (Linux), and both reproduce
  the committed `ts-index.json`.
* **Review is rules only.** The optional model step has only been run with fakes and recorded answers;
  the live provider has **never been called** (no keys were used). Its citations are checked against
  real file lines before an answer is kept.
* **Not run inside a live Claude Code session.** The MCP server and hook commands are exercised as
  separate processes the way Claude Code starts them (see "Use it with Claude Code"); skills and
  subagents are checked only as text (every command and tool they name exists).
* **Console sign-in is one shared token** (`CODEBRIEF_TOKEN`), not user accounts; `serve` refuses a
  non-loopback address without it. No cache eviction; one machine was used for every timing.

## Privacy and security

Reads repositories, never writes to them; the store lives outside them. No network calls at runtime
(the eval scripts download the pinned corpora). Secrets are redacted (key shapes, private keys, JWTs,
URL passwords, `password = "..."` literals) from packs, MCP answers and the console. Uploads in demo
mode are confined to a per-visitor temporary folder; zip traversal, links and bombs are rejected. The
container runs as uid 10001 with a read-only filesystem. The console answers only loopback host
names unless `CODEBRIEF_ALLOWED_HOSTS` adds more (DNS rebinding); with `CODEBRIEF_TOKEN` every page
and API call needs the token (cookie after the sign-in form, or `Authorization: Bearer`). The demo
limits requests per address and, separately, how many new visitor workspaces one address can create
(each is a folder, a synthetic repository and an index). Index jobs never replace a repository indexed
from another folder unless asked (`"replace": true`); a failed job can be retried
(`POST /api/jobs/{id}/retry`). The audit log is hash-chained: editing or deleting one entry breaks the chain, but someone with
write access to the database could rewrite the whole chain; nothing enforces append-only storage.

## Licence

MIT, (c) 2026 Mykhailo Zvir. IBM Plex fonts: SIL Open Font License 1.1. Icons: Lucide, ISC
([`src/codebrief/static/fonts/LICENSE-FONTS.txt`](src/codebrief/static/fonts/LICENSE-FONTS.txt)). Evaluation
corpora are fetched, not vendored; their licences are listed in `evals/corpus/corpora.json`.
