# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Install the comparison tool used by E3 and E5 (Graphify, PyPI package ``graphifyy``) into its own venv.

    python scripts/setup_graphify.py

It lives in evals/.cache/graphify-venv (git-ignored) and is never imported by codebrief: the evals call
it as a subprocess with every home directory redirected into evals/.cache/graphify-home, because its CLI
refreshes files under the user's home. Pinned to the version the committed results were measured with, and
its dependencies to ``evals/graphify.lock`` (a ``pip freeze`` of the venv those results came from).
"""

from __future__ import annotations

import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / "evals" / ".cache" / "graphify-venv"
PIN = "graphifyy[mcp]==0.9.126"  # E5 starts its MCP server, which needs the mcp extra
LOCK = ROOT / "evals" / "graphify.lock"


def main() -> int:
    if not VENV.exists():
        venv.EnvBuilder(with_pip=True, clear=False).create(VENV)
    py = VENV / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    subprocess.run([str(py), "-m", "pip", "install", "-q", "-c", str(LOCK), PIN], check=True)
    out = subprocess.run([str(py), "-m", "pip", "show", "graphifyy"], capture_output=True, text=True, check=True).stdout
    print(next(line for line in out.splitlines() if line.startswith("Version")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
