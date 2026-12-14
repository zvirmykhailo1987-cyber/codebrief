# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Per-file facts for Python, from the standard library ``ast`` only.

The facts of a file depend on its bytes and nothing else (not its path, not other files), so they are
cached by blob SHA and reused across branches, renames and repositories. Everything that needs the
rest of the repository (which module a name comes from, which method ``self.x.y()`` reaches) is done
later by :mod:`codebrief.link`.

Facts are plain JSON:

``symbols``  qualname (as ``co_qualname`` spells it: ``C.m``, ``f.<locals>.g``), kind, lines, signature
``imports``  ``import a.b as c`` / ``from ..x import y as z``, with the scope they bind in
``calls``    the called expression as name parts (``["self", "repo", "save"]``), the calling scope, line
``refs``     a function-looking name passed as a value (``map(f, xs)``, ``key=f``): a call happens elsewhere
``protocol`` ``for x in v`` / ``with v`` / ``len(v)`` / ``v[k]``: the dunder the syntax calls on ``v``
``attrs``    attribute reads (``self.total``): a property getter is a call the source does not spell
``types``    what a local or ``self.attr`` holds when the code says so (constructor, annotation)
"""

from __future__ import annotations

import ast
from typing import Any

Facts = dict[str, Any]
UNKNOWN = "?"
_BUILTIN_DUNDER = {"len": "__len__", "iter": "__iter__", "next": "__next__", "repr": "__repr__", "str": "__str__",
                   "hash": "__hash__", "bool": "__bool__", "reversed": "__reversed__"}  # fmt: skip
_SIG_MAX = 240


def _parts(node: ast.expr) -> list[str]:
    """``a.b.c`` -> ["a", "b", "c"]; an unknown receiver becomes "?" (``f().g`` -> ["?", "g"])."""
    out: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        out.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        out.append(cur.id)
    elif isinstance(cur, ast.Call) and isinstance(cur.func, ast.Name) and cur.func.id == "super":
        out.append("super()")
    else:
        out.append(UNKNOWN)
    out.reverse()
    return out


def _type_parts(node: ast.expr | None) -> list[str] | None:
    """The class an annotation names: ``Cls``, ``mod.Cls``, ``Optional[Cls]``, ``Cls | None``, ``"Cls"``."""
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            node = ast.parse(node.value, mode="eval").body
        except SyntaxError:
            return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left, right = _type_parts(node.left), _type_parts(node.right)
        if left and right and right != ["None"]:
            return None
        return left or right
    if isinstance(node, ast.Subscript):
        head = _parts(node.value)
        if head[-1] == "Optional":
            return _type_parts(node.slice)
        return None
    if isinstance(node, (ast.Name, ast.Attribute)):
        p = _parts(node)
        return None if UNKNOWN in p or p == ["None"] else p
    return None


def _sig(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    try:
        if isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(b) for b in [*node.bases, *node.keywords])
            s = f"class {node.name}({bases})" if bases else f"class {node.name}"
        else:
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            s = f"{prefix} {node.name}({ast.unparse(node.args)})"
            if node.returns is not None:
                s += f" -> {ast.unparse(node.returns)}"
    except (ValueError, RecursionError):  # pragma: no cover - unparse of exotic trees
        s = f"def {node.name}(...)"
    return s if len(s) <= _SIG_MAX else s[: _SIG_MAX - 3] + "..."


def _doc(node: ast.AST) -> str:
    try:
        d = ast.get_docstring(node, clean=True)  # type: ignore[arg-type]
    except TypeError:  # pragma: no cover
        return ""
    return d.strip().splitlines()[0][:160] if d else ""


class _Visitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.symbols: list[dict[str, Any]] = []
        self.imports: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.refs: list[dict[str, Any]] = []
        self.attrs: list[dict[str, Any]] = []
        self.protocol: list[dict[str, Any]] = []
        self.types: list[dict[str, Any]] = []
        self.toplevel: set[str] = set()
        self.all: list[str] | None = None
        # (qualname, kind, first parameter name or "", is_static)
        self.stack: list[tuple[str, str, str, bool]] = [("", "module", "", False)]

    # ── scopes ──────────────────────────────────────────────────────────────────────────────
    def _qual(self, name: str) -> str:
        top, kind, _, _ = self.stack[-1]
        if kind == "module":
            return name
        if kind == "class":
            return f"{top}.{name}"
        return f"{top}.<locals>.{name}"

    @property
    def scope(self) -> str:
        return self.stack[-1][0]

    def _enclosing_class(self) -> str | None:
        """The class whose method we are directly in, if any (for ``self.attr = ...``)."""
        if len(self.stack) >= 2 and self.stack[-1][1] == "function" and self.stack[-2][1] == "class":
            return self.stack[-2][0]
        return None

    def _bind_top(self, name: str) -> None:
        if len(self.stack) == 1:
            self.toplevel.add(name)

    # ── definitions ─────────────────────────────────────────────────────────────────────────
    def _decorators(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> list[list[str]]:
        out = []
        for dec in node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            p = _parts(target)
            out.append(p)
            if not isinstance(dec, ast.Call):  # ``@foo`` calls foo(fn) in the enclosing scope
                self.calls.append({"s": self.scope, "p": p, "l": dec.lineno, "d": 1})
            self.visit(dec)
        return out

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        decorators = self._decorators(node)
        for default in [*node.args.defaults, *[d for d in node.args.kw_defaults if d is not None]]:
            self.visit(default)
        q = self._qual(node.name)
        parent_kind = self.stack[-1][1]
        kind = "method" if parent_kind == "class" else "function"
        names = [a.arg for a in [*node.args.posonlyargs, *node.args.args]]
        dec_names = {d[-1] for d in decorators}
        is_static = "staticmethod" in dec_names
        first = names[0] if names and kind == "method" and not is_static else ""
        first_line = min([node.lineno, *[d.lineno for d in node.decorator_list]])
        self.symbols.append(
            {
                "q": q,
                "k": kind,
                "l": node.lineno,
                "e": node.end_lineno or node.lineno,
                "f": first_line,
                "sig": _sig(node),
                "doc": _doc(node),
                "dec": decorators,
                "params": [a.arg for a in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]],
                "ret": _type_parts(node.returns),
                "cm": "classmethod" in dec_names,
            }
        )
        self._bind_top(node.name)
        self.stack.append((q, "function", first, is_static))
        for a in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]:
            t = _type_parts(a.annotation)
            if t is not None:
                self.types.append({"s": q, "v": a.arg, "t": t, "via": "annotation"})
        for stmt in node.body:
            self.visit(stmt)
        self.stack.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        decorators = self._decorators(node)
        for b in [*node.bases, *[k.value for k in node.keywords]]:
            self.visit(b)
        q = self._qual(node.name)
        self.symbols.append(
            {
                "q": q,
                "k": "class",
                "l": node.lineno,
                "e": node.end_lineno or node.lineno,
                "f": min([node.lineno, *[d.lineno for d in node.decorator_list]]),
                "sig": _sig(node),
                "doc": _doc(node),
                "dec": decorators,
                "bases": [_parts(b) for b in node.bases],
            }
        )
        self._bind_top(node.name)
        self.stack.append((q, "class", "", False))
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                t = _type_parts(stmt.annotation)
                if t is not None:
                    self.types.append({"c": q, "v": stmt.target.id, "t": t, "via": "annotation"})
            self.visit(stmt)
        self.stack.pop()

    # ── imports ─────────────────────────────────────────────────────────────────────────────
    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            self.imports.append({"k": "import", "m": a.name, "a": a.asname, "l": node.lineno, "s": self.scope})
            self._bind_top((a.asname or a.name).split(".")[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for a in node.names:
            self.imports.append(
                {"k": "from", "m": node.module or "", "lv": node.level, "n": a.name, "a": a.asname, "l": node.lineno, "s": self.scope}
            )
            if a.name != "*":
                self._bind_top(a.asname or a.name)

    # ── assignments: types and __all__ ──────────────────────────────────────────────────────
    def _record_type(self, target: ast.expr, value_type: list[str] | None, via: str, line: int) -> None:
        if value_type is None:
            return
        if isinstance(target, ast.Name):
            if self.stack[-1][1] == "function":
                self.types.append({"s": self.scope, "v": target.id, "t": value_type, "via": via})
            elif self.stack[-1][1] == "module":
                self.types.append({"s": "", "v": target.id, "t": value_type, "via": via})
        elif (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and (cls := self._enclosing_class()) is not None
            and target.value.id == self.stack[-1][2]
            and self.stack[-1][2]
        ):
            self.types.append({"c": cls, "v": target.attr, "t": value_type, "via": via})

    def visit_Assign(self, node: ast.Assign) -> None:
        for t in node.targets:
            for name in _target_names(t):
                self._bind_top(name)
            if isinstance(t, ast.Name) and t.id == "__all__" and len(self.stack) == 1:
                self.all = _literal_names(node.value)
        if isinstance(node.value, ast.Call):
            via_type = _parts(node.value.func)
            if UNKNOWN not in via_type:
                for t in node.targets:
                    self._record_type(t, via_type, "call", node.lineno)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            self._bind_top(node.target.id)
        if self.stack[-1][1] != "class":  # class-level annotations are recorded in visit_ClassDef
            self._record_type(node.target, _type_parts(node.annotation), "annotation", node.lineno)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.target, ast.Name) and node.target.id == "__all__" and len(self.stack) == 1 and self.all is not None:
            extra = _literal_names(node.value)
            if extra:
                self.all = [*self.all, *extra]
        self.generic_visit(node)

    # ── calls and references ────────────────────────────────────────────────────────────────
    def visit_Call(self, node: ast.Call) -> None:
        p = _parts(node.func)
        self.calls.append({"s": self.scope, "p": p, "l": node.lineno})
        if len(p) == 1 and p[0] in _BUILTIN_DUNDER and len(node.args) == 1:
            self._protocol(node.args[0], _BUILTIN_DUNDER[p[0]], node.lineno)
        for arg in [*node.args, *[k.value for k in node.keywords]]:
            if isinstance(arg, (ast.Name, ast.Attribute)):
                rp = _parts(arg)
                if UNKNOWN not in rp:
                    self.refs.append({"s": self.scope, "p": rp, "l": arg.lineno})
        # the called attribute itself is a call, not a read: visit only its receiver
        self.visit(node.func.value if isinstance(node.func, ast.Attribute) else node.func)
        for arg in node.args:
            self.visit(arg)
        for kw in node.keywords:
            self.visit(kw.value)

    def _protocol(self, receiver: ast.expr, dunder: str, line: int) -> None:
        if isinstance(receiver, (ast.Name, ast.Attribute)):
            p = _parts(receiver)
            if UNKNOWN not in p:
                self.protocol.append({"s": self.scope, "p": p, "m": dunder, "l": line})

    def visit_For(self, node: ast.For | ast.AsyncFor) -> None:
        self._protocol(node.iter, "__aiter__" if isinstance(node, ast.AsyncFor) else "__iter__", node.lineno)
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def visit_With(self, node: ast.With | ast.AsyncWith) -> None:
        enter, exit_ = ("__aenter__", "__aexit__") if isinstance(node, ast.AsyncWith) else ("__enter__", "__exit__")
        for item in node.items:
            ctx = item.context_expr
            if isinstance(ctx, ast.Call) and isinstance(item.optional_vars, ast.Name):
                t = _parts(ctx.func)
                if UNKNOWN not in t:  # ``with Cls(...) as x``: x is assumed to be what __enter__ returns, usually self
                    self._record_type(item.optional_vars, t, "with", node.lineno)
            if isinstance(ctx, (ast.Name, ast.Attribute)):
                self._protocol(ctx, enter, node.lineno)
                self._protocol(ctx, exit_, node.lineno)
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.ctx, ast.Load):
            self._protocol(node.value, "__getitem__", node.lineno)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        """``obj.attr`` read: a property getter runs here (resolved later, only when ``obj`` is known)."""
        if isinstance(node.ctx, ast.Load):
            p = _parts(node)
            if p[0] != UNKNOWN:
                self.attrs.append({"s": self.scope, "p": p, "l": node.lineno})
        self.generic_visit(node)


def _target_names(t: ast.expr) -> list[str]:
    if isinstance(t, ast.Name):
        return [t.id]
    if isinstance(t, (ast.Tuple, ast.List)):
        return [n for e in t.elts for n in _target_names(e)]
    if isinstance(t, ast.Starred):
        return _target_names(t.value)
    return []


def _literal_names(node: ast.expr) -> list[str] | None:
    if isinstance(node, (ast.List, ast.Tuple)):
        out = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        return out if len(out) == len(node.elts) else None
    return None


def extract(source: bytes, path: str = "<file>") -> Facts:
    """Facts of one Python file; a file that does not parse still yields a module with ``error`` set."""
    try:
        tree = compile(source, path, "exec", ast.PyCF_ONLY_AST, dont_inherit=True)
    except (SyntaxError, ValueError, UnicodeDecodeError, RecursionError, MemoryError) as exc:
        # SyntaxError's own str() shortens the path differently per OS; report message and line ourselves
        msg = f"{exc.msg} (line {exc.lineno})" if isinstance(exc, SyntaxError) else str(exc)
        return {"lang": "python", "error": f"{type(exc).__name__}: {msg[:200]}", "symbols": [], "imports": [], "calls": [],
                "refs": [], "attrs": [], "protocol": [], "types": [], "top": [], "all": None, "doc": "", "lines": source.count(b"\n") + 1}  # fmt: skip
    assert isinstance(tree, ast.Module)
    v = _Visitor()
    try:
        for stmt in tree.body:
            v.visit(stmt)
    except RecursionError:
        return {"lang": "python", "error": "RecursionError: nesting too deep", "symbols": [], "imports": [], "calls": [],
                "refs": [], "attrs": [], "protocol": [], "types": [], "top": [], "all": None, "doc": "", "lines": source.count(b"\n") + 1}  # fmt: skip
    return {
        "lang": "python",
        "error": None,
        "symbols": v.symbols,
        "imports": v.imports,
        "calls": v.calls,
        "refs": v.refs,
        "attrs": v.attrs,
        "protocol": v.protocol,
        "types": v.types,
        "top": sorted(v.toplevel),
        "all": v.all,
        "doc": _doc(tree),
        "lines": source.count(b"\n") + 1,
    }
