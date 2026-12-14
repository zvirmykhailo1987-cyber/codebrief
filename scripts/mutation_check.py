# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Inject known bugs into codebrief, one at a time, and check that the test suite catches every one.

Each mutant is an exact text replacement in a copy of ``src/`` (the working tree is never touched),
followed by the test files most likely to notice it. A mutant that leaves those tests green is a
hole in the suite; the script exits 1 if there is any.

    python scripts/mutation_check.py              # all mutants
    python scripts/mutation_check.py --list       # show them
    python scripts/mutation_check.py --only 3,7   # a subset (1-based)

Results go to ``evals/results/mutation-check.json`` (with --write).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# (id, file under src/codebrief, original text, mutated text, test files, what the bug means)
MUTANTS: list[tuple[str, str, str, str, list[str], str]] = [
    ("weight-import", "model.py", '"import": 1.0,', '"import": 0.4,', ["test_query.py", "test_index.py"], "import edges lose confidence"),
    (
        "impact-tests-filter",
        "query.py",
        "if h.node.is_test), key=lambda h: (-h.conf, h.node.id))",
        "if not h.node.is_test), key=lambda h: (-h.conf, h.node.id))",
        ["test_query.py"],
        "impact lists non-tests as tests",
    ),
    (
        "impact-no-overrides",
        "query.py",
        "if overrides and not forward:",
        "if False:",
        ["test_query.py"],
        "callers of a base method are not reached through overrides",
    ),
    ("conf-not-multiplied", "query.py", "c = conf * e.weight", "c = conf", ["test_query.py"], "confidence ignores edge weights"),
    (
        "class-methods-ignored",
        "query.py",
        'if target.kind == "class":',
        "if False:",
        ["test_query.py"],
        "a class's impact skips its methods",
    ),
    ("depth-off-by-one", "query.py", "if d >= depth:", "if d > depth:", ["test_query.py"], "callers(depth=1) returns two levels"),
    (
        "pack-over-budget",
        "pack.py",
        "if used + c > budget:\n                continue",
        "if used + c > budget * 2:\n                continue",
        ["test_query.py"],
        "a pack can exceed its token budget",
    ),
    (
        "pack-no-redaction",
        "pack.py",
        "text, k = redact(text)",
        "k = 0",
        ["test_query.py", "test_hostile.py"],
        "bodies leave without secret redaction",
    ),
    ("tokens-letters", "tokens.py", "n += -(-len(s) // 6)", "n += len(s) // 6", ["test_query.py"], "short words count as zero tokens"),
    ("tokens-newlines", "tokens.py", 'if "\\n" in s or len(s) > 1:', "if len(s) > 1:", ["test_query.py"], "a lone newline is free"),
    (
        "truncate-overrun",
        "tokens.py",
        "return cut[: nl + 1] if nl > 0 else cut",
        "return text[: lo + 1]",
        ["test_query.py"],
        "truncate returns more than fits",
    ),
    (
        "blob-sha",
        "walk.py",
        'hashlib.sha1(b"blob %d\\0" % len(data) + data, usedforsecurity=False)',
        "hashlib.sha1(data, usedforsecurity=False)",
        ["test_index.py"],
        "cache keys stop matching git blob ids",
    ),
    (
        "safe-join-nul",
        "walk.py",
        'if not rel or "\\0" in rel:',
        "if not rel:",
        ["test_hostile.py"],
        "a NUL byte in a path is not rejected as unsafe",
    ),
    (
        "zip-links",
        "web.py",
        "if stat.S_ISLNK(info.external_attr >> 16):",
        "if False:",
        ["test_web.py"],
        "symlinks in uploads are extracted",
    ),
    (
        "zip-bomb-ratio",
        "web.py",
        "info.file_size / info.compress_size > 200)",
        "info.file_size / info.compress_size > 200_000)",
        ["test_web.py"],
        "zip bombs are accepted",
    ),
    (
        "csrf-off",
        "web.py",
        "if not cookie or not hmac.compare_digest(cookie.encode(), token.encode()):",
        "if False:",
        ["test_web.py"],
        "forms accept requests without the CSRF token",
    ),
    ("rate-window", "web.py", "while q and now - q[0] > self.window_s:", "while q:", ["test_web.py"], "the rate limiter forgets every hit"),
    ("redact-cloud-keys", "redact.py", "(?:AKIA|ASIA)", "(?:AKIB|ASIB)", ["test_query.py"], "cloud access key ids are not redacted"),
    (
        "redact-assigned",
        "redact.py",
        "(?P<val>[^\"'\\n]{6,})",
        "(?P<val>[^\"'\\n]{60,})",
        ["test_query.py"],
        "password = '...' literals are not redacted",
    ),
    (
        "mcp-no-redaction",
        "mcp_server.py",
        'return redact(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))[0]',
        'return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))',
        ["test_mcp_hooks.py"],
        "MCP answers leak secrets",
    ),
    (
        "cite-line-range",
        "llm.py",
        "if not 1 <= n <= count:",
        "if not 1 <= n:",
        ["test_review.py"],
        "a model citation past the end of the file is accepted",
    ),
    (
        "cite-empty",
        "llm.py",
        "if not cites:\n        return False",
        "if not cites:\n        return True",
        ["test_review.py"],
        "an answer without citations is accepted",
    ),
    (
        "unsure-threshold",
        "review.py",
        "UNSURE_CONF = 0.5",
        "UNSURE_CONF = 0.0",
        ["test_review.py"],
        "weakly reached symbols are not flagged",
    ),
    ("wide-threshold", "review.py", "WIDE = 25", "WIDE = 100_000", ["test_review.py"], "wide blast radius never raises risk"),
    (
        "diff-new-lines",
        "review.py",
        '            new_line += 1\n        elif raw.startswith("-"):',
        '            new_line += 2\n        elif raw.startswith("-"):',
        ["test_review.py"],
        "diff line numbers drift",
    ),
    (
        "diff-dev-null",
        "review.py",
        'if new == "/dev/null":\n                cur.status = "deleted"',
        'if new == "/dev/null":\n                cur.status = "modified"',
        ["test_review.py"],
        "deleted files look modified",
    ),
    ("hook-exit", "hooks.py", "    return 0", "    return 2", ["test_mcp_hooks.py", "test_cli.py"], "a hook failure blocks the tool call"),
    (
        "job-id-content",
        "worker.py",
        'f"{repo}|{root.resolve()}|{snap}"',
        'f"{repo}|{root.resolve()}"',
        ["test_worker.py"],
        "a changed tree reuses the old job",
    ),
    (
        "reaper-attempts",
        "worker.py",
        'if int(j["attempts"]) < MAX_ATTEMPTS:',
        "if True:",
        ["test_worker.py"],
        "a job out of attempts is retried forever",
    ),
    (
        "retry-to-failed",
        "worker.py",
        'state = "failed" if job["attempts"] >= self.max_attempts else "retry"',
        'state = "retry"',
        ["test_worker.py"],
        "a failing job is never marked failed",
    ),
    (
        "test-file-rule",
        "link.py",
        'base.startswith("test_")',
        'base.startswith("tst_")',
        ["test_index.py", "test_query.py"],
        "test_*.py files are not recognised as tests",
    ),
    (
        "syntax-error-kept",
        "pyindex.py",
        'msg = f"{exc.msg} (line {exc.lineno})" if isinstance(exc, SyntaxError) else str(exc)',
        'msg = ""',
        ["test_index.py"],
        "syntax errors lose their message",
    ),
]


