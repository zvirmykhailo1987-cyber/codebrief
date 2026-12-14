# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Review pipeline for a change: planner -> impact -> test-gap -> summary.

Each step is a pure function over the graph and the diff; nothing here edits code, comments or sends
anything. The optional model step (``llm.py``) is asked only about symbols the rules are unsure of,
and its answer is kept only when every ``path:line`` it cites exists.

    codebrief review BASE..HEAD          # rules only (default)
    codebrief review change.diff --json  # a unified diff file instead of a git range

The graph must describe the *new* side of the change (index the working tree at HEAD first);
changed lines are mapped onto symbols by their line span in that index.
"""

from __future__ import annotations

import os
import re
import subprocess  # nosec B404 - fixed argv, no shell, hostile-config options disabled
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from codebrief import llm
from codebrief.model import Graph, Node
from codebrief.query import Engine
from codebrief.store import Store

MAX_DIFF_BYTES = 2_000_000
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_RANGE = re.compile(r"^[\w./~^@{}-]{1,200}\.\.[\w./~^@{}-]{1,200}$")
UNSURE_CONF = 0.5  # best test path below this: rules are unsure whether any test really reaches the symbol
WIDE = 25  # dependents above this: wide blast radius


@dataclass
class FileChange:
    path: str
    added: list[int] = field(default_factory=list)  # new-side line numbers (added or modified)
    removed: int = 0
    status: str = "modified"  # added | deleted | modified | renamed


@dataclass
class Plan:
    files: list[FileChange]
    symbols: list[str]  # changed symbol ids, new side
    untracked_files: list[str]  # changed source files the index does not know (not indexed / deleted)
    test_files: list[str]


@dataclass
class SymbolImpact:
    id: str
    at: str
    kind: str
    dependents: int
    tests: list[tuple[str, float]]  # (test id, confidence)
    best_conf: float
    heuristic_share: float  # share of direct callers reached only through heuristic edges


@dataclass
class Proposal:
    """One thing a person approves or rejects in the console; the audit log records the decision."""

    id: str
    kind: str  # run-tests | add-test | check-callers
    title: str
    detail: str
    cites: list[str]


@dataclass
class Review:
    range: str
    plan: Plan
    impacts: list[SymbolImpact]
    gaps: list[str]
    unsure: list[str]
    tests_to_run: list[str]
    risk: str
    summary: str
    proposals: list[Proposal]
    model: dict[str, Any] = field(default_factory=lambda: {"used": False})

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── input ───────────────────────────────────────────────────────────────────────────────────
def parse_diff(text: str) -> list[FileChange]:
    """Unified diff (``git diff -U0`` or any ``-U``) -> changed files with new-side line numbers."""
    files: list[FileChange] = []
    cur: FileChange | None = None
    new_line = 0
    in_hunk = False
    for raw in text.splitlines():
        if raw.startswith("diff --git "):
            cur, in_hunk = None, False
            continue
        if raw.startswith("--- "):
            in_hunk = False
            old = raw[4:].strip()
            cur = FileChange(path="", status="deleted" if old == "/dev/null" else "modified")
            cur.removed = 0
            if old == "/dev/null":
                cur.status = "added"
            files.append(cur)
            cur.path = _strip_prefix(old)
            continue
        if raw.startswith("+++ ") and cur is not None:
            new = raw[4:].strip()
            if new == "/dev/null":
                cur.status = "deleted"
            else:
                cur.path = _strip_prefix(new)
            continue
        m = _HUNK.match(raw)
        if m and cur is not None:
            new_line, in_hunk = int(m.group(3)), True
            continue
        if not in_hunk or cur is None:
            continue
        if raw.startswith("+"):
            if not cur.added or cur.added[-1] != new_line:
                cur.added.append(new_line)
            new_line += 1
        elif raw.startswith("-"):
            cur.removed += 1
            if not cur.added or cur.added[-1] != new_line:  # a pure deletion touches the line now at its place
                cur.added.append(new_line)
        elif raw.startswith("\\"):
            continue
        else:
            new_line += 1
    return [f for f in files if f.path]


def _strip_prefix(p: str) -> str:
    p = p.split("\t", 1)[0]
    if p.startswith('"') and p.endswith('"'):
        p = p[1:-1]
    return p[2:] if p[:2] in ("a/", "b/") else p


def git_diff(root: Path, rng: str) -> str:
    """``git diff -U0 BASE HEAD`` with everything that could run repository-configured programs turned off."""
    if not _RANGE.match(rng) or rng.startswith("-"):
        raise ValueError("range must look like BASE..HEAD")
    base, head = rng.split("..", 1)
    if base.startswith("-") or head.startswith("-"):
        raise ValueError("range must look like BASE..HEAD")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    argv = ["git", "-c", "core.fsmonitor=false", "-c", "diff.external=", "-c", "core.hooksPath=" + os.devnull,
            "--no-pager", "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--relative", "-U0", base, head, "--"]  # fmt: skip
    # --relative: when the indexed folder sits inside a larger repository (a monorepo package, or a folder
    # under a home directory that is itself a repository), only changes under it count and paths come out
    # relative to it - the same paths the graph uses. Without it, "src/app.py" would be "pkg/src/app.py".
    out = subprocess.run(argv, cwd=root, env=env, capture_output=True, timeout=60, check=False)  # nosec B603
    if out.returncode != 0:
        raise ValueError("git diff failed: " + out.stderr.decode("utf-8", "replace").strip()[:300])
    if len(out.stdout) > MAX_DIFF_BYTES:
        raise ValueError("diff too large")
    return out.stdout.decode("utf-8", "replace")


# ── steps ───────────────────────────────────────────────────────────────────────────────────
def planner(files: list[FileChange], graph: Graph) -> Plan:
    """Changed lines -> the innermost indexed symbols whose span contains them."""
    by_path: dict[str, list[Node]] = {}
    for n in graph.nodes.values():
        if n.kind != "module":
            by_path.setdefault(n.path, []).append(n)
    known = {n.path for n in graph.nodes.values()}
    symbols: list[str] = []
    untracked: list[str] = []
    tests: list[str] = []
    for f in files:
        if f.path not in known:
            if f.path.endswith((".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
                untracked.append(f.path)
            continue
        if any(n.is_test for n in graph.nodes.values() if n.path == f.path):
            tests.append(f.path)
        nodes = by_path.get(f.path, [])
        for line in f.added:
            inner = [n for n in nodes if n.first <= line <= n.end]
            if inner:
                best = max(inner, key=lambda n: (n.line, -n.end))
                if best.id not in symbols:
                    symbols.append(best.id)
    return Plan(files=files, symbols=symbols, untracked_files=untracked, test_files=sorted(set(tests)))


def impact_step(plan: Plan, eng: Engine) -> list[SymbolImpact]:
    out = []
    for sid in plan.symbols:
        n = eng.g.nodes[sid]
        res = eng.impact(sid)
        tests, impacted = res["tests"], res["impacted"]
        assert isinstance(tests, list) and isinstance(impacted, list)
        direct = eng.inc.get(sid, [])
        heur = sum(1 for e in direct if e.weight < 1.0)
        out.append(
            SymbolImpact(
                id=sid,
                at=f"{n.path}:{n.line}",
                kind=n.kind,
                dependents=len(impacted),
                tests=[(h.node.id, round(h.conf, 3)) for h in tests if h.node.id != sid],
                best_conf=max((h.conf for h in tests if h.node.id != sid), default=1.0 if n.is_test else 0.0),
                heuristic_share=round(heur / len(direct), 3) if direct else 0.0,
            )
        )
    return out


def test_gap_step(impacts: list[SymbolImpact], graph: Graph) -> tuple[list[str], list[str]]:
    """(gaps: changed non-test symbols no test reaches; unsure: reached only through weak paths)."""
    gaps, unsure = [], []
    for si in impacts:
        if graph.nodes[si.id].is_test:
            continue
        if not si.tests:
            gaps.append(si.id)
        elif si.best_conf < UNSURE_CONF:
            unsure.append(si.id)
    return gaps, unsure


def summary_step(
    rng: str, plan: Plan, impacts: list[SymbolImpact], gaps: list[str], unsure: list[str]
) -> tuple[str, str, list[str], list[Proposal]]:
    run: dict[str, float] = {}
    for si in impacts:
        for t, c in si.tests:
            run[t] = max(run.get(t, 0.0), c)
    tests_to_run = sorted(run, key=lambda t: (-run[t], t))
    wide = [si for si in impacts if si.dependents > WIDE]
    if gaps and wide:
        risk = "high"
    elif gaps or wide or unsure or plan.untracked_files:
        risk = "medium"
    else:
        risk = "low"
    parts = [f"{len(plan.files)} files, {len(plan.symbols)} changed symbols"]
    if tests_to_run:
        parts.append(f"{len(tests_to_run)} tests reach them")
    if gaps:
        parts.append(f"{len(gaps)} changed symbols no test reaches")
    if unsure:
        parts.append(f"{len(unsure)} reached only through heuristic edges")
    if wide:
        parts.append(f"{len(wide)} with more than {WIDE} dependents")
    if plan.untracked_files:
        parts.append(f"{len(plan.untracked_files)} source files not in the index")
    summary = f"Risk {risk} (rules only): " + "; ".join(parts) + "."
    proposals: list[Proposal] = []
    if tests_to_run:
        proposals.append(Proposal("run-tests", "run-tests", f"Run {len(tests_to_run)} impacted tests before merging",
                                  ", ".join(tests_to_run[:12]) + (" ..." if len(tests_to_run) > 12 else ""), []))  # fmt: skip
    by_id = {si.id: si for si in impacts}
    for sid in gaps:
        si = by_id[sid]
        proposals.append(Proposal(f"add-test:{sid}", "add-test", f"Add a test that reaches {sid}",
                                  f"{si.dependents} symbols depend on it and no test reaches it in the graph.", [si.at]))  # fmt: skip
    for si in wide:
        if si.heuristic_share > 0:
            proposals.append(Proposal(f"check-callers:{si.id}", "check-callers", f"Check the heuristic callers of {si.id}",
                                      f"{si.dependents} dependents; {si.heuristic_share:.0%} of direct callers are name matches.", [si.at]))  # fmt: skip
    return summary, risk, tests_to_run, proposals


# ── pipeline ────────────────────────────────────────────────────────────────────────────────
def review_diff(
    graph: Graph, diff_text: str, rng: str = "diff", *, root: Path | None = None, provider: llm.Provider | None = None
) -> Review:
    if len(diff_text.encode("utf-8", "replace")) > MAX_DIFF_BYTES:
        raise ValueError("diff too large")
    eng = Engine(graph)
    plan = planner(parse_diff(diff_text), graph)
    impacts = impact_step(plan, eng)
    gaps, unsure = test_gap_step(impacts, graph)
    summary, risk, tests_to_run, proposals = summary_step(rng, plan, impacts, gaps, unsure)
    rev = Review(rng, plan, impacts, gaps, unsure, tests_to_run, risk, summary, proposals)
    if provider is not None and unsure and root is not None:
        rev.model = llm.ask_unsure(provider, root, graph, [i for i in impacts if i.id in unsure])
    return rev


def review_range(store: Store, repo: str, root: Path, rng: str, *, use_model: bool = False) -> dict[str, Any]:
    diff = Path(rng).read_text(encoding="utf-8", errors="replace") if Path(rng).is_file() else git_diff(root, rng)
    provider = llm.provider_from_env() if use_model else None
    return review_diff(store.graph(repo), diff, rng, root=root, provider=provider).as_dict()


def render_text(r: dict[str, Any]) -> str:
    lines = [r["summary"], ""]
    for si in r["impacts"]:
        tests = ", ".join(f"{t} ({c:.2f})" for t, c in si["tests"][:5]) or "none"
        lines.append(f"  {si['id']}  {si['at']}  dependents {si['dependents']}  tests: {tests}")
    if r["gaps"]:
        lines += ["", "Test gaps (changed, no test reaches them):", *(f"  {g}" for g in r["gaps"])]
    if r["tests_to_run"]:
        lines += ["", "Run first:", *(f"  {t}" for t in r["tests_to_run"][:30])]
    if r["model"].get("used"):
        lines += ["", f"Model step: {r['model'].get('kept', 0)} answers kept, {r['model'].get('dropped', 0)} dropped"]
    return "\n".join(lines)
