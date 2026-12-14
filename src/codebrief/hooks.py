# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Claude Code hooks (wired in ``plugin/hooks/hooks.json``). They nudge; they never block.

    python -m codebrief.hooks session-start   incremental re-index of the project, one line of context
    python -m codebrief.hooks pre-tool        before Grep/Glob/Read: the graph's answer for that symbol/file

Both read the hook JSON on stdin and print hook JSON on stdout with ``additionalContext`` only - never a
``permissionDecision`` - and exit 0 on any error, so a broken index can never stop the session.
``CODEBRIEF_HINTS=off`` silences the PreToolUse hint.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from codebrief.indexer import index_repo
from codebrief.query import Engine
from codebrief.redact import redact
from codebrief.store import Store, open_store

_IDENT = re.compile(r"^(?:def\s+|class\s+)?([A-Za-z_][A-Za-z0-9_]{2,})\(?$")
_REGEX_NOISE = re.compile(r"\\b|\\s[*+]?|\\\(|[\^$]")


def _store() -> Store:
    return open_store(os.environ.get("CODEBRIEF_DB") or str(Path.home() / ".codebrief" / "codebrief.db"))


def _out(event: str, text: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": redact(text)[0][:1200]}})


PROJECT_MARKERS = (".git", "pyproject.toml", "setup.py", "setup.cfg", "package.json", "tsconfig.json", ".codebrief")


def should_index(root: Path) -> str | None:
    """Why the session-start hook must NOT index ``root`` (None: go ahead).

    Claude Code can start in the home folder or a drive root; indexing that would walk every file the
    user owns into the store. Only folders that look like a project are indexed automatically.
    """
    if os.environ.get("CODEBRIEF_AUTO_INDEX", "on").lower() == "off":
        return "CODEBRIEF_AUTO_INDEX=off"
    root = root.resolve()
    if root == root.parent or root == Path.home().resolve():
        return f"{root} is a home folder or a drive root"
    if not any((root / m).exists() for m in PROJECT_MARKERS):
        return f"{root} has no project marker ({', '.join(PROJECT_MARKERS[:5])}, ...); run `codebrief index .` to index it anyway"
    return None


def session_start(payload: dict[str, Any], store: Store) -> str:
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or ".")
    why_not = should_index(root)
    if why_not is not None:
        return _out("SessionStart", f"codebrief: not indexing ({why_not}).")
    rep = index_repo(root, store)
    state = "unchanged" if rep.unchanged else f"{rep.parsed} files re-parsed, {rep.reused} reused"
    return _out(
        "SessionStart",
        f"codebrief: {rep.repo} indexed ({rep.files} files, {state}; {rep.nodes} symbols, {rep.edges} edges). "
        "Before editing a symbol use the MCP tool `impact` for its tests; `symbol`/`neighbors` answer where/who-calls "
        "faster than grep; `context` gives cited code under a token budget.",
    )


def _repo_for(store: Store, cwd: str) -> tuple[str, Path] | None:
    here = str(Path(cwd).resolve())
    for r in store.repos():
        if here == r.root or here.startswith(r.root + os.sep):
            return r.name, Path(r.root)
    return None


def pre_tool(payload: dict[str, Any], store: Store) -> str:
    if os.environ.get("CODEBRIEF_HINTS", "hint").lower() == "off":
        return ""
    found = _repo_for(store, payload.get("cwd") or os.getcwd())
    if found is None:
        return ""
    repo, root = found
    tool = payload.get("tool_name", "")
    args = payload.get("tool_input") or {}
    eng = Engine(store.graph(repo))
    if tool == "Grep":
        m = _IDENT.match(_REGEX_NOISE.sub(" ", str(args.get("pattern", ""))).strip())
        if not m:
            return ""
        nodes = [n for n in eng.find(m.group(1), limit=3) if n.kind != "module"]
        if not nodes:
            return ""
        lines = []
        for n in nodes:
            callers = eng.callers(n.id)
            tests = eng.impact(n.id)["tests"]
            assert isinstance(tests, list)
            top = ", ".join(h.node.qual for h in callers[:3])
            lines.append(f"`{n.qual}` is defined at {n.path}:{n.line} ({n.sig}); {len(callers)} direct callers"
                         f"{' (' + top + ')' if top else ''}; {len(tests)} tests reach it.")  # fmt: skip
        return _out("PreToolUse", "codebrief: " + " ".join(lines) + " MCP `neighbors`/`impact` give the full lists.")
    if tool == "Glob":
        pat = str(args.get("pattern", ""))
        mods = sorted(n.path for n in eng.g.nodes.values() if n.kind == "module" and fnmatch.fnmatch(n.path, pat))
        if not mods or len(mods) > 20:
            return ""
        return _out("PreToolUse", f"codebrief: {len(mods)} indexed modules match {pat}: {', '.join(mods[:8])}. "
                    "MCP `symbol` finds a definition without listing files.")  # fmt: skip
    if tool == "Read":
        try:
            rel = Path(str(args.get("file_path", ""))).resolve().relative_to(root).as_posix()
        except ValueError:
            return ""
        syms = sorted(
            (n for n in eng.g.nodes.values() if n.path == rel and n.kind in ("function", "method", "class")), key=lambda n: n.line
        )
        if not syms:
            return ""
        ranked = sorted(syms, key=lambda n: -len(eng.inc.get(n.id, [])))[:5]
        desc = "; ".join(f"{n.qual} (line {n.line}, {len(eng.inc.get(n.id, []))} callers)" for n in ranked)
        return _out("PreToolUse", f"codebrief: {rel} defines {len(syms)} symbols; most used: {desc}.")
    return ""


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        payload = json.loads(raw) if raw.strip() else {}
        st = _store()
        text = session_start(payload, st) if argv[:1] == ["session-start"] else pre_tool(payload, st)
        if text:
            print(text)
    except Exception as exc:  # a hook must never break the session
        print(f"codebrief hook skipped: {type(exc).__name__}", file=sys.stderr)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
