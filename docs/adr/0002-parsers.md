# ADR 0002: Python's own `ast` for Python, tree-sitter for TypeScript/JavaScript

Status: accepted

## Context

The graph is only as good as the facts extracted per file: definitions, imports, call sites with the
enclosing scope, attribute access, annotations, decorators, test markers.

## Decision

* **Python: the standard library `ast`.** Exact for the language version that runs codebrief, no
  native dependency, and every node carries line and end line. A file that does not parse still yields
  a module node with the error recorded (it is never silently dropped).
* **TypeScript, TSX, JavaScript: tree-sitter** (`tree-sitter-typescript`, `tree-sitter-javascript`).
  Error-tolerant: a file with a syntax error keeps the definitions that parsed and is marked `partial`.
  No TypeScript compiler, no type checker, no `node_modules` resolution: relative imports, index files,
  `.js` written for `.ts` sources, re-exports and `export *` are resolved by codebrief's own linker.

Parsing is per file and depends only on the file's bytes; linking (resolving names across files) is a
separate global step (`link.py`, `tsindex._TSLinker`). That split is what makes the blob cache possible
(ADR 0005).

## Consequences

* Python resolution understands what `ast` shows plus a light type flow (annotations, constructor
  assignments, return annotations); it does not run a type checker. Dynamic dispatch through dicts,
  `getattr`, callbacks registered at runtime is missed (see E1/E2 recall in the README).
* tree-sitter ships a native extension. On the machine this was built on, an application-control policy
  blocks loading it, so the TypeScript tests and the TS report run on Linux (Docker image, CI); they
  are skipped where the extension cannot load and the indexer reports `tree-sitter is not available`
  instead of failing.
