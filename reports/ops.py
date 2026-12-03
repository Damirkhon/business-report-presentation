"""Operations review: shipping, delivery, returns and cancellations, per month and per center.

Items count in the month they were ordered (`order_items.created_at`). `thelook_ecommerce` is
synthetic and contains events dated in the future, so a ship, delivery or return after `as_of`
(the time the report is built) counts as not having happened yet, and items created after it are
left out. Cancellations can't be cut at `as_of`: `order_items` has no `cancelled_at`.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from google.cloud import bigquery

from bq import run_query
from formatting import days, days_change, pct, percent, pp
from insights import Insights

log = logging.getLogger(__name__)

DS = "bigquery-public-data.thelook_ecommerce"
CENTER_ROWS = 10  # rows in the template's table
MINUTES_PER_DAY = Decimal(1440)
TENTH = Decimal("0.1")

# One row per order item, with events after @as_of treated as not happened yet.
ITEMS = f"""
SELECT DATE_TRUNC(DATE(oi.created_at), MONTH) AS month,
       oi.inventory_item_id,
       oi.status = 'Cancelled' AS cancelled,
       oi.status = 'Returned' AND oi.returned_at <= @as_of AS returned,
       oi.shipped_at <= @as_of AS shipped,
       IF(oi.shipped_at <= @as_of,
          TIMESTAMP_DIFF(oi.shipped_at, oi.created_at, MINUTE), NULL) AS ship_minutes,
       IF(oi.delivered_at <= @as_of,
          TIMESTAMP_DIFF(oi.delivered_at, oi.shipped_at, MINUTE), NULL) AS deliver_minutes
FROM `{DS}.order_items` AS oi
"""

# PERCENTILE_CONT is exact and deterministic (APPROX_QUANTILES is neither); it ignores NULLs.
TOTALS_SQL = f"""
WITH items AS ({ITEMS}
  WHERE DATE(oi.created_at) >= DATE_SUB(@month, INTERVAL 1 MONTH)
    AND DATE(oi.created_at) < DATE_ADD(@month, INTERVAL 1 MONTH)
    AND oi.created_at <= @as_of),
medians AS (
  SELECT *,
         PERCENTILE_CONT(ship_minutes, 0.5) OVER (PARTITION BY month) AS ship_median,
         PERCENTILE_CONT(deliver_minutes, 0.5) OVER (PARTITION BY month) AS deliver_median
  FROM items)
SELECT month,
       COUNT(*) AS item_count,
       COUNTIF(cancelled) AS cancelled,
       COUNTIF(returned) AS returned,
       COUNTIF(shipped) AS shipped,
       ANY_VALUE(ship_median) AS ship_median_minutes,
       ANY_VALUE(deliver_median) AS deliver_median_minutes
FROM medians
GROUP BY month
"""

CENTERS_SQL = f"""
WITH items AS ({ITEMS}
  WHERE DATE(oi.created_at) >= @month
    AND DATE(oi.created_at) < DATE_ADD(@month, INTERVAL 1 MONTH)
    AND oi.created_at <= @as_of),
by_center AS (
  SELECT i.*, ii.product_distribution_center_id AS center_id,
         PERCENTILE_CONT(i.ship_minutes, 0.5)
           OVER (PARTITION BY ii.product_distribution_center_id) AS ship_median
  FROM items AS i
  JOIN `{DS}.inventory_items` AS ii ON i.inventory_item_id = ii.id)
SELECT dc.name,
       COUNT(*) AS item_count,
       COUNTIF(b.cancelled) AS cancelled,
       COUNTIF(b.returned) AS returned,
       COUNTIF(b.shipped) AS shipped,
       ANY_VALUE(b.ship_median) AS ship_median_minutes
