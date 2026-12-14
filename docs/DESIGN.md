# Design

codebrief turns a repository into a call graph that says how sure it is about every edge, and keeps it
fresh cheaply enough that an agent can ask it before every edit. Decisions with alternatives are in
[`docs/adr/`](adr/).

## Pieces

```
                          +---------------------------- one process per use, no daemon -------------------------+
 repository (read-only)   |                                                                                     |
  *.py *.ts *.tsx *.js -->| walk.scan        blob id per file (git's sha1), skip rules, size limit, no symlinks   |
                          |   |                                                                                 |
                          |   v                                                                                 |
                          | cache lookup     facts by (blob, INDEXER_VERSION)  ----- hit: no parse              |
                          |   | miss                                                                            |
                          |   v                                                                                 |
                          | parse            pyindex (ast) | tsindex (tree-sitter)    per file, pure            |
                          |   |                                                                                 |
                          |   v                                                                                 |
                          | link             link.py (Python) + _TSLinker (TS/JS)     global, in memory         |
                          |   |              every edge: kind, conf (resolved|heuristic), reason, line         |
                          |   v                                                                                 |
                          | store            SQLite WAL  |  PostgreSQL     one snapshot replaced atomically     |
                          +---+---------------------------------------------------------------------------------+
                              |
        +---------------------+----------------------+--------------------+-----------------+
        v                     v                      v                    v                 v
   query.Engine          pack.build             review               mcp_server          hooks
   find, callers,        personalised PageRank  planner -> impact    4 read-only tools   SessionStart: re-index
   callees, impact,      from question seeds,   -> test-gap ->       < 600 schema tokens PreToolUse Grep/Glob/Read:
   path                  signatures then        summary (rules);                         a hint, never a block
                         bodies, redacted,      optional model step
                         hard token budget      with checked cites
        |                     |                      |
        +----------+----------+----------------------+
                   v
       CLI (codebrief ...)      web console + JSON API (FastAPI, Jinja, one compiled TS script)
                                         |
                                         v  POST /api/jobs
                               jobs table (Postgres) <--- workers (claim with lease, heartbeat, reaper)
                                         ^                       ^
                                         +---- Redis: job ids ---+   (wake-up only; state lives in the table)
```

## Data model

* **Node**: module, class, function or method; id `module.path:Qual.name` (TS: `path/without/ext:Name`),
  file, first/def/end lines, signature, docstring, `is_test`.
* **Edge**: `calls`, `refs` (a function passed as a value), `fixture` (pytest), `imports`, `inherits`,
  `overrides`, `contains`; each with `conf` and `reason`. Confidence of a path = product of edge
  weights ([ADR 0003](adr/0003-edge-confidence.md)).
* **Snapshot**: the sorted `(path, blob)` list hashed; a repository's graph is replaced as a whole.
* **Audit**: append-only rows, each with the sha256 of the previous row; the console shows whether the
  chain is intact.

## Resolution, in order of trust

Python: local definition, import binding (with re-exports through `__init__`), `self.`/`cls.` methods
through the MRO, `super()`, constructors (`Cls()` -> `Cls.__init__`), attributes typed by annotations or
by constructor assignment, return annotations, decorators, properties, dunder protocols (`len(x)` ->
`__len__`), pytest fixtures by parameter name. Only then heuristics: a name defined once in the
repository (0.5), a name defined several times (0.25 each). Calls on parameters that are themselves
callables (`notify(x)`) produce no edge.

TypeScript/JavaScript: named, default and namespace imports, `require`, re-export chains and `export *`,
relative modules with `.js`->`.ts` and `index` files, `this.`/`super.` through `extends`, static methods,
`new` -> constructor, jest/vitest `describe`/`it`/`test` blocks as test symbols. Then the same two
heuristics.

## Impact and tests

`impact(X)` walks callers backwards (best-first on confidence), including callers of base methods
when X overrides them, and returns every reachable symbol with its best path. Tests are reported as
pytest node ids: a test method defined on a mixin or base class is expanded to every subclass pytest
would collect (`Test*` names or unittest `TestCase` subclasses) that does not override it. Tests among them are the
answer to "what should I run"; each comes with the path that reaches X, so a person can judge a 0.25
edge. A class's impact includes its methods.

## Context packs

`pack.build(question, budget)`: seeds are symbols whose names match words of the
question (paths and docstrings are not searched yet); personalised PageRank from the seeds over the call graph ranks the rest. The pack is filled
with one `path:line signature` line per symbol (up to 35% of the budget), then whole bodies in rank
order while they fit. PageRank runs over integer-indexed adjacency lists cached on the graph, adding
the same terms in the same order as a plain dict implementation, so ranks are bit-for-bit identical
(a test keeps the dict version as its oracle). Every body passes through secret redaction. It never exceeds the budget
(property-tested with Hypothesis). Token counts use one approximate counter (`tokens.py`) for every
policy compared, so ratios are fair even where absolute counts are off.

## Console

Server-rendered Jinja, no framework, CSP `default-src 'none'` on every page. The symbol page draws its
caller/callee graph as SVG on the server; one TypeScript file (`web_ts/graph.ts`, compiled and
committed as `static/graph.js`, inlined with a `sha256-` CSP hash) adds the confidence slider, focus and
keyboard navigation. Without JavaScript the page still shows the graph and a working filter form.
Edges: **solid** = resolved, **dashed** = heuristic; arrow points from caller to callee. Light and dark
themes follow the system; the layout holds at 375 px.

Safety: Host-header allowlist (loopback names unless `CODEBRIEF_ALLOWED_HOSTS`), optional shared
token (`CODEBRIEF_TOKEN`: sign-in form sets an HMAC-derived cookie; the API takes `Authorization:
Bearer`), double-submit CSRF cookie on forms, JSON API requires `application/json`, per-IP rate limit,
request and upload size limits, zip extraction that rejects traversal, links, bombs and non-source
files, everything escaped by Jinja autoescape. Demo mode gives each visitor a synthetic repository in
their own temporary folder (LRU, 1 h TTL); every request counts against a per-address limit, and
creating a workspace has its own, tighter one (`CODEBRIEF_NEW_SESSIONS_PER_10MIN`, default 6), since a
client that drops cookies would otherwise make the server build one per request. Behind your own
reverse proxy, `CODEBRIEF_TRUST_PROXY=1` takes the address from the last `X-Forwarded-For` hop. Job
submission is disabled there.

## Worker service

See [ADR 0004](adr/0004-job-queue.md). Compose file: `api`, `worker` (scale it), `postgres`, `redis`; app
containers run as uid 10001 with a read-only root filesystem, `tmpfs /tmp`, all capabilities dropped and
`no-new-privileges`; repositories are mounted read-only under `/repos` and only paths under
`CODEBRIEF_ROOTS` can be enqueued.

## What is deliberately missing

Type inference beyond annotations; cross-language edges; indexing of third-party packages; a vector
index (names, paths and graph structure answer the questions measured here; semantic search would be a
separate, measured addition); user accounts in the console (one shared `CODEBRIEF_TOKEN` guards a
console reachable from other machines, and `serve` refuses a non-loopback address without it).
