import json
import logging
from datetime import date
from typing import Any

import psycopg
import pytest

import db
import obs
import pipeline
from insights import Insights, NeedsReview
from reports import REPORTS
from slides import DeckExists

pytestmark = pytest.mark.docker

OCT = date(2026, 10, 1)
TEMPLATE = "tmpl-123"
INSIGHTS = Insights(headline="h", insights=["a", "b", "c"], recommendation="r")


class Calls:
    def __init__(self) -> None:
        self.build: list[date] = []
        self.insights: list[tuple] = []
        self.deck: list[tuple] = []
        self.replace: list[bool] = []  # create_deck's `replace` keyword, per call


@pytest.fixture
def stubs(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Calls:
    """Stub every slow seam of the mbr report; tests override pieces to fail."""
    calls = Calls()
    mbr = REPORTS["mbr"]
    monkeypatch.setenv(mbr.template_env, TEMPLATE)

    def build(month: date) -> str:
        calls.build.append(month)
        return "REPORT"

    def generate_insights(facts: dict, title: str, guidance: str, year: int) -> Insights:
        calls.insights.append((facts, title, guidance, year))
        return INSIGHTS

    def create_deck(
        template_id: str,
        report_key: str,
        title: str,
        month: date,
        values: dict[str, str],
        *,
        replace: bool,  # no default: execute_run must always say whether to replace
    ) -> str:
        calls.deck.append((template_id, report_key, title, month, values))
        calls.replace.append(replace)
        return "deck-xyz"

    monkeypatch.setattr(mbr, "build", build)
    monkeypatch.setattr(mbr, "facts_for_llm", lambda report: {"facts_of": report})
    monkeypatch.setattr(mbr, "placeholder_values", lambda report, ins: {"headline": ins.headline})
    monkeypatch.setattr(pipeline, "generate_insights", generate_insights)
    monkeypatch.setattr(pipeline, "create_deck", create_deck)
    return calls


def runs(conn: psycopg.Connection) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT report_type, month, status, step, deck_id, error, finished_at "
        "FROM report_runs ORDER BY id"
    ).fetchall()


def test_run_report_succeeds_and_returns_deck_id(stubs: Calls, conn: psycopg.Connection) -> None:
    assert pipeline.run_report("mbr", OCT) == "deck-xyz"

    [(rtype, month, status, step, deck_id, error, finished_at)] = runs(conn)
    assert (rtype, month, status, step, deck_id, error) == (
        "mbr",
        OCT,
        "succeeded",
        "slides",
        "deck-xyz",
        None,
    )
    assert finished_at is not None


def test_seams_receive_expected_arguments(stubs: Calls) -> None:
    mbr = REPORTS["mbr"]
    pipeline.run_report("mbr", OCT)

    assert stubs.build == [OCT]
    assert stubs.insights == [({"facts_of": "REPORT"}, mbr.title, mbr.llm_guidance, 2026)]
    assert stubs.deck == [(TEMPLATE, "mbr", mbr.title, OCT, {"headline": "h"})]
    assert stubs.replace == [True]  # AC-1.3: the batch CLI path still replaces


def test_claim_run_returns_run_and_records_running(stubs: Calls, conn: psycopg.Connection) -> None:
    run = pipeline.claim_run("mbr", OCT)

    assert run == pipeline.Run(
        run_id=run.run_id, report_key="mbr", month=OCT, template_id=TEMPLATE, replace=True
    )
    assert runs(conn) == [("mbr", OCT, "running", "started", None, None, None)]
    assert stubs.build == []  # claiming does no slow work


def test_claim_run_records_replace_false(stubs: Calls, conn: psycopg.Connection) -> None:
    run = pipeline.claim_run("mbr", OCT, replace=False)
    assert run.replace is False
    assert runs(conn) == [("mbr", OCT, "running", "started", None, None, None)]


@pytest.mark.parametrize("replace", [True, False])
def test_execute_run_passes_replace_to_create_deck(
    stubs: Calls, conn: psycopg.Connection, replace: bool
) -> None:
    run = pipeline.claim_run("mbr", OCT, replace=replace)
    assert pipeline.execute_run(run) == "deck-xyz"
    assert stubs.replace == [replace]
    assert runs(conn)[0][2:5] == ("succeeded", "slides", "deck-xyz")


