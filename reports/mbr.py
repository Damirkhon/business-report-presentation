import os
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from google.cloud import bigquery

from bq import run_query
from formatting import TENTH, money, pct, share
from insights import Insights
from sheets import read_targets

DS = "bigquery-public-data.thelook_ecommerce"
VALID = "oi.status NOT IN ('Cancelled', 'Returned')"
TWO_MONTHS = """DATE(oi.created_at) >= DATE_SUB(@month, INTERVAL 1 MONTH)
  AND DATE(oi.created_at) < DATE_ADD(@month, INTERVAL 1 MONTH)"""

TOTALS_SQL = f"""
SELECT DATE_TRUNC(DATE(oi.created_at), MONTH) AS month,
       COUNT(DISTINCT oi.order_id) AS orders,
       ROUND(CAST(SUM(oi.sale_price) AS NUMERIC), 2) AS revenue
FROM `{DS}.order_items` AS oi
WHERE {VALID} AND {TWO_MONTHS}
GROUP BY month
"""

CATEGORIES_SQL = f"""
SELECT DATE_TRUNC(DATE(oi.created_at), MONTH) AS month,
       p.category,
       ROUND(CAST(SUM(oi.sale_price) AS NUMERIC), 2) AS revenue
FROM `{DS}.order_items` AS oi
JOIN `{DS}.products` AS p ON oi.product_id = p.id
WHERE {VALID} AND {TWO_MONTHS}
GROUP BY month, p.category
"""

SOURCES_SQL = f"""
SELECT u.traffic_source AS source,
       COUNT(DISTINCT oi.user_id) AS customers,
       ROUND(CAST(SUM(oi.sale_price) AS NUMERIC), 2) AS revenue
FROM `{DS}.order_items` AS oi
JOIN `{DS}.users` AS u ON oi.user_id = u.id
WHERE {VALID}
  AND DATE(oi.created_at) >= @month
  AND DATE(oi.created_at) < DATE_ADD(@month, INTERVAL 1 MONTH)
GROUP BY source
ORDER BY revenue DESC
"""


@dataclass(frozen=True)
class Metric:
    current: Decimal
    previous: Decimal
    change_pct: Decimal | None


@dataclass(frozen=True)
class CategoryRow:
    category: str
    revenue: Decimal
    change_pct: Decimal | None


@dataclass(frozen=True)
class SourceRow:
    source: str
    customers: int
    revenue: Decimal


@dataclass(frozen=True)
class MonthlyReport:
    month: date
    revenue: Metric
    orders: Metric
    avg_order_value: Metric
    revenue_target: Decimal | None
    target_attainment_pct: Decimal | None
    top_categories: tuple[CategoryRow, ...]
    traffic_sources: tuple[SourceRow, ...]


def pct_change(current: Decimal, previous: Decimal) -> Decimal | None:
    if previous == 0:
        return None
    return ((current - previous) / previous * 100).quantize(Decimal("0.1"), ROUND_HALF_UP)


def metric(current: Decimal, previous: Decimal) -> Metric:
    return Metric(current, previous, pct_change(current, previous))


def previous_month(month: date) -> date:
    return (month - timedelta(days=1)).replace(day=1)


def build_report(month: date, targets: dict[date, Decimal]) -> MonthlyReport:
    if month.day != 1:
        raise ValueError(f"month must be the 1st, got {month}")
    prev = previous_month(month)
    params = [bigquery.ScalarQueryParameter("month", "DATE", month)]

    totals = {row.month: row for row in run_query(TOTALS_SQL, params)}
    if month not in totals or prev not in totals:
        raise ValueError(f"No sales data for {month} or {prev}")
    cur, old = totals[month], totals[prev]

    cents = Decimal("0.01")
    aov_cur = (cur.revenue / cur.orders).quantize(cents, ROUND_HALF_UP)
    aov_old = (old.revenue / old.orders).quantize(cents, ROUND_HALF_UP)

    cat_rev: dict[tuple[date, str], Decimal] = {
        (r.month, r.category): r.revenue for r in run_query(CATEGORIES_SQL, params)
    }
    current_cats = sorted(
        ((cat, rev) for (m, cat), rev in cat_rev.items() if m == month),
        key=lambda item: item[1],
        reverse=True,
    )[:5]
    top_categories = tuple(
        CategoryRow(cat, rev, pct_change(rev, cat_rev.get((prev, cat), Decimal(0))))
        for cat, rev in current_cats
    )

    sources = tuple(
        SourceRow(r.source, r.customers, r.revenue) for r in run_query(SOURCES_SQL, params)
    )

    target = targets.get(month)
    attainment = (
        (cur.revenue / target * 100).quantize(Decimal("0.1"), ROUND_HALF_UP) if target else None
    )

    sources_total = sum((s.revenue for s in sources), Decimal(0))
    if sources_total != cur.revenue:
        raise ValueError(f"Reconciliation failed: sources {sources_total} != revenue {cur.revenue}")

    return MonthlyReport(
        month=month,
        revenue=metric(cur.revenue, old.revenue),
        orders=metric(Decimal(cur.orders), Decimal(old.orders)),
        avg_order_value=metric(aov_cur, aov_old),
        revenue_target=target,
        target_attainment_pct=attainment,
        top_categories=top_categories,
        traffic_sources=sources,
    )