FROM by_center AS b
JOIN `{DS}.distribution_centers` AS dc ON dc.id = b.center_id
GROUP BY dc.name
ORDER BY COUNTIF(b.shipped) DESC, dc.name  -- not the alias: b.shipped is a BOOL column
"""


@dataclass(frozen=True)
class OpsMetric:
    current: Decimal | None
    previous: Decimal | None
    change: Decimal | None  # % for counts; absolute (days, pp) for durations and rates


@dataclass(frozen=True)
class CenterRow:
    name: str
    shipped: int
    days_to_ship: Decimal | None
    return_rate: Decimal | None  # %


@dataclass(frozen=True)
class OpsReport:
    month: date
    as_of: datetime
    items_shipped: OpsMetric
    days_to_ship: OpsMetric
    days_to_deliver: OpsMetric
    return_rate: OpsMetric
    cancel_rate: OpsMetric
    centers: tuple[CenterRow, ...]


# --- pure calculation (tested without BigQuery) -----------------------------------------


def to_days(minutes: Any) -> Decimal | None:
    """BigQuery FLOAT minutes → days. str() first, so 2.1 doesn't become 2.0999999…"""
    if minutes is None:
        return None
    return Decimal(str(minutes)) / MINUTES_PER_DAY


def rate(part: int, whole: int) -> Decimal | None:
    """part / whole in %, or None when there is nothing to divide by."""
    return None if whole == 0 else Decimal(part) * 100 / Decimal(whole)


def pct_change(current: Decimal, previous: Decimal) -> Decimal | None:
    if previous == 0:
        return None
    return ((current - previous) / previous * 100).quantize(TENTH, ROUND_HALF_UP)


def difference(current: Decimal | None, previous: Decimal | None) -> Decimal | None:
    if current is None or previous is None:
        return None
    return current - previous


def compute(
    totals: list[Any], centers: list[Any], month: date, prev: date, as_of: datetime
) -> OpsReport:
    by_month = {row.month: row for row in totals}
    if month not in by_month or prev not in by_month:
        raise ValueError(f"No order items for {month} or {prev}")
    cur, old = by_month[month], by_month[prev]

    def not_cancelled(row: Any) -> int:
        return int(row.item_count) - int(row.cancelled)

    ship_cur, ship_old = to_days(cur.ship_median_minutes), to_days(old.ship_median_minutes)
    del_cur, del_old = to_days(cur.deliver_median_minutes), to_days(old.deliver_median_minutes)
    ret_cur = rate(cur.returned, not_cancelled(cur))
    ret_old = rate(old.returned, not_cancelled(old))
    can_cur, can_old = rate(cur.cancelled, cur.item_count), rate(old.cancelled, old.item_count)

    rows = tuple(
        CenterRow(
            name=c.name,
            shipped=int(c.shipped),
            days_to_ship=to_days(c.ship_median_minutes),
            return_rate=rate(c.returned, not_cancelled(c)),
        )
        for c in centers
    )
    center_shipped = sum(r.shipped for r in rows)
    if center_shipped != int(cur.shipped):
        raise ValueError(
            f"Reconciliation failed: centers shipped {center_shipped} != total {cur.shipped}"
        )
    if len(rows) > CENTER_ROWS:
        log.warning("%d distribution centers; the deck shows the first %d", len(rows), CENTER_ROWS)

    return OpsReport(
        month=month,
        as_of=as_of,
        items_shipped=OpsMetric(
            Decimal(cur.shipped),
            Decimal(old.shipped),
            pct_change(Decimal(cur.shipped), Decimal(old.shipped)),
        ),
        days_to_ship=OpsMetric(ship_cur, ship_old, difference(ship_cur, ship_old)),
        days_to_deliver=OpsMetric(del_cur, del_old, difference(del_cur, del_old)),
        return_rate=OpsMetric(ret_cur, ret_old, difference(ret_cur, ret_old)),
        cancel_rate=OpsMetric(can_cur, can_old, difference(can_cur, can_old)),
        centers=rows,
    )


def previous_month(month: date) -> date:
    return date(month.year - 1, 12, 1) if month.month == 1 else date(month.year, month.month - 1, 1)


