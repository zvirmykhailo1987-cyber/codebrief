# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""End-to-end checks against real processes, not test clients.

    python scripts/e2e_check.py             # a live uvicorn process on a temporary SQLite store
    python scripts/e2e_check.py --compose   # the docker compose stack: api + 2 workers + redis + postgres;
                                            # enqueue a job, kill the worker that holds it, check recovery

Every check prints PASS/FAIL; the exit code is the number of failures. The compose stack is always
taken down (``down -v``) at the end, even on failure.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""), flush=True)
    if not ok:
        FAILS.append(name)


def http(method: str, url: str, body: Any = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
    data = None
    h = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("content-type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:  # nosec B310 - local URLs only
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read().decode("utf-8", "replace")


def wait_http(url: str, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if http("GET", url)[0] == 200:
                return True
        except OSError:
            pass
        time.sleep(0.5)
    return False


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def pages(base: str, repo: str) -> None:
    code, h, body = http("GET", f"{base}/healthz")
    check("healthz answers 200", code == 200, body[:100])
    code, h, body = http("GET", f"{base}/")
    check("home page lists the repository", code == 200 and repo in body, str(code))
    csp = h.get("content-security-policy", "")
    check("home page has a strict CSP", "default-src 'none'" in csp and "script-src 'none'" in csp, csp)
    code, _, body = http("GET", f"{base}/api/repos")
    check("API lists the repository", code == 200 and any(r.get("name") == repo for r in json.loads(body)), body[:200])
    code, _, body = http("GET", f"{base}/api/repos/{repo}/symbols?q=line_total")
    syms = json.loads(body) if code == 200 else []
    check("API finds a symbol", bool(syms), body[:200])
    if syms:
        sid = syms[0]["id"]
        code, h, body = http("GET", f"{base}/r/{repo}/symbol/{sid}")
        csp = h.get("content-security-policy", "")
        check(
            "symbol page ships the graph script under a hash CSP",
            code == 200 and "script-src 'sha256-" in csp and 'type="module"' in body,
            csp,
        )
        code, _, body = http("GET", f"{base}/api/repos/{repo}/impact?name={sid}")
        check("API impact names tests", code == 200 and json.loads(body)["tests_total"] > 0, body[:200])
    code, _, body = http("POST", f"{base}/api/repos/{repo}/pack", {"question": "how is the total computed", "budget": 500})
    d = json.loads(body) if code == 200 else {}
    check("API pack stays within its budget", code == 200 and 0 < d.get("tokens", 0) <= 500, body[:200])
    code, _, _ = http("POST", f"{base}/api/repos/{repo}/pack", None, {"content-type": "text/plain"})
    check("API refuses non-JSON bodies (CSRF defence)", code == 415, str(code))
    req = urllib.request.Request(
        f"{base}/r/{repo}/pack", data=b"question=x&budget=100", method="POST", headers={"content-type": "application/x-www-form-urlencoded"}
    )
    try:
        urllib.request.urlopen(req, timeout=10)  # nosec B310 - local URL
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    check("form POST without CSRF token is refused", code == 403, str(code))
    code, _, _ = http("GET", f"{base}/r/{repo}/symbol/..%2F..%2Fetc%2Fpasswd")
    check("unknown/hostile symbol id is a 404, not a crash", code == 404, str(code))


def live() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "shop"
        shutil.copytree(ROOT / "tests" / "fixtures" / "shop", repo)
        db = str(Path(tmp) / "e2e.db")
        env = {**os.environ, "CODEBRIEF_DB": db, "PYTHONUTF8": "1", "PYTHONPATH": str(ROOT / "src")}
        r = subprocess.run(
            [sys.executable, "-m", "codebrief", "index", str(repo), "--repo", "shop"], env=env, capture_output=True, text=True, check=False
        )
        check("CLI indexes the sample", r.returncode == 0, r.stderr[-300:])
        port = free_port()
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "codebrief.web:create_app", "--factory", "--host", "127.0.0.1", "--port", str(port)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )  # fmt: skip
        try:
            base = f"http://127.0.0.1:{port}"
            up = wait_http(base + "/healthz", 30)
            check("server process starts", up)
            if up:
                pages(base, "shop")
        finally:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()


def dc(*args: str, env: dict[str, str] | None = None, check_rc: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(["docker", "compose", "-p", "codebrief-e2e", *args], cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    if check_rc and r.returncode != 0:
        raise RuntimeError(f"docker compose {' '.join(args)} failed: {r.stderr[-800:]}")
    return r


def compose() -> None:
    env = {**os.environ, "CODEBRIEF_JOB_DELAY": "10", "MSYS_NO_PATHCONV": "1"}
    base = "http://127.0.0.1:8165"
    try:
        dc("up", "-d", "--scale", "worker=2", env=env)
        up = wait_http(base + "/healthz", 120)
        check("compose stack: api healthy", up)
        if not up:
            print(dc("logs", "--tail", "50", check_rc=False).stdout[-3000:])
            return
        code, _, body = http("POST", base + "/api/jobs", {"path": "/repos/shop", "repo": "shop"})
        check("job enqueued (202)", code == 202, f"{code} {body[:200]}")
        job = json.loads(body).get("job") if code in (200, 202) else None
        code2, _, body2 = http("POST", base + "/api/jobs", {"path": "/repos/shop", "repo": "shop"})
        check("same tree enqueued twice is the same job", code2 == 200 and json.loads(body2).get("job") == job, body2[:200])
        code3, _, _ = http("POST", base + "/api/jobs", {"path": "/etc", "repo": "x"})
        check("folders outside CODEBRIEF_ROOTS are refused", code3 == 403, str(code3))
        holder = None
        end = time.monotonic() + 30
        while time.monotonic() < end and holder is None:
            rows = json.loads(http("GET", base + "/api/jobs")[2])
            row = next((r for r in rows if r["id"] == job), None)
            if row and row["state"] == "running":
                holder = row["worker"]
            time.sleep(0.3)
        check("a worker claims the job", holder is not None)
        if holder is None:
            return
        host = holder.rsplit("-", 1)[0]
        ids = dc("ps", "-q", "worker").stdout.split()
        victim = next((i for i in ids if i.startswith(host) or host.startswith(i[:12])), None)
        check("the holding worker's container is found", victim is not None, f"{holder} vs {ids}")
        if victim is None:
            return
        subprocess.run(["docker", "kill", victim], capture_output=True, check=False)
        print(f"      killed worker container {victim[:12]} while it held job {job}")
        final = None
        end = time.monotonic() + 90
        while time.monotonic() < end:
            rows = json.loads(http("GET", base + "/api/jobs")[2])
            final = next((r for r in rows if r["id"] == job), None)
            if final and final["state"] in ("done", "failed"):
                break
            time.sleep(1)
        ok = bool(final and final["state"] == "done" and final["worker"] != holder and int(final["attempts"]) >= 2)
        check("after the kill another worker finishes the job (lease expired, re-queued)", ok, json.dumps(final))
        if ok:
            pages(base, "shop")
    finally:
        dc("down", "-v", "--remove-orphans", env=env, check_rc=False)
        left = subprocess.run(
            ["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=codebrief-e2e"],
            capture_output=True,
            text=True,
            check=False,
        )
        check("compose stack removed", not left.stdout.strip(), left.stdout)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--compose", action="store_true")
    a = ap.parse_args()
    compose() if a.compose else live()
    print(f"\n{'all checks passed' if not FAILS else str(len(FAILS)) + ' failed: ' + ', '.join(FAILS)}")
    return len(FAILS)


if __name__ == "__main__":
    raise SystemExit(main())
