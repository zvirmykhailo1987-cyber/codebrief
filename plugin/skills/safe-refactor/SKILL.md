---
name: safe-refactor
description: Plan and carry out a refactor in small verified steps - plan, impact, minimal test list, edit, verify. Use when the user asks to refactor, extract, rename, move or split code, or to change a signature used in many places.
---

# Safe refactor

Plan -> impact -> minimal tests -> edit -> verify. One symbol at a time.

1. Plan. State the end state in one sentence and list the symbols that change.
2. Impact, per symbol: MCP tool `impact` (CLI `codebrief impact NAME --json`).
   Also list its direct callers with MCP tool `neighbors` (`direction` "callers", `depth` 1): every caller
   whose call must change is part of the plan. Heuristic callers (`conf` < 1) must be opened and checked.
3. Minimal test list: the union of the `tests` from step 2, as pytest ids. Run it BEFORE editing: it must
   pass, otherwise stop and tell the user the baseline is red.
4. Edit the smallest step that keeps the code working (for a rename: add the new name, move callers,
   remove the old one).
5. Verify: run the minimal test list again. Then `codebrief index .` and re-run step 2 for the changed
   symbols; a caller that still points at the old symbol is a missed call site.
6. Use `codebrief review BASE..HEAD` (rules only) on the finished change and show the user its test-gap
   section: changed functions that no test reaches.

Never delete code whose callers you could not see; say what was not verified.
