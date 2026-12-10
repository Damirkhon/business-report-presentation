"""Phase 8 in mcp_server.call_tool: one `mcp_call` record per tools/call (FR-6) and the
`mcp:<request id>` conversation on everything logged during the call (FR-2).

The client is opened inside each test (see tests/mcp/fakes.py). Both protocol eras.
"""

import json
import logging
from typing import Any

import mcp_types as types
import pytest

import obs
from tests.mcp.fakes import ERAS, EXISTING, FakeClaim, FakeDB, FakeJobs, Mode, call, connect

GEN = {"report_type": "mbr", "month": "2026-09"}
REGEN = {**GEN, "regenerate": True}


@pytest.fixture(autouse=True)
def capture_info(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def records(caplog: pytest.LogCaptureFixture, name: str) -> list[dict[str, Any]]:
    return [
        json.loads(obs.JsonFormatter().format(r))
        for r in caplog.records
        if getattr(r, "event", None) == name
    ]


async def test_ok_call(mode: Mode, caplog: pytest.LogCaptureFixture) -> None:
    await call(mode, "list_report_types", {}, FakeJobs())

    [record] = records(caplog, "mcp_call")
    assert record["tool"] == "list_report_types"
    assert record["protocol_version"] == ERAS[mode]
    assert record["outcome"] == "ok"
    assert isinstance(record["ms"], int)
    assert record["transport"] == "mcp"
    assert record["conversation"].startswith("mcp:")


async def test_error_call(mode: Mode, caplog: pytest.LogCaptureFixture) -> None:
    result = await call(mode, "drop_tables", {}, FakeJobs())

    assert result.is_error is True
    [record] = records(caplog, "mcp_call")
    assert (record["tool"], record["outcome"]) == ("drop_tables", "error")


async def test_records_during_the_call_carry_its_conversation(
    mode: Mode, caplog: pytest.LogCaptureFixture, fake_db: FakeDB, claim: FakeClaim
) -> None:
    jobs = FakeJobs()
    async with connect(mode, jobs) as c:
        await c.call_tool("generate_report", GEN)
        await c.call_tool("list_report_types", {})

    calls = records(caplog, "mcp_call")
    tools = records(caplog, "tool_call")
    assert [r["tool"] for r in calls] == ["generate_report", "list_report_types"]
    assert [r["tool"] for r in tools] == ["generate_report", "list_report_types"]
    for mcp_record, tool_record in zip(calls, tools, strict=True):
        assert tool_record["conversation"] == mcp_record["conversation"]
        assert tool_record["transport"] == "mcp"
    assert calls[0]["conversation"] != calls[1]["conversation"]  # one per request
    assert tools[0]["run_id"] == 42
    assert "conversation" not in obs.current()


async def test_modern_era_confirmation_logs_input_required_then_ok(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, claim: FakeClaim
) -> None:
    """2026-07-28: the first round returns InputRequiredResult, the client answers and calls
    again; each round is its own tools/call."""
    monkeypatch.setattr("agent.tools._query", FakeDB(latest_succeeded=EXISTING))

    async def yes(context: Any, params: Any) -> types.ElicitResult:
        return types.ElicitResult(action="accept", content={"replace": True})

    jobs = FakeJobs()
    async with connect("auto", jobs, confirm=True, elicitation_callback=yes) as c:
        result = await c.call_tool("generate_report", REGEN)

    assert result.is_error is False
    calls = records(caplog, "mcp_call")
    assert [r["outcome"] for r in calls] == ["input_required", "ok"]
    assert {r["protocol_version"] for r in calls} == {ERAS["auto"]}
    assert [r["outcome"] for r in records(caplog, "tool_call")] == ["input_required", "started"]
    assert len(jobs.submitted) == 1


async def test_handshake_era_confirmation_is_one_call(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, claim: FakeClaim
) -> None:
    monkeypatch.setattr("agent.tools._query", FakeDB(latest_succeeded=EXISTING))

    async def no(context: Any, params: Any) -> types.ElicitResult:
        return types.ElicitResult(action="decline")

    async with connect("legacy", FakeJobs(), confirm=True, elicitation_callback=no) as c:
        await c.call_tool("generate_report", REGEN)

    [record] = records(caplog, "mcp_call")
    assert (record["outcome"], record["protocol_version"]) == ("ok", ERAS["legacy"])
    [tool] = records(caplog, "tool_call")
    assert tool["outcome"] == "declined"
    assert tool["conversation"] == record["conversation"]
