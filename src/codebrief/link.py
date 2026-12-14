# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Turn per-file Python facts into one repository graph.

Resolution follows Python's own scoping as far as it can be known without running code: function
locals (nested defs, local imports, annotated or constructor-assigned variables, parameters that
shadow globals), then the module scope (definitions, imports followed through re-exports and ``*``),
then builtins. ``self.x()`` / ``cls.x()`` / ``super().x()`` walk a simplified MRO of project classes;
``self.attr.x()`` uses what ``__init__`` (or a class annotation) assigned to ``attr``.

Every call edge carries ``resolved`` or ``heuristic`` and the reason. When the receiver is unknown the
fallback is a name match over project methods, kept only if at most ``MAX_CANDIDATES`` methods have that
name (ADR 0003); calls into the standard library or other packages produce no edge.
"""

from __future__ import annotations

import builtins
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from codebrief.model import (
    CALLS,
    CONTAINS,
    FIXTURE,
    HEURISTIC,
    IMPORTS,
    INHERITS,
    INSTANTIATES,
    OVERRIDES,
    REFS,
    RESOLVED,
    Edge,
    Graph,
    Node,
)
from codebrief.pyindex import UNKNOWN, Facts

MAX_CANDIDATES = 3
PROPERTY_DECORATORS = frozenset({"property", "cached_property", "getter"})
BUILTINS = frozenset(dir(builtins))
Target = tuple[str, str]  # ("mod", name) | ("sym", id) | ("inst", class id) | ("ext", dotted) | ("builtin", name) | ("param", name)


def module_id(mod: str) -> str:
    return f"{mod}:"


def sym_id(mod: str, qual: str) -> str:
    return f"{mod}:{qual}"


def is_test_path(path: str) -> bool:
    parts = path.split("/")
    base = parts[-1]
    return (
        base.startswith("test_")
        or base.endswith("_test.py")
        or any(p in ("tests", "test", "testing") for p in parts[:-1])
        or base == "conftest.py"
    )


def module_names(paths: list[str]) -> dict[str, str]:
    """Dotted module name per path: climb while the directory is a package (has ``__init__.py``)."""
    pyset = sorted(p for p in paths if p.endswith(".py"))
    packages = {p.rsplit("/", 1)[0] if "/" in p else "" for p in pyset if p.split("/")[-1] == "__init__.py"}
    out: dict[str, str] = {}
    taken: dict[str, str] = {}
    for p in pyset:
        d = p.rsplit("/", 1)[0] if "/" in p else ""
        root = d
        while root and root in packages:
            root = root.rsplit("/", 1)[0] if "/" in root else ""
        rel = p[len(root) + 1 :] if root else p
        parts = rel[:-3].split("/")
        if parts[-1] == "__init__":
            parts = parts[:-1]
        name = ".".join(parts) or "__init__"
        if name in taken:  # two top-level modules with one name (tests/a/conftest.py, tests/b/conftest.py)
            name = p[:-3].replace("/", ".")
        taken[name] = p
        out[p] = name
    return out


@dataclass
class LinkStats:
    call_sites: Counter[str] = field(default_factory=Counter)


class Linker:
    def __init__(self, files: dict[str, Facts]) -> None:
        self.files = {p: f for p, f in files.items() if f.get("lang") == "python"}
        self.mod_of = module_names(list(self.files))
        self.path_of = {m: p for p, m in self.mod_of.items()}
        self.syms: dict[str, dict[str, dict[str, Any]]] = {}
        self.mod_bind: dict[str, dict[str, tuple[int, Target | dict[str, Any]]]] = {}
        self.local_imports: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
        self.local_types: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(dict)
        self.class_types: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(dict)
        self.stars: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.methods_by_name: dict[str, list[str]] = defaultdict(list)
        self.functions_by_name: dict[str, list[str]] = defaultdict(list)
        self._mro_cache: dict[str, list[str]] = {}
        self._resolving: set[tuple[str, str]] = set()
        self._typing: set[tuple[str, str]] = set()
        self.stats = LinkStats()
        for path, facts in self.files.items():
            self._load(self.mod_of[path], facts)

    # ── loading ─────────────────────────────────────────────────────────────────────────────
    def _load(self, mod: str, facts: Facts) -> None:
        syms = {s["q"]: s for s in facts["symbols"]}
        self.syms[mod] = syms
        bind: dict[str, tuple[int, Target | dict[str, Any]]] = {}
        for s in facts["symbols"]:
            if "." not in s["q"]:
                bind[s["q"]] = (s["l"], ("sym", sym_id(mod, s["q"])))
            if s["k"] == "method" and not s["q"].split(".")[-1].startswith("__"):
                self.methods_by_name[s["q"].split(".")[-1]].append(sym_id(mod, s["q"]))
            elif s["k"] == "function" and "." not in s["q"]:
                self.functions_by_name[s["q"]].append(sym_id(mod, s["q"]))
        for imp in facts["imports"]:
            if imp["k"] == "from" and imp["n"] == "*":
                if imp["s"] == "":
                    self.stars[mod].append(imp)
                continue
            name = imp["a"] or (imp["n"] if imp["k"] == "from" else imp["m"].split(".")[0])
            if imp["s"] == "":
                prev = bind.get(name)
                if prev is None or prev[0] <= imp["l"]:
                    bind[name] = (imp["l"], imp)
            else:
                self.local_imports[(mod, imp["s"])][name] = imp
        for t in facts["types"]:
            if "c" in t:
                self.class_types[(mod, t["c"])].setdefault(t["v"], t["t"])
            else:
                self.local_types[(mod, t["s"])].setdefault(t["v"], t["t"])
        self.mod_bind[mod] = bind

    # ── module-level name resolution ────────────────────────────────────────────────────────
    def _abs_module(self, mod: str, imp: dict[str, Any]) -> str:
        level = imp.get("lv", 0)
        if not level:
            return str(imp["m"])
        path = self.path_of.get(mod, "")
        pkg_parts = mod.split(".") if path.endswith("__init__.py") else mod.split(".")[:-1]
        if level > 1:
            pkg_parts = pkg_parts[: len(pkg_parts) - (level - 1)] if level - 1 <= len(pkg_parts) else []
        base = ".".join(pkg_parts)
        return f"{base}.{imp['m']}" if imp["m"] and base else (imp["m"] or base)

    def _module_target(self, dotted: str) -> Target:
        return ("mod", dotted) if dotted in self.path_of else ("ext", dotted)

    def _import_target(self, mod: str, imp: dict[str, Any]) -> Target | None:
        if imp["k"] == "import":
            if imp["a"]:
                return self._module_target(imp["m"])
            return self._module_target(imp["m"].split(".")[0])
        base = self._abs_module(mod, imp)
        sub = f"{base}.{imp['n']}" if base else imp["n"]
        if sub in self.path_of:
            return ("mod", sub)
        if base in self.path_of:
            return self.resolve_in_module(base, imp["n"])
        return ("ext", sub)

    def resolve_in_module(self, mod: str, name: str) -> Target | None:
        key = (mod, name)
        if key in self._resolving:
            return None
        self._resolving.add(key)
        try:
            entry = self.mod_bind.get(mod, {}).get(name)
            if entry is not None:
                val = entry[1]
                if isinstance(val, dict):
                    return self._import_target(mod, val)
                return val
            t = self.local_types.get((mod, ""), {}).get(name)
            if t is not None:
                inst = self._type_of(mod, "", t)
                if inst:
                    return inst
            sub = f"{mod}.{name}"
            if sub in self.path_of:
                return ("mod", sub)
            for star in self.stars.get(mod, []):
                base = self._abs_module(mod, star)
                if base in self.path_of:
                    allowed = self.files[self.path_of[base]].get("all")
                    if allowed is not None and name not in allowed:
                        continue
                    if allowed is None and name.startswith("_"):
                        continue
                    found = self.resolve_in_module(base, name)
                    if found is not None:
                        return found
            return None
        finally:
            self._resolving.discard(key)

    # ── classes ─────────────────────────────────────────────────────────────────────────────
    def _split(self, sid: str) -> tuple[str, str]:
        mod, _, qual = sid.partition(":")
        return mod, qual

    def _sym(self, sid: str) -> dict[str, Any] | None:
        mod, qual = self._split(sid)
        return self.syms.get(mod, {}).get(qual)

    def mro(self, cid: str) -> list[str]:
        if cid in self._mro_cache:
            return self._mro_cache[cid]
        self._mro_cache[cid] = [cid]  # cycle guard
        out = [cid]
        sym = self._sym(cid)
        if sym is not None:
            mod, qual = self._split(cid)
            for base in sym.get("bases", []):
                t = self.resolve_parts(mod, _parent(qual), base)[0]
                if t is not None and t[0] == "sym" and (bs := self._sym(t[1])) is not None and bs["k"] == "class":
                    for c in self.mro(t[1]):
                        if c not in out:
                            out.append(c)
        self._mro_cache[cid] = out
        return out

    def method(self, cid: str, name: str, *, skip_self: bool = False) -> str | None:
        for c in self.mro(cid)[1 if skip_self else 0 :]:
            mod, qual = self._split(c)
            if f"{qual}.{name}" in self.syms.get(mod, {}):
                return sym_id(mod, f"{qual}.{name}")
        return None

    def _attr_type(self, cid: str, attr: str) -> Target | None:
        for c in self.mro(cid):
            mod, qual = self._split(c)
            t = self.class_types.get((mod, qual), {}).get(attr)
            if t is not None:
                return self._type_of(mod, qual, t)
        return None

    def _type_of(self, mod: str, scope: str, parts: list[str]) -> Target | None:
        """What a variable holds when it was assigned ``parts(...)`` or annotated ``parts``."""
        key = (mod, f"{scope}|{'.'.join(parts)}")
        if key in self._typing:  # ``x = x(...)``: the name refers to itself
            return None
        self._typing.add(key)
        try:
            return self._type_of_inner(mod, scope, parts)
        finally:
            self._typing.discard(key)

    def _type_of_inner(self, mod: str, scope: str, parts: list[str]) -> Target | None:
        t, _ = self.resolve_parts(mod, scope, parts, for_type=True)
        if t is None or t[0] != "sym":
            return None
        sym = self._sym(t[1])
        if sym is None:
            return None
        if sym["k"] == "class":
            return ("inst", t[1])
        ret = sym.get("ret")
        if ret:
            rmod, rqual = self._split(t[1])
            r, _ = self.resolve_parts(rmod, _parent(rqual), ret, for_type=True)
            if r is not None and r[0] == "sym" and (rs := self._sym(r[1])) is not None and rs["k"] == "class":
                return ("inst", r[1])
        return None

    # ── scoped resolution ───────────────────────────────────────────────────────────────────
    def lookup(self, mod: str, scope: str, name: str) -> tuple[Target | None, str]:
        syms = self.syms.get(mod, {})
        q = scope
        first = True
        while q:
            sym = syms.get(q)
            if sym is None:
                q = _parent(q)
                continue
            if sym["k"] == "class":
                if first and f"{q}.{name}" in syms:  # a call written directly in the class body
                    return ("sym", sym_id(mod, f"{q}.{name}")), "local-def"
                first = False
                q = _parent(q)
                continue
            first = False
            if f"{q}.<locals>.{name}" in syms:
                return ("sym", sym_id(mod, f"{q}.<locals>.{name}")), "local-def"
            imp = self.local_imports.get((mod, q), {}).get(name)
            if imp is not None:
                return self._import_target(mod, imp), "import"
            t = self.local_types.get((mod, q), {}).get(name)
            if t is not None:
                inst = self._type_of(mod, q, t)
                if inst is not None:
                    return inst, "local-type"
            if sym["k"] == "method":
                params = sym.get("params", [])
                static = any(d and d[-1] == "staticmethod" for d in sym.get("dec", []))
                if params and not static and params[0] == name:
                    cls = sym_id(mod, _parent(q))
                    return (("sym", cls), "cls-method") if sym.get("cm") else (("inst", cls), "self-method")
            if name in sym.get("params", []):
                return ("param", name), "param"
            q = _parent(q)
        t2 = self.resolve_in_module(mod, name)
        if t2 is not None:
            if t2[0] == "inst":
                return t2, "local-type"
            return t2, "local-def" if t2[0] == "sym" and t2[1].startswith(f"{mod}:") else "import"
        if name in BUILTINS:
            return ("builtin", name), "builtin"
        return None, "unknown"

    def resolve_parts(self, mod: str, scope: str, parts: list[str], *, for_type: bool = False) -> tuple[Target | None, str]:
        head, rest = parts[0], parts[1:]
        if head == UNKNOWN:
            return None, "unknown"
        if head == "super()":
            q = scope
            while q and (s := self.syms.get(mod, {}).get(q)) is not None and s["k"] != "method":
                q = _parent(q)
            if not q or not rest:
                return None, "unknown"
            cls = sym_id(mod, _parent(q))
            m = self.method(cls, rest[0], skip_self=True)
            if m is None:
                return None, "unknown"
            target: Target | None = ("sym", m)
            reason = "super"
            rest = rest[1:]
        else:
            target, reason = self.lookup(mod, scope, head)
        for attr in rest:
            if target is None:
                return None, reason
            kind, val = target
            if kind == "mod":
                sub = f"{val}.{attr}"
                if sub in self.path_of:
                    target = ("mod", sub)
                else:
                    target = self.resolve_in_module(val, attr)
                    if target is not None and target[0] == "sym" and reason in ("import", "local-def", "module-attr"):
                        reason = "module-attr"
            elif kind == "sym":
                sym = self._sym(val)
                if sym is None or sym["k"] != "class":
                    return None, "unknown"
                m = self.method(val, attr)
                if m is not None:
                    target = ("sym", m)
                    if reason not in ("self-method", "cls-method", "super", "local-type", "attr-type", "return-type"):
                        reason = "class-attr"
                else:
                    t = self._attr_type(val, attr)
                    if t is None:
                        return None, "unknown"
                    target, reason = t, "attr-type"
            elif kind == "inst":
                m = self.method(val, attr)
                if m is not None:
                    target = ("sym", m)
                else:
                    t = self._attr_type(val, attr)
                    if t is None:
                        return None, "unknown"
                    target, reason = t, "attr-type"
            elif kind == "ext":
                target = ("ext", f"{val}.{attr}")
            elif kind == "builtin":
                return ("builtin", f"{val}.{attr}"), "builtin"
            else:  # a parameter without a known type
                return None, "param"
        return target, reason

    # ── one call site ───────────────────────────────────────────────────────────────────────
    def resolve_call(self, mod: str, scope: str, parts: list[str]) -> tuple[list[tuple[str, str, str]], str]:
        """Return ([(callee id, confidence, reason)], outcome) for one call expression."""
        target, reason = self.resolve_parts(mod, scope, parts)
        if target is not None:
            kind, val = target
            if kind in ("ext", "builtin"):
                return [], "external"
            if kind == "sym":
                sym = self._sym(val)
                if sym is not None and sym["k"] == "class":
                    init = self.method(val, "__init__")
                    return ([(init, RESOLVED, "constructor")] if init else []), "constructor"
                if sym is not None:
                    return [(val, RESOLVED, reason)], "resolved"
            if kind == "inst":
                call = self.method(val, "__call__")
                return ([(call, RESOLVED, reason)] if call else []), "resolved" if call else "unresolved"
            if kind == "mod":
                return [], "unresolved"
        last = parts[-1]
        if last.startswith("__") or last == UNKNOWN:
            return [], "unresolved"
        if len(parts) >= 2:
            cands = self.methods_by_name.get(last, [])
            if len(cands) == 1:
                return [(cands[0], HEURISTIC, "unique-name")], "heuristic"
            if 1 < len(cands) <= MAX_CANDIDATES:
                return [(c, HEURISTIC, "ambiguous-name") for c in cands], "heuristic"
            return [], "unresolved"
        if reason == "unknown":
            cands = self.functions_by_name.get(last, [])
            if len(cands) == 1:
                return [(cands[0], HEURISTIC, "global-name")], "heuristic"
        return [], "unresolved"

    # ── whole graph ─────────────────────────────────────────────────────────────────────────
    def build(self) -> Graph:
        g = Graph()
        best: dict[tuple[str, str, str], Edge] = {}

        def add(e: Edge) -> None:
            if e.src == e.dst and e.kind != CALLS:
                return
            k = (e.src, e.dst, e.kind)
            old = best.get(k)
            if old is None or (old.conf == HEURISTIC and e.conf == RESOLVED) or (old.conf == e.conf and e.line < old.line):
                best[k] = e

        for path, facts in sorted(self.files.items()):
            mod = self.mod_of[path]
            test_file = is_test_path(path)
            if facts.get("error"):
                g.errors[path] = facts["error"]
            g.add(Node(module_id(mod), "module", mod.rsplit(".", 1)[-1], "", mod, path, 1, facts.get("lines", 1), 1,
                       f"module {mod}", facts.get("doc", ""), "python", False))  # fmt: skip
            for s in facts["symbols"]:
                q = s["q"]
                name = q.rsplit(".", 1)[-1]
                is_test = test_file and s["k"] in ("function", "method") and name.startswith("test") and "<locals>" not in q
                g.add(Node(sym_id(mod, q), s["k"], name, q, mod, path, s["l"], s["e"], s["f"], s["sig"], s["doc"], "python", is_test))
                parent = _parent(q)
                add(Edge(sym_id(mod, parent) if parent else module_id(mod), sym_id(mod, q), CONTAINS, RESOLVED, "contains", s["l"]))
            for imp in facts["imports"]:
                if imp["k"] == "from" and imp["n"] == "*":
                    base = self._abs_module(mod, imp)
                    if base in self.path_of:
                        add(Edge(module_id(mod), module_id(base), IMPORTS, RESOLVED, "import", imp["l"]))
                    continue
                t = self._import_target(mod, imp)
                target_mod = None
                if t is not None and t[0] == "mod":
                    target_mod = t[1]
                elif t is not None and t[0] == "sym":
                    target_mod = self._split(t[1])[0]
                if imp["k"] == "import" and imp["m"] in self.path_of:
                    target_mod = imp["m"]
                if target_mod is None and imp["k"] == "from" and (base := self._abs_module(mod, imp)) in self.path_of:
                    target_mod = base
                if target_mod and target_mod != mod:
                    add(Edge(module_id(mod), module_id(target_mod), IMPORTS, RESOLVED, "import", imp["l"]))
            for c in facts["calls"]:
                src = sym_id(mod, c["s"]) if c["s"] else module_id(mod)
                targets, outcome = self.resolve_call(mod, c["s"], c["p"])
                self.stats.call_sites[outcome] += 1
                for dst, conf, reason in targets:
                    add(Edge(src, dst, CALLS, conf, "decorator" if c.get("d") and conf == RESOLVED else reason, c["l"]))
                if outcome == "constructor":
                    t, _ = self.resolve_parts(mod, c["s"], c["p"])
                    if t is not None:
                        add(Edge(src, t[1], INSTANTIATES, RESOLVED, "constructor", c["l"]))
            for r in facts["refs"]:
                t, _ = self.resolve_parts(mod, r["s"], r["p"])
                if t is not None and t[0] == "sym" and (rs := self._sym(t[1])) is not None and rs["k"] in ("function", "method"):
                    src = sym_id(mod, r["s"]) if r["s"] else module_id(mod)
                    add(Edge(src, t[1], REFS, HEURISTIC, "passed-as-value", r["l"]))
            for pr in facts.get("protocol", []):
                t, _ = self.resolve_parts(mod, pr["s"], pr["p"])
                if t is not None and t[0] == "inst" and (m := self.method(t[1], pr["m"])) is not None:
                    src = sym_id(mod, pr["s"]) if pr["s"] else module_id(mod)
                    add(Edge(src, m, CALLS, RESOLVED, "protocol", pr["l"]))
            for a in facts.get("attrs", []):
                t, reason = self.resolve_parts(mod, a["s"], a["p"])
                if (
                    t is not None
                    and t[0] == "sym"
                    and (ps := self._sym(t[1])) is not None
                    and ps["k"] == "method"
                    and {d[-1] for d in ps.get("dec", []) if d} & PROPERTY_DECORATORS
                ):
                    src = sym_id(mod, a["s"]) if a["s"] else module_id(mod)
                    add(Edge(src, t[1], CALLS, RESOLVED, "property", a["l"]))
            for s in facts["symbols"]:
                if s["k"] == "class":
                    cid = sym_id(mod, s["q"])
                    for b in s.get("bases", []):
                        t, _ = self.resolve_parts(mod, _parent(s["q"]), b)
                        if t is not None and t[0] == "sym":
                            add(Edge(cid, t[1], INHERITS, RESOLVED, "inherits", s["l"]))
                elif s["k"] == "method":
                    cls = sym_id(mod, _parent(s["q"]))
                    name = s["q"].rsplit(".", 1)[-1]
                    over = self.method(cls, name, skip_self=True)
                    if over is not None:
                        add(Edge(sym_id(mod, s["q"]), over, OVERRIDES, RESOLVED, "override", s["l"]))
        self._fixtures(g, add)
        g.edges = sorted(best.values(), key=lambda e: (e.src, e.dst, e.kind))
        return g

    def _fixtures(self, g: Graph, add: Any) -> None:
        """pytest injects fixtures by parameter name: test -> fixture edges (same module, then conftest.py upwards)."""
        fixtures: dict[str, dict[str, str]] = {}
        for path, facts in self.files.items():
            if not is_test_path(path):
                continue
            mod = self.mod_of[path]
            found = {
                s["q"]: sym_id(mod, s["q"])
                for s in facts["symbols"]
                if s["k"] == "function" and "." not in s["q"] and any(d and d[-1] == "fixture" for d in s.get("dec", []))
            }
            if found:
                fixtures[path] = found
        if not fixtures:
            return
        for path, facts in self.files.items():
            if not is_test_path(path):
                continue
            mod = self.mod_of[path]
            chain = [path]
            d = path.rsplit("/", 1)[0] if "/" in path else ""
            while True:
                chain.append(f"{d}/conftest.py" if d else "conftest.py")
                if not d:
                    break
                d = d.rsplit("/", 1)[0] if "/" in d else ""
            for s in facts["symbols"]:
                if s["k"] not in ("function", "method"):
                    continue
                params = s.get("params", [])[1 if s["k"] == "method" else 0 :]
                for p in params:
                    for owner in chain:
                        fid = fixtures.get(owner, {}).get(p)
                        if fid is not None and fid != sym_id(mod, s["q"]):
                            add(Edge(sym_id(mod, s["q"]), fid, FIXTURE, RESOLVED, "pytest-fixture", s["l"]))
                            break


def _parent(q: str) -> str:
    if ".<locals>." in q:
        return q.rsplit(".<locals>.", 1)[0]
    return q.rsplit(".", 1)[0] if "." in q else ""


def link(files: dict[str, Facts]) -> tuple[Graph, LinkStats]:
    linker = Linker(files)
    g = linker.build()
    return g, linker.stats
