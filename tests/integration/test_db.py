from datetime import date

import psycopg
import pytest

import db

pytestmark = pytest.mark.docker

OCT = date(2026, 10, 1)
SEP = date(2026, 9, 1)


def row(conn: psycopg.Connection, run_id: int) -> tuple:
    r = conn.execute(
        "SELECT status, step, deck_id, error, finished_at FROM report_runs WHERE id = %s",
        (run_id,),
    ).fetchone()
    assert r is not None
    return r


def test_start_run_records_running_row(conn: psycopg.Connection) -> None:
    run_id = db.start_run(conn, "mbr", OCT)
    status, step, deck_id, error, finished_at = row(conn, run_id)
    assert (status, step, deck_id, error, finished_at) == ("running", "started", None, None, None)


def test_second_running_claim_same_type_and_month_is_rejected(conn: psycopg.Connection) -> None:
    db.start_run(conn, "mbr", OCT)
    with pytest.raises(RuntimeError, match="mbr report for 2026-10 is already running"):
        db.start_run(conn, "mbr", OCT)
    count = conn.execute("SELECT count(*) FROM report_runs").fetchone()
    assert count == (1,)


def test_other_type_same_month_is_allowed(conn: psycopg.Connection) -> None:
    a = db.start_run(conn, "mbr", OCT)
    b = db.start_run(conn, "other", OCT)
    assert a != b


def test_same_type_other_month_is_allowed(conn: psycopg.Connection) -> None:
    db.start_run(conn, "mbr", OCT)
    db.start_run(conn, "mbr", SEP)


def test_new_claim_allowed_after_finish(conn: psycopg.Connection) -> None:
    first = db.start_run(conn, "mbr", OCT)
    db.finish(conn, first, "failed", error="boom")
    second = db.start_run(conn, "mbr", OCT)
    assert second > first


def test_stale_running_row_is_marked_failed(conn: psycopg.Connection) -> None:
    old = db.start_run(conn, "mbr", OCT)
    conn.execute(
        "UPDATE report_runs SET updated_at = now() - make_interval(mins => %s) WHERE id = %s",
        (db.STALE_MINUTES + 5, old),
    )

    new = db.start_run(conn, "mbr", OCT)  # would be "already running" without the cleanup

    status, _, _, error, finished_at = row(conn, old)
    assert status == "failed"
    assert error == "stale: no progress"
    assert finished_at is not None
    assert row(conn, new)[0] == "running"


def test_recent_running_row_is_not_stale(conn: psycopg.Connection) -> None:
    run_id = db.start_run(conn, "mbr", OCT)
    db.start_run(conn, "mbr", SEP)  # triggers the cleanup pass
    assert row(conn, run_id)[0] == "running"


def test_set_step_and_finish(conn: psycopg.Connection) -> None:
    run_id = db.start_run(conn, "mbr", OCT)
    db.set_step(conn, run_id, "insights")
    assert row(conn, run_id)[1] == "insights"

    db.finish(conn, run_id, "succeeded", deck_id="deck-1")
    status, step, deck_id, error, finished_at = row(conn, run_id)
    assert (status, step, deck_id, error) == ("succeeded", "insights", "deck-1", None)
    assert finished_at is not None


def test_latest_run_returns_newest_for_type_and_month(conn: psycopg.Connection) -> None:
    assert db.latest_run(conn, "mbr", OCT) is None

    first = db.start_run(conn, "mbr", OCT)
    db.finish(conn, first, "failed", error="boom")
    db.start_run(conn, "other", OCT)
    db.start_run(conn, "mbr", SEP)
    second = db.start_run(conn, "mbr", OCT)
    db.finish(conn, second, "succeeded", deck_id="deck-2")

    latest = db.latest_run(conn, "mbr", OCT)
    assert latest is not None
    assert latest["status"] == "succeeded"
    assert latest["deck_id"] == "deck-2"
    assert latest["error"] is None
    assert set(latest) == {"status", "step", "deck_id", "error", "started_at", "finished_at"}


def test_latest_succeeded_ignores_failed_and_running(conn: psycopg.Connection) -> None:
    assert db.latest_succeeded(conn, "mbr", OCT) is None

    ok1 = db.start_run(conn, "mbr", OCT)
    db.finish(conn, ok1, "succeeded", deck_id="deck-old")
    ok2 = db.start_run(conn, "mbr", OCT)
    db.finish(conn, ok2, "succeeded", deck_id="deck-new")
    bad = db.start_run(conn, "mbr", OCT)
    db.finish(conn, bad, "failed", error="boom")
    review = db.start_run(conn, "mbr", OCT)
    db.finish(conn, review, "needs_review", error="check")
    db.start_run(conn, "mbr", OCT)  # still running
    other = db.start_run(conn, "other", OCT)
    db.finish(conn, other, "succeeded", deck_id="deck-other")

    latest = db.latest_succeeded(conn, "mbr", OCT)
    assert latest is not None
    assert latest["id"] == ok2
    assert latest["deck_id"] == "deck-new"
    assert latest["finished_at"] is not None


def test_latest_succeeded_none_when_only_failures(conn: psycopg.Connection) -> None:
    bad = db.start_run(conn, "mbr", OCT)
    db.finish(conn, bad, "failed", error="boom")
    db.start_run(conn, "mbr", OCT)
    assert db.latest_succeeded(conn, "mbr", OCT) is None


def test_recent_runs_newest_first_with_limit(conn: psycopg.Connection) -> None:
    assert db.recent_runs(conn, 5) == []

    ids = [
        db.start_run(conn, "mbr", date(2026, m, 1))
        for m in (1, 2, 3, 4)  # different months, so all can be running
    ]
    newest = db.start_run(conn, "other", date(2026, 1, 1))

    runs = db.recent_runs(conn, 3)
    assert [r["id"] for r in runs] == [newest, ids[3], ids[2]]
    assert runs[0]["report_type"] == "other"
    assert runs[1]["month"] == date(2026, 4, 1)
    assert set(runs[0]) == {
        "id",
        "report_type",
        "month",
        "status",
        "step",
        "deck_id",
        "error",
        "started_at",
        "finished_at",
    }

    assert len(db.recent_runs(conn, 100)) == 5
