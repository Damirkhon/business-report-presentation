"""Operations review (`reports/ops.py`): pure calculation, text, query wiring, registry."""

import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from insights import Insights
from reports import REPORTS, get_report
from reports.ops import (
    CENTERS_SQL,
    TOTALS_SQL,
    OperationsReview,
    OpsReport,
    build_report,
    compute,
    previous_month,
    to_days,
)

OPS = OperationsReview()
MONTH = date(2026, 10, 1)
PREV = date(2026, 9, 1)
AS_OF = datetime(2026, 12, 3, 9, 30, tzinfo=UTC)
INSIGHTS = Insights(
    headline="Shipping got faster",
    insights=["one", "two", "three"],
    recommendation="Do the thing",
)


def total(
    month: date,
    *,
    item_count: int,
    cancelled: int,
    returned: int,
    shipped: int,
    ship: float | None,
    deliver: float | None,
) -> SimpleNamespace:
    return SimpleNamespace(
        month=month,
        item_count=item_count,
        cancelled=cancelled,
        returned=returned,
        shipped=shipped,
        ship_median_minutes=ship,
        deliver_median_minutes=deliver,
    )


def center(
    name: str,
    *,
    item_count: int,
    cancelled: int,
    returned: int,
    shipped: int,
    ship: float | None,
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        item_count=item_count,
        cancelled=cancelled,
        returned=returned,
        shipped=shipped,
        ship_median_minutes=ship,
    )


# Current: 1000 items, 100 cancelled, 90 returned, 800 shipped; 0.9 / 3.0 days.
# Previous: 800 items, 50 cancelled, 60 returned, 640 shipped; 1.0 / 2.5 days.
CUR = total(MONTH, item_count=1000, cancelled=100, returned=90, shipped=800, ship=1296.0, deliver=4320.0)  # fmt: skip
OLD = total(PREV, item_count=800, cancelled=50, returned=60, shipped=640, ship=1440.0, deliver=3600.0)  # fmt: skip
CENTERS = [
    center("Memphis TN", item_count=600, cancelled=50, returned=55, shipped=500, ship=1152.0),
    center("Chicago IL", item_count=400, cancelled=50, returned=35, shipped=300, ship=None),
]


def ops_report(totals: list[Any] | None = None, centers: list[Any] | None = None) -> OpsReport:
    return compute(
        totals if totals is not None else [CUR, OLD],
        centers if centers is not None else CENTERS,
        MONTH,
        PREV,
        AS_OF,
    )


def all_strings(value: Any) -> bool:
    if isinstance(value, dict):
        return all(isinstance(k, str) and all_strings(v) for k, v in value.items())
    if isinstance(value, list):
        return all(all_strings(v) for v in value)
    return isinstance(value, str)


# --- compute: every metric and change ---------------------------------------------------


def test_compute_metrics_and_changes() -> None:
    r = ops_report()
    assert r.month == MONTH
    assert r.as_of == AS_OF

    assert r.items_shipped.current == Decimal(800)
    assert r.items_shipped.previous == Decimal(640)
    assert r.items_shipped.change == Decimal("25.0")  # (800 - 640) / 640

    assert r.days_to_ship.current == Decimal("0.9")  # 1296 / 1440
    assert r.days_to_ship.previous == Decimal(1)
    assert r.days_to_ship.change == Decimal("-0.1")

    assert r.days_to_deliver.current == Decimal(3)  # 4320 / 1440
    assert r.days_to_deliver.previous == Decimal("2.5")  # 3600 / 1440
    assert r.days_to_deliver.change == Decimal("0.5")

    assert r.return_rate.current == Decimal(10)  # 90 / (1000 - 100)
    assert r.return_rate.previous == Decimal(8)  # 60 / (800 - 50)
    assert r.return_rate.change == Decimal(2)

    assert r.cancel_rate.current == Decimal(10)  # 100 / 1000
    assert r.cancel_rate.previous == Decimal("6.25")  # 50 / 800
    assert r.cancel_rate.change == Decimal("3.75")


def test_compute_centers() -> None:
    r = ops_report()
    assert [c.name for c in r.centers] == ["Memphis TN", "Chicago IL"]
    memphis, chicago = r.centers
    assert memphis.shipped == 500
    assert memphis.days_to_ship == Decimal("0.8")  # 1152 / 1440
    assert memphis.return_rate == Decimal(10)  # 55 / (600 - 50)
    assert chicago.shipped == 300
    assert chicago.days_to_ship is None
    assert chicago.return_rate == Decimal(10)  # 35 / (400 - 50)


def test_totals_row_order_does_not_matter() -> None:
    assert ops_report(totals=[OLD, CUR]) == ops_report(totals=[CUR, OLD])


