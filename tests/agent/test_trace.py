"""Phase 8 trace records from agent/: `tool_call` (FR-3, AC-3.1), `turn` (FR-4, AC-4.1,
AC-4.2) and the run context `JobRunner` binds (FR-2, AC-2.1).

No Docker, no network: the DB and claims are stubbed as in test_tools (`Env`), the model is
the `ScriptedLLM` from test_loop, and `pipeline.execute_run` is stubbed where agent.jobs
looks it up. Records are read from `caplog` and checked through `obs.JsonFormatter`.
"""

import asyncio
import json
import logging
from datetime import date
from typing import Any

import httpx2
import openai
import pytest

import obs
import pipeline
from agent.jobs import JobRunner
from agent.llm import ToolCall
from agent.loop import (
    EMPTY_REPLY,
    MAX_STEPS,
    MODEL_UNAVAILABLE_REPLY,
    STEP_LIMIT_REPLY,
    Conversation,
    run_agent,
)
from agent.tools import HANDLERS, ConfirmationRequired, ToolContext, execute_tool, short
from tests.agent.test_loop import ScriptedLLM, turn
from tests.agent.test_tools import EXISTING, GEN, TODAY, Env, FakeClaim, FakeDB

TIMEOUT = 5.0  # seconds; only reached when something is broken


