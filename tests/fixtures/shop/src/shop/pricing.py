"""Prices."""
from decimal import Decimal

__all__ = ["total", "VAT"]
VAT = Decimal("0.22")


def total(lines):
    """Sum of lines with VAT."""
    return sum(line_total(q, p) for q, p in lines) * (1 + VAT)


def line_total(qty, price):
    return qty * price


def _unused():
    return line_total(1, 2)
