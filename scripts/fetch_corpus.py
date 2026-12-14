# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Fetch the pinned evaluation corpora into evals/.cache (git-ignored) and verify their sha256.

    python scripts/fetch_corpus.py            # fetch what is missing, verify every tarball
    python scripts/fetch_corpus.py --pin      # record the sha256 of tarballs whose pin is empty (first fetch only)

A tarball whose hash differs from the pin is rejected: the evals never run on code that changed under them.
Extraction uses tarfile's ``data`` filter (no absolute paths, no links out, no device files).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "evals" / "corpus" / "corpora.json"
CACHE = ROOT / "evals" / ".cache"


def corpora() -> dict[str, list[dict[str, object]]]:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def source_dir(name: str) -> Path:
    return CACHE / "src" / name


def fetch(entry: dict[str, object], *, pin: bool) -> tuple[str, bool]:
    name = str(entry["name"])
    tarball = CACHE / "tarballs" / f"{name}-{entry['tag']}.tar.gz"
    if not tarball.exists():
        tarball.parent.mkdir(parents=True, exist_ok=True)
        url = str(entry["url"])
        if not url.startswith("https://codeload.github.com/"):
            raise SystemExit(f"{name}: refusing a URL outside codeload.github.com")
        req = urllib.request.Request(url, headers={"User-Agent": "codebrief-corpus-fetch"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read(50_000_000)
        tarball.write_bytes(data)
    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    want = str(entry.get("sha256") or "")
    if want and want != digest:
        raise SystemExit(f"{name}: sha256 {digest} does not match the pin {want}")
    pinned_now = False
    if not want:
        if not pin:
            raise SystemExit(f"{name}: no sha256 pin yet; run with --pin once and commit corpora.json")
        entry["sha256"] = digest
        pinned_now = True
    dest = source_dir(name)
    if not dest.exists():
        tmp = CACHE / "src" / f".{name}.tmp"
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir(parents=True)
        with tarfile.open(tarball, "r:gz") as tf:
            tf.extractall(tmp, filter="data")
        (inner,) = list(tmp.iterdir())
        inner.rename(dest)
        tmp.rmdir()
    return digest, pinned_now


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pin", action="store_true")
    ap.add_argument("--only", help="comma-separated corpus names")
    a = ap.parse_args()
    cfg = corpora()
    only = set(a.only.split(",")) if a.only else None
    changed = False
    for group in ("python", "typescript", "switch"):
        for entry in cfg[group]:
            if only and entry["name"] not in only:
                continue
            digest, pinned = fetch(entry, pin=a.pin)
            changed |= pinned
            print(f"{entry['name']:16} {entry['tag']:10} sha256 {digest[:16]}...  {'PINNED NOW' if pinned else 'ok'}")
    if changed:
        CONFIG.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