def target_text(r: MonthlyReport) -> str:
    # `is not None`, not truthiness: a zero target is a value, not "missing".
    return "n/a" if r.revenue_target is None else money(r.revenue_target)


def attainment_text(r: MonthlyReport) -> str:
    if r.target_attainment_pct is None:
        return "n/a"
    return f"{r.target_attainment_pct.quantize(TENTH, ROUND_HALF_UP)}%"


class MonthlyBusinessReview:
    key = "mbr"
    title = "Business Review"
    description = (
        "Monthly business review: revenue, orders and average order value "
        "vs the previous month, revenue vs target, top 5 categories, and "
        "revenue by traffic source."
    )
    template_env = "MBR_TEMPLATE_ID"
    llm_guidance = (
        "- The headline must state the main result with its number, "
        "e.g. target attainment.\n"
        '- A percentage "change" means growth versus the previous month, '
        "never a share of total."
    )

    def build(self, month: date) -> MonthlyReport:
        return build_report(month, read_targets(os.environ["SHEET_ID"]))

    def facts_for_llm(self, r: MonthlyReport) -> dict:
        """All numbers are formatted here, in code. The LLM only copies them."""
        total = r.revenue.current
        return {
            "month": r.month.strftime("%B %Y"),
            "revenue": money(total),
            "revenue_change_vs_previous_month": pct(r.revenue.change_pct),
            "revenue_target": target_text(r),
            "target_attainment": attainment_text(r),
            "orders": f"{r.orders.current:,.0f}",
            "orders_change": pct(r.orders.change_pct),
            "average_order_value": money(r.avg_order_value.current),
            "average_order_value_change": pct(r.avg_order_value.change_pct),
            "top_categories": [
                {"category": c.category, "revenue": money(c.revenue), "change": pct(c.change_pct)}
                for c in r.top_categories
            ],
            "traffic_sources": [
                {
                    "source": s.source,
                    "revenue": money(s.revenue),
                    "share_of_revenue": share(s.revenue, total),
                    "customers": f"{s.customers:,}",
                }
                for s in r.traffic_sources
            ],
        }

    def placeholder_values(self, r: MonthlyReport, ins: Insights) -> dict[str, str]:
        """Every value is formatted in code; the deck only receives strings."""
        values = {
            "month": r.month.strftime("%B %Y"),
            "revenue": money(r.revenue.current),
            "revenue_change": pct(r.revenue.change_pct),
            "orders": f"{r.orders.current:,.0f}",
            "orders_change": pct(r.orders.change_pct),
            "aov": money(r.avg_order_value.current),
            "aov_change": pct(r.avg_order_value.change_pct),
            "target": target_text(r),
            "attainment": attainment_text(r),
            "headline": ins.headline,
            "recommendation": ins.recommendation,
        }
        for i, text in enumerate(ins.insights, start=1):
            values[f"insight_{i}"] = text

        for i in range(1, 6):  # empty strings if fewer than 5 rows
            cat = r.top_categories[i - 1] if i <= len(r.top_categories) else None
            values[f"cat_{i}_name"] = cat.category if cat else ""
            values[f"cat_{i}_revenue"] = money(cat.revenue) if cat else ""
            values[f"cat_{i}_change"] = pct(cat.change_pct) if cat else ""

        total = r.revenue.current
        for i in range(1, 6):
            src = r.traffic_sources[i - 1] if i <= len(r.traffic_sources) else None
            values[f"src_{i}_name"] = src.source if src else ""
            values[f"src_{i}_share"] = share(src.revenue, total) if src else ""
            values[f"src_{i}_revenue"] = money(src.revenue) if src else ""
            values[f"src_{i}_customers"] = f"{src.customers:,}" if src else ""
        return values
