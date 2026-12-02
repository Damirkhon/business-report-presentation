from decimal import Decimal

import pytest

from formatting import money, pct, percent, share


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal(0), "0.00"),
        (Decimal("12.5"), "12.50"),
        (Decimal("1234567.89"), "1,234,567.89"),
        (Decimal("-1234.5"), "-1,234.50"),
    ],
)
def test_money(value: Decimal, expected: str) -> None:
    assert money(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("12.3"), "+12.3%"),
        (Decimal("-4.0"), "-4.0%"),
        (Decimal(0), "+0.0%"),
        (None, "n/a"),
    ],
)
def test_pct(value: Decimal | None, expected: str) -> None:
    assert pct(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("0.125"), "0.13"),  # half-even would give 0.12
        (Decimal("2.345"), "2.35"),
        (Decimal("-0.125"), "-0.13"),  # half-up rounds away from zero
    ],
)
def test_money_rounds_half_up(value: Decimal, expected: str) -> None:
    assert money(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("0.25"), "+0.3%"),  # half-even would give +0.2%
        (Decimal("12.45"), "+12.5%"),
        (Decimal("-0.25"), "-0.3%"),
    ],
)
def test_pct_rounds_half_up(value: Decimal, expected: str) -> None:
    assert pct(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("104.2"), "104.2%"),  # unsigned, unlike pct
        (Decimal("0.0"), "0.0%"),
        (Decimal("99.95"), "100.0%"),  # half-up
        (Decimal(50), "50.0%"),
    ],
)
def test_percent(value: Decimal, expected: str) -> None:
    assert percent(value) == expected


@pytest.mark.parametrize(
    ("part", "total", "expected"),
    [
        (Decimal(25), Decimal(100), "25.0%"),
        (Decimal(1), Decimal(3), "33.3%"),
        (Decimal(2), Decimal(3), "66.7%"),
        (Decimal(100), Decimal(100), "100.0%"),
        (Decimal(1), Decimal(16), "6.3%"),  # ROUND_HALF_UP, not banker's (6.2)
        (Decimal("0.0045"), Decimal(1), "0.5%"),  # 0.45 rounds up to 0.5
    ],
)
def test_share_rounds_half_up(part: Decimal, total: Decimal, expected: str) -> None:
    assert share(part, total) == expected
