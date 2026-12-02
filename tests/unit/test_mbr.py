from datetime import date
from decimal import Decimal

import pytest

from insights import Insights
from reports.mbr import (
    CategoryRow,
    Metric,
    MonthlyBusinessReview,
    MonthlyReport,
    SourceRow,
    pct_change,
    previous_month,
)

MBR = MonthlyBusinessReview()
INSIGHTS = Insights(
    headline="Revenue hit 104.2% of target",
    insights=["one", "two", "three"],
    recommendation="Do the thing",
)


def report(
    *,
    categories: tuple[CategoryRow, ...] | None = None,
    sources: tuple[SourceRow, ...] | None = None,
    target: Decimal | None = Decimal("120000.00"),
    attainment: Decimal | None = Decimal("104.2"),
) -> MonthlyReport:
    return MonthlyReport(
        month=date(2026, 10, 1),
        revenue=Metric(Decimal("125000.00"), Decimal("100000.00"), Decimal("25.0")),
        orders=Metric(Decimal(1500), Decimal(1600), Decimal("-6.3")),
        avg_order_value=Metric(Decimal("83.33"), Decimal("62.50"), Decimal("33.3")),
        revenue_target=target,
        target_attainment_pct=attainment,
        top_categories=categories
        if categories is not None
        else (
            CategoryRow("Jeans", Decimal("30000.00"), Decimal("10.0")),
            CategoryRow("Outerwear", Decimal("20000.00"), None),
        ),
        traffic_sources=sources
        if sources is not None
        else (
            SourceRow("Search", 1200, Decimal("100000.00")),
            SourceRow("Email", 300, Decimal("25000.00")),
        ),
    )


# --- zero is a value, not "missing" ----------------------------------------------------


def test_zero_attainment_is_shown_not_na() -> None:
    r = report(attainment=Decimal("0.0"))
    assert MBR.facts_for_llm(r)["target_attainment"] == "0.0%"
    assert MBR.placeholder_values(r, INSIGHTS)["attainment"] == "0.0%"


def test_zero_target_is_shown_not_na() -> None:
    r = report(target=Decimal("0.00"), attainment=None)
    assert MBR.facts_for_llm(r)["revenue_target"] == "0.00"
    assert MBR.placeholder_values(r, INSIGHTS)["target"] == "0.00"


# --- pct_change / previous_month -------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "previous", "expected"),
    [
        (Decimal(110), Decimal(100), Decimal("10.0")),
        (Decimal(90), Decimal(100), Decimal("-10.0")),
        (Decimal(100), Decimal(100), Decimal("0.0")),
        (Decimal(2), Decimal(3), Decimal("-33.3")),
        (Decimal("1.00125"), Decimal(1), Decimal("0.1")),  # 0.125 -> 0.1
        (Decimal("1.0005"), Decimal(1), Decimal("0.1")),  # 0.05 half-up -> 0.1
    ],
)
def test_pct_change(current: Decimal, previous: Decimal, expected: Decimal) -> None:
    result = pct_change(current, previous)
    assert result == expected
    assert result is not None and result.as_tuple().exponent == -1


def test_pct_change_previous_zero_is_none() -> None:
    assert pct_change(Decimal(100), Decimal(0)) is None
    assert pct_change(Decimal(0), Decimal(0)) is None


@pytest.mark.parametrize(
    ("month", "expected"),
    [
        (date(2026, 10, 1), date(2026, 9, 1)),
        (date(2026, 1, 1), date(2025, 12, 1)),
        (date(2024, 3, 1), date(2024, 2, 1)),
    ],
)
def test_previous_month(month: date, expected: date) -> None:
    assert previous_month(month) == expected


# --- facts_for_llm ----------------------------------------------------------------------


