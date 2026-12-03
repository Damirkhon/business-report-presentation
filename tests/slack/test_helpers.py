"""slack_app.py pure helpers and SerializedLLM (AC-3.1, AC-3.4, AC-5.1, AC-5.3).

No network, no Slack: clocks are injected, the model is a fake.
"""

import asyncio
from typing import Any

import pytest

from agent.llm import AssistantTurn, SerializedLLM
from slack_app import (
    CONVERSATION_TTL,
    RATE_LIMIT,
    RATE_WINDOW,
    SEEN_EVENTS_TTL,
    ConversationStore,
    RateLimiter,
    SeenEvents,
    allowed_channels,
    conversation_key,
    reply_thread,
    strip_mention,
)
from tests.agent.test_loop import turn


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# --- AC-3.1: mention stripping ---------------------------------------------------------


def test_strip_mention_plain_bot_id() -> None:
    assert strip_mention("<@UBOT> make a report", "UBOT") == "make a report"


def test_strip_mention_with_name_suffix() -> None:
    assert strip_mention("<@UBOT|slider-agent> make a report", "UBOT") == "make a report"


def test_strip_mention_keeps_other_users_mentions() -> None:
    text = "<@UBOT> send it to <@U2> and <@U3|bob>"
    assert strip_mention(text, "UBOT") == "send it to <@U2> and <@U3|bob>"


def test_strip_mention_collapses_whitespace_and_handles_mid_text_mentions() -> None:
    text = "  hey\n\t<@UBOT>   september\n review <@UBOT|x>  "
    assert strip_mention(text, "UBOT") == "hey september review"


def test_strip_mention_only_mention_is_empty() -> None:
    assert strip_mention("<@UBOT>", "UBOT") == ""
    assert strip_mention("   ", "UBOT") == ""


def test_strip_mention_does_not_strip_prefix_of_another_id() -> None:
    # `<@UBOTX>` is a different user; the regex must not treat it as the bot.
    assert strip_mention("<@UBOTX> hi", "UBOT") == "<@UBOTX> hi"


# --- AC-3.1: conversation keys and reply threads ---------------------------------------


def test_channel_thread_message() -> None:
    event = {"channel": "C1", "ts": "5.0", "thread_ts": "1.0"}
    assert conversation_key(event) == ("C1", "1.0")
    assert reply_thread(event) == "1.0"


def test_top_level_channel_mention_starts_a_thread() -> None:
    event = {"channel": "C1", "ts": "1.0"}
    assert conversation_key(event) == ("C1", "1.0")
    assert reply_thread(event) == "1.0"


def test_top_level_dm_is_one_conversation_answered_top_level() -> None:
    first = {"channel": "D1", "channel_type": "im", "ts": "1.0"}
    second = {"channel": "D1", "channel_type": "im", "ts": "2.0"}
    assert conversation_key(first) == conversation_key(second) == ("D1",)
    assert reply_thread(first) is None


def test_threaded_dm() -> None:
    event = {"channel": "D1", "channel_type": "im", "ts": "5.0", "thread_ts": "1.0"}
    assert conversation_key(event) == ("D1", "1.0")
    assert reply_thread(event) == "1.0"


def test_allowed_channels_parses_comma_separated_ids() -> None:
    assert allowed_channels({"SLACK_ALLOWED_CHANNELS": " C1, C2 ,,C3 "}) == {"C1", "C2", "C3"}
    assert allowed_channels({"SLACK_ALLOWED_CHANNELS": ""}) == frozenset()
    assert allowed_channels({}) == frozenset()


# --- AC-3.4: rate limiter --------------------------------------------------------------


def test_rate_limit_allows_ten_then_rejects_and_resets_after_window() -> None:
    clock = FakeClock()
    limiter = RateLimiter(clock=clock)
    for _ in range(RATE_LIMIT):
        assert limiter.allow("U1")
        clock.advance(1)
    assert not limiter.allow("U1")  # 11th within the window
    assert limiter.allow("U2")  # other users are unaffected
    clock.advance(RATE_WINDOW - RATE_LIMIT)  # first message is now exactly one window old
    assert limiter.allow("U1")
    assert not limiter.allow("U1")  # only the oldest slot freed up


