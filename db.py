import os
from datetime import date

import psycopg
from psycopg import errors
from psycopg.rows import dict_row

STALE_MINUTES = int(os.environ.get("STALE_MINUTES", "30"))


def connect() -> psycopg.Connection:
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)


def start_run(conn: psycopg.Connection, report_type: str, month: date) -> int:
    # A run that hasn't updated for too long crashed without cleaning up.
    conn.execute(
        """
        UPDATE report_runs
        SET status = 'failed', error = 'stale: no progress', finished_at = now()
        WHERE status = 'running'
          AND updated_at < now() - make_interval(mins => %s)
        """,
        (STALE_MINUTES,),
    )
    try:
        row = conn.execute(
            """
            INSERT INTO report_runs (report_type, month, status, step)
            VALUES (%s, %s, 'running', 'started')
            RETURNING id
            """,
            (report_type, month),
        ).fetchone()
    except errors.UniqueViolation:
        raise RuntimeError(f"A {report_type} report for {month:%Y-%m} is already running") from None
    assert row is not None  # INSERT ... RETURNING always returns a row
    return row[0]


def set_step(conn: psycopg.Connection, run_id: int, step: str) -> None:
    conn.execute(
        "UPDATE report_runs SET step = %s, updated_at = now() WHERE id = %s",
        (step, run_id),
    )


def finish(
    conn: psycopg.Connection,
    run_id: int,
    status: str,
    deck_id: str | None = None,
    error: str | None = None,
) -> None:
    conn.execute(
        """
        UPDATE report_runs
        SET status = %s, deck_id = %s, error = %s,
            updated_at = now(), finished_at = now()
        WHERE id = %s
        """,
        (status, deck_id, error, run_id),
    )


def latest_run(conn: psycopg.Connection, report_type: str, month: date) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            """
            SELECT status, step, deck_id, error, started_at, finished_at
            FROM report_runs
            WHERE report_type = %s AND month = %s
            ORDER BY id DESC
            LIMIT 1
            """,
            (report_type, month),
        ).fetchone()


def latest_succeeded(conn: psycopg.Connection, report_type: str, month: date) -> dict | None:
    """The most recent successful run for this report and month, if any."""
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            """
            SELECT id, deck_id, finished_at
            FROM report_runs
            WHERE report_type = %s AND month = %s AND status = 'succeeded'
            ORDER BY id DESC
            LIMIT 1
            """,
            (report_type, month),
        ).fetchone()


def recent_runs(conn: psycopg.Connection, limit: int) -> list[dict]:
    """The newest runs across all report types, newest first."""
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            """
            SELECT id, report_type, month, status, step, deck_id, error,
                   started_at, finished_at
            FROM report_runs
            ORDER BY id DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
