# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Queries, impact, context packs, token counting and redaction (with Hypothesis on the budgeter)."""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from codebrief import pack, tokens
from codebrief.model import Graph
from codebrief.query import Engine
from codebrief.redact import redact


def test_find_by_name_qual_dotted_and_id(engine: Engine) -> None:
    assert engine.find("total")[0].id == "shop.pricing:total"  # function before method
    assert engine.find("Cart.total")[0].id == "shop.cart:Cart.total"
    assert engine.find("shop.cart.Cart")[0].id == "shop.cart:Cart"
    assert engine.find("shop.cart:make_repo")[0].kind == "function"
    assert engine.find("shop.pricing")[0].kind == "module"
    assert engine.find("cart.Cart.add")[0].id == "shop.cart:Cart.add"
    assert engine.find("") == [] and engine.find("nope") == []
    with pytest.raises(KeyError):
        engine.resolve("nope")


def test_callers_callees_depth_and_override(engine: Engine) -> None:
    callers = {h.node.id: h for h in engine.callers("line_total", depth=1)}
    assert set(callers) == {"shop.pricing:total", "shop.pricing:_unused", "test_cart:test_line_total"}
    assert callers["test_cart:test_line_total"].conf == 0.5  # passed as a value
    deep = {h.node.id for h in engine.callers("line_total", depth=3)}
    assert "shop.cart:Cart.checkout" in deep
    callees = {h.node.id for h in engine.callees("Cart.checkout")}
    assert {"shop.cart:Cart.total", "shop.cart:make_repo", "shop.store:Repo.size"} <= callees
    # AuditRepo.save overrides Repo.save: a change to it reaches callers of Repo.save
    over = {h.node.id for h in engine.callers("AuditRepo.save")}
    assert "shop.cart:Cart.add" in over
    assert engine.callers("Cart.checkout")[0].as_dict()["where"].startswith("tests/test_cart.py:")


def test_impact_reaches_tests_with_confidence(engine: Engine) -> None:
    res = engine.impact("shop.pricing:line_total")
    tests = {h.node.id: h.conf for h in res["tests"]}  # type: ignore[union-attr]
    assert set(tests) == {"test_cart:test_line_total", "test_cart:test_total", "test_cart:test_checkout"}
    assert tests["test_cart:test_total"] == pytest.approx(0.5)  # through the unique-name heuristic
    strict = engine.impact("shop.pricing:line_total", min_conf=0.9)
    assert {h.node.id for h in strict["tests"]} == set()  # type: ignore[union-attr]
    cls = engine.impact("shop.store:Repo")
    assert {h.node.id for h in cls["tests"]} >= {"test_cart:TestRepo.test_make"}  # type: ignore[union-attr]
    self_test = engine.impact("test_cart:test_total")
    assert self_test["tests"][0].node.id == "test_cart:test_total"  # type: ignore[index]


def test_fixture_edges_count_for_impact(engine: Engine) -> None:
    tests = {h.node.id for h in engine.impact("Cart.__init__")["tests"]}  # type: ignore[union-attr]
    assert "test_cart:test_total" in tests  # only through the `cart` fixture


def test_path(engine: Engine) -> None:
    p = engine.path("Cart.checkout", "line_total")
    assert p is not None and [e.dst for e in p] == ["shop.cart:Cart.total", "shop.pricing:total", "shop.pricing:line_total"]
    assert engine.path("line_total", "Cart.checkout") is None
    assert engine.path("total", "total") == []
    assert engine.subclasses("shop.store:Repo") == ["shop.store:AuditRepo"]
    assert len(engine.tests()) == 4


def test_pack_cites_and_stays_in_budget(graph: Graph, shop: Path) -> None:
    p = pack.build(graph, shop, "what does Cart.checkout call?", 400)
    assert p.tokens <= 400 and tokens.count(p.text) == p.tokens
    assert "src/shop/cart.py:" in p.text and "shop.cart:Cart.checkout" in p.seeds
    assert p.symbols and p.bodies
    assert pack.build(graph, shop, "x", 5).text == ""
    big = pack.build(graph, shop, "line_total", 100_000)
    assert "def line_total" in big.text


def test_pack_redacts_secrets(graph: Graph, shop: Path) -> None:
    f = shop / "src" / "shop" / "pricing.py"
    fake = "sk-ant-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
    f.write_text(
        f.read_text(encoding="utf-8").replace("return qty * price", f'api_key = "{fake}"\n    return qty * price'), encoding="utf-8"
    )
    p = pack.build(graph, shop, "line_total", 5000)
    assert fake not in p.text and "«redacted:" in p.text and p.redactions >= 1


def test_pack_skips_files_that_escape_or_vanish(graph: Graph, tmp_path: Path) -> None:
    p = pack.build(graph, tmp_path / "gone", "line_total", 2000)
    assert p.bodies == [] and p.tokens <= 2000


