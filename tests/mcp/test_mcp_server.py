"""mcp_server.py: the MCP view of agent/tools.py (FR-1, FR-2 of docs/features/mcp-server/SPEC.md).

An in-memory MCP client talks to the server in both protocol eras: "legacy" negotiates the
handshake era (2025-11-25), "auto" the modern era (2026-07-28). No Docker, no network: the DB
is stubbed at `agent.tools._query`, claims at `agent.tools.pipeline.claim_run`.

The client is opened inside each test, not in a yielding fixture: its anyio cancel scope must
be entered and exited in the same task, and pytest-asyncio runs fixture teardown in another.
"""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any

import pytest
from mcp import Client

import db
import mcp_server
import pipeline
from agent.jobs import JobRunner
from agent.llm import ToolCall
from agent.tools import FIRST_MONTH, TOOL_SCHEMAS, ToolContext, execute_tool
from reports import REPORTS
from slides import deck_url

TODAY = date(2026, 12, 2)
SEP = date(2026, 9, 1)
FINISHED = datetime(2026, 10, 1, 9, 1, 30, tzinfo=UTC)
EXISTING = {"id": 3, "deck_id": "old-deck", "finished_at": FINISHED}

ERAS = {"legacy": "2025-11-25", "auto": "2026-07-28"}

# --- fakes -----------------------------------------------------------------------------


class FakeJobs:
    def __init__(self) -> None:
        self.submitted: list[pipeline.Run] = []

    def submit(self, run: pipeline.Run) -> None:
        self.submitted.append(run)


class FakeDB:
    """Replaces `agent.tools._query`: dispatches on the db function it is handed."""

    def __init__(
        self,
        latest_run: dict[str, Any] | None = None,
        latest_succeeded: dict[str, Any] | None = None,
    ) -> None:
        self.results: dict[Callable[..., Any], Any] = {
            db.latest_run: latest_run,
            db.latest_succeeded: latest_succeeded,
            db.recent_runs: [],
        }
        self.calls: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []

    def __call__(self, fn: Callable[..., Any], *args: Any) -> Any:
        self.calls.append((fn, args))
        if fn not in self.results:
            raise AssertionError(f"unexpected db call {fn!r}")
        return self.results[fn]


class FakeClaim:
    def __init__(self) -> None:
        self.calls: list[tuple[str, date, bool]] = []  # (key, month, replace)

    def __call__(self, key: str, month: date, *, replace: bool = True) -> pipeline.Run:
        self.calls.append((key, month, replace))
        return pipeline.Run(
            run_id=42, report_key=key, month=month, template_id="tmpl", replace=replace
        )


@pytest.fixture(params=list(ERAS))
def mode(request: pytest.FixtureRequest) -> str:
    value: str = request.param
    return value


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> FakeDB:
    fake = FakeDB()
    monkeypatch.setattr("agent.tools._query", fake)
    return fake


@pytest.fixture
def claim(monkeypatch: pytest.MonkeyPatch) -> FakeClaim:
    fake = FakeClaim()
    monkeypatch.setattr("agent.tools.pipeline.claim_run", fake)
    return fake


@pytest.fixture
def jobs() -> FakeJobs:
    return FakeJobs()


@asynccontextmanager
async def connect(mode: str, jobs: Any) -> AsyncIterator[Client]:
    """A client connected in `mode`; asserts the era was really negotiated."""
    server = mcp_server.build_server(jobs, today=lambda: TODAY)
    async with Client(server, mode=mode) as c:  # type: ignore[arg-type]
        assert c.protocol_version == ERAS[mode]
        yield c


async def call(mode: str, name: str, arguments: dict[str, Any], jobs: Any = None) -> Any:
    async with connect(mode, jobs or FakeJobs()) as c:
        return await c.call_tool(name, arguments)


def payload(result: Any) -> dict[str, Any]:
    """The single text block of a tool result, parsed."""
    assert len(result.content) == 1
    block = result.content[0]
    assert block.type == "text"
    data = json.loads(block.text)
    assert isinstance(data, dict)
    return data


