# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Command line: ``codebrief index|query|impact|pack|review|serve|mcp|worker|doctor|eval``.

The store lives outside the repository (``CODEBRIEF_DB`` or ``~/.codebrief/codebrief.db``): indexing
never writes into the code it reads.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from codebrief import __version__
from codebrief.indexer import index_repo
from codebrief.pack import build as build_pack
from codebrief.query import Engine
from codebrief.store import Store, open_store


def default_db() -> str:
    return os.environ.get("CODEBRIEF_DB") or str(Path.home() / ".codebrief" / "codebrief.db")


def pick_repo(store: Store, name: str | None) -> str:
    repos = store.repos()
    if name:
        if not any(r.name == name for r in repos):
            raise SystemExit(f"repository {name!r} is not indexed; run: codebrief index PATH --repo {name}")
        return name
    cwd = str(Path.cwd().resolve())
    for r in repos:
        if cwd == r.root or cwd.startswith(r.root + os.sep):
            return r.name
    if len(repos) == 1:
        return repos[0].name
    if not repos:
        raise SystemExit("nothing indexed yet; run: codebrief index PATH")
    raise SystemExit("several repositories are indexed; pass --repo (" + ", ".join(r.name for r in repos) + ")")


def _print(obj: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=1, ensure_ascii=False, default=str))
    elif isinstance(obj, list):
        for row in obj:
            print(row if isinstance(row, str) else json.dumps(row, ensure_ascii=False, default=str))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            print(f"{k}: {v}")
    else:
        print(obj)


def cmd_index(a: argparse.Namespace) -> int:
    store = open_store(a.db)
    rep = index_repo(Path(a.path), store, a.repo)
    store.audit("cli", "index", {"repo": rep.repo, "snapshot": rep.snapshot, "parsed": rep.parsed, "reused": rep.reused})
    d = rep.as_dict()
    if a.json:
        _print(d, True)
    else:
        print(
            f"{rep.repo}: {rep.files} files ({rep.parsed} parsed, {rep.reused} reused from cache, {rep.skipped} skipped, "
            f"{rep.parse_errors} with syntax errors) -> {rep.nodes} symbols, {rep.edges} edges in {rep.ms['total']:.0f} ms"
        )
    return 0


def _engine(a: argparse.Namespace) -> tuple[Store, str, Engine]:
    store = open_store(a.db)
    repo = pick_repo(store, a.repo)
    return store, repo, Engine(store.graph(repo))


def cmd_query(a: argparse.Namespace) -> int:
    _, _, eng = _engine(a)
    try:
        if a.what == "def":
            out: Any = [{"id": n.id, "kind": n.kind, "where": f"{n.path}:{n.line}", "sig": n.sig, "doc": n.doc} for n in eng.find(a.name)]
        elif a.what == "callers":
            out = [h.as_dict() for h in eng.callers(a.name, a.depth)]
        elif a.what == "callees":
            out = [h.as_dict() for h in eng.callees(a.name, a.depth)]
        else:
            if not a.to:
                raise SystemExit("query path needs --to NAME")
            p = eng.path(a.name, a.to)
            out = None if p is None else [f"{e.src} -[{e.conf}:{e.reason}] line {e.line}-> {e.dst}" for e in p]
    except KeyError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        return 2
    _print(out if out is not None else "no path", a.json)
    return 0


def cmd_impact(a: argparse.Namespace) -> int:
    _, _, eng = _engine(a)
    try:
        res = eng.impact(a.name, min_conf=a.min_conf)
    except KeyError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        return 2
    tests = res["tests"]
    assert isinstance(tests, list)
    impacted = res["impacted"]
    assert isinstance(impacted, list)
    out = {
        "target": res["target"].id,  # type: ignore[attr-defined]
        "tests": [h.as_dict() for h in tests],
        "impacted_symbols": len(impacted),
        "pytest_args": sorted(tid for tid, _ in eng.test_ids(tests)),
    }
    if a.json:
        _print(out, True)
    else:
        print(f"{out['target']}: {len(tests)} tests reach it, {len(impacted)} symbols in its reverse closure")
        for h in tests[: a.limit]:
            print(f"  {h.conf:.2f}  {h.node.path}:{h.node.line}  {h.node.qual}")
        if len(tests) > a.limit:
            print(f"  ... {len(tests) - a.limit} more (--limit)")
    return 0


