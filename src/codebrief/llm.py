# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Optional model step for the review pipeline. Off by default; everything works without it.

The model is asked only about changed symbols the rules are unsure of (every test path to them goes
through a heuristic edge). It answers in strict JSON; the answer is kept only if every ``path:line``
it cites exists in the repository and lies inside the file. Answers are replayed from a cassette
keyed by the prompt hash, so tests and evals never call an API; a spend cap stops live calls.

Status: the provider that calls the Anthropic API is written but has NOT been run against the live
service (no key was used while building this). Tests use ``FakeProvider`` and ``CassetteProvider``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from codebrief import tokens
from codebrief.model import Graph
from codebrief.walk import UnsafePath, safe_join

if TYPE_CHECKING:  # pragma: no cover
    from codebrief.review import SymbolImpact

PROMPT_VERSION = "unsure-v1"
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["covered", "not_covered", "unclear"]},
        "citations": {"type": "array", "items": {"type": "string"}},
        "note": {"type": "string"},
    },
    "required": ["verdict", "citations", "note"],
    "additionalProperties": False,
}
SYSTEM = (
    "You check whether tests really exercise a changed function. You get the function and the test code that "
    "a static call graph links to it through name-matched (uncertain) edges. Answer covered / not_covered / "
    "unclear, and cite every claim as path:line from the code shown. Do not cite anything you were not shown."
)
# USD per million tokens (input, output); used only to enforce the cap, list prices as of Nov 2026
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0)}
_CITE = re.compile(r"^([\w./-]{1,300}):(\d{1,7})$")


class ModelUnavailable(RuntimeError):
    """No cassette entry, the cap is reached, or the answer is malformed: the rules' result stands."""


class Provider(Protocol):
    model: str

    def complete(self, system: str, user: str, schema: dict[str, Any]) -> tuple[dict[str, Any], int, int]: ...


@dataclass
class FakeProvider:
    """Deterministic stand-in: ``answer(user_prompt)`` returns the JSON object."""

    answer: Callable[[str], dict[str, Any]]
    model: str = "fake"
    calls: int = 0

    def complete(self, system: str, user: str, schema: dict[str, Any]) -> tuple[dict[str, Any], int, int]:
        self.calls += 1
        return self.answer(user), tokens.count(system + user), 50


@dataclass
class CassetteProvider:
    """Replays recorded answers; with ``inner`` set, records new ones (only when a live provider is given)."""

    folder: Path
    inner: Provider | None = None
    model: str = "claude-haiku-5-5"

    def _path(self, system: str, user: str) -> Path:
        digest = hashlib.sha256(f"{PROMPT_VERSION}|{self.model}|{system}|{user}".encode()).hexdigest()[:32]
        return self.folder / f"{digest}.json"

    def complete(self, system: str, user: str, schema: dict[str, Any]) -> tuple[dict[str, Any], int, int]:
        p = self._path(system, user)
        if p.is_file():
            rec = json.loads(p.read_text(encoding="utf-8"))
            return rec["answer"], int(rec["in"]), int(rec["out"])
        if self.inner is None:
            raise ModelUnavailable("no cassette entry for this prompt")
        answer, tin, tout = self.inner.complete(system, user, schema)
        self.folder.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"model": self.model, "answer": answer, "in": tin, "out": tout}, indent=1), encoding="utf-8", newline="\n")
        return answer, tin, tout


@dataclass
class AnthropicProvider:  # pragma: no cover - never run against the live API in this repository
    model: str = "claude-haiku-5-5"
    max_tokens: int = 400

    def complete(self, system: str, user: str, schema: dict[str, Any]) -> tuple[dict[str, Any], int, int]:
        try:
            import anthropic
        except ImportError as exc:
            raise ModelUnavailable("install the 'model' extra") from exc
        client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from the environment
        msg = client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"format": {"type": "json_schema", "schema": schema}},
        )
        text = "".join(getattr(b, "text", "") for b in msg.content)
        return json.loads(text), msg.usage.input_tokens, msg.usage.output_tokens


