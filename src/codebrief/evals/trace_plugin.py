# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""pytest plugin: record every call edge between functions of one project while its own tests run.

Loaded with ``-p codebrief.evals.trace_plugin``; ``CODEBRIEF_TRACE_ROOT`` is the project root and
``CODEBRIEF_TRACE_OUT`` the JSON file to write. Uses ``sys.monitoring`` (PEP 669) ``PY_START``: it fires
once per call (not on generator resumes), and code outside the root is disabled after its first start,
so the standard library and pytest itself cost almost nothing.

A call made through C code (``map(f, xs)``, ``sorted(key=f)``) is attributed to the Python frame that
called the C function, exactly as a reader of the source would expect. Lambdas and comprehensions are
folded into the function that contains them (the static indexer does the same).
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from pathlib import Path
from types import CodeType
from typing import Any

_TOOL = 4
_root = ""
_codes: dict[int, CodeType] = {}
_inside: dict[int, bool] = {}
_edges: Counter[tuple[int, int]] = Counter()


def _is_inside(code: CodeType) -> bool:
    key = id(code)
    hit = _inside.get(key)
    if hit is None:
        fn = os.path.normcase(os.path.abspath(code.co_filename)) if code.co_filename and not code.co_filename.startswith("<") else ""
        hit = bool(fn) and fn.startswith(_root)
        _inside[key] = hit
        _codes[key] = code
    return hit


def _on_start(code: CodeType, offset: int) -> Any:
    if not _is_inside(code):
        return sys.monitoring.DISABLE
    frame = sys._getframe(1).f_back
    if frame is None:
        return None
    caller = frame.f_code
    if _is_inside(caller):
        _edges[(id(caller), id(code))] += 1
    return None


def _rel(code: CodeType) -> str:
    return Path(os.path.abspath(code.co_filename)).resolve().relative_to(Path(_root_display)).as_posix()


_root_display = ""


def pytest_configure(config: Any) -> None:
    global _root, _root_display
    root = os.environ.get("CODEBRIEF_TRACE_ROOT")
    if not root:
        return
    _root_display = str(Path(root).resolve())
    _root = os.path.normcase(_root_display) + os.sep
    mon = sys.monitoring
    mon.use_tool_id(_TOOL, "codebrief-trace")
    mon.register_callback(_TOOL, mon.events.PY_START, _on_start)
    mon.set_events(_TOOL, mon.events.PY_START)


def pytest_unconfigure(config: Any) -> None:
    out = os.environ.get("CODEBRIEF_TRACE_OUT")
    if not _root or not out:
        return
    mon = sys.monitoring
    mon.set_events(_TOOL, 0)
    mon.register_callback(_TOOL, mon.events.PY_START, None)
    mon.free_tool_id(_TOOL)
    rows = []
    for (a, b), n in sorted(_edges.items()):
        ca, cb = _codes[a], _codes[b]
        rows.append([_rel(ca), ca.co_qualname, ca.co_firstlineno, _rel(cb), cb.co_qualname, cb.co_firstlineno, n])
    Path(out).write_text(json.dumps({"root": _root_display, "edges": rows}), encoding="utf-8", newline="\n")


# ── outcomes (E2): which test ids passed and failed ─────────────────────────────────────────
_outcomes: dict[str, str] = {}


def pytest_runtest_logreport(report: Any) -> None:
    if not os.environ.get("CODEBRIEF_OUTCOMES_OUT"):
        return
    if report.when == "call" or report.outcome != "passed":
        prev = _outcomes.get(report.nodeid)
        if prev != "failed":
            _outcomes[report.nodeid] = report.outcome


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    out = os.environ.get("CODEBRIEF_OUTCOMES_OUT")
    if out:
        Path(out).write_text(json.dumps(_outcomes, sort_keys=True), encoding="utf-8", newline="\n")
