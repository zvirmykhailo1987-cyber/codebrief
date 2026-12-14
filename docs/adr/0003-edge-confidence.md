# ADR 0003: Every edge says how it was resolved; confidence multiplies along a path

Status: accepted

## Context

A static call graph of a dynamic language is wrong in both directions. Users (people and agents) need
to know which answers are solid before they skip a test or trust a caller list.

## Decision

Each edge has `conf` (`resolved` or `heuristic`) and a `reason` (for example `import`, `self-method`,
`attr-type`, `constructor`, `super`, `override`, `unique-name`, `ambiguous-name`, `passed-as-value`).
`model.REASON_WEIGHT` maps reasons to a weight in (0, 1]; a path's confidence is the product of its
edge weights, and impact keeps the best path to each symbol.

The weights were fixed by reasoning about what each rule can get wrong, **before** looking at the
evaluation numbers, and were not tuned on the corpora:

* 1.0: the target is named exactly (import binding, local definition, `self.` method on the class or an
  ancestor, constructor, decorator, property).
* 0.85-0.9: the target comes from a type the code states (parameter or attribute annotation, return
  annotation, pytest fixture).
* 0.7: an override reached through its base method (the caller may hold another subclass).
* 0.5: a name that exists exactly once in the repository, or a function passed as a value.
* 0.25: a name defined several times; one edge to each candidate.

## Consequences

* The console, the CLI and MCP answers show confidence and reason next to every caller and test.
* `--min-conf` gives a second operating point; E2 reports `min_conf=0.5` as a fixed alternative, not a
  tuned one.
* The weights are a heuristic, not calibrated probabilities. E1's `by_reason` table shows how often
  each reason was observed at runtime; recalibrating them on that table would make E1 circular.
