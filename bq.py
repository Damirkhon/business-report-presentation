import logging

from google.cloud import bigquery

import obs

log = logging.getLogger(__name__)

PROJECT_ID = "bigquery-exercise-2026"  # your project ID
MAX_BYTES = 50 * 1024 * 1024  # refuse queries scanning over 50 MB

client = bigquery.Client(project=PROJECT_ID)

QUERY = """
SELECT
  DATE_TRUNC(DATE(created_at), MONTH) AS month,
  COUNT(DISTINCT order_id) AS orders,
  ROUND(SUM(sale_price), 2) AS revenue
FROM `bigquery-public-data.thelook_ecommerce.order_items`
WHERE status NOT IN ('Cancelled', 'Returned')
  AND created_at >= @since
GROUP BY month
ORDER BY month DESC
"""


def run_query(sql: str, params: list) -> list:
    elapsed = obs.timer()
    # 1. Dry run: estimate cost without running
    dry_config = bigquery.QueryJobConfig(
        query_parameters=params, dry_run=True, use_query_cache=False
    )
    dry_job = client.query(sql, job_config=dry_config)
    scanned = dry_job.total_bytes_processed
    log.info("Would scan %.1f MB", scanned / 1024**2)

    if scanned > MAX_BYTES:
        raise ValueError(f"Query too expensive: {scanned} bytes")

    # 2. Real run
    config = bigquery.QueryJobConfig(query_parameters=params)
    rows = list(client.query(sql, job_config=config).result())
    obs.event(log, "bq_query", bytes_scanned=scanned, rows=len(rows), ms=elapsed())
    return rows


if __name__ == "__main__":
    params = [bigquery.ScalarQueryParameter("since", "TIMESTAMP", "2025-01-01 00:00:00")]
    rows = run_query(QUERY, params)
    for row in rows:
        print(dict(row))
