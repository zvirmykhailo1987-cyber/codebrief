# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The indexer: per-file facts, the resolver, edge labels, the blob cache."""

from __future__ import annotations

from pathlib import Path

from codebrief import INDEXER_VERSION, pyindex
from codebrief.indexer import index_repo
from codebrief.link import Linker, is_test_path, link, module_names
from codebrief.model import Graph
from codebrief.store import SQLiteStore
from codebrief.walk import blob_sha


def edges(g: Graph, kind: str = "calls") -> dict[tuple[str, str], tuple[str, str]]:
    return {(e.src, e.dst): (e.conf, e.reason) for e in g.edges if e.kind == kind}


def test_blob_sha_matches_git() -> None:
    # `printf 'hello\n' | git hash-object --stdin`
    assert blob_sha(b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_facts_shape_and_qualnames() -> None:
    src = b"""
import os.path as osp
from .x import y as z
def outer(a: "Cls"):
    def inner():
        return z()
    return inner()
class C(Base):
    attr: Helper
    def m(self):
        self.h = Helper()
        return self.h.go()
    @staticmethod
    def s(x):
        return x
"""
    f = pyindex.extract(src)
    quals = {s["q"]: s["k"] for s in f["symbols"]}
    assert quals == {"outer": "function", "outer.<locals>.inner": "function", "C": "class", "C.m": "method", "C.s": "method"}
    assert {"k": "import", "m": "os.path", "a": "osp", "l": 2, "s": ""} in f["imports"]
    assert any(i["k"] == "from" and i["lv"] == 1 and i["n"] == "y" and i["a"] == "z" for i in f["imports"])
    assert {"s": "outer.<locals>.inner", "p": ["z"], "l": 6} in f["calls"]
    assert any(t.get("c") == "C" and t["v"] == "h" and t["t"] == ["Helper"] for t in f["types"])
    assert any(t.get("c") == "C" and t["v"] == "attr" for t in f["types"])
    assert any(t.get("s") == "outer" and t["v"] == "a" and t["t"] == ["Cls"] for t in f["types"])
    assert f["top"] == ["C", "osp", "outer", "z"]


def test_broken_and_hostile_sources_still_yield_a_module() -> None:
    for src in [b"def f(:\n", b"\xff\xfe\x00garbage", b"x = '\xe9'\n", ("(" * 300 + ")" * 300).encode()]:
        f = pyindex.extract(src)
        assert f["lang"] == "python"
        assert f["symbols"] == [] or f["error"] is None
    assert pyindex.extract(b"def f(:\n")["error"].startswith("SyntaxError")
    latin = b"# -*- coding: latin-1 -*-\ndef caf\xe9_name():\n    return 1\n"
    assert pyindex.extract(latin)["error"] is not None or pyindex.extract(latin)["symbols"]
    ok = pyindex.extract("# -*- coding: latin-1 -*-\ns = 'é'\ndef f():\n    return s\n".encode("latin-1"))
    assert ok["error"] is None and ok["symbols"][0]["q"] == "f"


def test_annotations_optional_union_and_strings() -> None:
    f = pyindex.extract(b"def f(a: Optional[A], b: B | None, c: 'mod.C', d: list[int], e: A | B):\n    pass\n")
    types = {t["v"]: t["t"] for t in f["types"]}
    assert types == {"a": ["A"], "b": ["B"], "c": ["mod", "C"]}


def test_module_names_src_layout_and_collisions() -> None:
    names = module_names(
        ["src/pkg/__init__.py", "src/pkg/a.py", "tests/a/conftest.py", "tests/b/conftest.py", "setup.py", "src/pkg/sub/__init__.py"]
    )
    assert names["src/pkg/a.py"] == "pkg.a"
    assert names["src/pkg/__init__.py"] == "pkg"
    assert names["src/pkg/sub/__init__.py"] == "pkg.sub"
    assert names["setup.py"] == "setup"
    assert {names["tests/a/conftest.py"], names["tests/b/conftest.py"]} == {"conftest", "tests.b.conftest"}


def test_is_test_path() -> None:
    assert is_test_path("tests/x.py") and is_test_path("pkg/test_a.py") and is_test_path("a_test.py")
    assert not is_test_path("pkg/core.py")


def test_resolution_reasons_on_the_sample(graph: Graph) -> None:
    calls = edges(graph)
    assert calls[("shop.cart:Cart.total", "shop.pricing:total")] == ("resolved", "module-attr")
    assert calls[("shop.cart:Cart.checkout", "shop.cart:Cart.total")] == ("resolved", "self-method")
    assert calls[("shop.cart:Cart.add", "shop.store:AuditRepo.save")] == ("resolved", "attr-type")
    assert calls[("shop.store:AuditRepo.save", "shop.store:Repo.save")] == ("resolved", "super")
    assert calls[("shop.cart:Cart.checkout", "shop.store:Repo.count")] == ("resolved", "local-type")  # via return annotation
    assert calls[("shop.cart:Cart.checkout", "shop.store:Repo.size")] == ("resolved", "property")
    assert calls[("shop.cart:Cart.checkout", "shop.store:Repo.__len__")] == ("resolved", "protocol")
    assert calls[("shop.cart:make_repo", "shop.store:Repo.__init__")] == ("resolved", "constructor")
    assert calls[("test_cart:test_checkout", "shop.cart:Cart.empty")] == ("resolved", "class-attr")
    assert calls[("test_cart:test_total", "shop.cart:Cart.total")] == ("heuristic", "unique-name")
    assert calls[("test_cart:TestRepo.test_make", "shop.cart:make_repo")] == ("resolved", "import")
    assert calls[("shop.pricing:total", "shop.pricing:line_total")] == ("resolved", "local-def")
    assert ("shop.cart:Cart.checkout", "shop.cart:apply") not in calls  # notify(amount) is a parameter call
    assert edges(graph, "refs")[("test_cart:test_line_total", "shop.pricing:line_total")] == ("heuristic", "passed-as-value")
    assert edges(graph, "fixture")[("test_cart:test_total", "conftest:cart")] == ("resolved", "pytest-fixture")
    assert edges(graph, "overrides")[("shop.store:AuditRepo.save", "shop.store:Repo.save")][1] == "override"
    assert ("shop.store:AuditRepo", "shop.store:Repo") in edges(graph, "inherits")
    assert ("shop:", "shop.pricing:") in edges(graph, "imports")
    assert graph.errors == {"tests/test_broken.py": "SyntaxError: invalid syntax (line 1)"}
    tests = sorted(n.id for n in graph.nodes.values() if n.is_test)
    assert tests == ["test_cart:TestRepo.test_make", "test_cart:test_checkout", "test_cart:test_line_total", "test_cart:test_total"]


def _facts(files: dict[str, str]) -> dict[str, dict[str, object]]:
    return {p: pyindex.extract(s.encode(), p) for p, s in files.items()}


def test_star_imports_respect_all_and_reexports() -> None:
    g, _ = link(_facts({
        "pkg/__init__.py": "from .impl import *\n",
        "pkg/impl.py": "__all__ = ['pub']\ndef pub():\n    pass\ndef hidden():\n    pass\n",
        "use.py": "from pkg import pub, hidden\ndef run():\n    pub()\n    hidden()\n",
    }))  # fmt: skip
    calls = edges(g)
    assert calls[("use:run", "pkg.impl:pub")] == ("resolved", "import")
    assert ("use:run", "pkg.impl:hidden") in calls and calls[("use:run", "pkg.impl:hidden")][0] == "heuristic"


def test_relative_imports_levels_and_submodules() -> None:
    g, _ = link(_facts({
        "a/__init__.py": "",
        "a/b/__init__.py": "",
        "a/b/c.py": "from .. import d\nfrom ..d import f as g\nimport a.d\ndef run():\n    d.f()\n    g()\n    a.d.f()\n",
        "a/d.py": "def f():\n    pass\n",
    }))  # fmt: skip
    calls = edges(g)
    assert calls[("a.b.c:run", "a.d:f")] == ("resolved", "module-attr")


def test_shadowing_parameter_and_builtins_give_no_edge() -> None:
    g, stats = link(_facts({"m.py": "def len(x):\n    pass\ndef f(len, xs):\n    len(xs)\n    print(xs)\n    sorted(xs)\n"}))
    assert ("m:f", "m:len") not in edges(g)
    assert stats.call_sites["external"] >= 2


def test_ambiguous_names_cap_and_self_reference_guard() -> None:
    many = "".join(f"class C{i}:\n    def go(self):\n        pass\n" for i in range(5))
    g, _ = link(_facts({"m.py": many + "def f(x):\n    x.go()\n", "n.py": "x = x()\ndef h():\n    y = y()\n    return y.z()\n"}))
    assert not any(src == "m:f" for src, _ in edges(g))
    g2, _ = link(
        _facts({"m.py": "class A:\n    def go(self):\n        pass\nclass B:\n    def go(self):\n        pass\ndef f(x):\n    x.go()\n"})
    )
    assert {v for (s, _), v in edges(g2).items() if s == "m:f"} == {("heuristic", "ambiguous-name")}


def test_inheritance_cycle_and_unknown_bases_do_not_hang() -> None:
    g, _ = link(
        _facts(
            {
                "m.py": "class A(B):\n    def f(self):\n        self.g()\nclass B(A):\n    def g(self):\n        pass\nclass C(object, Missing):\n    pass\n"
            }
        )
    )
    assert edges(g)[("m:A.f", "m:B.g")] == ("resolved", "self-method")


def test_classmethod_cls_call_and_instance_call() -> None:
    g, _ = link(
        _facts(
            {
                "m.py": "class A:\n    @classmethod\n    def make(cls):\n        return cls.build()\n    @classmethod\n    def build(cls):\n        pass\n    def __call__(self):\n        pass\ndef f():\n    a = A()\n    a()\n"
            }
        )
    )
    calls = edges(g)
    assert calls[("m:A.make", "m:A.build")] == ("resolved", "cls-method")
    assert calls[("m:f", "m:A.__call__")] == ("resolved", "local-type")


def test_blob_cache_reuses_unchanged_files(shop: Path, store: SQLiteStore) -> None:
    first = index_repo(shop, store, "shop")
    assert first.parsed == first.files == 7 and first.reused == 0
    again = index_repo(shop, store, "shop")
    assert again.unchanged and again.parsed == 0
    (shop / "src" / "shop" / "pricing.py").write_text("def total(lines):\n    return 0\n", encoding="utf-8")
    edit = index_repo(shop, store, "shop")
    assert edit.parsed == 1 and edit.reused == 6 and not edit.unchanged
    # a second repository with the same content parses nothing
    other = index_repo(shop, store, "shop-copy")
    assert other.parsed == 0 and other.reused == 7
    assert store.blob_count() == 8
    assert store.get_facts([], INDEXER_VERSION) == {}


def test_linker_resolve_call_outcomes() -> None:
    lk = Linker(_facts({"m.py": "import os\nclass A:\n    pass\ndef f():\n    os.getcwd()\n    A()\n    unknown_thing()\n"}))
    assert lk.resolve_call("m", "f", ["os", "getcwd"])[1] == "external"
    assert lk.resolve_call("m", "f", ["A"]) == ([], "constructor")
    assert lk.resolve_call("m", "f", ["unknown_thing"]) == ([], "unresolved")
    assert lk.resolve_call("m", "f", ["?", "__x__"]) == ([], "unresolved")
    assert lk.resolve_call("m", "f", ["super()", "x"])[1] == "unresolved"


def test_same_bytes_in_two_languages_keep_their_own_facts(tmp_path: Path, store: SQLiteStore) -> None:
    """An empty ``__init__.py`` and an empty ``index.ts`` share a blob id; the cache must not hand one the other's facts."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "web").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_bytes(b"")
    (tmp_path / "pkg" / "core.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "web" / "index.ts").write_bytes(b"")
    first = index_repo(tmp_path, store, "mixed")  # used to raise KeyError: 'web/index.ts' in the Python linker
    assert first.parsed == first.files == 3
    g = store.graph("mixed")
    assert g.nodes["pkg:"].lang == "python" and g.nodes["pkg.core:f"].path == "pkg/core.py"
    # and with the cache already holding the Python facts for that blob
    (tmp_path / "pkg" / "core.py").write_text("def f():\n    return 2\n", encoding="utf-8")
    again = index_repo(tmp_path, store, "mixed")
    assert {n.lang for n in store.graph("mixed").nodes.values() if n.path == "web/index.ts"} <= {"typescript"}
    assert again.files == 3 and again.reused + again.parsed == 3


def test_two_folders_with_one_name_do_not_overwrite_each_other(tmp_path: Path, store: SQLiteStore) -> None:
    """The SessionStart hook names a project after its folder; ``work/api`` must not replace ``oss/api``."""
    a, b = tmp_path / "work" / "api", tmp_path / "oss" / "api"
    for root, fn in ((a, "from_work"), (b, "from_oss")):
        root.mkdir(parents=True)
        (root / "m.py").write_text(f"def {fn}():\n    return 1\n", encoding="utf-8")
    ra, rb = index_repo(a, store), index_repo(b, store)
    assert ra.repo == "api" and rb.repo.startswith("api-") and rb.repo != ra.repo
    assert "m:from_work" in store.graph("api").nodes and "m:from_oss" in store.graph(rb.repo).nodes
    assert index_repo(a, store).unchanged and index_repo(b, store).repo == rb.repo  # stable on every run
