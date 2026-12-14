# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
from __future__ import annotations

import base64
import hashlib
import io
import re
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from codebrief import web
from codebrief.indexer import index_repo
from codebrief.store import SQLiteStore

CONSOLE_TOKEN = "console-" + "t" * 16  # a test value, built so secret scanners do not flag the fixture
DIFF = "--- a/src/shop/pricing.py\n+++ b/src/shop/pricing.py\n@@ -14 +14 @@\n-    return qty * price\n+    return round(qty * price, 2)\n@@ -18 +18 @@\n-    return line_total(1, 2)\n+    return line_total(2, 2)\n"


@pytest.fixture
def client(shop: Path, store: SQLiteStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.delenv("CODEBRIEF_DEMO", raising=False)
    monkeypatch.setenv("CODEBRIEF_ROOTS", str(shop.parent))
    index_repo(shop, store, "shop")
    with TestClient(web.create_app(store)) as c:
        yield c


@pytest.fixture
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("CODEBRIEF_DEMO", "1")
    monkeypatch.setenv("CODEBRIEF_DEMO_DIR", str(tmp_path))
    monkeypatch.setenv("CODEBRIEF_NEW_SESSIONS_PER_10MIN", "100")  # these tests are many visitors from one test client
    with TestClient(web.create_app()) as c:
        yield c


def csrf(c: TestClient, url: str) -> str:
    html = c.get(url).text
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, url
    return m.group(1)


def test_pages_render_with_security_headers(client: TestClient) -> None:
    for url in ("/", "/r/shop", "/r/shop/search?q=total", "/r/shop/pack", "/r/shop/review", "/audit"):
        r = client.get(url)
        assert r.status_code == 200, url
        csp = r.headers["content-security-policy"]
        assert "script-src 'none'" in csp and "frame-ancestors 'none'" in csp
        assert r.headers["x-frame-options"] == "DENY" and "<script" not in r.text.replace('type="application/json"', "")


def test_symbol_page_inlines_only_the_hashed_script(client: TestClient) -> None:
    r = client.get("/r/shop/symbol/shop.pricing:line_total")
    assert r.status_code == 200
    assert "Cart.total" in r.text or "total" in r.text
    js = re.search(r'<script type="module">(.*?)</script>', r.text, re.S)
    assert js is not None
    digest = "sha256-" + base64.b64encode(hashlib.sha256(js.group(1).encode()).digest()).decode()
    assert f"script-src '{digest}'" in r.headers["content-security-policy"]
    assert js.group(1) == (Path(web.__file__).parent / "static" / "graph.js").read_text(encoding="utf-8")
    assert 'class="graph"' in r.text and 'id="graph-data"' in r.text
    # the server-rendered graph honours the confidence filter without the script
    low = client.get("/r/shop/symbol/shop.pricing:line_total?min_conf=100&depth=9")
    assert low.status_code == 200


def test_escaping_of_hostile_names(client: TestClient) -> None:
    r = client.get("/r/shop/search", params={"q": "<script>alert(1)</script>"})
    assert r.status_code == 200 and "<script>alert(1)" not in r.text and "&lt;script&gt;" in r.text


def test_not_found_and_bad_input(client: TestClient) -> None:
    assert client.get("/r/nope").status_code == 404
    r = client.get("/r/shop/symbol/no.such:thing")
    assert r.status_code == 404 and "No symbol" in r.text
    assert client.get("/nowhere").status_code == 404
    assert client.get("/api/repos/shop/impact").status_code == 422
    assert client.get("/api/repos/shop/impact", params={"name": "zzz_none"}).json()["error"]


def test_csrf_required_on_every_form(client: TestClient) -> None:
    for url, data in (("/r/shop/pack", {"question": "x"}), ("/r/shop/review", {"diff": DIFF})):
        r = client.post(url, data={**data, "csrf": "forged"})
        assert r.status_code == 403, url


def test_full_cycle_review_approve_audit(client: TestClient) -> None:
    tok = csrf(client, "/r/shop/review")
    r = client.post("/r/shop/review", data={"diff": DIFF, "csrf": tok}, follow_redirects=False)
    assert r.status_code == 303
    page = client.get(r.headers["location"])
    assert "Risk" in page.text and "Proposals" in page.text
    pids = re.findall(r'name="proposal" value="([^"]+)"', page.text)
    assert "run-tests" in pids and any(p.startswith("add-test:") for p in pids)
    loc = r.headers["location"]
    d = client.post(
        loc + "/decide",
        data={"proposal": "run-tests", "decision": "approve", "note": "ran them <b>ok</b>", "csrf": tok},
        follow_redirects=False,
    )
    assert d.status_code == 303
    gap = next(p for p in pids if p.startswith("add-test:"))
    client.post(loc + "/decide", data={"proposal": gap, "decision": "reject", "csrf": tok})
    after = client.get(loc).text
    assert "approved" in after and "rejected" in after and "<b>ok</b>" not in after
    audit = client.get("/audit").text
    assert "Chain intact: 3 entries" in audit and "proposal.approve" in audit and "proposal.reject" in audit
    assert client.post(loc + "/decide", data={"proposal": "nope", "decision": "approve", "csrf": tok}).status_code == 400
    assert client.post(loc + "/decide", data={"proposal": "run-tests", "decision": "maybe", "csrf": tok}).status_code == 400
    assert client.get("/r/shop/review/ffffff").status_code == 404
    assert "Recent reviews" in client.get("/r/shop/review").text


def test_review_upload_limits_and_garbage(client: TestClient) -> None:
    tok = csrf(client, "/r/shop/review")
    assert client.post("/r/shop/review", data={"diff": "hello", "csrf": tok}).status_code == 400
    big = ("+" + "x" * 99 + "\n") * 6000
    assert client.post("/r/shop/review", data={"csrf": tok}, files={"file": ("a.diff", big.encode())}).status_code == 413
    assert client.post("/r/shop/review", data={"csrf": tok, "diff": big}).status_code == 413
    ok = client.post("/r/shop/review", data={"csrf": tok}, files={"file": ("a.diff", DIFF.encode())}, follow_redirects=False)
    assert ok.status_code == 303
    huge = client.post("/r/shop/review", content=b"x" * (web.MAX_BODY + 10), headers={"content-type": "application/octet-stream"})
    assert huge.status_code == 413


def test_pack_form_and_api(client: TestClient) -> None:
    tok = csrf(client, "/r/shop/pack")
    r = client.post("/r/shop/pack", data={"question": "how is line_total priced", "budget": "500", "csrf": tok})
    assert r.status_code == 200 and "pricing.py" in r.text
    assert client.post("/r/shop/pack", data={"question": " ", "csrf": tok}).status_code == 400
    api = client.post("/api/repos/shop/pack", json={"question": "line_total", "budget": 300})
    assert api.status_code == 200 and api.json()["tokens"] <= 300
    assert client.post("/api/repos/shop/pack", data={"question": "x"}).status_code == 415
    assert client.post("/api/repos/shop/pack", json=["x"]).status_code == 422


def test_json_api(client: TestClient) -> None:
    repos = client.get("/api/repos").json()
    assert repos[0]["name"] == "shop"
    syms = client.get("/api/repos/shop/symbols", params={"q": "line_total"}).json()
    assert syms[0]["id"] == "shop.pricing:line_total"
    callers = client.get("/api/repos/shop/neighbors", params={"name": "line_total"}).json()
    assert callers and all(0 < c["conf"] <= 1 for c in callers)
    assert client.get("/api/repos/shop/neighbors", params={"name": "line_total", "direction": "callees"}).status_code == 200
    assert client.get("/api/repos/shop/neighbors", params={"name": "zzz"}).status_code == 404
    imp = client.get("/api/repos/shop/impact", params={"name": "line_total"}).json()
    assert imp["tests_total"] >= 1
    assert client.get("/healthz").json()["mode"] == "local"


def test_jobs_api_is_confined_to_allowed_roots(client: TestClient, shop: Path, tmp_path: Path) -> None:
    r = client.post("/api/jobs", json={"path": str(shop), "repo": "shop2"})
    assert r.status_code == 202 and r.json()["created"]
    again = client.post("/api/jobs", json={"path": str(shop), "repo": "shop2"})
    assert again.status_code == 200 and again.json() == {"job": r.json()["job"], "created": False}
    assert client.get("/api/jobs").json()[0]["state"] == "queued"
    assert client.post("/api/jobs", json={"path": "C:/Windows" if Path("C:/").exists() else "/etc"}).status_code == 403
    assert client.post("/api/jobs", json={"path": str(shop / "missing")}).status_code == 404
    assert client.post("/api/jobs", data={"path": str(shop)}).status_code == 415
    assert client.post("/api/jobs", json={"nope": 1}).status_code == 422


def test_rate_limit(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    lim = web.RateLimiter(2, 60)
    assert lim.allow("a", 0) and lim.allow("a", 1) and not lim.allow("a", 2) and lim.allow("a", 120)
    small = web.RateLimiter(1, 60, max_ips=2)
    for ip in "abc":
        small.allow(ip)
    assert list(small.hits) == ["b", "c"]


def test_rate_limit_through_http(shop: Path, store: SQLiteStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEBRIEF_RATE_PER_MIN", "2")
    monkeypatch.delenv("CODEBRIEF_DEMO", raising=False)
    index_repo(shop, store, "shop")
    with TestClient(web.create_app(store)) as c:
        codes = [c.post("/api/repos/shop/pack", json={"question": "x"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


# --- demo mode -----------------------------------------------------------------------------------


def _zip(entries: dict[str, bytes], link: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in entries.items():
            z.writestr(name, body)
        if link:
            info = zipfile.ZipInfo(link)
            info.external_attr = 0o120777 << 16
            z.writestr(info, "/etc/passwd")
    return buf.getvalue()


def test_demo_sessions_are_isolated(demo: TestClient, tmp_path: Path) -> None:
    home = demo.get("/")
    assert home.status_code == 200 and "ledger" in home.text and "demo" in home.text
    assert "cb_sid" in demo.cookies
    tok = csrf(demo, "/r/ledger/review")
    diff = "--- a/ledger/importer.py\n+++ b/ledger/importer.py\n@@ -24 +24 @@\n-    return x\n+    return y\n"
    r = demo.post("/r/ledger/review", data={"diff": diff, "csrf": tok}, follow_redirects=False)
    assert r.status_code == 303 and "audit_trail" in demo.get(r.headers["location"]).text
    with TestClient(demo.app) as other:
        assert other.get("/").status_code == 200
        assert other.cookies["cb_sid"] != demo.cookies["cb_sid"]
        assert other.get(r.headers["location"]).status_code == 404  # another visitor cannot see the review
        assert "Chain intact: 0 entries" in other.get("/audit").text
    assert "Chain intact: 1 entries" in demo.get("/audit").text
    assert demo.post("/api/jobs", json={"path": str(tmp_path)}).status_code == 404
    assert demo.get("/api/jobs").status_code == 404
    assert demo.get("/healthz").json()["mode"] == "demo"


def test_demo_upload_and_hostile_archives(demo: TestClient) -> None:
    tok = csrf(demo, "/")
    good = _zip({"pkg/a.py": b"def f():\n    return g()\n\ndef g():\n    return 1\n", "pkg/notes.txt": b"x", "pkg/b.bin": b"\0"})
    r = demo.post("/upload", data={"csrf": tok}, files={"file": ("p.zip", good)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/r/upload"
    assert re.search(r">(pkg.)?a:f<", demo.get("/r/upload/search?q=f").text)
    for bad, msg in (
        (_zip({"../evil.py": b"x=1"}), "unsafe path"),
        (_zip({"/abs.py": b"x=1"}), "unsafe path"),
        (_zip({"ok.py": b"x=1"}, link="link.py"), "link"),
        (_zip({"notes.txt": b"x"}), "no Python"),
        (b"not a zip", "not a zip"),
        (_zip({"bomb.py": b"0" * 3_000_000}), "expands too much"),
    ):
        with TestClient(demo.app) as visitor:  # a fresh visitor each time: the per-session upload limit is 5
            vtok = csrf(visitor, "/")
            resp = visitor.post("/upload", data={"csrf": vtok}, files={"file": ("x.zip", bad)})
        assert resp.status_code == 400 and msg in resp.text, msg


def test_upload_needs_demo_and_csrf(client: TestClient, demo: TestClient) -> None:
    tok = csrf(client, "/r/shop/pack")
    assert client.post("/upload", data={"csrf": tok}, files={"file": ("p.zip", b"x")}).status_code == 404
    assert demo.post("/upload", data={"csrf": "x"}, files={"file": ("p.zip", b"x")}).status_code == 403


def test_safe_extract_limits(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="larger than"):
        web.safe_extract(b"x" * (web.MAX_ZIP + 1), tmp_path)
    many = _zip({f"m{i}.txt": b"" for i in range(web.MAX_ZIP_FILES + 1)})
    with pytest.raises(ValueError, match="entries"):
        web.safe_extract(many, tmp_path)
    assert web.safe_extract(_zip({"d/": b"", "d/x.py": b"y = 1\n"}), tmp_path / "o") == 1


def test_sessions_expire_and_are_bounded(tmp_path: Path) -> None:
    s = web.Sessions(tmp_path, max_sessions=2, ttl_s=1000)
    a, ws_a, new = s.get(None)
    assert new and ws_a.folder is not None and (ws_a.folder / "ledger").is_dir()
    assert s.get(a)[1] is ws_a
    s.get(None)
    s.get(None)  # evicts the oldest
    assert a not in s.items and not ws_a.folder.exists()
    s.ttl = -1
    s.get(None)
    assert len(s.items) == 1


def test_filters() -> None:
    assert web.num(1234567) == "1 234 567" and web.num(None) == "—"
    assert web.pct(0.5) == "50%" and web.pct(None) == "—"
    import time

    assert web.ago(time.time()) == "just now" and "min" in web.ago(time.time() - 300) and "h ago" in web.ago(time.time() - 7200)
    assert re.match(r"\d\d \w{3} \d{4}", web.ago(1_000_000))


def test_console_redacts_secrets_in_signatures_and_docstrings(shop: Path, store: SQLiteStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEBRIEF_DEMO", raising=False)
    key = "sk-ant-" + "a1b2c3d4" * 4
    (shop / "src" / "shop" / "client.py").write_text(
        f'def connect(user, api_key="{key}"):\n    """Falls back to ghp_{"x1" * 18}."""\n    return user\n', encoding="utf-8"
    )
    index_repo(shop, store, "shop")
    with TestClient(web.create_app(store)) as c:
        page = c.get("/r/shop/symbol/shop.client:connect")
        found = c.get("/r/shop/search", params={"q": "connect"})
        api = c.get("/api/repos/shop/symbols", params={"q": "connect"})
    assert page.status_code == found.status_code == api.status_code == 200
    for text in (page.text, found.text, api.text):
        assert key not in text and "ghp_x1" not in text, text[:300]
    assert "redacted:model-api-key" in page.text


def test_local_console_refuses_unknown_host_names(client: TestClient, demo: TestClient) -> None:
    """A rebound DNS name pointing at 127.0.0.1 must not be able to read the local console."""
    assert client.get("/api/repos", headers={"host": "attacker.example:8165"}).status_code == 421
    assert client.get("/healthz", headers={"host": "127.0.0.1:8165"}).status_code == 200
    assert client.get("/healthz", headers={"host": "[::1]:8165"}).status_code == 200
    assert demo.get("/healthz", headers={"host": "demo.example.org"}).status_code == 200  # the public demo has no local data


def test_token_guards_pages_and_api(shop: Path, store: SQLiteStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """CODEBRIEF_TOKEN: pages redirect to a sign-in form, the API wants a Bearer header, /healthz stays open."""
    monkeypatch.delenv("CODEBRIEF_DEMO", raising=False)
    monkeypatch.setenv("CODEBRIEF_TOKEN", CONSOLE_TOKEN)
    index_repo(shop, store, "shop")
    with TestClient(web.create_app(store), follow_redirects=False) as c:
        assert c.get("/healthz").status_code == 200 and c.get("/static/app.css").status_code == 200
        r = c.get("/r/shop/search?q=total")
        assert r.status_code == 303 and r.headers["location"] == "/login?next=/r/shop/search"
        assert c.get("/api/repos").status_code == 401
        assert c.get("/api/repos", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert c.get("/api/repos", headers={"Authorization": f"Bearer {CONSOLE_TOKEN}"}).json()[0]["name"] == "shop"
        tok = csrf(c, "/login?next=/r/shop")
        bad = c.post("/login", data={"token": "guess", "next": "/r/shop", "csrf": tok})
        assert bad.status_code == 401 and "not the token" in bad.text and web.AUTH_COOKIE not in bad.cookies
        assert c.post("/login", data={"token": CONSOLE_TOKEN, "next": "/r/shop", "csrf": "forged"}).status_code == 403
        ok = c.post("/login", data={"token": CONSOLE_TOKEN, "next": "//evil.example/x", "csrf": tok})
        assert ok.status_code == 303 and ok.headers["location"] == "/"  # no open redirect
        assert CONSOLE_TOKEN not in ok.cookies[web.AUTH_COOKIE]  # the cookie is derived, not the token itself
        assert c.get("/r/shop").status_code == 200
        assert store.audit_verify()[0] and any(r["action"] == "console.login" for r in store.audit_log())


def test_without_a_token_login_is_a_no_op(client: TestClient) -> None:
    r = client.get("/login", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_jobs_never_replace_another_folders_repository(client: TestClient, shop: Path, tmp_path: Path) -> None:
    twin = shop.parent / "twin" / "shop"
    twin.mkdir(parents=True)
    (twin / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    r = client.post("/api/jobs", json={"path": str(twin), "repo": "shop"})
    assert r.status_code == 409 and "another folder" in r.json()["error"]
    assert client.post("/api/jobs", json={"path": str(twin), "repo": "shop", "replace": True}).status_code == 202
    auto = client.post("/api/jobs", json={"path": str(twin)})  # no name: folder name plus a path hash
    assert auto.status_code == 202
    names = {j["repo"] for j in client.get("/api/jobs").json()}
    assert any(n.startswith("shop-") for n in names)


def test_failed_jobs_can_be_retried_through_the_api(client: TestClient, store: SQLiteStore, shop: Path) -> None:
    job = client.post("/api/jobs", json={"path": str(shop), "repo": "again"}).json()["job"]
    assert client.post(f"/api/jobs/{job}/retry", json={}).status_code == 409  # queued, not failed
    store.job_claim(job, "w", 5, 1)
    store.job_finish(job, "w", "failed", error="boom")
    assert client.post(f"/api/jobs/{job}/retry", data={}).status_code == 415
    r = client.post(f"/api/jobs/{job}/retry", json={})
    assert r.status_code == 202 and client.get("/api/jobs?state=queued").json()[0]["id"] == job


def test_demo_limits_new_sessions_per_address(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each cookie-less visit would build a workspace (temp folder, synthetic repo, index): that is the DoS lever."""
    monkeypatch.setenv("CODEBRIEF_DEMO", "1")
    monkeypatch.setenv("CODEBRIEF_DEMO_DIR", str(tmp_path))
    monkeypatch.setenv("CODEBRIEF_NEW_SESSIONS_PER_10MIN", "2")
    monkeypatch.setenv("CODEBRIEF_DEMO_RATE_PER_MIN", "8")
    with TestClient(web.create_app()) as c:
        assert c.get("/").status_code == 200  # session 1, cookie kept by the client
        for _ in range(3):
            assert c.get("/").status_code == 200  # same session: no new workspace
        c.cookies.clear()
        assert c.get("/").status_code == 200  # session 2
        c.cookies.clear()
        r = c.get("/")
        assert r.status_code == 429 and "new demo sessions" in r.text
        assert len(list(tmp_path.glob("cb-demo-*"))) == 2
        for _ in range(3):
            c.get("/healthz")
        assert c.get("/healthz").status_code == 429  # every request counts in the demo


def test_proxy_header_is_ignored_unless_trusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEBRIEF_DEMO", "1")
    monkeypatch.setenv("CODEBRIEF_DEMO_DIR", str(tmp_path))
    monkeypatch.setenv("CODEBRIEF_NEW_SESSIONS_PER_10MIN", "1")
    with TestClient(web.create_app()) as c:
        assert c.get("/", headers={"X-Forwarded-For": "1.1.1.1"}).status_code == 200
        c.cookies.clear()
        assert c.get("/", headers={"X-Forwarded-For": "2.2.2.2"}).status_code == 429  # spoofed header: same client
    monkeypatch.setenv("CODEBRIEF_TRUST_PROXY", "1")
    with TestClient(web.create_app()) as c:
        assert c.get("/", headers={"X-Forwarded-For": "1.1.1.1"}).status_code == 200
        c.cookies.clear()
        assert c.get("/", headers={"X-Forwarded-For": "9.9.9.9, 2.2.2.2"}).status_code == 200  # proxy-appended hop
