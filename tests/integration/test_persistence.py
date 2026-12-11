"""Phase 9 against real Postgres: conversations (FR-2/FR-3), run origins (FR-4) and
interrupted runs (FR-5) in `db.py`, plus `agent.persistence` on top of them."""

from datetime import date, datetime, timedelta
from typing import Any

import psycopg
import pytest

import db
from agent.persistence import PgConversationRepo, interrupt_runs

pytestmark = pytest.mark.docker

OCT = date(2026, 10, 1)
SEP = date(2026, 9, 1)
KEY = "slack:C0123:1765432100.000100"
SLACK = {"transport": "slack", "channel": "C0123", "thread_ts": "1765432100.000100"}

# One real turn: user → assistant with a tool call → tool result → final reply. Non-ASCII on
# purpose (JSONB must round-trip it unchanged).
MESSAGES: list[dict[str, Any]] = [
    {"role": "user", "content": "Сделай отчёт за октябрь — «ops» 📊"},
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "generate_report",
                    "arguments": '{"report_type": "ops", "month": "2026-10"}',
                },
            }
        ],
    },
    {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": '{"status": "started", "run_id": 7, "note": "Takes about a minute…"}',
    },
    {"role": "assistant", "content": "Запустил, ссылка будет здесь. ✅"},
]


def updated_at(conn: psycopg.Connection, key: str) -> datetime:
    row = conn.execute(
        "SELECT updated_at FROM agent_conversations WHERE key = %s", (key,)
    ).fetchone()
    assert row is not None
    value: datetime = row[0]
    return value


def age(conn: psycopg.Connection, key: str, days: float) -> None:
    conn.execute(
        "UPDATE agent_conversations SET updated_at = now() - make_interval(secs => %s) "
        "WHERE key = %s",
        (days * 86400, key),
    )


