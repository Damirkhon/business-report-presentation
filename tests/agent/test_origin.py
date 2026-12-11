"""FR-4: `ToolContext.origin` reaches `pipeline.claim_run` and never reaches the model (AC-4.1).

No Docker: the DB and the claim are the stubs from test_tools (`Env`, `FakeDB`, `FakeClaim`).
"""

import json
from datetime import date
from typing import Any

import pytest

import pipeline
from agent import tools
from agent.llm import ToolCall
from agent.tools import ToolContext
from tests.agent.test_tools import SEP, TODAY, Env, FakeDB, full_row

GEN = {"report_type": "mbr", "month": "2026-09"}
SLACK = {"transport": "slack", "channel": "C0123", "thread_ts": "1765432100.000100"}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(monkeypatch)


def with_origin(env: Env, origin: dict[str, Any] | None) -> ToolContext:
    return ToolContext(jobs=env.jobs, confirm=env.confirm, today=lambda: TODAY, origin=origin)


async def call(env: Env, ctx: ToolContext, name: str, arguments: dict[str, Any]) -> Any:
    return await tools.execute_tool(ToolCall("call_1", name, arguments), ctx)


def test_tool_context_origin_defaults_to_none(env: Env) -> None:
    assert env.ctx.origin is None


async def test_generate_passes_origin_to_claim_run(env: Env) -> None:
    result = await call(env, with_origin(env, SLACK), "generate_report", GEN)

    assert result["status"] == "started"
    assert env.claim.calls == [("mbr", SEP, False)]
    assert env.claim.origins == [SLACK]


async def test_regenerate_passes_origin_to_claim_run(env: Env) -> None:
    env.use_db(FakeDB(latest_succeeded={"deck_id": "deck-old"}))
    result = await call(
        env, with_origin(env, SLACK), "generate_report", {**GEN, "regenerate": True}
    )

    assert result["status"] == "started"
    assert env.claim.calls == [("mbr", SEP, True)]
    assert env.claim.origins == [SLACK]


async def test_generate_without_origin_claims_with_none(env: Env) -> None:
    result = await env.call("generate_report", GEN)

    assert result["status"] == "started"
    assert env.claim.origins == [None]


async def test_started_result_does_not_contain_origin(env: Env) -> None:
    result = await call(env, with_origin(env, SLACK), "generate_report", GEN)

    assert set(result) == {"report_type", "month", "status", "run_id", "note"}
    text = json.dumps(result)
    assert "origin" not in text
    assert SLACK["channel"] not in text and SLACK["thread_ts"] not in text


async def test_status_does_not_expose_origin(env: Env) -> None:
    env.use_db(FakeDB(latest_run=full_row(origin=SLACK)))
    result = await call(
        env,
        with_origin(env, SLACK),
        "get_report_status",
        {"report_type": "mbr", "month": "2026-09"},
    )

    assert result["status"] == "succeeded"
    assert "origin" not in result
    assert SLACK["channel"] not in json.dumps(result)


async def test_recent_reports_do_not_expose_origin(env: Env) -> None:
    env.use_db(FakeDB(recent_runs=[full_row(origin=SLACK), full_row(id=8, origin=None)]))
    result = await call(env, with_origin(env, SLACK), "list_recent_reports", {})

    assert len(result["reports"]) == 2
    assert all("origin" not in r for r in result["reports"])
    assert SLACK["channel"] not in json.dumps(result)


@pytest.mark.parametrize("origin", [None, SLACK])
def test_claim_helper_forwards_origin(
    monkeypatch: pytest.MonkeyPatch, origin: dict[str, Any] | None
) -> None:
    seen: list[dict[str, Any] | None] = []

    def claim_run(
        key: str, month: date, *, replace: bool = True, origin: dict[str, Any] | None = None
    ) -> pipeline.Run:
        seen.append(origin)
        return pipeline.Run(run_id=1, report_key=key, month=month, template_id="t", replace=replace)

    monkeypatch.setattr("agent.tools.pipeline.claim_run", claim_run)

    run = tools._claim("mbr", SEP, False, None, origin)

    assert run.run_id == 1
    assert seen == [origin]


def test_claim_helper_origin_defaults_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any] | None] = []

    def claim_run(
        key: str, month: date, *, replace: bool = True, origin: dict[str, Any] | None = None
    ) -> pipeline.Run:
        seen.append(origin)
        return pipeline.Run(run_id=1, report_key=key, month=month, template_id="t", replace=replace)

    monkeypatch.setattr("agent.tools.pipeline.claim_run", claim_run)

    tools._claim("mbr", SEP, False, None)

    assert seen == [None]