async def direct(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The same call through `execute_tool`, as the REPL and Slack make it."""

    async def no(question: str) -> bool:
        return False

    ctx = ToolContext(jobs=FakeJobs(), confirm=no, today=lambda: TODAY)
    return await execute_tool(ToolCall("direct", name, arguments), ctx)


# --- AC-1.1: the same tools ------------------------------------------------------------


async def test_list_tools_mirrors_tool_schemas(mode: str) -> None:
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


async def test_future_month_error_matches_execute_tool(mode: str, fake_db: FakeDB) -> None:
    args = {"report_type": "mbr", "month": "2027-01"}
    expected = await direct("generate_report", args)
    assert "error" in expected  # the comparison is about an error, not two successes

    result = await call(mode, "generate_report", args)

    assert result.is_error is True
    assert payload(result) == expected
    assert fake_db.calls == []  # validation stopped it before any DB read


async def test_unknown_tool_is_an_error(mode: str) -> None:
    result = await call(mode, "drop_tables", {})

    assert result.is_error is True
    assert payload(result) == await direct("drop_tables", {})


async def test_missing_argument_is_an_error(mode: str, claim: FakeClaim) -> None:
    result = await call(mode, "generate_report", {"report_type": "mbr"})

    assert result.is_error is True
    assert payload(result) == await direct("generate_report", {"report_type": "mbr"})
    assert claim.calls == []


async def test_unknown_report_type_is_an_error(mode: str) -> None:
    args = {"report_type": "churn", "month": "2026-09"}
    result = await call(mode, "get_report_status", args)

    assert result.is_error is True
    assert payload(result) == await direct("get_report_status", args)


# --- AC-1.3: the dict as JSON text, isError iff "error" --------------------------------


async def test_list_report_types_result(mode: str) -> None:
    result = await call(mode, "list_report_types", {})

    assert result.is_error is False
    assert payload(result) == await direct("list_report_types", {})
    assert [t["key"] for t in payload(result)["report_types"]] == list(REPORTS)


async def test_get_report_status_with_data(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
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

    result = await call(mode, "get_report_status", {"report_type": "mbr", "month": "2026-09"})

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


async def test_db_failure_is_an_error(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(fn: Callable[..., Any], *args: Any) -> Any:
        raise ConnectionError("db is down")

    monkeypatch.setattr("agent.tools._query", down)
    result = await call(mode, "get_report_status", {"report_type": "mbr", "month": "2026-09"})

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


async def test_client_sees_instructions(mode: str) -> None:
    async with connect(mode, FakeJobs()) as c:
        assert c.instructions == mcp_server.instructions(TODAY)


# --- no make_confirm: a deck is never replaced -----------------------------------------


async def test_regenerate_without_confirm_declines(
    mode: str, monkeypatch: pytest.MonkeyPatch, claim: FakeClaim, jobs: FakeJobs
) -> None:
    monkeypatch.setattr("agent.tools._query", FakeDB(latest_succeeded=EXISTING))
    args = {"report_type": "mbr", "month": "2026-09", "regenerate": True}

    result = await call(mode, "generate_report", args, jobs)

    assert result.is_error is False
    data = payload(result)
    assert data["status"] == "declined"
    assert data["deck_url"] == deck_url("old-deck")
    assert claim.calls == []
    assert jobs.submitted == []


async def test_existing_deck_without_regenerate_is_exists(
    mode: str, monkeypatch: pytest.MonkeyPatch, claim: FakeClaim
) -> None:
    monkeypatch.setattr("agent.tools._query", FakeDB(latest_succeeded=EXISTING))

    result = await call(mode, "generate_report", {"report_type": "mbr", "month": "2026-09"})

    assert payload(result)["status"] == "exists"
    assert claim.calls == []


# --- a started run goes to the server's JobRunner --------------------------------------


async def test_started_run_is_submitted(
    mode: str, fake_db: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    result = await call(mode, "generate_report", {"report_type": "mbr", "month": "2026-09"}, jobs)

    assert result.is_error is False
    data = payload(result)
    assert data["status"] == "started"
    assert data["run_id"] == 42
    assert claim.calls == [("mbr", SEP, False)]
    assert [(r.run_id, r.report_key, r.month) for r in jobs.submitted] == [(42, "mbr", SEP)]


async def test_started_run_executes_in_real_job_runner(
    mode: str, monkeypatch: pytest.MonkeyPatch, fake_db: FakeDB, claim: FakeClaim
) -> None:
    executed: list[pipeline.Run] = []

    def execute_run(run: pipeline.Run) -> str:
        executed.append(run)
        return "new-deck"

    monkeypatch.setattr("agent.jobs.pipeline.execute_run", execute_run)
    notes: list[str] = []

    async def notify(text: str) -> None:
        notes.append(text)

    runner = JobRunner(notify)
    async with connect(mode, runner) as c:
        result = await c.call_tool("generate_report", {"report_type": "mbr", "month": "2026-09"})
        assert payload(result)["status"] == "started"
        await runner.wait()

    assert [r.run_id for r in executed] == [42]
    assert len(notes) == 1
    assert deck_url("new-deck") in notes[0]
