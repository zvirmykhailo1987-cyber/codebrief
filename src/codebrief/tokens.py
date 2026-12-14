# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""A documented, deterministic token-count approximation.

No tokenizer of the target model is available offline, so every number in this repo that says
"tokens" uses this counter. It imitates a byte-pair tokenizer on code:

* a run of letters is one token per 6 characters (rounded up): common identifiers and words are one token;
* a run of digits is one token per 3 digits;
* every other visible character (punctuation, operators, brackets) is one token;
* a run of whitespace is one token when it contains a newline or is longer than one space; a single
  space before a word is merged into it (free), as BPE vocabularies do.

All policies compared in the evals are measured with this same counter, so ratios between them are
fair even where the absolute count is off. Absolute counts were not checked against the real
tokenizer (see README, Limits).
"""

from __future__ import annotations

import re

_PIECE = re.compile(r"[^\W\d_]+|\d+|\s+|.", re.UNICODE | re.DOTALL)

METHOD = "bpe-approx-v1: letters/6, digits/3, 1 per symbol, 1 per newline-or-multi-space run"


def count(text: str) -> int:
    n = 0
    for m in _PIECE.finditer(text):
        s = m.group()
        c = s[0]
        if c.isspace():
            if "\n" in s or len(s) > 1:
                n += 1
        elif c.isdigit():
            n += -(-len(s) // 3)
        elif c.isalpha():
            n += -(-len(s) // 6)
        else:
            n += 1
    return n


def truncate(text: str, budget: int) -> str:
    """The longest prefix of ``text`` (cut at a line end when possible) that fits ``budget`` tokens."""
    if budget <= 0:
        return ""
    if count(text) <= budget:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if count(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    cut = text[:lo]
    nl = cut.rfind("\n")
    return cut[: nl + 1] if nl > 0 else cut
