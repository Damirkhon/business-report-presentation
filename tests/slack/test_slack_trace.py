"""Phase 8 in slack_app.handle_message: `slack_event` records (FR-6) and the transport /
conversation context on everything a turn logs (FR-2, AC-2.2).

Same fakes as test_slack_app: no network, no Slack, no Ollama, no DB.
"""

import asyncio
import json
import logging
from typing import Any

import pytest

import obs
from agent.llm import AssistantTurn
from slack_app import RATE_LIMIT, handle_message
from tests.agent.test_loop import ScriptedLLM, turn
from tests.slack.test_slack_app import (
    BOT,
    EchoLLM,
    FakeClock,
    FakeSlack,
    dm,
    echo,
    make_deps,
    mention,
)

TIMEOUT = 5.0


def ctx_of(record: logging.LogRecord) -> dict[str, Any]:
    """The context fields obs's record factory put on `record`."""
    value: dict[str, Any] = getattr(record, "ctx")  # noqa: B009 - set dynamically by obs
    return value


def data_of(record: logging.LogRecord) -> dict[str, Any]:
    """A trace record's fields (`obs.event`)."""
    value: dict[str, Any] = getattr(record, "data")  # noqa: B009 - set dynamically by obs
    return value


@pytest.fixture(autouse=True)
def capture_info(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.delenv("LOG_MESSAGE_TEXT", raising=False)  # turn records carry the text


def slack_events(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [
        json.loads(obs.JsonFormatter().format(r))
        for r in caplog.records
        if getattr(r, "event", None) == "slack_event"
    ]


# --- slack_event reasons -----------------------------------------------------------------


async def test_accepted_mention(caplog: pytest.LogCaptureFixture) -> None:
    await handle_message(
        mention("hi", event_id="Ev1", user="U7", channel="C1", ts="1.5"),
        FakeSlack(),
        make_deps(ScriptedLLM([turn("hello")])),
    )

    [record] = slack_events(caplog)
    assert record["reason"] == "accepted"
    assert (record["user"], record["channel"], record["event_id"]) == ("U7", "C1", "Ev1")
    assert (record["transport"], record["conversation"]) == ("slack", "C1:1.5")


async def test_duplicate(caplog: pytest.LogCaptureFixture) -> None:
    deps = make_deps(ScriptedLLM(forever=echo))
    await handle_message(mention("hi", event_id="Ev1"), FakeSlack(), deps)
    await handle_message(mention("hi", event_id="Ev1"), FakeSlack(), deps)  # Slack retry

    assert [r["reason"] for r in slack_events(caplog)] == ["accepted", "duplicate"]
    dup = slack_events(caplog)[1]
    # FR-6: a duplicate names who and where, like every other reason.
    assert (dup["event_id"], dup["user"], dup["channel"]) == ("Ev1", "U1", "C1")
    assert (dup["transport"], dup["conversation"]) == ("slack", "C1:1.0")


async def test_rate_limited(caplog: pytest.LogCaptureFixture) -> None:
    clock = FakeClock()
    deps = make_deps(ScriptedLLM(forever=echo), clock=clock)
    for i in range(RATE_LIMIT + 1):
        await handle_message(mention(f"m{i}", event_id=f"E{i}", ts=f"{i}.0"), FakeSlack(), deps)
        clock.advance(1)

    records = slack_events(caplog)
    assert [r["reason"] for r in records] == ["accepted"] * RATE_LIMIT + ["rate_limited"]
    last = records[-1]
    assert (last["user"], last["channel"], last["conversation"]) == (
        "U1",
        "C1",
        f"C1:{RATE_LIMIT}.0",
    )


async def test_not_allowed(caplog: pytest.LogCaptureFixture) -> None:
    await handle_message(
        mention("hi", channel="C9", ts="3.0"), FakeSlack(), make_deps(ScriptedLLM())
    )

    [record] = slack_events(caplog)
    assert (record["reason"], record["user"], record["channel"]) == ("not_allowed", "U1", "C9")
    assert record["conversation"] == "C9:3.0"


@pytest.mark.parametrize("text", ["", "   ", f"<@{BOT}|slider-agent>"])
async def test_empty(caplog: pytest.LogCaptureFixture, text: str) -> None:
    await handle_message(mention(text), FakeSlack(), make_deps(ScriptedLLM()))

    [record] = slack_events(caplog)
    assert (record["reason"], record["user"], record["channel"]) == ("empty", "U1", "C1")


@pytest.mark.parametrize(
    "extra",
    [{"bot_id": "B1"}, {"subtype": "message_changed"}, {"subtype": "channel_join"}],
)
async def test_bot_and_subtype_events_are_not_logged(
    caplog: pytest.LogCaptureFixture, extra: dict[str, Any]
) -> None:
    await handle_message(mention("hi", **extra), FakeSlack(), make_deps(ScriptedLLM()))
    assert slack_events(caplog) == []


async def test_event_without_user_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    body = mention("hi")
    del body["event"]["user"]
    await handle_message(body, FakeSlack(), make_deps(ScriptedLLM()))
    assert slack_events(caplog) == []


# --- context on every record of the turn (FR-2, AC-2.2) ----------------------------------


async def test_turn_records_carry_transport_and_conversation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = ScriptedLLM([turn(None, ("c1", "list_report_types", "{}")), turn("Two types.")])

    await handle_message(
        mention("what reports?", ts="9.0", thread_ts="1.0"), FakeSlack(), make_deps(llm)
    )

    names = [getattr(r, "event", None) for r in caplog.records]
    assert {"slack_event", "tool_call", "turn"} <= set(names)
    for r in caplog.records:
        if r.name in {"slack_app", "agent.loop", "agent.tools"}:
            assert ctx_of(r)["transport"] == "slack"
            assert ctx_of(r)["conversation"] == "C1:1.0"  # the thread, not the message ts
    assert "conversation" not in obs.current()


async def test_dm_conversation_is_the_channel(caplog: pytest.LogCaptureFixture) -> None:
    await handle_message(
        dm("hello", channel="D5"), FakeSlack(), make_deps(ScriptedLLM([turn("hi")]))
    )

    [record] = [r for r in caplog.records if getattr(r, "event", None) == "turn"]
    assert ctx_of(record)["conversation"] == "D5"


async def test_concurrent_conversations_do_not_mix(caplog: pytest.LogCaptureFixture) -> None:
    """AC-2.2: two threads handled at the same time keep their own fields."""

    class Tagged(EchoLLM):
        async def chat(
            self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
        ) -> AssistantTurn:
            text = messages[-1]["content"]
            logging.getLogger("tests.slack.llm").info("model sees %s", text)
            await asyncio.sleep(0)
            return await super().chat(messages, tools)

    deps = make_deps(Tagged(yields=5))
    slack = FakeSlack()
    await asyncio.wait_for(
        asyncio.gather(
            handle_message(mention("alpha", event_id="EA", channel="C1", ts="1.0"), slack, deps),
            handle_message(mention("beta", event_id="EB", channel="C2", ts="2.0"), slack, deps),
        ),
        TIMEOUT,
    )

    expected = {"alpha": "C1:1.0", "beta": "C2:2.0"}
    seen = [r for r in caplog.records if r.name == "tests.slack.llm"]
    assert sorted(r.getMessage() for r in seen) == ["model sees alpha", "model sees beta"]
    for r in seen:
        assert ctx_of(r)["conversation"] == expected[r.getMessage().split()[-1]]
    turns = [r for r in caplog.records if getattr(r, "event", None) == "turn"]
    assert sorted((ctx_of(r)["conversation"], data_of(r)["text"]) for r in turns) == [
        ("C1:1.0", "alpha"),
        ("C2:2.0", "beta"),
    ]
    accepted = [r for r in caplog.records if getattr(r, "event", None) == "slack_event"]
    assert sorted((ctx_of(r)["conversation"], data_of(r)["channel"]) for r in accepted) == [
        ("C1:1.0", "C1"),
        ("C2:2.0", "C2"),
    ]