def apply(src: Path, file: str, old: str, new: str) -> None:
    p = src / "codebrief" / file
    text = p.read_text(encoding="utf-8")
    n = text.count(old)
    if n != 1:
        raise SystemExit(f"mutant target in {file} occurs {n} times (must be exactly once): {old[:60]!r}")
    p.write_text(text.replace(old, new), encoding="utf-8", newline="\n")


def run_tests(work: Path, tests: list[str]) -> tuple[bool, float]:
    env = {**os.environ, "PYTHONPATH": f"{work / 'src'}{os.pathsep}{work / 'tests'}", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    t0 = time.perf_counter()
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", "--no-cov", *[f"tests/{t}" for t in tests]],
        cwd=work, env=env, capture_output=True, text=True, timeout=900, check=False,
    )  # fmt: skip
    return r.returncode == 0, time.perf_counter() - t0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--only")
    ap.add_argument("--write", action="store_true", help="write evals/results/mutation-check.json")
    a = ap.parse_args(argv)
    chosen = list(enumerate(MUTANTS, 1))
    if a.only:
        keep = {int(x) for x in a.only.split(",")}
        chosen = [(i, m) for i, m in chosen if i in keep]
    if a.list:
        for i, (mid, file, *_, why) in chosen:
            print(f"{i:2}. {mid:22} {file:16} {why}")
        return 0
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "base"
        shutil.copytree(ROOT / "src", base / "src", ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
        shutil.copytree(ROOT / "tests", base / "tests", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy2(ROOT / "pyproject.toml", base / "pyproject.toml")
        ok, secs = run_tests(base, sorted({t for m in MUTANTS for t in m[4]}))
        if not ok:
            print("the unmutated suite is not green; fix that first", file=sys.stderr)
            return 2
        for i, (mid, file, old, new, tests, why) in chosen:
            work = Path(tmp) / f"m{i}"
            shutil.copytree(base, work)
            apply(work / "src", file, old, new)
            green, secs = run_tests(work, tests)
            caught = not green
            rows.append(
                {"id": mid, "file": f"src/codebrief/{file}", "bug": why, "tests": tests, "caught": caught, "seconds": round(secs, 1)}
            )
            print(f"{i:2}. {'caught  ' if caught else 'SURVIVED'} {mid:22} ({secs:.0f}s) {why}", flush=True)
            shutil.rmtree(work, ignore_errors=True)
    survived = [r["id"] for r in rows if not r["caught"]]
    print(f"\n{len(rows) - len(survived)}/{len(rows)} injected bugs caught" + (f"; survived: {', '.join(survived)}" if survived else ""))
    if a.write and not a.only:
        out = ROOT / "evals" / "results" / "mutation-check.json"
        out.write_text(json.dumps({"check": "injected bugs vs the test suite (scripts/mutation_check.py)", "caught": len(rows) - len(survived),
                                   "total": len(rows), "mutants": rows}, indent=1) + "\n", encoding="utf-8", newline="\n")  # fmt: skip
        print(f"wrote {out}")
    return 1 if survived else 0


if __name__ == "__main__":
    raise SystemExit(main())
