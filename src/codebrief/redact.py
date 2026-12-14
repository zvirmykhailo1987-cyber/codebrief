# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Remove secrets from any text before it leaves codebrief (context packs, MCP answers, the console).

Patterns: provider key shapes (cloud, VCS, chat, payment, model APIs), private-key blocks, JWTs, URLs with a
password, and string literals assigned to a name that says it holds a secret. A redacted value keeps its kind
(``«redacted:aws-key»``) so a reader knows something was there.
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)),
    ("aws-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("slack-token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b")),
    ("stripe-key", re.compile(r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("model-api-key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("google-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("url-password", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")),
    ("bearer-token", re.compile(r"(?<=\bBearer )[A-Za-z0-9._~+/-]{16,}=*", re.I)),
]
_ASSIGNED = re.compile(
    r"""(?ix)
    (?P<name>\b[\w.-]*(?:password|passwd|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key|credential)s?[\w-]*)
    (?P<sep>\s*:\s*(?:[\w.| ]|\[(?:[^\[\]\n=]|\[[^\[\]\n=]*\])*\])+?\s*=\s*[rbu]{0,2}|\s*[:=]\s*[rbu]{0,2}|["']\s*:\s*[rbu]{0,2})
    (?P<q>["'])(?P<val>[^"'\n]{6,})(?P=q)
    """
)
_PLACEHOLDER = re.compile(r"^(?:x+|\*+|<[^>]*>|\$\{?\w+\}?|changeme|example|dummy|test|fake|none|null|your[_-].*)$", re.I)


def redact(text: str) -> tuple[str, int]:
    """Return (text with secrets replaced, number of replacements)."""
    n = 0
    for kind, pat in _PATTERNS:
        text, k = pat.subn(f"«redacted:{kind}»", text)
        n += k

    def _assigned(m: re.Match[str]) -> str:
        nonlocal n
        val = m.group("val")
        if _PLACEHOLDER.match(val) or val.startswith("«redacted"):
            return m.group(0)
        n += 1
        return f"{m.group('name')}{m.group('sep')}{m.group('q')}«redacted:assigned-secret»{m.group('q')}"

    text = _ASSIGNED.sub(_assigned, text)
    return text, n
