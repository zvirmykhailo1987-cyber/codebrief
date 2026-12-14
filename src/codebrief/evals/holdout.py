# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Score an outside question set written by someone else (format: evals/HOLDOUT_FORMAT.md).

    codebrief eval holdout FOLDER [--out results.json]

FOLDER holds ``questions.jsonl`` and one sub-folder per repository. Answers are compared by
``path::qualname`` (and pytest node ids for tests), never by codebrief's internal ids, so the author
needs no knowledge of this code. Nothing is downloaded and the projects' code is never executed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from codebrief.evals.common import ratio
from codebrief.query import Engine
from codebrief.store import SQLiteStore
from codebrief.walk import UnsafePath, safe_join

KINDS = ("definition", "callers", "callees", "tests")


def norm(r: str) -> str:
    path, _, qual = r.strip().replace("\\", "/").partition("::")
    qual = qual.split("[", 1)[0]  # parametrised test ids count once
    return f"{path.lstrip('./')}::{qual}"


def load(folder: Path) -> list[dict[str, Any]]:
    out = []
    for i, line in enumerate((folder / "questions.jsonl").read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        q = json.loads(line)
        if q.get("kind") not in KINDS or not isinstance(q.get("symbol"), str) or not isinstance(q.get("expected"), list):
            raise ValueError(f"questions.jsonl line {i}: need kind in {KINDS}, symbol (str), expected (list)")
        q.setdefault("id", f"q{i}")
        out.append(q)
    return out


def answer(eng: Engine, q: dict[str, Any]) -> list[str] | None:
    path, _, qual = norm(q["symbol"]).partition("::")
    target = next((n for n in eng.g.nodes.values() if n.path == path and n.qual.replace(".", "::") == qual.replace(".", "::")), None)
    if target is None:
        return None
    if q["kind"] == "definition":
        return [f"{target.path}:{target.line}"]
    # callers/callees are functions: HOLDOUT_FORMAT says ``path::qualname`` (dotted), even for test methods
    if q["kind"] == "callers":
        return [f"{h.node.path}::{h.node.qual}" for h in eng.callers(target.id, int(q.get("depth", 1)))]
    if q["kind"] == "callees":
        return [f"{h.node.path}::{h.node.qual}" for h in eng.callees(target.id, int(q.get("depth", 1)))]
    tests = eng.impact(target.id, min_conf=float(q.get("min_conf", 0.0)))["tests"]
    assert isinstance(tests, list)
    return [tid for tid, _ in eng.test_ids(tests)]  # pytest ids: inherited test methods run under each subclass


def score(folder: Path, db: Path) -> dict[str, Any]:
    from codebrief.indexer import index_repo

    questions = load(folder)
    store = SQLiteStore(db)
    engines: dict[str, Engine] = {}
    per_kind: dict[str, dict[str, int]] = {k: {"tp": 0, "pred": 0, "gold": 0, "exact": 0, "n": 0, "missing_symbol": 0} for k in KINDS}
    rows = []
    try:
        for q in questions:
            repo = str(q["repo"])
            if repo not in engines:
                root = safe_join(folder, repo)
                if not root.is_dir():
                    raise ValueError(f"no folder {repo!r} next to questions.jsonl")
                index_repo(root, store, repo)
                engines[repo] = Engine(store.graph(repo))
            got = answer(engines[repo], q)
            k = per_kind[q["kind"]]
            k["n"] += 1
            gold = {norm(x) if q["kind"] != "definition" else x.strip() for x in q["expected"]}
            if got is None:
                k["missing_symbol"] += 1
                k["gold"] += len(gold)
                rows.append({"id": q["id"], "found_symbol": False})
                continue
            pred = {norm(x) if q["kind"] != "definition" else x for x in got}
            tp = len(pred & gold)
            k["tp"] += tp
            k["pred"] += len(pred)
            k["gold"] += len(gold)
            k["exact"] += int(pred == gold)
            rows.append({"id": q["id"], "found_symbol": True, "tp": tp, "predicted": len(pred), "expected": len(gold),
                         "missed": sorted(gold - pred)[:20], "extra": sorted(pred - gold)[:20]})  # fmt: skip
    finally:
        store.close()
    summary = {
        kind: {
            "questions": v["n"],
            "recall": ratio(v["tp"], v["gold"]),
            "precision": ratio(v["tp"], v["pred"]),
            "exact": ratio(v["exact"], v["n"]),
            "symbol_not_found": v["missing_symbol"],
        }
        for kind, v in per_kind.items()
        if v["n"]
    }
    return {"holdout": str(folder), "questions": len(questions), "by_kind": summary, "per_question": rows}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="codebrief eval holdout")
    ap.add_argument("folder")
    ap.add_argument("--out", help="write the JSON result here (default: stdout)")
    a = ap.parse_args(argv)
    folder = Path(a.folder).resolve()
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        try:
            res = score(folder, Path(tmp) / "holdout.db")
        except (ValueError, UnsafePath, FileNotFoundError, json.JSONDecodeError) as exc:
            print(f"holdout: {exc}", file=sys.stderr)
            return 2
    text = json.dumps(res, indent=1)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8", newline="\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
