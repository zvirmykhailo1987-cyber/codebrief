# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Read a repository the way a hostile repository deserves: no symlinks, no escapes, size and binary limits.

Every file is identified by its git blob SHA (``sha1("blob <size>\\0" + bytes)``), computed here from the
bytes on disk, so the identity matches ``git hash-object`` without running git (a hostile repo's git
config can run programs; this code never starts a process).
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

MAX_FILE_BYTES = 1_000_000
MAX_FILES = 50_000
LANGS = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
}
SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".tox",
        ".nox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "site-packages",
        ".eggs",
        ".codebrief",
    }
)


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


@dataclass(frozen=True)
class SourceFile:
    path: str  # posix, relative to the root
    lang: str
    blob: str
    size: int


@dataclass
class Scan:
    root: Path
    files: list[SourceFile] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    head: str = ""

    @property
    def snapshot(self) -> str:
        h = hashlib.sha1(usedforsecurity=False)
        for f in sorted(self.files, key=lambda f: f.path):
            h.update(f"{f.path}\0{f.blob}\n".encode())
        return h.hexdigest()


class UnsafePath(ValueError):
    """A path that is absolute, climbs out of the root, or goes through a symlink."""


def safe_join(root: Path, rel: str) -> Path:
    """``root/rel`` only if it stays inside ``root`` and no component is a symlink."""
    if not rel or "\0" in rel:
        raise UnsafePath("empty path or NUL byte")
    p = PurePosixPath(rel.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or (p.parts and ":" in p.parts[0]):
        raise UnsafePath(f"path escapes the repository: {rel!r}")
    base = root.resolve()
    cur = base
    for part in p.parts:
        cur = cur / part
        if cur.is_symlink():
            raise UnsafePath(f"symlink in path: {rel!r}")
    if not cur.resolve().is_relative_to(base):  # pragma: no cover - guarded by the checks above
        raise UnsafePath(f"path escapes the repository: {rel!r}")
    return cur


def read_head(root: Path) -> str:
    """The revision ``HEAD`` names, read from ``.git/HEAD`` as text (no git process)."""
    head = root / ".git" / "HEAD"
    try:
        if head.is_symlink() or not head.is_file():
            return ""
        text = head.read_text(encoding="utf-8", errors="replace").strip()[:200]
    except OSError:  # pragma: no cover
        return ""
    return text.removeprefix("ref: ")


def _is_binary(data: bytes) -> bool:
    return b"\0" in data[:8192]


def _is_junction(p: Path) -> bool:
    try:
        return p.is_junction()
    except (OSError, AttributeError):  # pragma: no cover
        return False


def scan(root: Path, *, max_bytes: int = MAX_FILE_BYTES, extra_skip: frozenset[str] = frozenset()) -> tuple[Scan, dict[str, bytes]]:
    """Walk ``root``; return the scan and the bytes of every accepted file (keyed by path)."""
    root = root.resolve()
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    out = Scan(root=root, head=read_head(root))
    data: dict[str, bytes] = {}
    skip = SKIP_DIRS | extra_skip
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        keep = []
        for d in sorted(dirnames):
            full = here / d
            if d in skip:
                continue
            if full.is_symlink() or _is_junction(full):
                out.skipped.append((full.relative_to(root).as_posix(), "symlink"))
                continue
            keep.append(d)
        dirnames[:] = keep
        for name in sorted(filenames):
            full = here / name
            rel = full.relative_to(root).as_posix()
            lang = LANGS.get(os.path.splitext(name)[1].lower())
            if lang is None or name.endswith(".d.ts"):
                continue
            if len(out.files) >= MAX_FILES:
                out.skipped.append((rel, "file limit"))
                continue
            try:
                st = os.lstat(full)
            except OSError:  # pragma: no cover
                out.skipped.append((rel, "unreadable"))
                continue
            if stat.S_ISLNK(st.st_mode):
                out.skipped.append((rel, "symlink"))
                continue
            if not stat.S_ISREG(st.st_mode):  # pragma: no cover - fifos, devices
                out.skipped.append((rel, "not a regular file"))
                continue
            if st.st_size > max_bytes:
                out.skipped.append((rel, f"larger than {max_bytes} bytes"))
                continue
            try:
                with open(full, "rb") as fh:
                    raw = fh.read(max_bytes + 1)
            except OSError:  # pragma: no cover
                out.skipped.append((rel, "unreadable"))
                continue
            if len(raw) > max_bytes:  # pragma: no cover - grew between stat and read
                out.skipped.append((rel, f"larger than {max_bytes} bytes"))
                continue
            if _is_binary(raw):
                out.skipped.append((rel, "binary"))
                continue
            out.files.append(SourceFile(rel, lang, blob_sha(raw), len(raw)))
            data[rel] = raw
    return out, data