def build_report(month: date, as_of: datetime) -> OpsReport:
    if month.day != 1:
        raise ValueError(f"month must be the 1st, got {month}")
    params = [
        bigquery.ScalarQueryParameter("month", "DATE", month),
        bigquery.ScalarQueryParameter("as_of", "TIMESTAMP", as_of),
    ]
    return compute(
        run_query(TOTALS_SQL, params),
        run_query(CENTERS_SQL, params),
        month,
        previous_month(month),
        as_of,
    )


# --- text -------------------------------------------------------------------------------


def _days(d: Decimal | None) -> str:
    return "n/a" if d is None else days(d)


def _rate(d: Decimal | None) -> str:
    return "n/a" if d is None else percent(d)


def _as_of(r: OpsReport) -> str:
    return f"{r.as_of:%-d %B %Y}"


class OperationsReview:
    key = "ops"
    title = "Operations Review"
    description = (
        "Monthly operations review: items shipped, days to ship and to deliver, return and "
        "cancellation rates vs the previous month, and a table of distribution centers."
    )
    template_env = "OPS_TEMPLATE_ID"
    llm_guidance = (
        "- Fewer days to ship or deliver is better; a rising return or cancellation rate is "
        "bad.\n"
        '- Changes in rates are percentage points ("pp"); never write them as "%".\n'
        "- Name a distribution center only together with its figures from the facts."
    )

    def build(self, month: date) -> OpsReport:
        return build_report(month, datetime.now(UTC))

    def facts_for_llm(self, r: OpsReport) -> dict:
        """All numbers are formatted here, in code. The LLM only copies them."""
        return {
            "month": r.month.strftime("%B %Y"),
            "data_as_of": _as_of(r),
            "items_shipped": f"{r.items_shipped.current:,.0f}",
            "items_shipped_change": pct(r.items_shipped.change),
            "median_days_to_ship": _days(r.days_to_ship.current),
            "days_to_ship_change": days_change(r.days_to_ship.change),
            "median_days_to_deliver": _days(r.days_to_deliver.current),
            "days_to_deliver_change": days_change(r.days_to_deliver.change),
            "return_rate": _rate(r.return_rate.current),
            "return_rate_change": pp(r.return_rate.change),
            "cancellation_rate": _rate(r.cancel_rate.current),
            "cancellation_rate_change": pp(r.cancel_rate.change),
            "distribution_centers": [
                {
                    "center": c.name,
                    "items_shipped": f"{c.shipped:,}",
                    "median_days_to_ship": _days(c.days_to_ship),
                    "return_rate": _rate(c.return_rate),
                }
                for c in r.centers[:CENTER_ROWS]
            ],
        }

    def placeholder_values(self, r: OpsReport, ins: Insights) -> dict[str, str]:
        """Every value is formatted in code; the deck only receives strings."""
        values = {
            "month": r.month.strftime("%B %Y"),
            "headline": ins.headline,
            "recommendation": ins.recommendation,
            "items_shipped": f"{r.items_shipped.current:,.0f}",
            "items_shipped_change": pct(r.items_shipped.change),
            "days_to_ship": _days(r.days_to_ship.current),
            "days_to_ship_change": days_change(r.days_to_ship.change),
            "days_to_deliver": _days(r.days_to_deliver.current),
            "days_to_deliver_change": days_change(r.days_to_deliver.change),
            "return_rate": _rate(r.return_rate.current),
            "return_rate_change": pp(r.return_rate.change),
            "cancel_rate": _rate(r.cancel_rate.current),
            "cancel_rate_change": pp(r.cancel_rate.change),
        }
        for i, text in enumerate(ins.insights, start=1):
            values[f"insight_{i}"] = text
        for i in range(1, CENTER_ROWS + 1):  # empty strings if fewer centers
            c = r.centers[i - 1] if i <= len(r.centers) else None
            values[f"dc_{i}_name"] = c.name if c else ""
            values[f"dc_{i}_shipped"] = f"{c.shipped:,}" if c else ""
            values[f"dc_{i}_days_to_ship"] = _days(c.days_to_ship) if c else ""
            values[f"dc_{i}_return_rate"] = _rate(c.return_rate) if c else ""
        return values
