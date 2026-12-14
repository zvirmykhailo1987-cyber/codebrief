---
name: architecture-brief
description: Write an ADR-style map of a repository from its code graph - modules, entry points, hubs, layers, test coverage by area. Use when the user asks to explain, onboard onto, document or review the architecture of a codebase.
---

# Architecture brief

The brief is built from the graph, not from guessing: every claim cites `path:line`.

1. Make sure the repo is indexed and fresh: `codebrief index .` (fast when nothing changed).
2. Collect facts:
   - entry points and hubs: MCP tool `context` with the question "main entry points and most called functions",
     budget 4000;
   - for each hub (the 5-8 most cited symbols): MCP tool `neighbors` with `direction` "callers" and "callees";
   - the test reach of each hub: MCP tool `impact`.
3. Write the brief as an ADR-style document with these sections:
   - Context: what the code does, in two sentences, from module docstrings.
   - Structure: modules grouped into layers (who imports whom), with `path:line` for each hub.
   - Key flows: 2-3 call paths (`codebrief query path A --to B`) that carry the main behaviour.
   - Decisions visible in the code (storage, frameworks, extension points), each with a citation.
   - Risks: hubs with many dependents and few tests (`impact` shows `tests_total`).
   - Unknowns: anything the graph marks heuristic or cannot see (dynamic dispatch, plugins).
4. Propose the document to the user; write it to a file only when they say where.
