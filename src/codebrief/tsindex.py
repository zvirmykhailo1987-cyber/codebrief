# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""TypeScript / JavaScript facts via tree-sitter, and the linker that turns them into graph edges.

Per file (cached by blob, like Python): functions, ``const f = () => ...``, classes and methods,
imports and exports (including re-exports), call sites with their scope, ``extends``, and jest/vitest
style tests (``describe``/``it``/``test`` callbacks become test symbols).

Linking resolves relative imports (``./x`` -> ``x.ts``, ``x/index.ts``, ``.js`` written for ``.ts``),
named, default and namespace imports, re-export chains, ``this.m()`` through ``extends``, and
``new C()``. Anything else (unknown receivers, package imports) is a heuristic name match or nothing.
No type checker is involved: types are not inferred, so ``obj.m()`` on a typed variable is a name match.
"""

from __future__ import annotations

import posixpath
import re
from typing import Any

from codebrief.model import CALLS, CONTAINS, HEURISTIC, IMPORTS, INHERITS, OVERRIDES, RESOLVED, Edge, Graph, Node

MAX_CANDIDATES = 3
TEST_FUNCS = {"it", "test"}
SUITE_FUNCS = {"describe", "suite", "context"}
_EXT = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_parsers: dict[str, Any] = {}
_unavailable: list[str] = []


def _parser(lang: str) -> Any | None:
    if lang in _parsers:
        return _parsers[lang]
    try:
        import tree_sitter as ts

        if lang in ("typescript", "tsx"):
            import tree_sitter_typescript as tst

            language = ts.Language(tst.language_tsx() if lang == "tsx" else tst.language_typescript())
        else:
            import tree_sitter_javascript as tsj

            language = ts.Language(tsj.language())
        _parsers[lang] = ts.Parser(language)
    except (ImportError, OSError) as exc:  # e.g. a policy that blocks native extensions
        _unavailable.append(f"{type(exc).__name__}: {exc}")
        _parsers[lang] = None
    return _parsers[lang]


def is_test_path(path: str) -> bool:
    base = path.rsplit("/", 1)[-1]
    return bool(re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", base)) or any(p in ("tests", "test", "__tests__") for p in path.split("/")[:-1])


def _text(src: bytes, node: Any) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _string(src: bytes, node: Any) -> str | None:
    if node is None or node.type not in ("string", "template_string"):
        return None
    t = _text(src, node)
    return t[1:-1] if len(t) >= 2 else ""


class _Visitor:
    def __init__(self, src: bytes, path: str) -> None:
        self.src = src
        self.symbols: list[dict[str, Any]] = []
        self.imports: list[dict[str, Any]] = []
        self.exports: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.extends: dict[str, str] = {}
        self.suites: list[str] = []

    def sym(self, node: Any, name: str, qual: str, kind: str, exported: bool, test: bool = False) -> None:
        head = _text(self.src, node).split("{", 1)[0].split("=>", 1)[0]
        sig = " ".join(head.split())[:160]
        self.symbols.append({"name": name, "qual": qual, "kind": kind, "line": node.start_point[0] + 1, "end": node.end_point[0] + 1,
                             "sig": sig, "exported": exported, "test": test})  # fmt: skip

    def callee(self, fn: Any) -> list[str] | None:
        if fn.type == "identifier":
            return [_text(self.src, fn)]
        if fn.type == "member_expression":
            obj, prop = fn.child_by_field_name("object"), fn.child_by_field_name("property")
            if prop is None:
                return None
            name = _text(self.src, prop)
            if obj is not None and obj.type == "this":
                return ["this", name]
            if obj is not None and obj.type == "identifier":
                return [_text(self.src, obj), name]
            if obj is not None and obj.type == "super":
                return ["super", name]
            return ["?", name]
        return None

    def visit(self, node: Any, scope: str, cls: str, exported: bool = False) -> None:
        t = node.type
        if t in ("function_declaration", "generator_function_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                name = _text(self.src, name_node)
                qual = f"{scope}.{name}" if scope else name
                self.sym(node, name, qual, "function", exported and not scope)
                self._children(node.child_by_field_name("body"), qual, "")
                return
        if t in ("class_declaration", "abstract_class_declaration", "class"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                name = _text(self.src, name_node)
                qual = f"{scope}.{name}" if scope else name
                self.sym(node, name, qual, "class", exported and not scope)
                for ch in node.named_children:
                    if ch.type == "class_heritage":
                        for ext in ch.named_children:
                            if ext.type == "extends_clause":
                                val = ext.child_by_field_name("value") or (ext.named_children[0] if ext.named_children else None)
                                if val is not None and val.type in ("identifier", "member_expression"):
                                    self.extends[qual] = _text(self.src, val).rsplit(".", 1)[-1]
                body = node.child_by_field_name("body")
                if body is not None:
                    for m in body.named_children:
                        self._member(m, qual)
                return
        if t in ("lexical_declaration", "variable_declaration"):
            for d in node.named_children:
                if d.type != "variable_declarator":
                    continue
                name_node, val = d.child_by_field_name("name"), d.child_by_field_name("value")
                if (
                    name_node is not None
                    and name_node.type == "identifier"
                    and val is not None
                    and val.type in ("arrow_function", "function_expression", "function")
                ):
                    name = _text(self.src, name_node)
                    qual = f"{scope}.{name}" if scope else name
                    self.sym(d, name, qual, "function", exported and not scope)
                    self._body(val.child_by_field_name("body"), qual, "")
                elif name_node is not None and name_node.type == "identifier" and val is not None and val.type == "call_expression":
                    fn = val.child_by_field_name("function")
                    args = val.child_by_field_name("arguments")
                    if fn is not None and _text(self.src, fn) == "require" and args is not None and args.named_children:
                        spec = _string(self.src, args.named_children[0])
                        if spec is not None:
                            self.imports.append({"source": spec, "ns": _text(self.src, name_node)})
                            continue
                    self.visit(val, scope, cls)
                elif val is not None:
                    self.visit(val, scope, cls)
            return
        if t == "export_statement":
            src_node = node.child_by_field_name("source")
            source = _string(self.src, src_node) if src_node is not None else None
            decl = node.child_by_field_name("declaration")
            is_default = any(c.type == "default" for c in node.children)
            if decl is not None:
                before = len(self.symbols)
                self.visit(decl, scope, cls, exported=True)
                if is_default and len(self.symbols) > before:
                    self.exports.append({"name": self.symbols[before]["name"], "as": "default", "from": None})
                return
            clause = next((c for c in node.named_children if c.type == "export_clause"), None)
            if clause is not None:
                for spec in clause.named_children:
                    if spec.type == "export_specifier":
                        n, a = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                        if n is not None:
                            self.exports.append(
                                {
                                    "name": _text(self.src, n),
                                    "as": _text(self.src, a) if a is not None else _text(self.src, n),
                                    "from": source,
                                }
                            )
                return
            if source is not None and any(c.type == "*" for c in node.children):
                ns = next((c for c in node.named_children if c.type == "namespace_export"), None)
                if ns is None:
                    self.exports.append({"star": source})
                return
            if is_default:
                val = node.child_by_field_name("value") or next((c for c in node.named_children if c.type == "identifier"), None)
                if val is not None and val.type == "identifier":
                    self.exports.append({"name": _text(self.src, val), "as": "default", "from": None})
                    return
        if t == "import_statement":
            src_node = node.child_by_field_name("source")
            source = _string(self.src, src_node) if src_node is not None else None
            if source is None:
                return
            clause = next((c for c in node.named_children if c.type == "import_clause"), None)
            if clause is None:
                return
            for c in clause.named_children:
                if c.type == "identifier":
                    self.imports.append({"source": source, "name": "default", "as": _text(self.src, c)})
                elif c.type == "namespace_import":
                    ident = next((x for x in c.named_children if x.type == "identifier"), None)
                    if ident is not None:
                        self.imports.append({"source": source, "ns": _text(self.src, ident)})
                elif c.type == "named_imports":
                    for spec in c.named_children:
                        if spec.type == "import_specifier":
                            n, a = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                            if n is not None:
                                self.imports.append(
                                    {"source": source, "name": _text(self.src, n), "as": _text(self.src, a if a is not None else n)}
                                )
            return
        if t in ("call_expression", "new_expression"):
            fn = node.child_by_field_name("function" if t == "call_expression" else "constructor")
            args = node.child_by_field_name("arguments")
            parts = self.callee(fn) if fn is not None else None
            if parts is not None and t == "call_expression" and self._test_call(node, parts, args, scope, cls):
                return
            if parts is not None and scope:
                self.calls.append(
                    {"scope": scope, "cls": cls, "parts": parts, "new": t == "new_expression", "line": node.start_point[0] + 1}
                )
        self._children(node, scope, cls)

    def _member(self, m: Any, cls: str) -> None:
        if m.type in ("method_definition", "abstract_method_signature", "method_signature"):
            n = m.child_by_field_name("name")
            if n is None:
                return
            name = _text(self.src, n)
            qual = f"{cls}.{name}"
            self.sym(m, name, qual, "method", False)
            self._children(m.child_by_field_name("body"), qual, cls)
        elif m.type in ("public_field_definition", "field_definition"):
            n = m.child_by_field_name("name") or m.child_by_field_name("property")
            val = m.child_by_field_name("value")
            if n is not None and val is not None and val.type in ("arrow_function", "function_expression"):
                name = _text(self.src, n)
                qual = f"{cls}.{name}"
                self.sym(m, name, qual, "method", False)
                self._body(val.child_by_field_name("body"), qual, cls)

    def _test_call(self, node: Any, parts: list[str], args: Any, scope: str, cls: str) -> bool:
        base = parts[0] if parts[0] not in ("?", "this") else ""
        if base not in TEST_FUNCS | SUITE_FUNCS or args is None or not args.named_children:
            return False
        title = _string(self.src, args.named_children[0])
        cb = args.named_children[-1]
        if title is None or cb.type not in ("arrow_function", "function_expression", "function"):
            return False
        title = " ".join(title.split())[:80] or "(untitled)"
        if base in SUITE_FUNCS:
            self.suites.append(title)
            self._body(cb.child_by_field_name("body"), scope, cls)
            self.suites.pop()
            return True
        qual = " > ".join([*self.suites, title])
        self.sym(node, title, qual, "function", False, test=True)
        self._body(cb.child_by_field_name("body"), qual, "")
        return True

    def _body(self, node: Any, scope: str, cls: str) -> None:
        """A function body: a block, or the single expression of an arrow function."""
        if node is not None and node.type != "statement_block":
            self.visit(node, scope, cls)
        else:
            self._children(node, scope, cls)

    def _children(self, node: Any, scope: str, cls: str) -> None:
        if node is None:
            return
        for ch in node.named_children:
            self.visit(ch, scope, cls)


def extract(source: bytes, path: str, lang: str) -> dict[str, Any]:
    base: dict[str, Any] = {"lang": lang, "error": None, "symbols": [], "imports": [], "exports": [], "calls": [], "extends": {},
                            "lines": source.count(b"\n") + 1}  # fmt: skip
    parser = _parser(lang)
    if parser is None:
        base["error"] = "tree-sitter is not available: " + (_unavailable[-1] if _unavailable else "unknown")
        return base
    tree = parser.parse(source)
    v = _Visitor(source, path)
    for ch in tree.root_node.named_children:
        v.visit(ch, "", "")
    base.update(symbols=v.symbols, imports=v.imports, exports=v.exports, calls=v.calls, extends=v.extends)
    if tree.root_node.has_error:
        base["partial"] = True  # tree-sitter recovers: keep what parsed, say so
    return base


# ── linking ─────────────────────────────────────────────────────────────────────────────────
def _module(path: str) -> str:
    for ext in _EXT:
        if path.endswith(ext):
            return path[: -len(ext)]
    return path


class _TSLinker:
    def __init__(self, g: Graph, files: dict[str, dict[str, Any]]) -> None:
        self.g, self.files = g, files
        self.mod_of = {p: _module(p) for p in files}
        self.path_of_mod = {m: p for p, m in self.mod_of.items()}
        self._exports: dict[str, dict[str, str]] = {}
        self._busy: set[str] = set()
        self.by_name: dict[str, list[str]] = {}
        self.methods_by_name: dict[str, list[str]] = {}

    def nid(self, path: str, qual: str) -> str:
        return f"{self.mod_of[path]}:{qual}"

    def resolve_module(self, from_path: str, spec: str) -> str | None:
        if not spec.startswith("."):
            return None
        base = posixpath.normpath(posixpath.join(posixpath.dirname(from_path), spec))
        stem = _module(base)
        for cand in (base, *(stem + e for e in _EXT), *(posixpath.join(base, "index" + e) for e in _EXT)):
            if cand in self.files:
                return cand
        return None

    def bindings(self, path: str) -> dict[str, tuple[str, ...]]:
        f = self.files[path]
        out: dict[str, tuple[str, ...]] = {}
        for s in f["symbols"]:
            if "." not in s["qual"] and not s["test"]:
                out[s["name"]] = ("sym", self.nid(path, s["qual"]))
        for imp in f["imports"]:
            target = self.resolve_module(path, imp["source"])
            if target is None:
                continue
            if "ns" in imp:
                out[imp["ns"]] = ("ns", target)
            else:
                out[imp["as"]] = ("import", target, imp["name"])
        return out

    def exports(self, path: str) -> dict[str, str]:
        if path in self._exports:
            return self._exports[path]
        if path in self._busy:
            return {}
        self._busy.add(path)
        f = self.files[path]
        out: dict[str, str] = {}
        local = self.bindings(path)
        for s in f["symbols"]:
            if s["exported"]:
                out[s["name"]] = self.nid(path, s["qual"])
        for e in f.get("exports", []):
            if "star" in e:
                target = self.resolve_module(path, e["star"])
                if target is not None:
                    for k, v in self.exports(target).items():
                        out.setdefault(k, v)
                continue
            if e["from"] is not None:
                target = self.resolve_module(path, e["from"])
                got = self.exports(target).get(e["name"]) if target is not None else None
            else:
                got = self._binding_target(local.get(e["name"]))
            if got is not None:
                out[e["as"]] = got
        self._busy.discard(path)
        self._exports[path] = out
        return out

    def _binding_target(self, b: tuple[str, ...] | None) -> str | None:
        if b is None:
            return None
        if b[0] == "sym":
            return b[1]
        if b[0] == "import":
            return self.exports(b[1]).get(b[2])
        return None

    def method_in(self, cls_id: str, name: str, seen: set[str] | None = None) -> str | None:
        seen = seen or set()
        if cls_id in seen:
            return None
        seen.add(cls_id)
        cand = f"{cls_id}.{name}"
        if cand in self.g.nodes:
            return cand
        for e in self.g.edges:
            if e.kind == INHERITS and e.src == cls_id:
                got = self.method_in(e.dst, name, seen)
                if got:
                    return got
        return None

    def heuristic(self, pool: dict[str, list[str]], name: str) -> list[tuple[str, str]]:
        cands = pool.get(name, [])
        if not cands or len(cands) > MAX_CANDIDATES:
            return []
        reason = "ts-unique-name" if len(cands) == 1 else "ts-ambiguous-name"
        return [(c, reason) for c in cands]

    def link(self) -> None:
        g = self.g
        for path, f in self.files.items():
            mod = self.mod_of[path]
            g.add(
                Node(f"{mod}:", "module", mod.rsplit("/", 1)[-1], "", mod, path, 1, f.get("lines", 1), 1, f"module {path}", "", f["lang"])
            )
            for s in f["symbols"]:
                nid = self.nid(path, s["qual"])
                g.add(
                    Node(
                        nid,
                        s["kind"],
                        s["name"],
                        s["qual"],
                        mod,
                        path,
                        s["line"],
                        s["end"],
                        s["line"],
                        s["sig"],
                        "",
                        f["lang"],
                        bool(s["test"]),
                    )
                )
                parent = s["qual"].rsplit(".", 1)[0] if "." in s["qual"] and s["kind"] == "method" else ""
                g.edges.append(Edge(self.nid(path, parent) if parent else f"{mod}:", nid, CONTAINS, RESOLVED, "ts-local", s["line"]))
                if s["test"]:
                    continue
                if s["kind"] == "method":
                    self.methods_by_name.setdefault(s["name"], []).append(nid)
                elif "." not in s["qual"]:
                    self.by_name.setdefault(s["name"], []).append(nid)
        for path, f in self.files.items():
            b = self.bindings(path)
            for imp in f["imports"]:
                target = self.resolve_module(path, imp["source"])
                if target is not None:
                    g.edges.append(Edge(f"{self.mod_of[path]}:", f"{self.mod_of[target]}:", IMPORTS, RESOLVED, "ts-import"))
            for cls, base in f.get("extends", {}).items():
                tgt = self._binding_target(b.get(base))
                if tgt is not None and tgt in g.nodes and g.nodes[tgt].kind == "class":
                    g.edges.append(Edge(self.nid(path, cls), tgt, INHERITS, RESOLVED, "ts-local"))
        for path, f in self.files.items():
            for cls, _ in f.get("extends", {}).items():
                cid = self.nid(path, cls)
                for s in f["symbols"]:
                    if s["kind"] == "method" and s["qual"].startswith(cls + "."):
                        for e in [e for e in g.edges if e.kind == INHERITS and e.src == cid]:
                            base = self.method_in(e.dst, s["name"])
                            if base:
                                g.edges.append(Edge(self.nid(path, s["qual"]), base, OVERRIDES, RESOLVED, "override"))
        for path, f in self.files.items():
            b = self.bindings(path)
            for c in f["calls"]:
                src = self.nid(path, c["scope"])
                if src not in g.nodes:
                    continue
                for dst, reason in self.resolve_call(path, b, c):
                    if dst in g.nodes and dst != src:
                        conf = HEURISTIC if reason in ("ts-unique-name", "ts-ambiguous-name") else RESOLVED
                        g.edges.append(Edge(src, dst, CALLS, conf, reason, c["line"]))

    def resolve_call(self, path: str, b: dict[str, tuple[str, ...]], c: dict[str, Any]) -> list[tuple[str, str]]:
        parts = c["parts"]
        if len(parts) == 1:
            name = parts[0]
            got = b.get(name)
            if got is not None:
                tgt = self._binding_target(got)
                if tgt is None:
                    return []
                kind = self.g.nodes[tgt].kind if tgt in self.g.nodes else ""
                if kind == "class":
                    return [(tgt, "constructor")] if c["new"] else []
                return [(tgt, "ts-local" if got[0] == "sym" else "ts-import")]
            return [] if c["new"] else self.heuristic(self.by_name, name)
        head, name = parts
        if head in ("this", "super") and c["cls"]:
            cid = self.nid(path, c["cls"])
            if head == "super":
                bases = [e.dst for e in self.g.edges if e.kind == INHERITS and e.src == cid]
                found = next((m for m in (self.method_in(x, name) for x in bases) if m), None)
            else:
                found = self.method_in(cid, name)
            return [(found, "ts-this-method")] if found else self.heuristic(self.methods_by_name, name)
        got = b.get(head)
        if got is not None and got[0] == "ns":
            tgt = self.exports(got[1]).get(name)
            return [(tgt, "module-attr")] if tgt else []
        if got is not None:
            tgt = self._binding_target(got)
            if tgt is not None and tgt in self.g.nodes and self.g.nodes[tgt].kind == "class":
                found = self.method_in(tgt, name)  # static method
                return [(found, "ts-local")] if found else []
        return self.heuristic(self.methods_by_name, name)


def link_into(g: Graph, files: dict[str, dict[str, Any]]) -> None:
    _TSLinker(g, files).link()
