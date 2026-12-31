"""Functions with side effects: these must become POST routes."""

from __future__ import annotations

import sqlite3

DB_PATH = "prices.db"


def save_price(sku: str, price: float) -> None:
    """Store the price of a SKU."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT INTO prices (sku, price) VALUES (?, ?)", (sku, price))
    conn.commit()


def apply_discount(sku: str, price: float, percent: float) -> float:
    """Discount a SKU's price and store the result."""
    discounted = price * (1 - percent / 100)
    save_price(sku, discounted)
    return discounted


class PriceBook:
    """Prices read from a file chosen at construction."""

    def __init__(self, path: str):
        self.path = path

    def lookup(self, sku: str) -> str:
        """Look up a SKU."""
        return f"{self.path}:{sku}"
