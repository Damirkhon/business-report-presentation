"""mcp_server.py: the MCP view of agent/tools.py (FR-1, FR-2, FR-4, NFR-1 of
docs/features/mcp-server/SPEC.md).

An in-memory MCP client talks to the server in both protocol eras: "legacy" negotiates the
handshake era (2025-11-25), "auto" the modern era (2026-07-28). No Docker, no network: the DB
is stubbed at `agent.tools._query`, claims at `agent.tools.pipeline.claim_run`.
"""

import json
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import pytest

import db
import mcp_server
import pipeline
from agent.jobs import JobRunner
from agent.llm import ToolCall
from agent.tools import FIRST_MONTH, TOOL_SCHEMAS, ToolContext, execute_tool
from reports import REPORTS
from slides import deck_url
from tests.mcp.fakes import (
    EXISTING,
    FINISHED,
    SEP,
    TODAY,
    FakeClaim,
    FakeDB,
    FakeJobs,
    Mode,
    call,
    connect,
    payload,
)

GEN = {"report_type": "mbr", "month": "2026-09"}


async def direct(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The same call through `execute_tool`, as the REPL and Slack make it."""

    async def no(question: str) -> bool:
        return False

    ctx = ToolContext(jobs=FakeJobs(), confirm=no, today=lambda: TODAY)
    return await execute_tool(ToolCall("direct", name, arguments), ctx)


# --- AC-1.1: the same tools ------------------------------------------------------------


async def test_list_tools_mirrors_tool_schemas(mode: Mode) -> None:
    async with connect(mode, FakeJobs()) as c:
        listed = (await c.list_tools()).tools
    expected = [s["function"] for s in TOOL_SCHEMAS]

    assert [t.name for t in listed] == [f["name"] for f in expected]
    for tool, fn in zip(listed, expected, strict=True):
        assert tool.description == fn["description"]
        assert tool.input_schema == fn["parameters"]


def test_tools_helper_builds_from_tool_schemas() -> None:
    tools = mcp_server._tools()
    assert [t.name for t in tools] == [s["function"]["name"] for s in TOOL_SCHEMAS]
    assert [t.input_schema for t in tools] == [s["function"]["parameters"] for s in TOOL_SCHEMAS]


# --- AC-1.2: calls go through execute_tool ---------------------------------------------


async def test_future_month_error_matches_execute_tool(mode: Mode, fake_db: FakeDB) -> None:
    args = {"report_type": "mbr", "month": "2027-01"}
    expected = await direct("generate_report", args)
    assert "error" in expected  # the comparison is about an error, not two successes

    result = await call(mode, "generate_report", args, FakeJobs())

    assert result.is_error is True
    assert payload(result) == expected
    assert fake_db.calls == []  # validation stopped it before any DB read


async def test_unknown_tool_is_an_error(mode: Mode) -> None:
    result = await call(mode, "drop_tables", {}, FakeJobs())

    assert result.is_error is True
    assert payload(result) == await direct("drop_tables", {})


async def test_missing_argument_is_an_error(mode: Mode, claim: FakeClaim) -> None:
    result = await call(mode, "generate_report", {"report_type": "mbr"}, FakeJobs())

    assert result.is_error is True
    assert payload(result) == await direct("generate_report", {"report_type": "mbr"})
    assert claim.calls == []


async def test_unknown_report_type_is_an_error(mode: Mode) -> None:
    args = {"report_type": "churn", "month": "2026-09"}
    result = await call(mode, "get_report_status", args, FakeJobs())

    assert result.is_error is True
    assert payload(result) == await direct("get_report_status", args)


# --- AC-1.3: the dict as JSON text, isError iff "error" --------------------------------


async def test_list_report_types_result(mode: Mode) -> None:
    result = await call(mode, "list_report_types", {}, FakeJobs())

    assert result.is_error is False
    assert payload(result) == await direct("list_report_types", {})
    assert [t["key"] for t in payload(result)["report_types"]] == list(REPORTS)


async def test_get_report_status_with_data(mode: Mode, monkeypatch: pytest.MonkeyPatch) -> None:
    row = {
        "id": 7,
        "report_type": "mbr",
        "month": SEP,
        "status": "succeeded",
        "step": "slides",
        "deck_id": "deck-abc",
        "error": None,
        "started_at": datetime(2026, 10, 1, 9, 0, tzinfo=UTC),
        "finished_at": FINISHED,
    }
    fake = FakeDB(latest_run=row)
    monkeypatch.setattr("agent.tools._query", fake)

    result = await call(mode, "get_report_status", GEN, FakeJobs())

    assert result.is_error is False
    assert payload(result) == {
        "report_type": "mbr",
        "month": "2026-09",
        "status": "succeeded",
        "step": "slides",
        "deck_url": deck_url("deck-abc"),
        "started_at": "2026-10-01T09:00:00+00:00",
        "finished_at": "2026-10-01T09:01:30+00:00",
    }
    assert fake.calls == [(db.latest_run, ("mbr", SEP))]


async def test_db_failure_is_an_error(mode: Mode, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(fn: Callable[..., Any], *args: Any) -> Any:
        raise ConnectionError("db is down")

    monkeypatch.setattr("agent.tools._query", down)
    result = await call(mode, "get_report_status", GEN, FakeJobs())

    assert result.is_error is True
    assert payload(result) == {"error": "ConnectionError: db is down"}


def test_result_helper() -> None:
    ok = mcp_server._result({"status": "started", "month": "2026-09", "note": "naïve ✅"})
    assert ok.is_error is False
    assert len(ok.content) == 1
    block = ok.content[0]
    assert block.type == "text"
    assert json.loads(block.text) == {"status": "started", "month": "2026-09", "note": "naïve ✅"}

    assert mcp_server._result({"error": "nope"}).is_error is True


# --- AC-2.1: instructions --------------------------------------------------------------


def test_instructions_name_types_and_month_range() -> None:
    text = mcp_server.instructions(TODAY)

    for r in REPORTS.values():
        assert r.title in text
        assert r.key in text
    assert "2026-12-02" in text  # today
    assert f"{FIRST_MONTH:%Y-%m}" in text
    assert '"last month" is 2026-11' in text
    assert "regenerate=true" in text
    assert "declined" in text


def test_instructions_latest_month_across_year_boundary() -> None:
    assert '"last month" is 2026-12' in mcp_server.instructions(date(2027, 1, 15))


async def test_client_sees_instructions(mode: Mode) -> None:
    async with connect(mode, FakeJobs()) as c:
        assert c.instructions == mcp_server.instructions(TODAY)


# --- no make_confirm: a deck is never replaced -----------------------------------------


async def test_regenerate_without_confirm_declines(
    mode: Mode, monkeypatch: pytest.MonkeyPatch, claim: FakeClaim, jobs: FakeJobs
) -> None:
    monkeypatch.setattr("agent.tools._query", FakeDB(latest_succeeded=EXISTING))

    result = await call(mode, "generate_report", {**GEN, "regenerate": True}, jobs)

    assert result.is_error is False
    data = payload(result)
    assert data["status"] == "declined"
    assert data["deck_url"] == deck_url("old-deck")
    assert claim.calls == []
    assert jobs.submitted == []


async def test_existing_deck_without_regenerate_is_exists(
    mode: Mode, monkeypatch: pytest.MonkeyPatch, claim: FakeClaim
) -> None:
    monkeypatch.setattr("agent.tools._query", FakeDB(latest_succeeded=EXISTING))

    result = await call(mode, "generate_report", GEN, FakeJobs())

    assert payload(result)["status"] == "exists"
    assert claim.calls == []


# --- FR-4: a started run goes to the server's JobRunner --------------------------------


async def test_started_run_is_submitted_with_mcp_note(
    mode: Mode, fake_db: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    result = await call(mode, "generate_report", GEN, jobs)

    assert result.is_error is False
    data = payload(result)
    assert data["status"] == "started"
    assert data["run_id"] == 42
    assert data["note"] == mcp_server.STARTED_NOTE  # no "posted when ready" promise over MCP
    assert claim.calls == [("mbr", SEP, False)]
    assert claim.origins == [None]  # AC-4.1: an MCP run has no origin
    assert [(r.run_id, r.report_key, r.month) for r in jobs.submitted] == [(42, "mbr", SEP)]


async def test_started_run_executes_and_logs_outcome_without_stdout(
    mode: Mode,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    fake_db: FakeDB,
    claim: FakeClaim,
) -> None:
    """AC-4.1 + NFR-1: the run finishes in the server's JobRunner, its outcome is one log
    record from `_log_outcome`, and nothing reaches stdout (it carries the protocol)."""
    executed: list[pipeline.Run] = []

    def execute_run(run: pipeline.Run) -> str:
        executed.append(run)
        return "new-deck"

    monkeypatch.setattr("agent.jobs.pipeline.execute_run", execute_run)
    caplog.set_level(logging.INFO, logger="mcp_server")
    runner = JobRunner(mcp_server._log_outcome)

    async with connect(mode, runner) as c:
        await c.list_tools()
        result = await c.call_tool("generate_report", GEN)
        assert payload(result)["status"] == "started"
        await runner.wait()

    assert [r.run_id for r in executed] == [42]
    finished = [
        r for r in caplog.records if r.name == "mcp_server" and "run finished" in r.getMessage()
    ]
    assert len(finished) == 1
    assert deck_url("new-deck") in finished[0].getMessage()
    assert capsys.readouterr().out == ""


async def test_failed_run_outcome_is_logged(
    mode: Mode,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fake_db: FakeDB,
    claim: FakeClaim,
) -> None:
    def execute_run(run: pipeline.Run) -> str:
        raise TimeoutError("slides api")

    monkeypatch.setattr("agent.jobs.pipeline.execute_run", execute_run)
    caplog.set_level(logging.INFO, logger="mcp_server")
    runner = JobRunner(mcp_server._log_outcome)

    async with connect(mode, runner) as c:
        await c.call_tool("generate_report", GEN)
        await runner.wait()

    finished = [
        r for r in caplog.records if r.name == "mcp_server" and "run finished" in r.getMessage()
    ]
    assert len(finished) == 1
    assert "TimeoutError" in finished[0].getMessage()


async def test_error_call_writes_nothing_to_stdout(
    mode: Mode, capsys: pytest.CaptureFixture[str]
) -> None:
    await call(mode, "generate_report", {"report_type": "mbr", "month": "2027-01"}, FakeJobs())
    assert capsys.readouterr().out == ""