def test_float_minutes_go_through_str() -> None:
    assert to_days(1296.0) == Decimal("0.9")
    # Decimal(1440.3) would carry the binary float error; str() keeps it exact.
    assert to_days(1440.3) == Decimal("1440.3") / Decimal(1440)
    assert to_days(None) is None


# --- compute: errors --------------------------------------------------------------------


def test_previous_month_missing_raises() -> None:
    with pytest.raises(ValueError, match="No order items"):
        ops_report(totals=[CUR])


def test_current_month_missing_raises() -> None:
    with pytest.raises(ValueError, match="No order items"):
        ops_report(totals=[OLD])


def test_reconciliation_mismatch_raises() -> None:
    short = [CENTERS[0]]  # 500 != 800
    with pytest.raises(ValueError, match="Reconciliation failed"):
        ops_report(centers=short)


# --- compute: zero denominators and missing medians -------------------------------------


def test_no_items_gives_none_rates_and_na_text() -> None:
    empty = total(MONTH, item_count=0, cancelled=0, returned=0, shipped=0, ship=None, deliver=None)
    r = ops_report(totals=[empty, OLD], centers=[])
    assert r.return_rate.current is None
    assert r.return_rate.change is None
    assert r.cancel_rate.current is None
    assert r.cancel_rate.change is None
    assert r.days_to_ship.current is None
    assert r.days_to_ship.change is None
    assert r.days_to_deliver.current is None
    assert r.items_shipped.change == Decimal("-100.0")

    facts = OPS.facts_for_llm(r)
    for key in (
        "median_days_to_ship",
        "days_to_ship_change",
        "median_days_to_deliver",
        "days_to_deliver_change",
        "return_rate",
        "return_rate_change",
        "cancellation_rate",
        "cancellation_rate_change",
    ):
        assert facts[key] == "n/a", key

    values = OPS.placeholder_values(r, INSIGHTS)
    for key in (
        "days_to_ship",
        "days_to_ship_change",
        "days_to_deliver",
        "days_to_deliver_change",
        "return_rate",
        "return_rate_change",
        "cancel_rate",
        "cancel_rate_change",
    ):
        assert values[key] == "n/a", key


def test_all_cancelled_return_rate_is_na() -> None:
    cur = total(MONTH, item_count=5, cancelled=5, returned=0, shipped=0, ship=None, deliver=None)
    dc = center("Memphis TN", item_count=5, cancelled=5, returned=0, shipped=0, ship=None)
    r = ops_report(totals=[cur, OLD], centers=[dc])
    assert r.return_rate.current is None
    assert r.cancel_rate.current == Decimal(100)
    assert r.centers[0].return_rate is None

    values = OPS.placeholder_values(r, INSIGHTS)
    assert values["return_rate"] == "n/a"
    assert values["return_rate_change"] == "n/a"
    assert values["cancel_rate"] == "100.0%"
    assert values["dc_1_return_rate"] == "n/a"
    assert values["dc_1_days_to_ship"] == "n/a"
    assert OPS.facts_for_llm(r)["distribution_centers"][0]["return_rate"] == "n/a"


def test_previous_shipped_zero_gives_na_change() -> None:
    old = total(PREV, item_count=10, cancelled=0, returned=0, shipped=0, ship=None, deliver=None)
    r = ops_report(totals=[CUR, old])
    assert r.items_shipped.change is None
    assert r.days_to_ship.change is None  # previous median is None
    assert OPS.facts_for_llm(r)["items_shipped_change"] == "n/a"
    assert OPS.placeholder_values(r, INSIGHTS)["items_shipped_change"] == "n/a"


# --- center rows: more or fewer than the template's 10 ----------------------------------


def many_centers(n: int, each: int = 80) -> tuple[list[Any], list[Any]]:
    centers = [
        center(f"DC {i}", item_count=each, cancelled=0, returned=0, shipped=each, ship=1440.0)
        for i in range(1, n + 1)
    ]
    cur = total(
        MONTH,
        item_count=each * n,
        cancelled=0,
        returned=0,
        shipped=each * n,
        ship=1440.0,
        deliver=1440.0,
    )
    return [cur, OLD], centers


def test_more_than_ten_centers_logs_and_shows_first_ten(
    caplog: pytest.LogCaptureFixture,
) -> None:
    totals, centers = many_centers(12)
    with caplog.at_level(logging.WARNING, logger="reports.ops"):
        r = ops_report(totals=totals, centers=centers)
    assert any(
        rec.levelno == logging.WARNING and "12 distribution centers" in rec.getMessage()
        for rec in caplog.records
    )
    assert len(r.centers) == 12  # all kept in the report (reconciliation uses all)

    facts = OPS.facts_for_llm(r)
    assert [c["center"] for c in facts["distribution_centers"]] == [f"DC {i}" for i in range(1, 11)]

    values = OPS.placeholder_values(r, INSIGHTS)
    assert set(values) == EXPECTED_KEYS
    assert values["dc_10_name"] == "DC 10"
    assert "DC 11" not in values.values()