def test_deck_exists_marks_failed_and_reraises(
    stubs: Calls, conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = "A Monthly deck for October 2026 already exists; ask to regenerate it to replace it"

    def exists(*args: Any, **kwargs: Any) -> str:
        raise DeckExists(message)

    run = pipeline.claim_run("mbr", OCT, replace=False)
    with monkeypatch.context() as m:
        m.setattr(pipeline, "create_deck", exists)
        with pytest.raises(DeckExists, match="already exists"):
            pipeline.execute_run(run)

    [(_, _, status, step, deck_id, error, finished_at)] = runs(conn)
    assert (status, step, deck_id) == ("failed", "slides", None)
    assert error == repr(DeckExists(message))
    assert message in error
    assert finished_at is not None
    # the month is free again: a later run can claim it
    assert pipeline.run_report("mbr", OCT) == "deck-xyz"


def origin_of(conn: psycopg.Connection, run_id: int) -> Any:
    row = conn.execute("SELECT origin FROM report_runs WHERE id = %s", (run_id,)).fetchone()
    assert row is not None
    return row[0]


def test_claim_run_stores_origin(stubs: Calls, conn: psycopg.Connection) -> None:
    origin = {"transport": "slack", "channel": "C0123", "thread_ts": "1765432100.000100"}
    run = pipeline.claim_run("mbr", OCT, replace=False, origin=origin)
    assert origin_of(conn, run.run_id) == origin
    assert runs(conn) == [("mbr", OCT, "running", "started", None, None, None)]


def test_claim_run_without_origin_stores_null(stubs: Calls, conn: psycopg.Connection) -> None:
    run = pipeline.claim_run("mbr", OCT)
    assert origin_of(conn, run.run_id) is None


def test_run_report_stores_null_origin(stubs: Calls, conn: psycopg.Connection) -> None:
    """AC-4.1: the batch path (main.py) records no origin."""
    pipeline.run_report("mbr", OCT)
    assert conn.execute("SELECT origin FROM report_runs").fetchall() == [(None,)]


def test_claim_twice_is_already_running(stubs: Calls, conn: psycopg.Connection) -> None:
    pipeline.claim_run("mbr", OCT)
    with pytest.raises(RuntimeError, match="already running"):
        pipeline.claim_run("mbr", OCT)
    assert len(runs(conn)) == 1


def test_execute_after_claim(stubs: Calls, conn: psycopg.Connection) -> None:
    run = pipeline.claim_run("mbr", OCT)
    assert pipeline.execute_run(run) == "deck-xyz"
    assert runs(conn)[0][2:5] == ("succeeded", "slides", "deck-xyz")


@pytest.mark.parametrize(
    ("seam", "step"), [("build", "build"), ("insights", "insights"), ("deck", "slides")]
)
def test_exception_marks_failed_and_reraises(
    stubs: Calls,
    conn: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    seam: str,
    step: str,
) -> None:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise ValueError(f"{seam} exploded")

    target = {
        "build": (REPORTS["mbr"], "build"),
        "insights": (pipeline, "generate_insights"),
        "deck": (pipeline, "create_deck"),
    }[seam]
    monkeypatch.setattr(*target, boom)

    with pytest.raises(ValueError, match=f"{seam} exploded"):
        pipeline.run_report("mbr", OCT)

    [(_, _, status, recorded_step, deck_id, error, finished_at)] = runs(conn)
    assert status == "failed"
    assert recorded_step == step
    assert deck_id is None
    assert error == repr(ValueError(f"{seam} exploded"))
    assert finished_at is not None


def test_failed_error_is_truncated(
    stubs: Calls, conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(month: date) -> None:
        raise RuntimeError("x" * 5000)

    monkeypatch.setattr(REPORTS["mbr"], "build", boom)
    with pytest.raises(RuntimeError):
        pipeline.run_report("mbr", OCT)
    assert len(runs(conn)[0][5]) == 1000


def test_needs_review(
    stubs: Calls, conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(*args: Any) -> Insights:
        raise NeedsReview("LLM output failed validation")

    monkeypatch.setattr(pipeline, "generate_insights", review)

    with pytest.raises(NeedsReview):
        pipeline.run_report("mbr", OCT)

    [(_, _, status, step, deck_id, error, finished_at)] = runs(conn)
    assert (status, step, deck_id, error) == (
        "needs_review",
        "insights",
        None,
        "LLM output failed validation",
    )
    assert finished_at is not None
    assert stubs.deck == []


def test_new_claim_allowed_after_failure(
    stubs: Calls, conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(month: date) -> None:
        raise RuntimeError("bq down")

    with monkeypatch.context() as m:
        m.setattr(REPORTS["mbr"], "build", boom)
        with pytest.raises(RuntimeError):
            pipeline.run_report("mbr", OCT)

    assert pipeline.run_report("mbr", OCT) == "deck-xyz"
    assert [r[2] for r in runs(conn)] == ["failed", "succeeded"]


def test_interrupt_marks_failed_and_frees_the_month(
    stubs: Calls, conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C mid-run must not leave a `running` row blocking reruns for 30 minutes."""

    def interrupted(month: date) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(REPORTS["mbr"], "build", interrupted)
        with pytest.raises(KeyboardInterrupt):
            pipeline.run_report("mbr", OCT)

    [(_, _, status, step, _, error, finished_at)] = runs(conn)
    assert (status, step, error) == ("failed", "build", "KeyboardInterrupt()")
    assert finished_at is not None
    assert pipeline.run_report("mbr", OCT) == "deck-xyz"


def test_connection_failure_after_claim_marks_failed(
    stubs: Calls, conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the first connection of a run fails, a later one still records the failure."""
    run = pipeline.claim_run("mbr", OCT)
    real_connect = pipeline.db.connect
    attempts = 0

    def flaky_connect() -> psycopg.Connection:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise psycopg.OperationalError("connection lost")
        return real_connect()

    monkeypatch.setattr(pipeline.db, "connect", flaky_connect)
    with pytest.raises(psycopg.OperationalError):
        pipeline.execute_run(run)

    [(_, _, status, _, _, error, _)] = runs(conn)
    assert status == "failed"
    assert "connection lost" in error


def test_unknown_report_type_creates_no_row(stubs: Calls, conn: psycopg.Connection) -> None:
    with pytest.raises(ValueError, match="Unknown report type 'nope'"):
        pipeline.run_report("nope", OCT)
    assert runs(conn) == []


def test_missing_template_env_creates_no_row(
    stubs: Calls, conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MBR_TEMPLATE_ID")
    with pytest.raises(RuntimeError, match="Set MBR_TEMPLATE_ID"):
        pipeline.run_report("mbr", OCT)
    assert runs(conn) == []


def test_empty_template_env_creates_no_row(
    stubs: Calls, conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MBR_TEMPLATE_ID", "")
    with pytest.raises(RuntimeError, match="Set MBR_TEMPLATE_ID"):
        pipeline.claim_run("mbr", OCT)
    assert runs(conn) == []


def test_month_not_first_day_creates_no_row(stubs: Calls, conn: psycopg.Connection) -> None:
    with pytest.raises(ValueError, match="first day of a month"):
        pipeline.run_report("mbr", date(2026, 10, 15))
    assert runs(conn) == []
    assert stubs.build == []


# --- Phase 8: run_step / run_end trace records (AC-5.1) --------------------------------


def trace(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """The pipeline's trace records, as the JSON a log file gets."""
    return [
        json.loads(obs.JsonFormatter().format(r))
        for r in caplog.records
        if r.name == "pipeline" and getattr(r, "event", None) is not None
    ]


def test_succeeded_run_logs_steps_then_run_end(
    stubs: Calls, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    run = pipeline.claim_run("mbr", OCT)

    pipeline.execute_run(run)

    records = trace(caplog)
    assert [(r["event"], r.get("step")) for r in records] == [
        ("run_step", "build"),
        ("run_step", "insights"),
        ("run_step", "slides"),
        ("run_end", None),
    ]
    for r in records:
        assert (r["run_id"], r["report_type"], r["month"]) == (run.run_id, "mbr", "2026-10")
        assert isinstance(r["ms"], int)
    end = records[-1]
    assert (end["status"], end["deck_id"]) == ("succeeded", "deck-xyz")
    assert "error_type" not in end
    assert "run_id" not in obs.current()  # the binding ends with execute_run


def test_failed_run_logs_run_end_with_error_type_only(
    stubs: Calls, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NFR-1: the record has the exception type, never its message."""
    caplog.set_level(logging.INFO)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("password=hunter2 at db.internal")

    monkeypatch.setattr(pipeline, "generate_insights", boom)
    run = pipeline.claim_run("mbr", OCT)
    with pytest.raises(ValueError):
        pipeline.execute_run(run)

    records = trace(caplog)
    assert [(r["event"], r.get("step")) for r in records] == [
        ("run_step", "build"),
        ("run_step", "insights"),  # the step that failed is closed too
        ("run_end", None),
    ]
    end = records[-1]
    assert (end["status"], end["error_type"], end["run_id"]) == (
        "failed",
        "ValueError",
        run.run_id,
    )
    assert "deck_id" not in end
    for r in caplog.records:
        assert "hunter2" not in obs.JsonFormatter().format(r)


def test_needs_review_run_logs_run_end_needs_review(
    stubs: Calls, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO)

    def review(*args: Any) -> Insights:
        raise NeedsReview("numbers not in facts: 999")

    monkeypatch.setattr(pipeline, "generate_insights", review)
    with pytest.raises(NeedsReview):
        pipeline.run_report("mbr", OCT)

    end = trace(caplog)[-1]
    assert end["event"] == "run_end"
    assert end["status"] == "needs_review"
    assert "deck_id" not in end


def test_run_records_keep_the_callers_context(
    stubs: Calls, caplog: pytest.LogCaptureFixture
) -> None:
    """AC-2.1: a run started from a Slack turn carries that turn's transport/conversation."""
    caplog.set_level(logging.INFO)
    run = pipeline.claim_run("mbr", OCT)

    with obs.bind(transport="slack", conversation="C1:1.0"):
        pipeline.execute_run(run)

    for r in trace(caplog):
        assert (r["transport"], r["conversation"], r["run_id"]) == ("slack", "C1:1.0", run.run_id)


def test_run_end_ignores_an_exception_the_caller_is_handling(
    stubs: Calls, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression: run_end once read sys.exc_info(), which also sees the caller's handled
    exception, so a successful run called from an `except` block was logged as failed."""
    caplog.set_level(logging.INFO)
    run = pipeline.claim_run("mbr", OCT)

    try:
        raise LookupError("the caller's own, already handled")
    except LookupError:
        assert pipeline.execute_run(run) == "deck-xyz"

    (end,) = [r for r in trace(caplog) if r["event"] == "run_end"]
    assert (end["status"], end["deck_id"]) == ("succeeded", "deck-xyz")
    assert "error_type" not in end


class DBDown(Exception):
    """Stands in for psycopg.OperationalError when recording the outcome fails."""


def finish_fails_on(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    real = pipeline._finish

    def finish(run: pipeline.Run, st: str, **kwargs: Any) -> None:
        if st == status:
            raise DBDown("connection to db.internal refused")
        real(run, st, **kwargs)

    monkeypatch.setattr(pipeline, "_finish", finish)


def test_run_end_is_failed_when_recording_success_fails(
    stubs: Calls, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What propagates decides run_end: the deck exists, but the run didn't succeed."""
    caplog.set_level(logging.INFO)
    finish_fails_on(monkeypatch, "succeeded")
    run = pipeline.claim_run("mbr", OCT)

    with pytest.raises(DBDown):
        pipeline.execute_run(run)

    end = trace(caplog)[-1]
    assert end["event"] == "run_end"
    assert (end["status"], end["error_type"], end["run_id"]) == ("failed", "DBDown", run.run_id)
    assert "deck_id" not in end
    assert [r for r in trace(caplog) if r["event"] == "run_end"] == [end]


def test_run_end_is_failed_when_recording_needs_review_fails(
    stubs: Calls, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO)

    def review(*args: Any) -> Insights:
        raise NeedsReview("numbers not in facts: 999")

    monkeypatch.setattr(pipeline, "generate_insights", review)
    finish_fails_on(monkeypatch, "needs_review")
    run = pipeline.claim_run("mbr", OCT)

    with pytest.raises(DBDown):
        pipeline.execute_run(run)

    end = trace(caplog)[-1]
    assert (end["event"], end["status"], end["error_type"]) == ("run_end", "failed", "DBDown")
    for r in caplog.records:
        assert "db.internal" not in obs.JsonFormatter().format(r)


def test_execute_run_after_interrupt_keeps_failed_and_warns(
    stubs: Calls, conn: psycopg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """The run's thread outlived a restart: its late outcome is dropped, with a warning."""
    run = pipeline.claim_run(
        "mbr", OCT, origin={"transport": "slack", "channel": "C1", "thread_ts": "1.0"}
    )
    db.interrupt_runs(conn, "slack")

    assert pipeline.execute_run(run) == "deck-xyz"

    [(_, _, status, step, deck_id, error, _)] = runs(conn)
    assert (status, step, deck_id, error) == ("failed", "started", None, db.INTERRUPTED)
    [warning] = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "no longer running" in r.getMessage()
    ]
    assert str(run.run_id) in warning.getMessage() and "succeeded" in warning.getMessage()


def test_finish_of_a_running_run_does_not_warn(
    stubs: Calls, caplog: pytest.LogCaptureFixture
) -> None:
    pipeline.run_report("mbr", OCT)
    assert not [r for r in caplog.records if "no longer running" in r.getMessage()]
