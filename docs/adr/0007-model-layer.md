# ADR 0007: Rules first; an optional model only where rules are unsure, with checked citations

Status: accepted

## Context

`codebrief review` produces a plan, impacted symbols, test gaps and a risk summary from the graph.
Some questions the rules cannot settle (a changed symbol reached only through heuristic edges). A
model can help there, but it must not be required, must not be trusted blindly and must not spend
money silently.

## Decision

* The pipeline is planner -> impact -> test-gap -> summary, all rules. The summary says `rules only`.
* An optional step asks a model **only** about symbols the rules flagged as unsure, with the symbol's
  code and its candidate callers as context.
* The answer is kept only if every citation (`path:line`) points to an existing line inside the
  repository (`llm.verify_citations`, through `safe_join`); otherwise it is dropped and the drop is shown.
* Providers: `FakeProvider` (tests), `CassetteProvider` (replays recorded answers keyed by the sha256
  of the prompt; the default), `AnthropicProvider` (only with `CODEBRIEF_MODEL=live` and a key in the
  environment). A `SpendCap` (`CODEBRIEF_MODEL_MAX_USD`, default 0.20) stops calls before the cap.
* A person approves or rejects each proposal in the console; decisions go to the hash-chained audit log.

## Consequences

* **The live provider has never been run** in this project (no keys were used). The tests and evals
  use fakes and cassettes only. Its cost estimate is a static per-token table.
* Nothing in the evals depends on a model.
