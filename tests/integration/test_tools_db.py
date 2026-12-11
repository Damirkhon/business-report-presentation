"""agent/tools.py against real Postgres: real `_query`, real `db`, real `pipeline.claim_run`.

Nothing executes: jobs go to a fake runner, so no BigQuery/LLM/Slides is reached.
"""

from datetime import date
from typing import Any

import psycopg
import pytest

import db
import pipeline
from agent.llm import ToolCall
from agent.tools import ToolContext, execute_tool
from reports import REPORTS
from slides import deck_url

pytestmark = pytest.mark.docker

SEP = date(2026, 9, 1)
TODAY = date(2026, 12, 2)


class FakeJobs:
    def __init__(self) -> None:
        self.submitted: list[pipeline.Run] = []

    def submit(self, run: pipeline.Run) -> None:
        self.submitted.append(run)


class FakeConfirm:
    def __init__(self) -> None:
        self.questions: list[str] = []

    async def __call__(self, question: str) -> bool:
        self.questions.append(question)
        return True


class Agent:
    def __init__(self) -> None:
        self.jobs = FakeJobs()
        self.confirm = FakeConfirm()
        self.ctx = ToolContext(jobs=self.jobs, confirm=self.confirm, today=lambda: TODAY)

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return await execute_tool(ToolCall("call_1", name, arguments), self.ctx)


@pytest.fixture
def agent(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Agent:
    monkeypatch.setenv(REPORTS["mbr"].template_env, "tmpl-123")
    return Agent()


def count_rows(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(*) FROM report_runs").fetchone()
    assert row is not None
    return int(row[0])


def succeeded_run(conn: psycopg.Connection, report_type: str, month: date, deck: str) -> int:
    run_id = db.start_run(conn, report_type, month)
    db.finish(conn, run_id, "succeeded", deck_id=deck)
    return run_id


async def test_status_never_run(agent: Agent) -> None:
    result = await agent.call("get_report_status", {"report_type": "mbr", "month": "2026-09"})
    assert result == {"report_type": "mbr", "month": "2026-09", "status": "never_run"}


async def test_status_of_succeeded_run(agent: Agent, conn: psycopg.Connection) -> None:
    succeeded_run(conn, "mbr", SEP, "deck-1")
    result = await agent.call("get_report_status", {"report_type": "mbr", "month": "2026-09"})
    assert result["status"] == "succeeded"
    assert result["deck_url"] == deck_url("deck-1")
    assert "deck_id" not in result
    assert isinstance(result["started_at"], str)
    assert isinstance(result["finished_at"], str)


async def test_list_recent_reports(agent: Agent, conn: psycopg.Connection) -> None:
    succeeded_run(conn, "mbr", date(2026, 8, 1), "deck-aug")
    failed = db.start_run(conn, "mbr", SEP)
    db.finish(conn, failed, "failed", error="boom")

    result = await agent.call("list_recent_reports", {"limit": 0})
    assert [(r["month"], r["status"]) for r in result["reports"]] == [("2026-09", "failed")]

    result = await agent.call("list_recent_reports", {})
    reports = result["reports"]
    assert [(r["month"], r["status"]) for r in reports] == [
        ("2026-09", "failed"),
        ("2026-08", "succeeded"),
    ]
    assert reports[0]["error"] == "boom"
    assert reports[1]["deck_url"] == deck_url("deck-aug")
    assert all("deck_id" not in r and "id" not in r for r in reports)


async def test_generate_existing_creates_no_row(agent: Agent, conn: psycopg.Connection) -> None:
    succeeded_run(conn, "mbr", SEP, "deck-1")
    result = await agent.call("generate_report", {"report_type": "mbr", "month": "2026-09"})
    assert result["status"] == "exists"
    assert result["deck_url"] == deck_url("deck-1")
    assert count_rows(conn) == 1
    assert agent.jobs.submitted == []


async def test_generate_starts_then_second_is_already_running(
    agent: Agent, conn: psycopg.Connection
) -> None:
    first = await agent.call("generate_report", {"report_type": "mbr", "month": "2026-09"})
    assert first["status"] == "started"
    assert [r.run_id for r in agent.jobs.submitted] == [first["run_id"]]
    assert agent.jobs.submitted[0].template_id == "tmpl-123"
    row = db.latest_run(conn, "mbr", SEP)
    assert row is not None and row["status"] == "running"

    second = await agent.call("generate_report", {"report_type": "mbr", "month": "2026-09"})
    assert set(second) == {"error"}
    assert "already running" in second["error"]
    assert len(agent.jobs.submitted) == 1
    assert count_rows(conn) == 1


async def test_generate_without_template_id_creates_no_row(
    agent: Agent, conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(REPORTS["mbr"].template_env)
    result = await agent.call("generate_report", {"report_type": "mbr", "month": "2026-09"})
    assert "MBR_TEMPLATE_ID" in result["error"]
    assert count_rows(conn) == 0
    assert agent.jobs.submitted == []


# --- Phase 9: origin (AC-4.1) --------------------------------------------------------------

SLACK = {"transport": "slack", "channel": "C0123", "thread_ts": "1765432100.000100"}


async def test_generate_stores_context_origin_and_tools_never_show_it(
    agent: Agent, conn: psycopg.Connection
) -> None:
    agent.ctx = ToolContext(
        jobs=agent.jobs, confirm=agent.confirm, today=lambda: TODAY, origin=SLACK
    )
    started = await agent.call("generate_report", {"report_type": "mbr", "month": "2026-09"})
    assert started["status"] == "started"
    assert "origin" not in started
    row = conn.execute("SELECT origin FROM report_runs WHERE id = %s", (started["run_id"],))
    assert row.fetchone() == (SLACK,)

    status = await agent.call("get_report_status", {"report_type": "mbr", "month": "2026-09"})
    recent = await agent.call("list_recent_reports", {})
    assert status["status"] == "running"
    assert "origin" not in status
    assert len(recent["reports"]) == 1
    assert "origin" not in recent["reports"][0]


async def test_generate_without_origin_stores_null(agent: Agent, conn: psycopg.Connection) -> None:
    started = await agent.call("generate_report", {"report_type": "mbr", "month": "2026-09"})
    row = conn.execute("SELECT origin FROM report_runs WHERE id = %s", (started["run_id"],))
    assert row.fetchone() == (None,)