@pytest.fixture(autouse=True)
def capture_info(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(monkeypatch)


def events(caplog: pytest.LogCaptureFixture, name: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == name]


def one(caplog: pytest.LogCaptureFixture, name: str) -> dict[str, Any]:
    """The single `name` record, as the JSON a log file gets."""
    [record] = events(caplog, name)
    data = json.loads(obs.JsonFormatter().format(record))
    assert isinstance(data, dict)
    return data


# --- tool_call: one record per call on every path (AC-3.1) -------------------------------


async def test_tool_call_success_without_status_is_ok(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    result = await env.call("list_report_types", {})

    assert "error" not in result
    record = one(caplog, "tool_call")
    assert record["tool"] == "list_report_types"
    assert record["args"] == {}
    assert record["outcome"] == "ok"
    assert isinstance(record["ms"], int)
    assert "error" not in record
    assert "run_id" not in record


async def test_tool_call_started_run_records_status_and_run_id(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    result = await env.call("generate_report", GEN)

    assert result["status"] == "started"
    record = one(caplog, "tool_call")
    assert record["tool"] == "generate_report"
    assert record["args"] == GEN
    assert record["outcome"] == "started"
    assert record["run_id"] == 42
    assert "error" not in record


async def test_tool_call_exists_status(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    env.use_db(FakeDB(latest_succeeded=EXISTING))
    await env.call("generate_report", GEN)
    assert one(caplog, "tool_call")["outcome"] == "exists"


async def test_tool_call_tool_error(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    args = {"report_type": "mbr", "month": "2027-01"}  # not a complete month yet
    result = await env.call("generate_report", args)

    record = one(caplog, "tool_call")
    assert record["outcome"] == "error"
    assert record["error"] == result["error"]
    assert record["args"] == args


async def test_tool_call_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env = Env(monkeypatch)
    env.claim = FakeClaim(error=RuntimeError("db down"))
    monkeypatch.setattr("agent.tools.pipeline.claim_run", env.claim)

    result = await env.call("generate_report", GEN)

    record = one(caplog, "tool_call")
    assert record["outcome"] == "error"
    assert record["error"] == result["error"] == short("RuntimeError: db down")
    assert "run_id" not in record


async def test_tool_call_invalid_arguments(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    result = await env.call("generate_report", {"report_type": "mbr", "colour": "red"})

    record = one(caplog, "tool_call")
    assert record["outcome"] == "error"
    assert record["error"] == result["error"]
    assert "invalid arguments" in record["error"]


async def test_tool_call_unreadable_arguments(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    call = ToolCall("c1", "generate_report", None, "Expecting value: line 1 column 1")
    result = await execute_tool(call, env.ctx)

    record = one(caplog, "tool_call")
    assert record["outcome"] == "error"
    assert record["error"] == result["error"]
    assert "args" not in record  # None is dropped


async def test_tool_call_unknown_tool(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    result = await env.call("drop_tables", {"really": True})

    record = one(caplog, "tool_call")
    assert record["tool"] == "drop_tables"
    assert record["args"] == {"really": True}
    assert record["outcome"] == "error"
    assert record["error"] == result["error"]


async def test_tool_call_confirmation_required_is_input_required_and_reraised(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.use_db(FakeDB(latest_succeeded=EXISTING))

    async def ask_later(question: str) -> bool:
        raise ConfirmationRequired(question)

    ctx = ToolContext(jobs=env.jobs, confirm=ask_later, today=lambda: TODAY)
    call = ToolCall("c1", "generate_report", {**GEN, "regenerate": True})

    with pytest.raises(ConfirmationRequired):
        await execute_tool(call, ctx)

    record = one(caplog, "tool_call")
    assert record["outcome"] == "input_required"
    assert "error" not in record
    assert env.claim.calls == []


async def test_tool_call_keyboard_interrupt_in_a_handler_logs_error(
    env: Env, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a BaseException that isn't cancellation used to be logged as "cancelled"."""

    async def interrupted(ctx: ToolContext) -> dict[str, Any]:
        raise KeyboardInterrupt

    monkeypatch.setitem(HANDLERS, "list_report_types", interrupted)

    with pytest.raises(KeyboardInterrupt):
        await env.call("list_report_types", {})

    record = one(caplog, "tool_call")
    assert record["outcome"] == "error"
    assert "error" not in record  # no result to take an error text from


async def test_tool_call_system_exit_escaping_logs_error(
    env: Env, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exits(call: ToolCall, ctx: ToolContext) -> dict[str, Any]:
        raise SystemExit(3)

    monkeypatch.setattr("agent.tools._execute", exits)

    with pytest.raises(SystemExit):
        await env.call("generate_report", GEN)

    assert one(caplog, "tool_call")["outcome"] == "error"


async def test_tool_call_cancelled_error_raised_inside_logs_cancelled(
    env: Env, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled(call: ToolCall, ctx: ToolContext) -> dict[str, Any]:
        raise asyncio.CancelledError

    monkeypatch.setattr("agent.tools._execute", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await env.call("list_report_types", {})

    assert one(caplog, "tool_call")["outcome"] == "cancelled"


async def test_tool_call_cancelled_still_logs(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    env.use_db(FakeDB(latest_succeeded=EXISTING))
    asked = asyncio.Event()

    async def wait_forever(question: str) -> bool:
        asked.set()
        await asyncio.Event().wait()
        return True

    ctx = ToolContext(jobs=env.jobs, confirm=wait_forever, today=lambda: TODAY)
    task = asyncio.create_task(
        execute_tool(ToolCall("c1", "generate_report", {**GEN, "regenerate": True}), ctx)
    )
    await asyncio.wait_for(asked.wait(), TIMEOUT)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert one(caplog, "tool_call")["outcome"] == "cancelled"


async def test_tool_call_carries_the_bound_context(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    with obs.bind(transport="slack", conversation="C1:1.0"):
        await env.call("list_report_types", {})

    record = one(caplog, "tool_call")
    assert (record["transport"], record["conversation"]) == ("slack", "C1:1.0")


# --- turn (AC-4.1, AC-4.2) ---------------------------------------------------------------

USER_TEXT = "Please make the zebra-crossing report for September " + "please " * 40
MODEL_TEXT = "Sure, the giraffe deck for September is on its way " + "really " * 40


def generate_then_reply() -> ScriptedLLM:
    return ScriptedLLM([turn(None, ("c1", "generate_report", json.dumps(GEN))), turn(MODEL_TEXT)])


async def test_turn_record_after_generate_and_reply(
    env: Env, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOG_MESSAGE_TEXT", raising=False)

    reply = await run_agent(Conversation(), USER_TEXT, env.ctx, generate_then_reply())

    assert reply == MODEL_TEXT.strip()
    record = one(caplog, "turn")
    assert record["steps"] == 2
    assert record["tools"] == ["generate_report"]
    assert record["outcome"] == "reply"
    assert record["text"] == obs.truncate(USER_TEXT)
    assert record["reply"] == obs.truncate(MODEL_TEXT.strip())
    assert len(record["text"]) == obs.TRACE_TEXT_CHARS
    assert record["text"].endswith("…")
    assert isinstance(record["model_ms"], int)
    assert record["ms"] >= record["model_ms"]
    assert "text_len" not in record
    assert len(events(caplog, "tool_call")) == 1
    assert one(caplog, "tool_call")["run_id"] == 42


async def test_no_message_text_anywhere_with_flag_off(
    env: Env, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4.1: with LOG_MESSAGE_TEXT=0 neither the user's nor the model's text is logged."""
    monkeypatch.setenv("LOG_MESSAGE_TEXT", "0")
    caplog.set_level(logging.DEBUG)

    await run_agent(Conversation(), USER_TEXT, env.ctx, generate_then_reply())

    record = one(caplog, "turn")
    assert record["text_len"] == len(USER_TEXT)
    assert record["reply_len"] == len(MODEL_TEXT.strip())
    assert "text" not in record
    assert "reply" not in record
    for r in caplog.records:
        line = obs.JsonFormatter().format(r)
        for secret in ("zebra", "giraffe"):
            assert secret not in line
            assert secret not in r.getMessage()


async def test_turn_step_limit(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    llm = ScriptedLLM(forever=lambda n: turn(None, (f"c{n}", "list_report_types", "{}")))

    assert await run_agent(Conversation(), "loop", env.ctx, llm) == STEP_LIMIT_REPLY

    record = one(caplog, "turn")
    assert record["outcome"] == "step_limit"
    assert record["steps"] == MAX_STEPS
    assert record["tools"] == ["list_report_types"] * MAX_STEPS
    assert len(events(caplog, "tool_call")) == MAX_STEPS


async def test_turn_model_unavailable(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    llm = ScriptedLLM(error=openai.APITimeoutError(request=httpx2.Request("POST", "http://x")))

    assert await run_agent(Conversation(), "hi", env.ctx, llm) == MODEL_UNAVAILABLE_REPLY

    record = one(caplog, "turn")
    assert record["outcome"] == "model_unavailable"
    assert record["steps"] == 1
    assert record["tools"] == []


@pytest.mark.parametrize("content", [None, "  \n"])
async def test_turn_empty(env: Env, caplog: pytest.LogCaptureFixture, content: str | None) -> None:
    assert await run_agent(Conversation(), "?", env.ctx, ScriptedLLM([turn(content)])) == (
        EMPTY_REPLY
    )
    record = one(caplog, "turn")
    assert record["outcome"] == "empty"
    assert record["steps"] == 1


async def test_turn_that_raises_still_logs_error_then_propagates(
    env: Env, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4.2: a bug (not an API error) still leaves its turn record."""
    monkeypatch.delenv("LOG_MESSAGE_TEXT", raising=False)

    with pytest.raises(ValueError, match="bug"):
        await run_agent(Conversation(), "hi", env.ctx, ScriptedLLM(error=ValueError("bug")))

    record = one(caplog, "turn")
    assert record["outcome"] == "error"
    assert record["steps"] == 1
    assert record["text"] == "hi"
    assert "reply" not in record


async def test_cancelled_turn_logs_cancelled(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    started = asyncio.Event()

    class Hangs(ScriptedLLM):
        async def chat(self, messages: Any, tools: Any) -> Any:
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(run_agent(Conversation(), "hi", env.ctx, Hangs()))
    await asyncio.wait_for(started.wait(), TIMEOUT)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert one(caplog, "turn")["outcome"] == "cancelled"


# --- JobRunner binds the run's fields (FR-2, AC-2.1) -------------------------------------

SEP = date(2026, 9, 1)
RUN = pipeline.Run(run_id=20, report_key="mbr", month=SEP, template_id="tmpl")
RUN_FIELDS = {"run_id": 20, "report_type": "mbr", "month": "2026-09"}

job_log = logging.getLogger("tests.trace.job")


def test_run_fields() -> None:
    assert pipeline.run_fields(RUN) == RUN_FIELDS


async def test_records_during_a_run_carry_run_and_submitter_fields(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A record logged in the worker thread carries the run's fields, plus the transport
    and conversation of the turn that submitted it, even after that turn's scope ended."""

    def execute(run: pipeline.Run) -> str:
        job_log.info("working on %s", run.run_id)
        return "deck-1"

    monkeypatch.setattr("agent.jobs.pipeline.execute_run", execute)
    notes: list[str] = []

    async def notify(text: str) -> None:
        job_log.info("notifying")
        notes.append(text)

    runner = JobRunner(notify)
    with obs.bind(transport="slack", conversation="C1:1.0"):
        runner.submit(RUN)
    await asyncio.wait_for(runner.wait(), TIMEOUT)

    working, notifying = [r for r in caplog.records if r.name == job_log.name]
    for record in (working, notifying):
        assert obs.record_context(record) == {
            "transport": "slack",
            "conversation": "C1:1.0",
            **RUN_FIELDS,
        }
    assert len(notes) == 1
    assert "run_id" not in obs.current()


async def test_failure_and_notification_failure_records_carry_run_fields(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def execute(run: pipeline.Run) -> str:
        raise RuntimeError("bq down")

    async def broken_notify(text: str) -> None:
        raise RuntimeError("slack down")

    monkeypatch.setattr("agent.jobs.pipeline.execute_run", execute)
    runner = JobRunner(broken_notify)
    runner.submit(RUN)  # outside any scope: the fields come from JobRunner itself
    await asyncio.wait_for(runner.wait(), TIMEOUT)

    records = [r for r in caplog.records if r.name == "agent.jobs"]
    assert [r.levelno for r in records] == [logging.WARNING, logging.ERROR]
    for record in records:
        assert {k: obs.record_context(record)[k] for k in RUN_FIELDS} == RUN_FIELDS
