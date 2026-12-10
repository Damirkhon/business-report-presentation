import os
from datetime import date, timedelta
from typing import Any

import psycopg
from psycopg import errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

STALE_MINUTES = int(os.environ.get("STALE_MINUTES", "30"))


CONNECT_TIMEOUT = 5  # seconds: an unreachable DB fails fast instead of hanging a reply


def connect() -> psycopg.Connection:
    return psycopg.connect(
        os.environ["DATABASE_URL"], autocommit=True, connect_timeout=CONNECT_TIMEOUT
    )


def start_run(
    conn: psycopg.Connection,
    report_type: str,
    month: date,
    origin: dict[str, Any] | None = None,
) -> int:
    """Insert a `running` row. `origin` records who asked (Slack channel/thread), or None."""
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
            INSERT INTO report_runs (report_type, month, status, step, origin)
            VALUES (%s, %s, 'running', 'started', %s)
            RETURNING id
            """,
            (report_type, month, Jsonb(origin) if origin is not None else None),
        ).fetchone()
    except errors.UniqueViolation:
        raise RuntimeError(f"A {report_type} report for {month:%Y-%m} is already running") from None
    assert row is not None  # INSERT ... RETURNING always returns a row
    return row[0]


def set_step(conn: psycopg.Connection, run_id: int, step: str) -> None:
    # Only a running row: one already failed (stale, or interrupted by a restart) stays failed.
    conn.execute(
        "UPDATE report_runs SET step = %s, updated_at = now() WHERE id = %s AND status = 'running'",
        (step, run_id),
    )


def finish(
    conn: psycopg.Connection,
    run_id: int,
    status: str,
    deck_id: str | None = None,
    error: str | None = None,
) -> bool:
    """Record the outcome of a running run. Returns False if the row was no longer `running`
    (failed as stale, or as interrupted by a restart): a terminal status is never overwritten,
    so a retry claimed after the interruption stays the only live run for that month."""
    cur = conn.execute(
        """
        UPDATE report_runs
        SET status = %s, deck_id = %s, error = %s,
            updated_at = now(), finished_at = now()
        WHERE id = %s AND status = 'running'
        """,
        (status, deck_id, error, run_id),
    )
    return cur.rowcount == 1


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


INTERRUPTED = "interrupted: the bot restarted"


def interrupt_runs(conn: psycopg.Connection, transport: str) -> list[dict]:
    """Fail the `running` runs a transport started, after that transport's process restarted.

    Only rows whose `origin` names this transport: a run with no origin (REPL, MCP, batch) may
    still be running in another process. Assumes one process per transport (one Slack bot).
    """
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            """
            UPDATE report_runs
            SET status = 'failed', error = %s, updated_at = now(), finished_at = now()
            WHERE status = 'running' AND origin->>'transport' = %s
            RETURNING id, report_type, month, origin
            """,
            (INTERRUPTED, transport),
        ).fetchall()


# --- conversations (Phase 9) ---------------------------------------------------------------


def load_conversation(conn: psycopg.Connection, key: str) -> list[dict] | None:
    """The stored messages for a conversation, or None if there is none."""
    row = conn.execute("SELECT messages FROM agent_conversations WHERE key = %s", (key,)).fetchone()
    return row[0] if row is not None else None


def save_conversation(
    conn: psycopg.Connection, key: str, transport: str, messages: list[dict]
) -> None:
    """Replace a conversation's messages (insert if new)."""
    conn.execute(
        """
        INSERT INTO agent_conversations (key, transport, messages, updated_at)
        VALUES (%s, %s, %s, now())
        ON CONFLICT (key) DO UPDATE
        SET messages = EXCLUDED.messages, updated_at = now()
        """,
        (key, transport, Jsonb(messages)),
    )


def purge_conversations(conn: psycopg.Connection, older_than: timedelta) -> int:
    """Delete conversations idle for longer than `older_than`; returns how many."""
    cur = conn.execute(
        "DELETE FROM agent_conversations WHERE updated_at < now() - %s", (older_than,)
    )
    return cur.rowcount
