"""The only number formatting in the project. All rounding is ROUND_HALF_UP.

Python's format spec rounds Decimals half-to-even ("0.125" -> "0.12"), so values are
quantized explicitly before formatting.
"""

from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
TENTH = Decimal("0.1")


def _signed(d: Decimal) -> str:
    """One decimal with a sign; a value that rounds to zero is "+0.0", never "-0.0"."""
    q = d.quantize(TENTH, ROUND_HALF_UP)
    return f"{(q if q != 0 else abs(q)):+.1f}"


def money(d: Decimal) -> str:
    return f"{d.quantize(CENT, ROUND_HALF_UP):,.2f}"


def pct(d: Decimal | None) -> str:
    return "n/a" if d is None else f"{_signed(d)}%"


def percent(d: Decimal) -> str:
    """An unsigned level, e.g. target attainment "104.2%". For changes use `pct`."""
    return f"{d.quantize(TENTH, ROUND_HALF_UP)}%"


def share(part: Decimal, total: Decimal) -> str:
    return percent(part / total * 100)


def days(d: Decimal) -> str:
    """A duration, e.g. "2.1 days"."""
    return f"{d.quantize(TENTH, ROUND_HALF_UP)} days"


def days_change(d: Decimal | None) -> str:
    """A change in a duration, signed: "+0.3 days", "-1.0 days", "+0.0 days"."""
    return "n/a" if d is None else f"{_signed(d)} days"


def pp(d: Decimal | None) -> str:
    """A change in a rate, in percentage points: "+0.4 pp". Never "%", which reads as relative."""
    return "n/a" if d is None else f"{_signed(d)} pp"