def test_seeds_and_pagerank_without_seeds(graph: Graph) -> None:
    assert pack.seeds_for(graph, "the and what") == []
    r = pack.pagerank(graph, [])
    assert abs(sum(r.values()) - 1.0) < 1e-6
    assert pack.pagerank(Graph(), ["x"]) == {}


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(budget=st.integers(min_value=0, max_value=3000), q=st.text(min_size=0, max_size=60))
def test_pack_never_exceeds_budget(graph: Graph, shop: Path, budget: int, q: str) -> None:
    p = pack.build(graph, shop, q, budget)
    assert tokens.count(p.text) <= budget


@given(st.text(max_size=400), st.integers(min_value=0, max_value=200))
def test_truncate_fits_and_is_a_prefix(text: str, budget: int) -> None:
    cut = tokens.truncate(text, budget)
    assert tokens.count(cut) <= budget and text.startswith(cut)


@given(st.text(max_size=200), st.text(max_size=200))
def test_count_is_subadditive_on_line_boundaries(a: str, b: str) -> None:
    assert tokens.count(a + "\n" + b) <= tokens.count(a + "\n") + tokens.count(b) + 1


def test_token_counter_examples() -> None:
    assert tokens.count("") == 0
    assert tokens.count("hello") == 1 and tokens.count("hello world") == 2
    assert tokens.count("internationalization") == 4
    assert tokens.count("x = 12345\n") == 5


@pytest.mark.parametrize(
    "secret, kind",
    [
        ("AKIA" + "ABCDEFGHIJKLMNOP", "aws-key"),
        ("ghp_" + "a" * 36, "github-token"),
        ("xoxb-" + "1234567890-abc", "slack-token"),
        ("sk_live_" + "a1b2c3d4e5f6g7h8i9", "stripe-key"),
        ("sk-" + "abcdefghijklmnopqrstuv12", "model-api-key"),
        ("AIza" + "B" * 35, "google-key"),
        ("eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.c2lnbmF0dXJlMTIz", "jwt"),
        ("-----BEGIN RSA " + "PRIVATE KEY-----\nMIIE\n-----END RSA " + "PRIVATE KEY-----", "private-key"),
    ],
)
def test_redact_shapes(secret: str, kind: str) -> None:
    out, n = redact(f"value = {secret} # end")
    assert secret not in out and f"«redacted:{kind}»" in out and n >= 1


def test_redact_assigned_and_url_but_not_placeholders() -> None:
    out, n = redact('password = "hunter2hunter2"\nDB = "postgres://user:s3cret@host/db"\ntoken = "changeme"\nname = "visible"')
    assert "hunter2hunter2" not in out and "s3cret" not in out
    assert 'token = "changeme"' in out and '"visible"' in out and n == 2


def _index(tmp_path: Path, files: dict[str, str]) -> Engine:
    from codebrief.indexer import index_repo
    from codebrief.store import SQLiteStore

    root = tmp_path / "mini"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    st = SQLiteStore(tmp_path / "mini.db")
    index_repo(root, st, "mini")
    g = st.graph("mini")
    st.close()
    return Engine(g)


def test_import_edges_carry_full_confidence(engine: Engine) -> None:
    hits = {h.node.id: h for h in engine.callers("make_repo")}
    assert hits["test_cart:TestRepo.test_make"].via[-1].reason == "import"
    assert hits["test_cart:TestRepo.test_make"].conf == 1.0


def test_change_to_an_override_reaches_callers_of_the_base(tmp_path: Path) -> None:
    eng = _index(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/base.py": "class Sink:\n    def write(self, x):\n        return x\n",
            "app/impl.py": "from app.base import Sink\n\n\nclass FileSink(Sink):\n    def write(self, x):\n        return str(x)\n",
            "app/use.py": "from app.base import Sink\n\n\ndef emit(s: Sink):\n    return s.write(1)\n",
        },
    )
    assert "app.use:emit" in {h.node.id for h in eng.callers("app.base:Sink.write")}
    assert "app.use:emit" not in {h.node.id for h in eng.callees("app.impl:FileSink.write")}
    reach = {h.node.id for h in eng.callers("app.impl:FileSink.write")}
    assert "app.use:emit" in reach  # emit() may be handed a FileSink


def test_depth_limit_does_not_hide_nodes_behind_a_stronger_longer_path() -> None:
    """X reaches T by a guessed edge (1 step) and by a resolved chain (2 steps); Z calls X, so Z is 2 steps from T."""
    from codebrief.model import CALLS, HEURISTIC, RESOLVED, Edge, Node

    g = Graph()
    for i in "TXYZ":
        g.add(Node(f"m:{i}", "function", i, i, "m", "m.py", 1, 1, 1))
    g.edges = [
        Edge("m:X", "m:T", CALLS, HEURISTIC, "unique-name"),
        Edge("m:Y", "m:T", CALLS, RESOLVED, "import"),
        Edge("m:X", "m:Y", CALLS, RESOLVED, "import"),
        Edge("m:Z", "m:X", CALLS, RESOLVED, "import"),
    ]
    hits = {h.node.id: h for h in Engine(g).callers("m:T", depth=2)}
    assert set(hits) == {"m:X", "m:Y", "m:Z"}  # Z used to be missing
    assert hits["m:X"].conf == 1.0 and hits["m:X"].depth == 2  # X still reports its best path
    assert hits["m:Z"].depth == 2 and hits["m:Z"].conf == 0.5
    assert {h.node.id for h in Engine(g).callers("m:T", depth=1)} == {"m:X", "m:Y"}


