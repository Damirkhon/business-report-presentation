"""The only number formatting in the project. All rounding is ROUND_HALF_UP.

Python's format spec rounds Decimals half-to-even ("0.125" -> "0.12"), so values are
quantized explicitly before formatting.
"""

from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
TENTH = Decimal("0.1")


def money(d: Decimal) -> str:
    return f"{d.quantize(CENT, ROUND_HALF_UP):,.2f}"


def pct(d: Decimal | None) -> str:
    return "n/a" if d is None else f"{d.quantize(TENTH, ROUND_HALF_UP):+.1f}%"


def percent(d: Decimal) -> str:
    """An unsigned level, e.g. target attainment "104.2%". For changes use `pct`."""
    return f"{d.quantize(TENTH, ROUND_HALF_UP)}%"


def share(part: Decimal, total: Decimal) -> str:
    return percent(part / total * 100)