def test_ten_centers_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    totals, centers = many_centers(10)
    with caplog.at_level(logging.WARNING, logger="reports.ops"):
        ops_report(totals=totals, centers=centers)
    assert not caplog.records


def test_fewer_than_ten_centers_pads_with_empty_strings() -> None:
    values = OPS.placeholder_values(ops_report(), INSIGHTS)  # 2 centers
    for i in range(3, 11):
        for f in ("name", "shipped", "days_to_ship", "return_rate"):
            assert values[f"dc_{i}_{f}"] == "", f"dc_{i}_{f}"


# --- placeholder_values -----------------------------------------------------------------

EXPECTED_KEYS = {
    "month",
    "headline",
    "items_shipped",
    "items_shipped_change",
    "days_to_ship",
    "days_to_ship_change",
    "days_to_deliver",
    "days_to_deliver_change",
    "return_rate",
    "return_rate_change",
    "cancel_rate",
    "cancel_rate_change",
    "insight_1",
    "insight_2",
    "insight_3",
    "recommendation",
} | {
    f"dc_{i}_{f}" for i in range(1, 11) for f in ("name", "shipped", "days_to_ship", "return_rate")
}


def test_placeholder_values_has_exactly_the_template_keys_as_strings() -> None:
    values = OPS.placeholder_values(ops_report(), INSIGHTS)
    assert set(values) == EXPECTED_KEYS
    assert all(isinstance(v, str) for v in values.values())


def test_placeholder_values_with_no_centers_has_every_key() -> None:
    empty = total(MONTH, item_count=0, cancelled=0, returned=0, shipped=0, ship=None, deliver=None)
    values = OPS.placeholder_values(ops_report(totals=[empty, OLD], centers=[]), INSIGHTS)
    assert set(values) == EXPECTED_KEYS
    assert all(isinstance(v, str) for v in values.values())
    assert values["dc_1_name"] == ""


def test_placeholder_values_content() -> None:
    values = OPS.placeholder_values(ops_report(), INSIGHTS)
    assert values["month"] == "October 2026"
    assert values["headline"] == INSIGHTS.headline
    assert values["recommendation"] == INSIGHTS.recommendation
    assert [values[f"insight_{i}"] for i in (1, 2, 3)] == ["one", "two", "three"]
    assert values["items_shipped"] == "800"
    assert values["items_shipped_change"] == "+25.0%"
    assert values["days_to_ship"] == "0.9 days"
    assert values["days_to_ship_change"] == "-0.1 days"
    assert values["days_to_deliver"] == "3.0 days"
    assert values["days_to_deliver_change"] == "+0.5 days"
    assert values["return_rate"] == "10.0%"
    assert values["return_rate_change"] == "+2.0 pp"
    assert values["cancel_rate"] == "10.0%"
    assert values["cancel_rate_change"] == "+3.8 pp"  # 3.75 half-up
    assert (
        values["dc_1_name"],
        values["dc_1_shipped"],
        values["dc_1_days_to_ship"],
        values["dc_1_return_rate"],
    ) == ("Memphis TN", "500", "0.8 days", "10.0%")
    assert (
        values["dc_2_name"],
        values["dc_2_shipped"],
        values["dc_2_days_to_ship"],
        values["dc_2_return_rate"],
    ) == ("Chicago IL", "300", "n/a", "10.0%")


def test_large_counts_use_thousands_separators() -> None:
    cur = total(MONTH, item_count=1500, cancelled=0, returned=0, shipped=1234, ship=1.0, deliver=1.0)  # fmt: skip
    dc = center("Memphis TN", item_count=1500, cancelled=0, returned=0, shipped=1234, ship=1.0)
    r = ops_report(totals=[cur, OLD], centers=[dc])
    values = OPS.placeholder_values(r, INSIGHTS)
    assert values["items_shipped"] == "1,234"
    assert values["dc_1_shipped"] == "1,234"
    facts = OPS.facts_for_llm(r)
    assert facts["items_shipped"] == "1,234"
    assert facts["distribution_centers"][0]["items_shipped"] == "1,234"


# --- facts_for_llm ----------------------------------------------------------------------


def test_facts_for_llm_formats_everything() -> None:
    facts = OPS.facts_for_llm(ops_report())
    assert facts == {
        "month": "October 2026",
        "data_as_of": "3 December 2026",
        "items_shipped": "800",
        "items_shipped_change": "+25.0%",
        "median_days_to_ship": "0.9 days",
        "days_to_ship_change": "-0.1 days",
        "median_days_to_deliver": "3.0 days",
        "days_to_deliver_change": "+0.5 days",
        "return_rate": "10.0%",
        "return_rate_change": "+2.0 pp",
        "cancellation_rate": "10.0%",
        "cancellation_rate_change": "+3.8 pp",
        "distribution_centers": [
            {
                "center": "Memphis TN",
                "items_shipped": "500",
                "median_days_to_ship": "0.8 days",
                "return_rate": "10.0%",
            },
            {
                "center": "Chicago IL",
                "items_shipped": "300",
                "median_days_to_ship": "n/a",
                "return_rate": "10.0%",
            },
        ],
    }


