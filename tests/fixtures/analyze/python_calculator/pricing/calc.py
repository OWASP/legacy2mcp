"""Pure arithmetic: every function here can become a GET route."""

from __future__ import annotations


class Calculator:
    """A calculator with no state."""

    def add(self, a: int, b: int) -> int:
        """Add two whole numbers."""
        return a + b

    def divide(self, a: float, b: float) -> float:
        """Divide a by b."""
        return a / b

    @staticmethod
    def round_to(value: float, places: int = 2) -> float:
        """Round a value to a number of decimal places."""
        return round(value, places)


def total(prices: list[float]) -> float:
    """Sum a list of prices."""
    return sum(prices)


def describe(item, quantity: int = 1) -> str:
    """Describe an order line."""
    return f"{quantity} x {item}"


def merge(base: dict, extra: dict) -> dict:
    """Merge two price tables."""
    return {**base, **extra}


async def exchange_rate(currency: str) -> float:
    """A fixed exchange rate for a currency code."""
    if currency == "EUR":
        return 0.92
    return 1.0


def normalise_code(code: str) -> str:
    """Tidy a currency code. `.strip()` on a parameter can't be resolved, so this is a POST."""
    return code.strip().upper()