def cmd_pack(a: argparse.Namespace) -> int:
    store, repo, eng = _engine(a)
    info = store.repo(repo)
    assert info is not None
    p = build_pack(eng.g, Path(info.root), a.question, a.budget)
    if a.json:
        _print({"tokens": p.tokens, "budget": p.budget, "seeds": p.seeds, "symbols": p.symbols, "bodies": p.bodies, "text": p.text}, True)
    else:
        sys.stdout.write(p.text)
    return 0


def cmd_review(a: argparse.Namespace) -> int:
    from codebrief import review

    store = open_store(a.db)
    repo = pick_repo(store, a.repo)
    info = store.repo(repo)
    assert info is not None
    res = review.review_range(store, repo, Path(info.root), a.range, use_model=a.model)
    _print(res if a.json else review.render_text(res), a.json)
    return 0


LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def serve_refusal(host: str) -> str | None:
    """Why `serve` must not start: a console reachable from other machines shows source code, so it needs a token."""
    if host in LOOPBACK or os.environ.get("CODEBRIEF_DEMO") == "1" or os.environ.get("CODEBRIEF_TOKEN"):
        return None
    return (f"refusing to serve source code on {host} without CODEBRIEF_TOKEN; set one (any long random string) "
            "or bind to 127.0.0.1")  # fmt: skip


def cmd_serve(a: argparse.Namespace) -> int:
    why = serve_refusal(a.host)
    if why:
        print("codebrief: " + why, file=sys.stderr)
        return 2
    return _run_server(a)


def _run_server(a: argparse.Namespace) -> int:  # pragma: no cover - starts a server
    import uvicorn

    os.environ.setdefault("CODEBRIEF_DB", a.db)
    uvicorn.run("codebrief.web:create_app", factory=True, host=a.host, port=a.port)
    return 0


def cmd_mcp(a: argparse.Namespace) -> int:  # pragma: no cover - starts a server
    os.environ.setdefault("CODEBRIEF_DB", a.db)
    from codebrief import mcp_server

    mcp_server.server.run("stdio")
    return 0


def cmd_worker(a: argparse.Namespace) -> int:  # pragma: no cover - starts a loop
    from codebrief import worker

    return worker.main_loop(a.db, os.environ.get("CODEBRIEF_REDIS"))


def cmd_hook(a: argparse.Namespace) -> int:
    os.environ.setdefault("CODEBRIEF_DB", a.db)
    from codebrief import hooks

    return hooks.main([a.event])


def doctor_checks(db: str, cwd: Path) -> list[tuple[str, bool, str]]:
    """(check, ok, detail) for everything the plugin needs; `codebrief doctor` prints them."""
    import asyncio
    import shutil

    from codebrief import hooks, tokens

    out: list[tuple[str, bool, str]] = []
    exe = shutil.which("codebrief")
    out.append(("codebrief on PATH (hooks and .mcp.json call it)", exe is not None, exe or "not found: install the package"))
    out.append(("python >= 3.12", sys.version_info >= (3, 12), sys.version.split()[0]))
    try:
        store = open_store(db)
        repos = store.repos()
        out.append(("store opens", True, f"{db} ({len(repos)} repositories)"))
    except Exception as exc:  # report, do not crash: this command exists for broken setups
        out.append(("store opens", False, f"{db}: {type(exc).__name__}: {exc}"))
        return out
    here = str(cwd.resolve())
    mine = [r for r in repos if here == r.root or here.startswith(r.root + os.sep)]
    if mine:
        from codebrief.walk import scan

        r = max(mine, key=lambda r: len(r.root))
        fresh = scan(Path(r.root))[0].snapshot == r.snapshot
        out.append(("this folder is indexed", True, f"{r.name}: {r.stats.get('nodes', 0)} symbols"))
        out.append(("index is fresh", fresh, "matches the files" if fresh else "files changed; the next tool call re-indexes"))
    else:
        why = hooks.should_index(cwd)
        out.append(("this folder is indexed", False, why or "not yet: run `codebrief index .` or start a Claude Code session here"))
    from codebrief import mcp_server

    schemas = asyncio.run(mcp_server.tool_schemas())
    n = tokens.count(json.dumps(schemas, separators=(",", ":")))
    out.append(("MCP tools load", len(schemas) == 4 and n <= 600, f"{len(schemas)} tools, {n} schema tokens"))
    out.append(("git available (review BASE..HEAD)", shutil.which("git") is not None, shutil.which("git") or "not found"))
    return out