@dataclass
class SpendCap:
    max_usd: float
    spent: float = 0.0
    log: list[float] = field(default_factory=list)

    def charge(self, model: str, tin: int, tout: int) -> None:
        pin, pout = PRICES.get(model, (0.0, 0.0))
        cost = (tin * pin + tout * pout) / 1_000_000
        self.spent += cost
        self.log.append(cost)

    def check(self, model: str, est_in: int) -> None:
        pin, pout = PRICES.get(model, (0.0, 0.0))
        if self.spent + (est_in * pin + 400 * pout) / 1_000_000 > self.max_usd:
            raise ModelUnavailable(f"spend cap of ${self.max_usd:.2f} reached")


def provider_from_env() -> Provider:
    """Cassette replay by default; live calls only with CODEBRIEF_MODEL=live (and a key in the environment)."""
    folder = Path(os.environ.get("CODEBRIEF_CASSETTE", Path.home() / ".codebrief" / "cassette"))
    inner: Provider | None = AnthropicProvider() if os.environ.get("CODEBRIEF_MODEL") == "live" else None
    return CassetteProvider(folder, inner)


def verify_citations(root: Path, cites: list[str]) -> bool:
    """Every citation is ``path:line`` inside the repository, and the file has that line."""
    if not cites:
        return False
    for c in cites:
        m = _CITE.match(c.strip())
        if not m:
            return False
        try:
            p = safe_join(root, m.group(1))
        except UnsafePath:
            return False
        if not p.is_file():
            return False
        n = int(m.group(2))
        with p.open("rb") as fh:
            count = sum(1 for _ in fh)
        if not 1 <= n <= count:
            return False
    return True


def _excerpt(root: Path, graph: Graph, nid: str, limit: int = 60) -> str:
    n = graph.nodes[nid]
    try:
        lines = safe_join(root, n.path).read_text(encoding="utf-8", errors="replace").splitlines()
    except (UnsafePath, OSError):
        return ""
    lo, hi = max(n.line, 1), min(n.end, n.line + limit - 1, len(lines))
    return "\n".join(f"{n.path}:{i} {lines[i - 1]}" for i in range(lo, hi + 1))


def ask_unsure(
    provider: Provider, root: Path, graph: Graph, impacts: list[SymbolImpact], *, max_usd: float | None = None
) -> dict[str, Any]:
    cap = SpendCap(float(os.environ.get("CODEBRIEF_MODEL_MAX_USD", "0.20")) if max_usd is None else max_usd)
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for si in impacts:
        tests = [t for t, _ in si.tests[:3]]
        user = (
            "Changed function:\n"
            + _excerpt(root, graph, si.id)
            + "\n\nTests linked to it:\n"
            + "\n\n".join(_excerpt(root, graph, t, 30) for t in tests)
        )
        try:
            cap.check(provider.model, tokens.count(SYSTEM + user))
            answer, tin, tout = provider.complete(SYSTEM, user, SCHEMA)
            cap.charge(provider.model, tin, tout)
        except ModelUnavailable as exc:
            dropped.append({"id": si.id, "reason": str(exc)})
            continue
        ok = (
            isinstance(answer, dict)
            and answer.get("verdict") in ("covered", "not_covered", "unclear")
            and isinstance(answer.get("citations"), list)
            and all(isinstance(c, str) for c in answer["citations"])
            and verify_citations(root, answer["citations"])
        )
        if ok:
            kept.append({"id": si.id, **answer})
        else:
            dropped.append({"id": si.id, "reason": "citation not found in the repository" if isinstance(answer, dict) else "malformed"})
    return {"used": True, "model": provider.model, "kept": len(kept), "dropped": len(dropped), "answers": kept,
            "dropped_detail": dropped, "spent_usd": round(cap.spent, 6)}  # fmt: skip
