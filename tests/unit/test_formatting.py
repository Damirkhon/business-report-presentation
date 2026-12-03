from decimal import Decimal

import pytest

from formatting import days, days_change, money, pct, percent, pp, share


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


# --- AC-2.1: days, days_change, pp ------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("2.1"), "2.1 days"),
        (Decimal("2.05"), "2.1 days"),  # half-up; half-even would give 2.0
        (Decimal("2.15"), "2.2 days"),
        (Decimal("2.04"), "2.0 days"),
        (Decimal(2), "2.0 days"),  # integers get one decimal
        (Decimal(0), "0.0 days"),
        (Decimal("0.04"), "0.0 days"),
        (Decimal("13.95"), "14.0 days"),
    ],
)
def test_days(value: Decimal, expected: str) -> None:
    assert days(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("0.3"), "+0.3 days"),
        (Decimal("-1.0"), "-1.0 days"),
        (Decimal("2.05"), "+2.1 days"),  # half-up
        (Decimal("-2.05"), "-2.1 days"),  # half-up rounds away from zero
        (Decimal("0.25"), "+0.3 days"),
        (Decimal(2), "+2.0 days"),
        (Decimal(-2), "-2.0 days"),
        (Decimal(0), "+0.0 days"),
        (Decimal("-0"), "+0.0 days"),  # negative zero
        (Decimal("-0.04"), "+0.0 days"),  # rounds to zero: never "-0.0"
        (Decimal("0.04"), "+0.0 days"),
        (Decimal("-0.05"), "-0.1 days"),  # half-up away from zero is not zero
        (None, "n/a"),
    ],
)
def test_days_change(value: Decimal | None, expected: str) -> None:
    assert days_change(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("0.4"), "+0.4 pp"),
        (Decimal("-1.2"), "-1.2 pp"),
        (Decimal("2.05"), "+2.1 pp"),  # half-up
        (Decimal("-2.05"), "-2.1 pp"),
        (Decimal(3), "+3.0 pp"),
        (Decimal(0), "+0.0 pp"),
        (Decimal("-0.0"), "+0.0 pp"),  # negative zero
        (Decimal("-0.049"), "+0.0 pp"),  # rounds to zero: never "-0.0"
        (None, "n/a"),
    ],
)
def test_pp(value: Decimal | None, expected: str) -> None:
    assert pp(value) == expected
    assert "%" not in pp(value)  # a rate change is points, never relative "%"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("-0"), "+0.0%"),
        (Decimal("-0.04"), "+0.0%"),  # was "-0.0%" before the shared sign helper
        (Decimal("-0.05"), "-0.1%"),
        (Decimal("2.05"), "+2.1%"),
        (Decimal("-2.05"), "-2.1%"),
        (Decimal(2), "+2.0%"),
    ],
)
def test_pct_sign_and_negative_zero(value: Decimal, expected: str) -> None:
    assert pct(value) == expected