def test_facts_for_llm_formats_everything() -> None:
    facts = MBR.facts_for_llm(report())
    assert facts == {
        "month": "October 2026",
        "revenue": "125,000.00",
        "revenue_change_vs_previous_month": "+25.0%",
        "revenue_target": "120,000.00",
        "target_attainment": "104.2%",
        "orders": "1,500",
        "orders_change": "-6.3%",
        "average_order_value": "83.33",
        "average_order_value_change": "+33.3%",
        "top_categories": [
            {"category": "Jeans", "revenue": "30,000.00", "change": "+10.0%"},
            {"category": "Outerwear", "revenue": "20,000.00", "change": "n/a"},
        ],
        "traffic_sources": [
            {
                "source": "Search",
                "revenue": "100,000.00",
                "share_of_revenue": "80.0%",
                "customers": "1,200",
            },
            {
                "source": "Email",
                "revenue": "25,000.00",
                "share_of_revenue": "20.0%",
                "customers": "300",
            },
        ],
    }


def test_facts_for_llm_without_target() -> None:
    facts = MBR.facts_for_llm(report(target=None, attainment=None))
    assert facts["revenue_target"] == "n/a"
    assert facts["target_attainment"] == "n/a"


# --- placeholder_values ---------------------------------------------------------------

EXPECTED_KEYS = (
    {
        "month",
        "revenue",
        "revenue_change",
        "orders",
        "orders_change",
        "aov",
        "aov_change",
        "target",
        "attainment",
        "headline",
        "recommendation",
        "insight_1",
        "insight_2",
        "insight_3",
    }
    | {f"cat_{i}_{f}" for i in range(1, 6) for f in ("name", "revenue", "change")}
    | {f"src_{i}_{f}" for i in range(1, 6) for f in ("name", "share", "revenue", "customers")}
)


def test_placeholder_values_has_every_key_as_string() -> None:
    values = MBR.placeholder_values(report(), INSIGHTS)
    assert set(values) == EXPECTED_KEYS
    assert all(isinstance(v, str) for v in values.values())


def test_placeholder_values_content() -> None:
    values = MBR.placeholder_values(report(), INSIGHTS)
    assert values["month"] == "October 2026"
    assert values["revenue"] == "125,000.00"
    assert values["revenue_change"] == "+25.0%"
    assert values["orders"] == "1,500"
    assert values["orders_change"] == "-6.3%"
    assert values["aov"] == "83.33"
    assert values["aov_change"] == "+33.3%"
    assert values["target"] == "120,000.00"
    assert values["attainment"] == "104.2%"
    assert values["headline"] == INSIGHTS.headline
    assert values["recommendation"] == INSIGHTS.recommendation
    assert [values[f"insight_{i}"] for i in (1, 2, 3)] == ["one", "two", "three"]
    assert (values["cat_1_name"], values["cat_1_revenue"], values["cat_1_change"]) == (
        "Jeans",
        "30,000.00",
        "+10.0%",
    )
    assert values["cat_2_change"] == "n/a"
    assert (
        values["src_1_name"],
        values["src_1_share"],
        values["src_1_revenue"],
        values["src_1_customers"],
    ) == ("Search", "80.0%", "100,000.00", "1,200")


def test_placeholder_values_pads_short_lists_with_empty_strings() -> None:
    values = MBR.placeholder_values(report(), INSIGHTS)  # 2 categories, 2 sources
    for i in range(3, 6):
        for f in ("name", "revenue", "change"):
            assert values[f"cat_{i}_{f}"] == ""
        for f in ("name", "share", "revenue", "customers"):
            assert values[f"src_{i}_{f}"] == ""


def test_placeholder_values_with_no_rows_and_no_target() -> None:
    values = MBR.placeholder_values(
        report(categories=(), sources=(), target=None, attainment=None), INSIGHTS
    )
    assert set(values) == EXPECTED_KEYS
    assert values["target"] == "n/a"
    assert values["attainment"] == "n/a"
    assert values["cat_1_name"] == ""
    assert values["src_1_name"] == ""


def test_placeholder_values_only_first_five_rows() -> None:
    cats = tuple(CategoryRow(f"c{i}", Decimal(100 - i), None) for i in range(7))
    srcs = tuple(SourceRow(f"s{i}", i, Decimal("125000.00") / 7) for i in range(7))
    values = MBR.placeholder_values(report(categories=cats, sources=srcs), INSIGHTS)
    assert set(values) == EXPECTED_KEYS
    assert values["cat_5_name"] == "c4"
    assert values["src_5_name"] == "s4"