def test_redaction_covers_annotated_byte_and_bearer_secrets() -> None:
    cases = [
        'db_password: str = "hunter2hunter2"',
        'api_key: Optional[dict[str, str]] = "abcdefgh12"',
        'TOKEN = b"abcdefghijkl123"',
        'headers = {"Authorization": "Bearer abcdefghijklmnop1234"}',
    ]
    for text in cases:
        out, n = redact(text)
        assert n == 1 and "«redacted:" in out, text
    for text in ('def connect(token: str, host="localhost")', 'password = "changeme"'):
        assert redact(text) == (text, 0), text


def test_inherited_test_methods_expand_to_collected_subclasses(tmp_path: Path) -> None:
    """pytest runs a mixin's test once per collected subclass and never under the mixin itself."""
    from codebrief.indexer import index_repo
    from codebrief.store import SQLiteStore

    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "lib.py").write_text("def key(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "base.py").write_text(
        "import unittest\nfrom lib import key\n\n\nclass KeyMixin:\n    def test_key(self):\n        assert key(1) == 1\n\n"
        "    def test_other(self):\n        assert key(2) == 2\n\n\nclass DictTest(KeyMixin, unittest.TestCase):\n    pass\n\n\n"
        "class Plain(KeyMixin):\n    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_more.py").write_text(
        "from base import KeyMixin, DictTest\nfrom lib import key\n\n\nclass TestLRU(KeyMixin):\n"
        "    def test_other(self):\n        assert key(3) == 3\n\n\nclass SubDict(DictTest):\n    pass\n",
        encoding="utf-8",
    )
    st = SQLiteStore(tmp_path / "cb.db")
    index_repo(tmp_path, st, "t")
    eng = Engine(st.graph("t"))
    ids = dict(eng.test_ids(eng.impact("lib.key")["tests"]))  # type: ignore[arg-type]
    st.close()
    assert "tests/base.py::DictTest::test_key" in ids and "tests/test_more.py::SubDict::test_key" in ids
    assert "tests/test_more.py::TestLRU::test_key" in ids
    assert not any("KeyMixin" in t or "Plain" in t for t in ids)  # not collected by pytest
    assert "tests/test_more.py::TestLRU::test_other" in ids  # its own override
    assert "tests/base.py::DictTest::test_other" in ids
    assert eng.pytest_ids(eng.resolve("lib.key")) == ["lib.py::key"]


def _pagerank_reference(graph: Graph, seeds: list[str], damping: float = 0.85, iters: int = 40) -> dict[str, float]:
    """The original dict-based implementation, kept here as the oracle for the faster one."""
    from collections import defaultdict

    from codebrief.model import CALL_KINDS, CONTAINS, INHERITS, OVERRIDES

    nodes = list(graph.nodes)
    adj: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for e in graph.edges:
        if e.src not in graph.nodes or e.dst not in graph.nodes:
            continue
        w = e.weight if e.kind in CALL_KINDS else 0.3 if e.kind in (CONTAINS, INHERITS, OVERRIDES) else None
        if w is None:
            continue
        adj[e.src].append((e.dst, w))
        adj[e.dst].append((e.src, w))
    total = {n: sum(w for _, w in adj[n]) for n in nodes}
    valid = [s for s in seeds if s in graph.nodes]
    restart = {s: 1.0 / len(valid) for s in valid} if valid else {n: 1.0 / len(nodes) for n in nodes}
    rank = dict(restart)
    for _ in range(iters):
        nxt: dict[str, float] = defaultdict(float)
        dangling = 0.0
        for n, r in rank.items():
            if total.get(n, 0.0) <= 0:
                dangling += r
                continue
            for m, w in adj[n]:
                nxt[m] += damping * r * w / total[n]
        for s, p in restart.items():
            nxt[s] += (1 - damping + damping * dangling) * p
        rank = dict(nxt)
    return rank


def test_fast_pagerank_is_bit_for_bit_the_reference(graph: Graph) -> None:
    ids = sorted(graph.nodes)
    for seeds in ([], ["missing"], ids[:1], ids[2:5], [ids[0], ids[0], ids[3]], ids[::3]):
        assert list(pack.pagerank(graph, seeds).items()) == list(_pagerank_reference(graph, seeds).items())
    graph.add(type(graph.nodes[ids[0]])(**{**graph.nodes[ids[0]].__dict__, "id": "zz:new", "qual": "new", "name": "new"}))
    assert "zz:new" in pack.pagerank(graph, [])  # a mutated graph rebuilds the cached adjacency