def test_rejected_messages_do_not_extend_the_window() -> None:
    clock = FakeClock()
    limiter = RateLimiter(limit=2, window=100, clock=clock)
    assert limiter.allow("U1") and limiter.allow("U1")
    for _ in range(5):
        clock.advance(10)
        assert not limiter.allow("U1")
    clock.advance(50)  # 100 s after the first two, regardless of the rejected ones
    assert limiter.allow("U1")


def test_should_warn_once_per_stretch_of_rejections() -> None:
    clock = FakeClock()
    limiter = RateLimiter(limit=1, window=100, clock=clock)
    assert limiter.allow("U1")
    assert not limiter.allow("U1")
    assert limiter.should_warn("U1")
    assert not limiter.allow("U1")
    assert not limiter.should_warn("U1")
    clock.advance(100)
    assert limiter.allow("U1")  # an allowed message resets the warning
    assert not limiter.allow("U1")
    assert limiter.should_warn("U1")


# --- duplicate events ------------------------------------------------------------------


def test_seen_events_dedups_until_ttl() -> None:
    clock = FakeClock()
    seen = SeenEvents(clock=clock)
    assert seen.first_time("Ev1")
    assert not seen.first_time("Ev1")
    assert seen.first_time("Ev2")
    clock.advance(SEEN_EVENTS_TTL - 1)
    assert not seen.first_time("Ev1")
    clock.advance(1)
    assert seen.first_time("Ev1")


# --- AC-5.3: conversation store --------------------------------------------------------


def test_store_returns_same_entry_and_expires_idle_ones() -> None:
    clock = FakeClock()
    store = ConversationStore(clock=clock)
    a = store.get(("C1", "1.0"))
    a.conversation.messages.append({"role": "user", "content": "hi"})
    clock.advance(CONVERSATION_TTL - 1)
    assert store.get(("C1", "1.0")) is a  # access refreshes last_used
    clock.advance(CONVERSATION_TTL - 1)
    assert store.get(("C1", "1.0")) is a
    clock.advance(CONVERSATION_TTL)
    store.get(("D1",))  # any access drops idle entries
    assert len(store) == 1
    fresh = store.get(("C1", "1.0"))
    assert fresh is not a
    assert fresh.conversation.messages == []


def test_touch_refreshes_last_used() -> None:
    clock = FakeClock()
    store = ConversationStore(clock=clock)
    a = store.get(("C1",))
    clock.advance(CONVERSATION_TTL - 1)
    store.touch(a)
    clock.advance(CONVERSATION_TTL - 1)
    assert store.get(("C1",)) is a


async def test_store_keeps_entry_while_its_lock_is_held() -> None:
    clock = FakeClock()
    store = ConversationStore(clock=clock)
    a = store.get(("C1", "1.0"))
    async with a.lock:  # a turn is still running (e.g. awaiting a confirmation)
        clock.advance(CONVERSATION_TTL * 3)
        store.get(("C2", "2.0"))
        assert len(store) == 2
        assert store.get(("C1", "1.0")) is a
    clock.advance(CONVERSATION_TTL)
    store.get(("C2", "2.0"))
    assert len(store) == 1


# --- AC-5.1: SerializedLLM -------------------------------------------------------------


class OverlapLLM:
    """Records how many `chat` calls are in flight at once."""

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AssistantTurn:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        for _ in range(3):
            await asyncio.sleep(0)
        self.active -= 1
        return turn(f"echo {messages[-1]['content']}")


async def test_unserialized_fake_overlaps() -> None:
    inner = OverlapLLM()
    await asyncio.gather(*(inner.chat([{"content": str(i)}], []) for i in range(3)))
    assert inner.max_active == 3  # proves the serialized test below can fail


async def test_serialized_llm_lets_one_call_through_at_a_time() -> None:
    inner = OverlapLLM()
    llm = SerializedLLM(inner)
    results = await asyncio.gather(*(llm.chat([{"content": str(i)}], []) for i in range(3)))
    assert inner.max_active == 1
    assert [r.content for r in results] == ["echo 0", "echo 1", "echo 2"]


async def test_serialized_llm_releases_lock_on_error() -> None:
    class Boom:
        async def chat(
            self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
        ) -> AssistantTurn:
            raise RuntimeError("down")

    llm = SerializedLLM(Boom())
    for _ in range(2):  # a leaked lock would hang the second call
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(llm.chat([], []), 1)
