# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Synthetic repository for the public demo: a small stock-keeping package with tests.

Generated from a seed, written by this project, no third-party code and no personal data, so it is
safe to expose. Each demo visitor gets their own copy in their own session folder.
"""

from __future__ import annotations

import random
from pathlib import Path

_FILES: dict[str, str] = {
    "ledger/__init__.py": '''"""Stock ledger: items, batches, a warehouse and its reports."""
from ledger.models import Batch, Item
from ledger.stock import Warehouse

__all__ = ["Batch", "Item", "Warehouse"]
''',
    "ledger/models.py": '''"""Value objects."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Item:
    sku: str
    name: str
    unit_cost: float

    def label(self) -> str:
        return f"{self.sku} {self.name}"


@dataclass
class Batch:
    item: Item
    qty: int
    tags: list[str] = field(default_factory=list)

    def value(self) -> float:
        return round(self.qty * self.item.unit_cost, 2)

    def split(self, qty: int) -> "Batch":
        if not 0 < qty < self.qty:
            raise ValueError("split must leave both batches non-empty")
        self.qty -= qty
        return Batch(self.item, qty, list(self.tags))
''',
    "ledger/pricing.py": '''"""Prices and margins."""
from ledger.models import Batch

MARKUP = {markup}


def sale_price(batch: Batch) -> float:
    return round(batch.value() * (1 + MARKUP), 2)


def margin(batch: Batch, price: float) -> float:
    cost = batch.value()
    return 0.0 if price == 0 else round((price - cost) / price, 4)


def discounted(price: float, pct: float) -> float:
    if not 0 <= pct < 1:
        raise ValueError("pct in [0, 1)")
    return round(price * (1 - pct), 2)
''',
    "ledger/stock.py": '''"""The warehouse: receive, pick, move."""
from collections import defaultdict

from ledger.models import Batch, Item
from ledger.pricing import sale_price


class Warehouse:
    def __init__(self, name: str) -> None:
        self.name = name
        self.bins: dict[str, list[Batch]] = defaultdict(list)

    def receive(self, bin_id: str, item: Item, qty: int) -> Batch:
        batch = Batch(item, qty)
        self.bins[bin_id].append(batch)
        return batch

    def on_hand(self, sku: str) -> int:
        return sum(b.qty for batches in self.bins.values() for b in batches if b.item.sku == sku)

    def pick(self, sku: str, qty: int) -> list[Batch]:
        if self.on_hand(sku) < qty:
            raise ValueError("not enough stock")
        picked = []
        for batches in self.bins.values():
            for b in batches:
                if b.item.sku != sku or qty == 0:
                    continue
                take = min(b.qty, qty)
                picked.append(b.split(take) if take < b.qty else b)
                if take == b.qty:
                    b.qty = 0
                qty -= take
        self._compact()
        return picked

    def move(self, src: str, dst: str) -> None:
        self.bins[dst].extend(self.bins.pop(src, []))

    def stock_value(self) -> float:
        return round(sum(sale_price(b) for batches in self.bins.values() for b in batches), 2)

    def _compact(self) -> None:
        for k in list(self.bins):
            self.bins[k] = [b for b in self.bins[k] if b.qty > 0]
''',
    "ledger/reports.py": '''"""Reports over a warehouse."""
from ledger.pricing import margin, sale_price
from ledger.stock import Warehouse


def valuation(wh: Warehouse) -> dict[str, float]:
    out: dict[str, float] = {}
    for bin_id, batches in sorted(wh.bins.items()):
        out[bin_id] = round(sum(b.value() for b in batches), 2)
    return out


def low_margin(wh: Warehouse, floor: float = {floor}) -> list[str]:
    flagged = []
    for batches in wh.bins.values():
        for b in batches:
            if margin(b, sale_price(b)) < floor:
                flagged.append(b.item.label())
    return sorted(set(flagged))


def summary(wh: Warehouse) -> str:
    total = sum(valuation(wh).values())
    return f"{wh.name}: {len(wh.bins)} bins, cost {total:.2f}, sale {wh.stock_value():.2f}"
''',
    "ledger/importer.py": '''"""Load stock from CSV rows (header: sku,name,unit_cost,bin,qty)."""
import csv
from io import StringIO

from ledger.models import Item
from ledger.stock import Warehouse


def parse_rows(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(StringIO(text)))


def load(wh: Warehouse, text: str) -> int:
    n = 0
    for row in parse_rows(text):
        item = Item(row["sku"], row["name"], float(row["unit_cost"]))
        wh.receive(row["bin"], item, int(row["qty"]))
        n += 1
    return n


def audit_trail(wh: Warehouse) -> list[str]:
    # never called from a test: shows up as a test gap
    return [f"{k}:{len(v)}" for k, v in wh.bins.items()]
''',
    "tests/conftest.py": """import pytest

from ledger import Item, Warehouse


@pytest.fixture
def wh():
    w = Warehouse("main")
    w.receive("A1", Item("S-1", "bolt", {cost}), {qty})
    w.receive("B2", Item("S-2", "nut", 0.1), 50)
    return w
""",
    "tests/test_stock.py": """import pytest

from ledger import Item


def test_on_hand(wh):
    assert wh.on_hand("S-1") == {qty}


def test_pick_splits(wh):
    picked = wh.pick("S-1", 3)
    assert sum(b.qty for b in picked) == 3
    assert wh.on_hand("S-1") == {qty} - 3


def test_pick_too_much(wh):
    with pytest.raises(ValueError):
        wh.pick("S-2", 10_000)


def test_move(wh):
    wh.move("A1", "C3")
    assert "A1" not in wh.bins and wh.on_hand("S-1") == {qty}


def test_item_label():
    assert Item("S-9", "washer", 1.0).label() == "S-9 washer"
""",
    "tests/test_reports.py": """from ledger.importer import load
from ledger.reports import low_margin, summary, valuation


def test_valuation(wh):
    assert set(valuation(wh)) == {"A1", "B2"}


def test_summary(wh):
    assert summary(wh).startswith("main: 2 bins")


def test_low_margin_empty_with_markup(wh):
    assert low_margin(wh, floor=0.0) == []


def test_load(wh):
    assert load(wh, "sku,name,unit_cost,bin,qty\\nS-3,pin,0.5,A1,4\\n") == 1
""",
    "README.md": "# ledger\n\nSynthetic demo repository generated by codebrief (no real data).\n",
}


def synth(dest: Path, seed: int = 0) -> Path:
    """Write the demo repository into ``dest`` (created) and return it."""
    rnd = random.Random(seed)  # noqa: S311  # nosec B311 - synthetic demo values, not security
    values = {
        "markup": f"{rnd.choice([0.15, 0.2, 0.25, 0.3])}",
        "floor": f"{rnd.choice([0.1, 0.12, 0.15])}",
        "cost": f"{rnd.choice([0.4, 0.5, 0.6])}",
        "qty": str(rnd.randint(8, 40)),
    }
    for rel, text in _FILES.items():
        p = dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        for k, v in values.items():
            text = text.replace("{" + k + "}", v)
        p.write_text(text, encoding="utf-8", newline="\n")
    return dest
