from decimal import ROUND_HALF_UP, Decimal


def money(d: Decimal) -> str:
    return f"{d:,.2f}"


def pct(d: Decimal | None) -> str:
    return "n/a" if d is None else f"{d:+.1f}%"


def share(part: Decimal, total: Decimal) -> str:
    return f"{(part / total * 100).quantize(Decimal('0.1'), ROUND_HALF_UP)}%"
