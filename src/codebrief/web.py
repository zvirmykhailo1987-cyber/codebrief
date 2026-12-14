# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Web console and JSON API: browse a repository's call graph, see a symbol's callers, callees and the
tests that reach it, build a context pack, and review a diff - the review proposes, a person approves,
and every decision lands in the hash-chained audit log. Nothing is sent anywhere.

    codebrief serve                      # 127.0.0.1:8165, the repositories in CODEBRIEF_DB
    CODEBRIEF_DEMO=1 codebrief serve     # public demo: every visitor gets an isolated synthetic repository

The only script is ``static/graph.js`` (compiled from ``web_ts/graph.ts``), inlined on the symbol page
and allowed by its sha256 hash; every other page is served with ``script-src 'none'``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import math
import os
import secrets
import shutil
import stat
import tempfile
import threading
import time
import zipfile
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from codebrief import __version__, demo, review
from codebrief.indexer import index_repo
from codebrief.model import CALL_KINDS, Graph, Node
from codebrief.pack import build as build_pack
from codebrief.query import Engine
from codebrief.redact import redact
from codebrief.store import SQLiteStore, Store, open_store
from codebrief.walk import LANGS, UnsafePath, safe_join

HERE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
GRAPH_JS = (HERE / "static" / "graph.js").read_text(encoding="utf-8")
GRAPH_SHA = "sha256-" + base64.b64encode(hashlib.sha256(GRAPH_JS.encode("utf-8")).digest()).decode()
CSRF_COOKIE, SID_COOKIE, AUTH_COOKIE = "cb_csrf", "cb_sid", "cb_auth"
PUBLIC_PATHS = ("/healthz", "/login", "/static/")
MAX_BODY = 2_500_000  # any request body
MAX_ZIP = 2_000_000  # uploaded archive
MAX_UNZIPPED = 20_000_000
MAX_ZIP_FILES = 3_000
MAX_DIFF = 512_000
SOURCE_LINES = 120
REASON_LABEL = {
    "local-def": "same module", "import": "import", "module-attr": "module attribute", "self-method": "self.method",
    "cls-method": "cls.method", "class-attr": "class attribute", "super": "super()", "constructor": "constructor",
    "decorator": "decorator", "property": "property", "protocol": "protocol dunder", "attr-type": "attribute type",
    "local-type": "local type", "return-type": "return type", "pytest-fixture": "pytest fixture",
    "passed-as-value": "passed as value", "unique-name": "unique name match", "ambiguous-name": "ambiguous name match",
    "global-name": "global name match", "override": "override",
}  # fmt: skip


def num(n: float | None) -> str:
    return "—" if n is None else f"{n:,.0f}".replace(",", " ")


def pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def ago(ts: float) -> str:
    d = max(0, time.time() - ts)
    return (
        "just now"
        if d < 60
        else f"{d / 60:.0f} min ago"
        if d < 3600
        else f"{d / 3600:.0f} h ago"
        if d < 86400
        else time.strftime("%d %b %Y", time.localtime(ts))
    )


def scrub(text: str | None) -> str:
    """Secret redaction for anything a template shows from the code (signatures keep default values, docstrings)."""
    return redact(text or "")[0]


templates.env.filters.update(num=num, pct=pct, ago=ago, scrub=scrub)
templates.env.globals.update(REASON_LABEL=REASON_LABEL, num=num)