def test_facts_for_llm_only_strings_and_units() -> None:
    facts = OPS.facts_for_llm(ops_report())
    assert all_strings(facts)
    for key in ("return_rate_change", "cancellation_rate_change"):
        assert facts[key].endswith(" pp")
        assert "%" not in facts[key]
    for key in ("days_to_ship_change", "days_to_deliver_change"):
        assert facts[key].endswith(" days")


def test_facts_for_llm_data_as_of_has_no_leading_zero() -> None:
    r = compute([CUR, OLD], CENTERS, MONTH, PREV, datetime(2027, 1, 5, tzinfo=UTC))
    assert OPS.facts_for_llm(r)["data_as_of"] == "5 January 2027"


# --- build_report / previous_month ------------------------------------------------------


def test_build_report_passes_params_to_both_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, list[Any]]] = []

    def fake_run_query(sql: str, params: list[Any]) -> list[Any]:
        calls.append((sql, params))
        if sql == TOTALS_SQL:
            return [CUR, OLD]
        if sql == CENTERS_SQL:
            return CENTERS
        raise AssertionError("unexpected query")

    monkeypatch.setattr("reports.ops.run_query", fake_run_query)
    r = build_report(MONTH, AS_OF)

    assert r == ops_report()
    assert [sql for sql, _ in calls] == [TOTALS_SQL, CENTERS_SQL]
    for _, params in calls:
        by_name = {p.name: p for p in params}
        assert set(by_name) == {"month", "as_of"}
        assert by_name["month"].type_ == "DATE"
        assert by_name["month"].value == MONTH
        assert by_name["as_of"].type_ == "TIMESTAMP"
        assert by_name["as_of"].value == AS_OF


def test_build_report_rejects_month_not_on_the_first(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(sql: str, params: list[Any]) -> list[Any]:
        raise AssertionError("must not query")

    monkeypatch.setattr("reports.ops.run_query", fail)
    with pytest.raises(ValueError, match="must be the 1st"):
        build_report(date(2026, 10, 15), AS_OF)


def test_build_uses_now_as_as_of(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[datetime] = []

    def fake_build_report(month: date, as_of: datetime) -> str:
        seen.append(as_of)
        return "report"

    monkeypatch.setattr("reports.ops.build_report", fake_build_report)
    before = datetime.now(UTC)
    assert OPS.build(MONTH) == "report"
    after = datetime.now(UTC)
    assert len(seen) == 1
    assert seen[0].tzinfo is not None
    assert before <= seen[0] <= after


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


# --- SQL sanity (string checks only) ----------------------------------------------------


@pytest.mark.parametrize("sql", [TOTALS_SQL, CENTERS_SQL], ids=["totals", "centers"])
def test_sql_counts_only_events_up_to_as_of(sql: str) -> None:
    assert "oi.shipped_at <= @as_of" in sql
    assert "oi.delivered_at <= @as_of" in sql
    assert "oi.returned_at <= @as_of" in sql
    assert "@month" in sql


@pytest.mark.parametrize("sql", [TOTALS_SQL, CENTERS_SQL], ids=["totals", "centers"])
def test_sql_uses_exact_median(sql: str) -> None:
    assert "PERCENTILE_CONT(" in sql
    assert "APPROX_QUANTILES" not in sql


@pytest.mark.parametrize("sql", [TOTALS_SQL, CENTERS_SQL], ids=["totals", "centers"])
def test_sql_has_no_interpolated_values(sql: str) -> None:
    # Only the dataset name is formatted in; every value is an @param.
    assert "{" not in sql and "}" not in sql
    assert "%s" not in sql
    assert "2026" not in sql
    assert "bigquery-public-data.thelook_ecommerce" in sql


# --- registry (AC-3.3) ------------------------------------------------------------------


def test_registry_has_mbr_and_ops() -> None:
    assert set(REPORTS) == {"mbr", "ops"}
    assert isinstance(get_report("ops"), OperationsReview)


def test_operations_review_metadata() -> None:
    ops = get_report("ops")
    assert ops.key == "ops"
    assert ops.title == "Operations Review"
    assert ops.template_env == "OPS_TEMPLATE_ID"
    assert ops.description == (
        "Monthly operations review: items shipped, days to ship and to deliver, return and "
        "cancellation rates vs the previous month, and a table of distribution centers."
    )
    guidance = ops.llm_guidance
    assert "pp" in guidance
    assert "distribution center" in guidance
