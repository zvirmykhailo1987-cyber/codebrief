---
name: impact-check
description: Before editing a function, class or method, find what can break and the smallest set of tests to run. Use when the user asks to change, rename, fix or remove a symbol, or asks "what calls this", "what breaks if", "which tests cover".
---

# Impact check

Run this before the first edit to a symbol, not after.

1. Find the symbol. Call the MCP tool `symbol` with its name (or run `codebrief query def NAME`).
   If several match, pick the one in the file the user means; say which you picked.
2. Ask for its impact: MCP tool `impact` with the exact id from step 1
   (CLI: `codebrief impact NAME --json`).
3. Read the answer:
   - `tests` are the tests that reach the symbol through calls. Each has `conf`:
     1.0 means every edge on the path was resolved from imports, `self`, annotations or constructors;
     lower means at least one edge is a name match (`heuristic`). Treat < 0.5 as "maybe".
   - `dependents` is how many symbols can reach it. Large numbers mean a wide blast radius: say so.
4. Tell the user, in this order: the symbol (file:line), how many dependents, the tests to run
   (as `pytest path::test` ids), and which of them are only heuristic.
5. After the edit, run exactly those tests first. If they pass, run the full suite when it is cheap.

Limits to state when relevant: dynamic Python (getattr, callbacks, decorators that wrap) is not
always visible; the measured recall of this impact analysis is in the project's README (E2), not 100%.
Never claim the test list is complete.