class RateLimiter:
    """Per-IP sliding window with bounded memory (an LRU of addresses)."""

    def __init__(self, per_ip: int, window_s: int, max_ips: int = 10_000) -> None:
        self.per_ip, self.window_s, self.max_ips = per_ip, window_s, max_ips
        self.hits: OrderedDict[str, deque[float]] = OrderedDict()
        self.lock = threading.Lock()

    def allow(self, ip: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.lock:
            q = self.hits.pop(ip, deque())
            while q and now - q[0] > self.window_s:
                q.popleft()
            self.hits[ip] = q
            while len(self.hits) > self.max_ips:
                self.hits.popitem(last=False)
            if len(q) >= self.per_ip:
                return False
            q.append(now)
            return True


@dataclass
class Workspace:
    """What one visitor sees: a store, the folders of its repositories, its pending reviews."""

    store: Store
    actor: str
    folder: Path | None = None  # demo sessions own a temp folder
    reviews: OrderedDict[str, dict[str, Any]] = field(default_factory=OrderedDict)
    last: float = field(default_factory=time.time)
    uploads: int = 0

    def close(self) -> None:
        self.store.close()
        if self.folder is not None:
            shutil.rmtree(self.folder, ignore_errors=True)


class Sessions:
    """Demo mode: one isolated workspace per visitor, created on first visit, dropped after ``ttl_s``."""

    def __init__(self, base: Path, max_sessions: int = 200, ttl_s: float = 3600) -> None:
        self.base, self.max, self.ttl = base, max_sessions, ttl_s
        self.items: OrderedDict[str, Workspace] = OrderedDict()
        self.lock = threading.Lock()

    def has(self, sid: str | None) -> bool:
        with self.lock:
            ws = self.items.get(sid) if sid else None
            return ws is not None and time.time() - ws.last <= self.ttl

    def get(self, sid: str | None) -> tuple[str, Workspace, bool]:
        now = time.time()
        with self.lock:
            for k in [k for k, w in self.items.items() if now - w.last > self.ttl]:
                self.items.pop(k).close()
            if sid and sid in self.items:
                ws = self.items.pop(sid)
                ws.last = now
                self.items[sid] = ws
                return sid, ws, False
            while len(self.items) >= self.max:
                self.items.popitem(last=False)[1].close()
            sid = secrets.token_urlsafe(18)
            folder = Path(tempfile.mkdtemp(prefix="cb-demo-", dir=self.base))
            ws = Workspace(
                SQLiteStore(folder / "codebrief.db"), actor="visitor-" + hashlib.sha256(sid.encode()).hexdigest()[:8], folder=folder
            )
            root = demo.synth(folder / "ledger", seed=int.from_bytes(hashlib.sha256(sid.encode()).digest()[:4], "big"))
            index_repo(root, ws.store, "ledger")
            self.items[sid] = ws
            return sid, ws, True


def safe_extract(data: bytes, dest: Path) -> int:
    """Extract an uploaded zip of source files; refuses traversal, links, bombs and anything but source."""
    if len(data) > MAX_ZIP:
        raise ValueError(f"archive larger than {MAX_ZIP // 1_000_000} MB")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("not a zip archive") from exc
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_FILES:
        raise ValueError(f"more than {MAX_ZIP_FILES} entries")
    total, n = 0, 0
    for info in infos:
        name = info.filename.replace("\\", "/")
        pp = PurePosixPath(name)
        if info.is_dir():
            continue
        if name.startswith("/") or ".." in pp.parts or ":" in name or not pp.parts:
            raise ValueError(f"unsafe path in archive: {name[:80]}")
        if stat.S_ISLNK(info.external_attr >> 16):
            raise ValueError(f"link in archive: {name[:80]}")
        if pp.suffix not in LANGS:
            continue
        total += info.file_size
        if total > MAX_UNZIPPED or (info.compress_size and info.file_size / info.compress_size > 200):
            raise ValueError("archive expands too much")
        target = safe_join(dest, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src:
            body = src.read(info.file_size + 1)
        if len(body) > info.file_size:
            raise ValueError("archive entry larger than declared")
        target.write_bytes(body)
        n += 1
    if n == 0:
        raise ValueError("no Python or TypeScript files in the archive")
    return n


# ── graph view geometry (server-rendered SVG; the script only enhances it) ─────────────────────
def graph_view(eng: Engine, center: Node, min_conf: float = 0.0, limit: int = 12) -> dict[str, Any]:
    callers = [h for h in eng.callers(center.id) if h.conf >= min_conf][:limit]
    callees = [h for h in eng.callees(center.id) if h.conf >= min_conf][:limit]
    rows = max(len(callers), len(callees), 1)
    rh, top, w, bw, bh = 46, 28, 900, 236, 32
    h = top * 2 + rows * rh
    cx = {"caller": 14, "center": (w - bw) // 2, "callee": w - bw - 14}

    def label(n: Node) -> str:
        s = n.qual or n.name
        return s if len(s) <= 30 else "…" + s[-29:]

    nodes: list[dict[str, Any]] = [{"id": center.id, "label": label(center), "at": f"{center.path}:{center.line}", "role": "center", "conf": 1.0,
              "x": cx["center"], "y": top + (rows * rh - bh) / 2, "test": center.is_test}]  # fmt: skip
    edges = []
    for role, hits in (("caller", callers), ("callee", callees)):
        span = len(hits) * rh
        y0 = top + (rows * rh - span) / 2
        for i, hit in enumerate(hits):
            n = hit.node
            y = y0 + i * rh + (rh - bh) / 2
            nodes.append({"id": n.id, "label": label(n), "at": f"{n.path}:{n.line}", "role": role, "conf": round(hit.conf, 3),
                          "x": cx[role], "y": y, "test": n.is_test})  # fmt: skip
            e = hit.via[-1] if hit.via else None
            if role == "caller":
                x1, y1, x2, y2 = cx["caller"] + bw, y + bh / 2, cx["center"], nodes[0]["y"] + bh / 2
                s, t = n.id, center.id
            else:
                x1, y1, x2, y2 = cx["center"] + bw, nodes[0]["y"] + bh / 2, cx["callee"], y + bh / 2
                s, t = center.id, n.id
            mx = (x1 + x2) / 2
            edges.append({"s": s, "t": t, "conf": round(hit.conf, 3), "reason": REASON_LABEL.get(e.reason, e.reason) if e else "",
                          "heur": hit.conf < 1.0, "d": f"M{x1:.1f},{y1:.1f} C{mx:.1f},{y1:.1f} {mx:.1f},{y2:.1f} {x2:.1f},{y2:.1f}"})  # fmt: skip
    data = {"nodes": [{k: n[k] for k in ("id", "label", "at", "role", "conf")} for n in nodes],
            "edges": [{k: e[k] for k in ("s", "t", "conf", "reason")} for e in edges]}  # fmt: skip
    return {"w": w, "h": h, "bw": bw, "bh": bh, "nodes": nodes, "edges": edges, "json": json.dumps(data).replace("</", "<\\/"),
            "more_callers": max(0, len(eng.inc.get(center.id, [])) - len(callers)), "more_callees": max(0, len(eng.out.get(center.id, [])) - len(callees))}  # fmt: skip


def nice_max(top: float, ticks: int = 4) -> int:
    """Right end of an integer axis with ``ticks`` equal steps of 1, 2, 3 or 5 x 10^k."""
    if top <= 0:
        return ticks
    raw = top / ticks
    mag = 10 ** max(0, math.floor(math.log10(raw))) if raw >= 1 else 1
    step = next(m * mag for m in (1, 2, 3, 5, 10) if m * mag >= raw)
    return int(step * ticks)


def reason_chart(g: Graph) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for e in g.edges:
        if e.kind in CALL_KINDS:
            counts[e.reason] = counts.get(e.reason, 0) + 1
    rows = sorted(counts.items(), key=lambda kv: -kv[1])[:10]
    vmax = nice_max(max((v for _, v in rows), default=0))
    out = [
        (REASON_LABEL.get(r, r), v, "heur" if r in ("unique-name", "ambiguous-name", "global-name", "passed-as-value") else "res")
        for r, v in rows
    ]
    return {"rows": out, "vmax": vmax, "total": sum(counts.values())}


def create_app(store: Store | None = None) -> FastAPI:
    app = FastAPI(title="codebrief", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    demo_mode = os.environ.get("CODEBRIEF_DEMO") == "1"
    secure_cookie = os.environ.get("CODEBRIEF_COOKIE_SECURE", "0") == "1"
    limiter = RateLimiter(int(os.environ.get("CODEBRIEF_RATE_PER_MIN", "30")), 60)
    # demo: every request counts, and a new workspace (a temp folder, a synthetic repo, an index) costs far
    # more than a page, so visitors without a session cookie get only a few per ten minutes
    demo_limiter = RateLimiter(int(os.environ.get("CODEBRIEF_DEMO_RATE_PER_MIN", "120")), 60)
    session_limiter = RateLimiter(int(os.environ.get("CODEBRIEF_NEW_SESSIONS_PER_10MIN", "6")), 600)
    trust_proxy = os.environ.get("CODEBRIEF_TRUST_PROXY") == "1"
    token = os.environ.get("CODEBRIEF_TOKEN", "")
    auth_value = hmac.new(token.encode(), b"codebrief-console", hashlib.sha256).hexdigest() if token else ""
    local_ws = (
        None
        if demo_mode
        else Workspace(store or open_store(os.environ.get("CODEBRIEF_DB")), actor=os.environ.get("CODEBRIEF_ACTOR", "local"))
    )
    sessions = Sessions(Path(os.environ.get("CODEBRIEF_DEMO_DIR") or tempfile.gettempdir())) if demo_mode else None
    allowed_roots = [Path(p).resolve() for p in os.environ.get("CODEBRIEF_ROOTS", "").split(os.pathsep) if p.strip()]
    # DNS rebinding: a web page can point its own host name at 127.0.0.1 and then read this console as
    # same-origin. The local console only answers to loopback names (plus CODEBRIEF_ALLOWED_HOSTS).
    allowed_hosts = {
        "127.0.0.1",
        "localhost",
        "[::1]",
        *(h.strip().lower() for h in os.environ.get("CODEBRIEF_ALLOWED_HOSTS", "").split(",") if h.strip()),
    }
    engines: dict[tuple[int, str, str], Engine] = {}
    lock = threading.Lock()

    def client_ip(request: Request) -> str:
        if trust_proxy:  # behind your own reverse proxy: the address it appended last is the client's
            fwd = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
            if fwd:
                return fwd[-1]
        return request.client.host if request.client else "?"

    def workspace(request: Request) -> Workspace:
        if local_ws is not None:
            return local_ws
        assert sessions is not None
        cookie = request.cookies.get(SID_COOKIE)
        if not sessions.has(cookie) and not session_limiter.allow(client_ip(request)):
            raise HTTPException(429, "Too many new demo sessions from this address. Keep the cookie, or wait ten minutes.")
        sid, ws, new = sessions.get(cookie)
        if new:
            request.state.new_sid = sid
        return ws

    def engine(ws: Workspace, repo: str) -> tuple[Engine, Path]:
        info = ws.store.repo(repo)
        if info is None:
            raise HTTPException(404, "No repository with that name in this workspace.")
        key = (id(ws), repo, info.snapshot)
        with lock:
            eng = engines.get(key)
            if eng is None:
                if len(engines) > 64:
                    engines.clear()
                eng = engines[key] = Engine(ws.store.graph(repo))
        return eng, Path(info.root)

    def limit(request: Request) -> None:
        if not limiter.allow(client_ip(request)):
            raise HTTPException(429, "Too many requests in a short time. Wait a minute and try again.")

    def check_csrf(request: Request, token: str) -> None:
        cookie = request.cookies.get(CSRF_COOKIE, "")
        if not cookie or not hmac.compare_digest(cookie.encode(), token.encode()):
            raise HTTPException(403, "The form expired. Reload the page and try again.")

    def csrf_token(request: Request) -> str:
        tok = request.cookies.get(CSRF_COOKIE) or getattr(request.state, "csrf", None)
        if not tok:
            tok = request.state.csrf = secrets.token_urlsafe(24)
        return str(tok)

    def authed(request: Request) -> bool:
        bearer = request.headers.get("authorization", "")
        if bearer[:7].lower() == "bearer " and hmac.compare_digest(bearer[7:].strip().encode(), token.encode()):
            return True
        cookie = request.cookies.get(AUTH_COOKIE, "")
        return bool(cookie) and hmac.compare_digest(cookie.encode(), auth_value.encode())

    def safe_next(target: str) -> str:
        return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/"

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Any:
        host = request.headers.get("host", "").lower()
        host = host.rsplit(":", 1)[0] if not host.endswith("]") else host  # strip the port; keep "[::1]"
        if not demo_mode and host not in allowed_hosts:
            return JSONResponse({"error": "Unknown Host header; set CODEBRIEF_ALLOWED_HOSTS to serve this name."}, status_code=421)
        path = request.url.path
        public = path == "/healthz" or path == "/login" or path.startswith("/static/")
        if demo_mode and not path.startswith("/static/") and not demo_limiter.allow(client_ip(request)):
            return _error_response(request, 429, "Too many requests in a short time. Wait a minute and try again.")
        if token and not public and not authed(request):
            if path.startswith("/api/"):
                return JSONResponse({"error": "Send Authorization: Bearer <CODEBRIEF_TOKEN>."}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer"})  # fmt: skip
            return RedirectResponse("/login?next=" + quote(path, safe="/"), status_code=303)
        if request.method in ("POST", "PUT", "PATCH") and int(request.headers.get("content-length") or 0) > MAX_BODY:
            return _error_response(request, 413, f"The request is larger than {MAX_BODY // 1_000_000} MB.")
        resp = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        script = f"'{GRAPH_SHA}'" if getattr(request.state, "graph_js", False) else "'none'"
        resp.headers["Content-Security-Policy"] = (
            f"default-src 'none'; img-src 'self' data:; style-src 'self'; font-src 'self'; script-src {script}; "
            "connect-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        if getattr(request.state, "new_sid", None):
            resp.set_cookie(SID_COOKIE, request.state.new_sid, httponly=True, samesite="lax", secure=secure_cookie, max_age=3600)
        if getattr(request.state, "csrf", None):
            resp.set_cookie(CSRF_COOKIE, request.state.csrf, httponly=True, samesite="strict", secure=secure_cookie)
        return resp

    def page(request: Request, name: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        base = {"path": request.url.path, "version": __version__, "demo": demo_mode, "csrf": csrf_token(request)}
        return templates.TemplateResponse(request, name, {**base, **ctx}, status_code=status)

    def _error_response(request: Request, status: int, detail: str) -> Response:
        if request.url.path.startswith("/api/") or "html" not in request.headers.get("accept", "html"):
            return JSONResponse({"error": detail}, status_code=status)
        return templates.TemplateResponse(request, "error.html", {"path": request.url.path, "version": __version__, "demo": demo_mode,
                                                                  "status": status, "detail": detail, "csrf": ""}, status_code=status)  # fmt: skip

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        detail = "This page does not exist." if exc.status_code == 404 and exc.detail == "Not Found" else str(exc.detail)
        return _error_response(request, exc.status_code, detail)

    @app.exception_handler(RequestValidationError)
    async def bad_input(request: Request, exc: RequestValidationError) -> Response:
        return _error_response(request, 422, "Some of the input is missing or not valid.")

    # ── pages ───────────────────────────────────────────────────────────────────────────────
    @app.get("/", response_class=HTMLResponse)
    def home(request: Request) -> HTMLResponse:
        ws = workspace(request)
        repos = ws.store.repos()
        return page(request, "home.html", repos=repos, ok_audit=ws.store.audit_verify(), state="ready" if repos else "empty")

    @app.get("/r/{repo}", response_class=HTMLResponse)
    def repo_page(request: Request, repo: str) -> HTMLResponse:
        ws = workspace(request)
        eng, _ = engine(ws, repo)
        g = eng.g
        info = ws.store.repo(repo)
        defs = [n for n in g.nodes.values() if n.kind != "module"]
        calls = [e for e in g.edges if e.kind in CALL_KINDS]
        resolved = sum(1 for e in calls if e.weight >= 1.0)
        hubs_all = sorted((n for n in defs if not n.is_test), key=lambda n: (-len(eng.inc.get(n.id, [])), n.id))[:12]
        hubs = []
        for n in hubs_all:
            tests = eng.impact(n.id, max_depth=12)["tests"]
            assert isinstance(tests, list)
            hubs.append({"n": n, "callers": len(eng.inc.get(n.id, [])), "tests": len(tests)})
        stats = {
            "files": len(ws.store.files(repo)), "skipped": len(ws.store.skipped(repo)), "errors": len(g.errors),
            "symbols": len(defs), "tests": sum(1 for n in defs if n.is_test), "calls": len(calls),
            "resolved": resolved / len(calls) if calls else None,
        }  # fmt: skip
        return page(
            request, "repo.html", repo=repo, info=info, stats=stats, hubs=hubs, chart=reason_chart(g), errors=sorted(g.errors.items())[:20]
        )

    @app.get("/r/{repo}/search", response_class=HTMLResponse)
    def search(request: Request, repo: str, q: str = "") -> HTMLResponse:
        ws = workspace(request)
        eng, _ = engine(ws, repo)
        q = q.strip()[:200]
        hits: list[Node] = []
        if q:
            hits = eng.find(q, limit=50)
            if not hits:
                low = q.lower()
                hits = sorted(
                    (n for n in eng.g.nodes.values() if low in (n.qual or n.name).lower()), key=lambda n: (n.is_test, len(n.qual), n.id)
                )[:50]
        return page(request, "search.html", repo=repo, q=q, hits=hits, eng=eng, state="ready" if hits or not q else "empty")

    @app.get("/r/{repo}/symbol/{sid:path}", response_class=HTMLResponse)
    def symbol_page(request: Request, repo: str, sid: str, min_conf: int = 0, depth: int = 1) -> HTMLResponse:
        ws = workspace(request)
        eng, root = engine(ws, repo)
        n = eng.g.nodes.get(sid)
        if n is None:
            raise HTTPException(404, "No symbol with that id. It may have been renamed since the last index.")
        depth = max(1, min(depth, 3))
        mc = max(0, min(min_conf, 100))
        imp = eng.impact(n.id)
        source: list[tuple[int, str]] = []
        try:
            lines = safe_join(root, n.path).read_text(encoding="utf-8", errors="replace").splitlines()
            text, _ = redact("\n".join(lines[n.first - 1 : min(n.end, n.first - 1 + SOURCE_LINES)]))
            source = list(enumerate(text.split("\n"), start=n.first))
        except (UnsafePath, OSError):
            source = []
        request.state.graph_js = True
        return page(request, "symbol.html", repo=repo, n=n, callers=eng.callers(n.id, depth)[:80], callees=eng.callees(n.id, depth)[:80],
                    impact=imp, view=graph_view(eng, n, mc / 100), min_conf=mc, depth=depth, source=source, truncated=n.end - n.first + 1 > SOURCE_LINES,
                    graph_js=GRAPH_JS, subclasses=eng.subclasses(n.id) if n.kind == "class" else [])  # fmt: skip

    @app.get("/r/{repo}/pack", response_class=HTMLResponse)
    def pack_form(request: Request, repo: str) -> HTMLResponse:
        engine(workspace(request), repo)
        return page(request, "pack.html", repo=repo, question="", budget=2000, result=None, error=None)

    @app.post("/r/{repo}/pack", response_class=HTMLResponse)
    def pack_post(request: Request, repo: str, question: str = Form(""), budget: int = Form(2000), csrf: str = Form("")) -> HTMLResponse:
        check_csrf(request, csrf)
        limit(request)
        eng, root = engine(workspace(request), repo)
        question, budget = question.strip()[:500], max(200, min(budget, 20000))
        if not question:
            return page(request, "pack.html", 400, repo=repo, question="", budget=budget, result=None, error="Write a question first.")
        t0 = time.perf_counter()
        result = build_pack(eng.g, root, question, budget)
        return page(
            request,
            "pack.html",
            repo=repo,
            question=question,
            budget=budget,
            result=result,
            ms=(time.perf_counter() - t0) * 1000,
            error=None,
        )

    @app.get("/r/{repo}/review", response_class=HTMLResponse)
    def review_form(request: Request, repo: str) -> HTMLResponse:
        ws = workspace(request)
        engine(ws, repo)
        recent = [(rid, r) for rid, r in reversed(ws.reviews.items()) if r["repo"] == repo]
        return page(request, "review_form.html", repo=repo, error=None, diff="", recent=recent)

    @app.post("/r/{repo}/review")
    async def review_post(
        request: Request, repo: str, diff: str = Form(""), file: UploadFile | None = File(None), csrf: str = Form("")
    ) -> Response:
        check_csrf(request, csrf)
        limit(request)
        ws = workspace(request)
        eng, root = engine(ws, repo)
        if file is not None and file.filename:
            raw = await file.read(MAX_DIFF + 1)
            if len(raw) > MAX_DIFF:
                return page(
                    request, "review_form.html", 413, repo=repo, error=f"The diff is larger than {MAX_DIFF // 1000} KB.", diff="", recent=[]
                )
            diff = raw.decode("utf-8", "replace")
        if len(diff.encode("utf-8", "replace")) > MAX_DIFF:
            return page(
                request, "review_form.html", 413, repo=repo, error=f"The diff is larger than {MAX_DIFF // 1000} KB.", diff="", recent=[]
            )
        if not review.parse_diff(diff):
            return page(
                request,
                "review_form.html",
                400,
                repo=repo,
                error="That is not a unified diff (git diff output).",
                diff=diff[:20000],
                recent=[],
            )
        r = (await run_in_threadpool(review.review_diff, eng.g, diff, "pasted diff", root=root)).as_dict()
        rid = secrets.token_hex(6)
        ws.reviews[rid] = {"repo": repo, "review": r, "decisions": {}, "at": time.time()}
        while len(ws.reviews) > 30:
            ws.reviews.popitem(last=False)
        ws.store.audit(ws.actor, "review.created", {"repo": repo, "review": rid, "risk": r["risk"], "symbols": r["plan"]["symbols"][:50]})
        return RedirectResponse(f"/r/{repo}/review/{rid}", status_code=303)

    @app.get("/r/{repo}/review/{rid}", response_class=HTMLResponse)
    def review_page(request: Request, repo: str, rid: str) -> HTMLResponse:
        ws = workspace(request)
        engine(ws, repo)
        item = ws.reviews.get(rid)
        if item is None or item["repo"] != repo:
            raise HTTPException(404, "This review is no longer kept (reviews live in memory). Run it again.")
        return page(request, "review.html", repo=repo, rid=rid, r=item["review"], decisions=item["decisions"])

    @app.post("/r/{repo}/review/{rid}/decide")
    def decide(
        request: Request,
        repo: str,
        rid: str,
        proposal: str = Form(...),
        decision: str = Form(...),
        note: str = Form(""),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        ws = workspace(request)
        item = ws.reviews.get(rid)
        if item is None or item["repo"] != repo:
            raise HTTPException(404, "This review is no longer kept. Run it again.")
        if decision not in ("approve", "reject"):
            raise HTTPException(400, "Choose approve or reject.")
        if proposal not in {p["id"] for p in item["review"]["proposals"]}:
            raise HTTPException(400, "Unknown proposal.")
        note = note.strip()[:500]
        digest = ws.store.audit(ws.actor, f"proposal.{decision}", {"repo": repo, "review": rid, "proposal": proposal, "note": note})
        item["decisions"][proposal] = {"decision": decision, "note": note, "hash": digest, "at": time.time()}
        return RedirectResponse(f"/r/{repo}/review/{rid}#p-{proposal}", status_code=303)

    @app.get("/audit", response_class=HTMLResponse)
    def audit(request: Request) -> HTMLResponse:
        ws = workspace(request)
        ok, n = ws.store.audit_verify()
        rows = list(reversed(ws.store.audit_log()))[:200]
        for r in rows:
            r["data"] = json.loads(r["payload"])
        return page(request, "audit.html", rows=rows, ok=ok, n=n, state="ready" if rows else "empty")

    @app.post("/upload")
    async def upload(request: Request, file: UploadFile = File(...), csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        if not demo_mode:
            raise HTTPException(404, "Uploads are part of the demo; index local code with `codebrief index PATH`.")
        limit(request)
        ws = workspace(request)
        raw = await file.read(MAX_ZIP + 1)
        if ws.uploads >= 5:
            raise HTTPException(429, "Five uploads per session. Start a new session to upload more.")
        assert ws.folder is not None
        ws.uploads += 1
        dest = ws.folder / f"upload-{ws.uploads}"
        try:
            n = safe_extract(raw, dest)
        except (ValueError, UnsafePath) as exc:
            shutil.rmtree(dest, ignore_errors=True)
            repos = ws.store.repos()
            return page(request, "home.html", 400, repos=repos, ok_audit=ws.store.audit_verify(), upload_error=str(exc), state="error")
        rep = index_repo(dest, ws.store, "upload")
        ws.store.audit(ws.actor, "upload.indexed", {"files": n, "symbols": rep.nodes, "snapshot": rep.snapshot})
        return RedirectResponse("/r/upload", status_code=303)

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/") -> Response:
        if not token:
            return RedirectResponse("/", status_code=303)
        return page(request, "login.html", next=safe_next(next), error="")

    @app.post("/login", response_class=HTMLResponse)
    def login(request: Request, token_in: str = Form("", alias="token"), next: str = Form("/"), csrf: str = Form("")) -> Response:
        if not token:
            return RedirectResponse("/", status_code=303)
        check_csrf(request, csrf)
        limit(request)  # slows guessing down to the API rate
        if not hmac.compare_digest(token_in.encode(), token.encode()):
            return page(request, "login.html", 401, next=safe_next(next), error="That is not the token this console was started with.")
        resp = RedirectResponse(safe_next(next), status_code=303)
        resp.set_cookie(AUTH_COOKIE, auth_value, httponly=True, samesite="strict", secure=secure_cookie, max_age=12 * 3600)
        assert local_ws is not None or sessions is not None
        if local_ws is not None:
            local_ws.store.audit(local_ws.actor, "console.login", {"ip": client_ip(request)})
        return resp

    @app.get("/healthz")
    def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__, "mode": "demo" if demo_mode else "local"}

    # ── JSON API ────────────────────────────────────────────────────────────────────────────
    def hit_json(h: Any) -> dict[str, Any]:
        return {"id": h.node.id, "at": f"{h.node.path}:{h.node.line}", "depth": h.depth, "conf": round(h.conf, 3),
                "reason": h.via[-1].reason if h.via else ""}  # fmt: skip

    @app.get("/api/repos")
    def api_repos(request: Request) -> list[dict[str, Any]]:
        return [
            {"name": r.name, "snapshot": r.snapshot, "head": r.head, "indexed_at": r.indexed_at, "stats": r.stats}
            for r in workspace(request).store.repos()
        ]

    @app.get("/api/repos/{repo}/symbols")
    def api_symbols(request: Request, repo: str, q: str) -> list[dict[str, Any]]:
        eng, _ = engine(workspace(request), repo)
        return [{"id": n.id, "kind": n.kind, "at": f"{n.path}:{n.line}", "sig": scrub(n.sig)} for n in eng.find(q[:200], limit=20)]

    @app.get("/api/repos/{repo}/neighbors")
    def api_neighbors(request: Request, repo: str, name: str, direction: str = "callers", depth: int = 1) -> list[dict[str, Any]]:
        eng, _ = engine(workspace(request), repo)
        try:
            hits = eng.callees(name, min(depth, 4)) if direction == "callees" else eng.callers(name, min(depth, 4))
        except KeyError as exc:
            raise HTTPException(404, str(exc.args[0])) from exc
        return [hit_json(h) for h in hits[:200]]

    @app.get("/api/repos/{repo}/impact")
    def api_impact(request: Request, repo: str, name: str, min_conf: float = 0.0) -> dict[str, Any]:
        eng, _ = engine(workspace(request), repo)
        try:
            res = eng.impact(name, min_conf=min_conf)
        except KeyError as exc:
            raise HTTPException(404, str(exc.args[0])) from exc
        tests, impacted = res["tests"], res["impacted"]
        assert isinstance(tests, list) and isinstance(impacted, list)
        return {
            "target": res["target"].id,  # type: ignore[attr-defined]
            "dependents": len(impacted),
            "tests": [hit_json(h) for h in tests[:200]],
            "tests_total": len(tests),
        }

    @app.post("/api/repos/{repo}/pack")
    async def api_pack(request: Request, repo: str) -> dict[str, Any]:
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(415, "Send JSON.")  # a cross-site form cannot send this content type
        limit(request)
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("question"), str):
            raise HTTPException(422, 'Expected {"question": str, "budget": int}.')
        eng, root = engine(workspace(request), repo)
        # async handlers run on the event loop: CPU and disk work goes to the thread pool so one request cannot stall the rest
        p = await run_in_threadpool(build_pack, eng.g, root, body["question"][:500], max(200, min(int(body.get("budget", 3000)), 20000)))
        return {
            "text": p.text,
            "tokens": p.tokens,
            "budget": p.budget,
            "symbols": p.symbols,
            "bodies": p.bodies,
            "redactions": p.redactions,
        }

    @app.post("/api/jobs")
    async def api_job(request: Request) -> JSONResponse:
        if demo_mode:
            raise HTTPException(404, "Not available in the demo.")
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(415, "Send JSON.")
        limit(request)
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("path"), str):
            raise HTTPException(422, 'Expected {"path": str, "repo": str}.')
        root = Path(body["path"]).resolve()
        if not any(root == a or a in root.parents for a in allowed_roots):
            raise HTTPException(403, "That folder is outside CODEBRIEF_ROOTS.")
        if not root.is_dir():
            raise HTTPException(404, "No such folder.")
        from codebrief import worker
        from codebrief.indexer import default_name

        assert local_ws is not None
        name = str(body.get("repo") or default_name(local_ws.store, root))[:100]
        prev = local_ws.store.repo(name)
        if prev is not None and prev.root != str(root) and body.get("replace") is not True:
            raise HTTPException(409, f'{name!r} is already indexed from another folder; pick another repo name or send "replace": true.')
        job_id, created = await run_in_threadpool(
            worker.enqueue, local_ws.store, name, root, os.environ.get("CODEBRIEF_REDIS")
        )  # scans the tree
        local_ws.store.audit(local_ws.actor, "job.enqueued", {"job": job_id, "repo": name, "created": created})
        return JSONResponse({"job": job_id, "created": created}, status_code=202 if created else 200)

    @app.post("/api/jobs/{job_id}/retry")
    def api_job_retry(request: Request, job_id: str) -> JSONResponse:
        if demo_mode:
            raise HTTPException(404, "Not available in the demo.")
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(415, "Send JSON.")
        limit(request)
        from codebrief import worker

        assert local_ws is not None
        if not worker.retry(local_ws.store, job_id[:40], os.environ.get("CODEBRIEF_REDIS")):
            raise HTTPException(409, "Only a failed job can be retried.")
        local_ws.store.audit(local_ws.actor, "job.retried", {"job": job_id[:40]})
        return JSONResponse({"job": job_id[:40], "state": "queued"}, status_code=202)

    @app.get("/api/jobs")
    def api_jobs(request: Request, state: str | None = None) -> list[dict[str, Any]]:
        if demo_mode:
            raise HTTPException(404, "Not available in the demo.")
        assert local_ws is not None
        return local_ws.store.jobs(state=state)

    app.state.sessions = sessions
    app.state.workspace = local_ws
    return app