def keys(conn: psycopg.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT key FROM agent_conversations ORDER BY key")]


def run_row(conn: psycopg.Connection, run_id: int) -> tuple[Any, ...]:
    row = conn.execute(
        "SELECT status, error, finished_at, origin FROM report_runs WHERE id = %s", (run_id,)
    ).fetchone()
    assert row is not None
    return tuple(row)


# --- conversations -------------------------------------------------------------------------


def test_load_unknown_key_is_none(conn: psycopg.Connection) -> None:
    assert db.load_conversation(conn, "slack:nope") is None


def test_save_then_load_round_trips_tool_calls_and_unicode(conn: psycopg.Connection) -> None:
    db.save_conversation(conn, KEY, "slack", MESSAGES)

    assert db.load_conversation(conn, KEY) == MESSAGES
    row = conn.execute(
        "SELECT transport, jsonb_typeof(messages) FROM agent_conversations WHERE key = %s",
        (KEY,),
    ).fetchone()
    assert row == ("slack", "array")


def test_empty_history_round_trips(conn: psycopg.Connection) -> None:
    db.save_conversation(conn, KEY, "slack", [])
    assert db.load_conversation(conn, KEY) == []


def test_save_upserts_and_bumps_updated_at(conn: psycopg.Connection) -> None:
    db.save_conversation(conn, KEY, "slack", MESSAGES)
    age(conn, KEY, days=1)
    before = updated_at(conn, KEY)

    db.save_conversation(conn, KEY, "slack", MESSAGES[:1])

    assert db.load_conversation(conn, KEY) == MESSAGES[:1]
    assert updated_at(conn, KEY) > before
    assert keys(conn) == [KEY]  # replaced, not a second row


def test_conversations_are_kept_per_key(conn: psycopg.Connection) -> None:
    db.save_conversation(conn, "slack:C1:1.0", "slack", [{"role": "user", "content": "a"}])
    db.save_conversation(conn, "slack:C1:2.0", "slack", [{"role": "user", "content": "b"}])

    assert db.load_conversation(conn, "slack:C1:1.0") == [{"role": "user", "content": "a"}]
    assert db.load_conversation(conn, "slack:C1:2.0") == [{"role": "user", "content": "b"}]


def test_purge_deletes_only_rows_older_than_the_cutoff(conn: psycopg.Connection) -> None:
    """AC-3.1"""
    for key, days in [("old-a", 8), ("old-b", 30), ("edge-young", 6.9), ("fresh", 0)]:
        db.save_conversation(conn, key, "slack", MESSAGES)
        age(conn, key, days)

    deleted = db.purge_conversations(conn, timedelta(days=7))

    assert deleted == 2
    assert keys(conn) == ["edge-young", "fresh"]
    assert db.purge_conversations(conn, timedelta(days=7)) == 0


def test_purge_on_empty_table_returns_zero(conn: psycopg.Connection) -> None:
    assert db.purge_conversations(conn, timedelta(days=7)) == 0


# --- run origin ----------------------------------------------------------------------------


def test_start_run_stores_origin_as_jsonb(conn: psycopg.Connection) -> None:
    run_id = db.start_run(conn, "mbr", OCT, SLACK)

    assert run_row(conn, run_id) == ("running", None, None, SLACK)
    row = conn.execute(
        "SELECT jsonb_typeof(origin), origin->>'channel' FROM report_runs WHERE id = %s",
        (run_id,),
    ).fetchone()
    assert row == ("object", "C0123")


def test_start_run_with_null_thread_ts(conn: psycopg.Connection) -> None:
    origin = {"transport": "slack", "channel": "D1", "thread_ts": None}
    run_id = db.start_run(conn, "mbr", OCT, origin)
    assert run_row(conn, run_id)[3] == origin


def test_start_run_without_origin_stores_null(conn: psycopg.Connection) -> None:
    run_id = db.start_run(conn, "mbr", OCT)
    assert run_row(conn, run_id)[3] is None
    row = conn.execute("SELECT origin IS NULL FROM report_runs WHERE id = %s", (run_id,))
    assert row.fetchone() == (True,)  # SQL NULL, not JSON null


# --- interrupted runs ----------------------------------------------------------------------


def test_interrupt_runs_touches_only_running_runs_of_the_transport(
    conn: psycopg.Connection,
) -> None:
    """AC-5.1"""
    slack_running = db.start_run(conn, "mbr", OCT, SLACK)
    dm_origin = {"transport": "slack", "channel": "D9", "thread_ts": None}
    slack_running_dm = db.start_run(conn, "ops", OCT, dm_origin)
    no_origin = db.start_run(conn, "mbr", SEP)
    other_transport = db.start_run(conn, "ops", SEP, {"transport": "mcp"})
    slack_done = db.start_run(conn, "mbr", date(2026, 8, 1), SLACK)
    db.finish(conn, slack_done, "succeeded", deck_id="deck-1")
    slack_failed = db.start_run(conn, "mbr", date(2026, 7, 1), SLACK)
    db.finish(conn, slack_failed, "failed", error="boom")

    rows = db.interrupt_runs(conn, "slack")

    assert sorted(rows, key=lambda r: r["id"]) == [
        {"id": slack_running, "report_type": "mbr", "month": OCT, "origin": SLACK},
        {"id": slack_running_dm, "report_type": "ops", "month": OCT, "origin": dm_origin},
    ]
    for run_id in (slack_running, slack_running_dm):
        status, error, finished_at, _ = run_row(conn, run_id)
        assert (status, error) == ("failed", db.INTERRUPTED)
        assert finished_at is not None
    assert run_row(conn, no_origin)[:3] == ("running", None, None)
    assert run_row(conn, other_transport)[:3] == ("running", None, None)
    assert run_row(conn, slack_done)[:2] == ("succeeded", None)
    assert run_row(conn, slack_failed)[:2] == ("failed", "boom")


def test_interrupt_runs_twice_finds_nothing_the_second_time(conn: psycopg.Connection) -> None:
    """AC-5.2: a second startup has nothing left to interrupt."""
    db.start_run(conn, "mbr", OCT, SLACK)
    assert len(db.interrupt_runs(conn, "slack")) == 1
    assert db.interrupt_runs(conn, "slack") == []


def test_interrupted_month_can_be_claimed_again(conn: psycopg.Connection) -> None:
    db.start_run(conn, "mbr", OCT, SLACK)
    db.interrupt_runs(conn, "slack")
    db.start_run(conn, "mbr", OCT, SLACK)  # no "already running"


def test_interrupt_runs_with_nothing_running(conn: psycopg.Connection) -> None:
    assert db.interrupt_runs(conn, "slack") == []


# --- agent.persistence ---------------------------------------------------------------------


async def test_pg_repo_round_trip(database_url: str, conn: psycopg.Connection) -> None:
    repo = PgConversationRepo("slack")

    assert await repo.load(KEY) is None
    await repo.save(KEY, MESSAGES)
    assert await repo.load(KEY) == MESSAGES
    await repo.save(KEY, MESSAGES[:1])
    assert await repo.load(KEY) == MESSAGES[:1]

    row = conn.execute("SELECT transport FROM agent_conversations WHERE key = %s", (KEY,))
    assert row.fetchone() == ("slack",)


async def test_pg_repo_purge(database_url: str, conn: psycopg.Connection) -> None:
    repo = PgConversationRepo("slack")
    await repo.save("old", MESSAGES)
    await repo.save("new", MESSAGES)
    age(conn, "old", days=8)

    assert await repo.purge(timedelta(days=7)) == 1
    assert keys(conn) == ["new"]


async def test_persistence_interrupt_runs(database_url: str, conn: psycopg.Connection) -> None:
    run_id = db.start_run(conn, "mbr", OCT, SLACK)
    db.start_run(conn, "mbr", SEP)  # no origin: untouched

    rows = await interrupt_runs("slack")

    assert rows == [{"id": run_id, "report_type": "mbr", "month": OCT, "origin": SLACK}]
    assert run_row(conn, run_id)[:2] == ("failed", db.INTERRUPTED)
    assert await interrupt_runs("slack") == []


# --- a terminal status is never overwritten ------------------------------------------------


def full_row(conn: psycopg.Connection, run_id: int) -> tuple[Any, ...]:
    row = conn.execute(
        "SELECT status, step, deck_id, error, finished_at FROM report_runs WHERE id = %s",
        (run_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_finish_after_interrupt_returns_false_and_keeps_the_row_failed(
    conn: psycopg.Connection,
) -> None:
    """A run's thread outliving a restart must not overwrite the interrupted status."""
    run_id = db.start_run(conn, "mbr", OCT, SLACK)
    db.set_step(conn, run_id, "insights")
    db.interrupt_runs(conn, "slack")
    status, step, deck_id, error, finished_at = full_row(conn, run_id)

    db.set_step(conn, run_id, "slides")
    assert db.finish(conn, run_id, "succeeded", deck_id="deck-late") is False

    assert full_row(conn, run_id) == (status, step, deck_id, error, finished_at)
    assert (status, step, deck_id, error) == ("failed", "insights", None, db.INTERRUPTED)


def test_finish_after_interrupt_does_not_clobber_a_retry(conn: psycopg.Connection) -> None:
    old = db.start_run(conn, "mbr", OCT, SLACK)
    db.interrupt_runs(conn, "slack")
    retry = db.start_run(conn, "mbr", OCT, SLACK)

    assert db.finish(conn, old, "failed", error="late") is False

    assert full_row(conn, old)[3] == db.INTERRUPTED
    assert full_row(conn, retry)[0] == "running"
    assert db.finish(conn, retry, "succeeded", deck_id="deck-1") is True
    assert full_row(conn, retry)[:3] == ("succeeded", "started", "deck-1")


def test_finish_of_a_running_run_returns_true(conn: psycopg.Connection) -> None:
    run_id = db.start_run(conn, "mbr", OCT, SLACK)
    db.set_step(conn, run_id, "slides")

    assert db.finish(conn, run_id, "succeeded", deck_id="deck-1") is True

    assert full_row(conn, run_id)[:4] == ("succeeded", "slides", "deck-1", None)
    assert db.finish(conn, run_id, "failed", error="again") is False  # already terminal
    assert full_row(conn, run_id)[:4] == ("succeeded", "slides", "deck-1", None)


def test_finish_unknown_run_returns_false(conn: psycopg.Connection) -> None:
    assert db.finish(conn, 999, "succeeded", deck_id="x") is False