def cmd_doctor(a: argparse.Namespace) -> int:
    checks = doctor_checks(a.db, Path.cwd())
    if a.json:
        print(json.dumps([{"check": c, "ok": ok, "detail": d} for c, ok, d in checks], indent=1))
    else:
        for c, ok, d in checks:
            print(f"{'ok  ' if ok else 'FAIL'}  {c}: {d}")
    hard = {"store opens", "MCP tools load", "python >= 3.12"}
    return 0 if all(ok for c, ok, _ in checks if c in hard) else 1


def cmd_eval(a: argparse.Namespace) -> int:  # pragma: no cover - delegates
    from codebrief.evals import run

    return run.main(a.rest)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="codebrief", description="Local-first code graph for Claude Code.")
    ap.add_argument("--version", action="version", version=f"codebrief {__version__}")
    ap.add_argument("--db", default=default_db(), help="SQLite path or postgresql:// URL (default: %(default)s)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("index", help="index (or re-index) a repository")
    p.add_argument("path")
    p.add_argument("--repo", help="name to store it under (default: folder name)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_index)

    p = sub.add_parser("query", help="def / callers / callees / path")
    p.add_argument("what", choices=["def", "callers", "callees", "path"])
    p.add_argument("name")
    p.add_argument("--to", help="target symbol for 'path'")
    p.add_argument("--depth", type=int, default=1)
    p.add_argument("--repo")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_query)

    p = sub.add_parser("impact", help="what can break if NAME changes, and which tests reach it")
    p.add_argument("name")
    p.add_argument("--min-conf", type=float, default=0.0)
    p.add_argument("--limit", type=int, default=25)
    p.add_argument("--repo")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_impact)

    p = sub.add_parser("pack", help="the most relevant code for a question under a token budget")
    p.add_argument("question")
    p.add_argument("--budget", type=int, default=4000)
    p.add_argument("--repo")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_pack)

    p = sub.add_parser("review", help="rules-only review of a git range: plan, impact, test gaps, summary")
    p.add_argument("range", help="BASE..HEAD, or a path to a unified diff file")
    p.add_argument("--model", action="store_true", help="ask the optional model where rules are unsure (fake/cassette only)")
    p.add_argument("--repo")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_review)

    p = sub.add_parser("serve", help="web console and API on 127.0.0.1:8165")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8165)
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("mcp", help="MCP server on stdio (4 read-only tools)")
    p.set_defaults(fn=cmd_mcp)

    p = sub.add_parser("worker", help="index-job worker (Redis queue)")
    p.set_defaults(fn=cmd_worker)

    p = sub.add_parser("hook", help="Claude Code hook entry point (reads hook JSON on stdin; never blocks)")
    p.add_argument("event", choices=["session-start", "pre-tool"])
    p.set_defaults(fn=cmd_hook)

    p = sub.add_parser("doctor", help="check the install: PATH, store, index freshness, MCP tools")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("eval", help="run or verify the evaluations (see evals/)")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_eval)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    a, unknown = ap.parse_known_args(argv)
    if a.cmd == "eval":
        a.rest = [*unknown, *a.rest]  # options such as --verify belong to the eval runner
    elif unknown:
        ap.error("unrecognized arguments: " + " ".join(unknown))
    return int(a.fn(a))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
