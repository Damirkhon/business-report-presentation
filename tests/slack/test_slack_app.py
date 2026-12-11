"""slack_app.handle_message: filtering, replies, jobs per thread, concurrency (AC-3.*, AC-5.*).

No network, no Slack, no Ollama, no DB: the Slack client and the model are fakes, and the tool
layer's DB/pipeline seams (`agent.tools._query`, `pipeline.claim_run`, `pipeline.execute_run`)
are stubbed.
"""

import asyncio
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

import pytest

import pipeline
from agent.jobs import JobRunner
from agent.llm import LLM, AssistantTurn, SerializedLLM
from slack_app import (
    EMPTY_HINT,
    FAILED,
    NOT_ENABLED,
    RATE_LIMIT,
    RATE_LIMITED,
    RATE_WINDOW,
    REACTION,
    SEEN_EVENTS_TTL,
    ConversationStore,
    Deps,
    RateLimiter,
    SeenEvents,
    ThreadJobs,
    handle_message,
    no_confirm,
)
from slides import deck_url
from tests.agent.test_loop import ScriptedLLM, turn

BOT = "UBOT"
TIMEOUT = 5.0  # seconds; only reached when something is broken

# --- fakes -----------------------------------------------------------------------------


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass(frozen=True)
class Posted:
    channel: str
    thread_ts: str | None
    text: str | None


class FakeSlack:
    """Satisfies `slack_app.SlackClient`; records posts and reactions."""

    def __init__(self) -> None:
        self.posts: list[Posted] = []
        self.reactions: list[tuple[str, str, str]] = []  # (channel, name, timestamp)

    async def chat_postMessage(
        self, *, channel: str, text: str | None = None, thread_ts: str | None = None
    ) -> Any:
        self.posts.append(Posted(channel, thread_ts, text))
        return {"ok": True}

    async def reactions_add(self, *, channel: str, name: str, timestamp: str) -> Any:
        self.reactions.append((channel, name, timestamp))
        return {"ok": True}

    def texts(self) -> list[str | None]:
        return [p.text for p in self.posts]


class BrokenSlack(FakeSlack):
    """Every Slack call fails, after being recorded."""

    def __init__(self, *, post_fails: bool = True, reaction_fails: bool = True) -> None:
        super().__init__()
        self.post_fails, self.reaction_fails = post_fails, reaction_fails

    async def chat_postMessage(
        self, *, channel: str, text: str | None = None, thread_ts: str | None = None
    ) -> Any:
        await super().chat_postMessage(channel=channel, text=text, thread_ts=thread_ts)
        if self.post_fails:
            raise RuntimeError("slack down")
        return {"ok": True}

    async def reactions_add(self, *, channel: str, name: str, timestamp: str) -> Any:
        await super().reactions_add(channel=channel, name=name, timestamp=timestamp)
        if self.reaction_fails:
            raise RuntimeError("already_reacted")
        return {"ok": True}


def echo(_: int) -> AssistantTurn:
    return turn("ok")


class EchoLLM:
    """Answers each user message with `re: <text>` after yielding to the event loop."""

    def __init__(self, yields: int = 3) -> None:
        self.yields = yields
        self.requests: list[list[dict[str, Any]]] = []
        self.active = 0
        self.max_active = 0

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AssistantTurn:
        self.requests.append(list(messages))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        for _ in range(self.yields):
            await asyncio.sleep(0)
        self.active -= 1
        return turn(f"re: {messages[-1]['content']}")


def mention(
    text: str,
    *,
    event_id: str = "Ev1",
    user: str = "U1",
    channel: str = "C1",
    ts: str = "1.0",
    thread_ts: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "app_mention",
        "user": user,
        "channel": channel,
        "ts": ts,
        "text": f"<@{BOT}> {text}",
        **extra,
    }
    if thread_ts is not None:
        event["thread_ts"] = thread_ts
    return {"event_id": event_id, "event": event}


def dm(
    text: str,
    *,
    event_id: str = "EvD1",
    user: str = "U1",
    channel: str = "D1",
    ts: str = "1.0",
    thread_ts: str | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "message",
        "channel_type": "im",
        "user": user,
        "channel": channel,
        "ts": ts,
        "text": text,
    }
    if thread_ts is not None:
        event["thread_ts"] = thread_ts
    return {"event_id": event_id, "event": event}


async def never_notify(text: str) -> None:
    raise AssertionError(f"unrouted notification: {text}")


def make_deps(
    llm: LLM,
    *,
    clock: FakeClock | None = None,
    jobs: JobRunner | None = None,
    channels: frozenset[str] = frozenset({"C1", "C2"}),
) -> Deps:
    clock = clock or FakeClock()
    return Deps(
        llm=llm,
        jobs=jobs or JobRunner(notify=never_notify),
        bot_user_id=BOT,
        allowed_channels=channels,
        store=ConversationStore(clock=clock),
        limiter=RateLimiter(clock=clock),
        seen=SeenEvents(clock=clock),
    )


# --- happy path: reaction and reply in the right place ---------------------------------


async def test_mention_gets_reaction_and_reply_in_thread() -> None:
    llm = ScriptedLLM([turn("Hello there")])
    slack = FakeSlack()
    deps = make_deps(llm)

    await handle_message(mention("hi", ts="1.5"), slack, deps)

    assert slack.reactions == [("C1", REACTION, "1.5")]
    assert slack.posts == [Posted("C1", "1.5", "Hello there")]
    # The model saw the text without the bot mention.
    assert llm.requests[0][0][-1] == {"role": "user", "content": "hi"}


async def test_reply_in_existing_channel_thread_and_reaction_on_the_message() -> None:
    slack = FakeSlack()
    deps = make_deps(ScriptedLLM([turn("sure")]))

    await handle_message(mention("again", ts="9.0", thread_ts="1.0"), slack, deps)

    assert slack.reactions == [("C1", REACTION, "9.0")]
    assert slack.posts == [Posted("C1", "1.0", "sure")]


async def test_top_level_dm_answered_top_level_without_allow_list() -> None:
    slack = FakeSlack()
    deps = make_deps(ScriptedLLM([turn("hi back")]), channels=frozenset())

    await handle_message(dm("hello"), slack, deps)

    assert slack.posts == [Posted("D1", None, "hi back")]


async def test_threaded_dm_answered_in_thread() -> None:
    slack = FakeSlack()
    deps = make_deps(ScriptedLLM([turn("hi back")]))

    await handle_message(dm("hello", ts="5.0", thread_ts="2.0"), slack, deps)

    assert slack.posts == [Posted("D1", "2.0", "hi back")]


async def test_conversation_history_kept_per_thread() -> None:
    llm = EchoLLM()
    slack = FakeSlack()
    deps = make_deps(llm)

    await handle_message(mention("one", event_id="E1", ts="1.0"), slack, deps)
    await handle_message(mention("two", event_id="E2", ts="2.0", thread_ts="1.0"), slack, deps)
    await handle_message(mention("other", event_id="E3", ts="3.0"), slack, deps)

    users = [[m["content"] for m in r if m["role"] == "user"] for r in llm.requests]
    assert users == [["one"], ["one", "two"], ["other"]]


# --- AC-3.2: ignored events and allow-list ---------------------------------------------


async def test_duplicate_event_id_ignored_then_accepted_after_ttl() -> None:
    clock = FakeClock()
    llm = ScriptedLLM(forever=echo)
    slack = FakeSlack()
    deps = make_deps(llm, clock=clock)

    await handle_message(mention("hi", event_id="Ev1"), slack, deps)
    await handle_message(mention("hi", event_id="Ev1"), slack, deps)  # Slack retry
    assert llm.calls == 1
    assert len(slack.posts) == 1
    assert len(slack.reactions) == 1

    clock.advance(SEEN_EVENTS_TTL)
    await handle_message(mention("hi", event_id="Ev1"), slack, deps)
    assert llm.calls == 2


@pytest.mark.parametrize(
    "extra",
    [{"bot_id": "B1"}, {"subtype": "message_changed"}, {"subtype": "channel_join"}],
)
async def test_bot_and_subtype_messages_ignored(extra: dict[str, Any]) -> None:
    llm = ScriptedLLM()
    slack = FakeSlack()

    await handle_message(mention("hi", **extra), slack, make_deps(llm))

    assert llm.calls == 0
    assert slack.posts == []
    assert slack.reactions == []


async def test_ignored_bot_message_does_not_consume_event_id() -> None:
    llm = ScriptedLLM(forever=echo)
    slack = FakeSlack()
    deps = make_deps(llm)

    await handle_message(mention("hi", event_id="Ev1", bot_id="B1"), slack, deps)
    await handle_message(mention("hi", event_id="Ev1"), slack, deps)

    assert llm.calls == 1


async def test_channel_not_on_allow_list_gets_notice_and_agent_does_not_run() -> None:
    llm = ScriptedLLM()
    slack = FakeSlack()

    await handle_message(mention("hi", channel="C9", ts="3.0"), slack, make_deps(llm))

    assert slack.posts == [Posted("C9", "3.0", NOT_ENABLED)]
    assert slack.reactions == []
    assert llm.calls == 0


@pytest.mark.parametrize("text", ["", "   ", f"<@{BOT}|slider-agent>"])
async def test_empty_text_gets_hint(text: str) -> None:
    llm = ScriptedLLM()
    slack = FakeSlack()

    await handle_message(mention(text, ts="4.0"), slack, make_deps(llm))

    assert slack.posts == [Posted("C1", "4.0", EMPTY_HINT)]
    assert llm.calls == 0


# --- NFR-3: failures -------------------------------------------------------------------


async def test_turn_that_raises_posts_type_name_only() -> None:
    llm = ScriptedLLM(error=ValueError("secret internals at /srv/db"))
    slack = FakeSlack()
    deps = make_deps(llm)

    await handle_message(mention("hi"), slack, deps)

    assert slack.texts() == [FAILED.format("ValueError")]
    posted = slack.posts[0].text or ""
    assert "secret" not in posted
    assert "Traceback" not in posted
    # The conversation's lock is released, so the next message is handled.
    llm.error = None
    llm.turns.append(turn("fine now"))
    await handle_message(mention("again", event_id="Ev2", thread_ts="1.0", ts="2.0"), slack, deps)
    assert slack.texts()[-1] == "fine now"


async def test_reaction_failure_does_not_stop_the_turn() -> None:
    slack = BrokenSlack(post_fails=False, reaction_fails=True)

    await handle_message(mention("hi"), slack, make_deps(ScriptedLLM([turn("answer")])))

    assert slack.reactions == [("C1", REACTION, "1.0")]
    assert slack.texts() == ["answer"]


async def test_post_failure_is_not_raised() -> None:
    llm = ScriptedLLM([turn("answer")])
    slack = BrokenSlack()

    await handle_message(mention("hi"), slack, make_deps(llm))

    assert llm.calls == 1
    assert slack.texts() == ["answer"]  # attempted, failed, swallowed


async def test_notice_post_failure_is_not_raised() -> None:
    slack = BrokenSlack()
    await handle_message(mention("hi", channel="C9"), slack, make_deps(ScriptedLLM()))
    assert slack.texts() == [NOT_ENABLED]


# --- AC-3.4: rate limit ----------------------------------------------------------------


async def test_rate_limit_eleventh_message_rejected_once_then_resets() -> None:
    clock = FakeClock()
    llm = ScriptedLLM(forever=echo)
    slack = FakeSlack()
    deps = make_deps(llm, clock=clock)

    for i in range(RATE_LIMIT):
        await handle_message(mention(f"m{i}", event_id=f"E{i}", ts=f"{i}.0"), slack, deps)
        clock.advance(1)
    assert llm.calls == RATE_LIMIT
    assert slack.texts() == ["ok"] * RATE_LIMIT

    await handle_message(mention("m11", event_id="E11", ts="11.0"), slack, deps)
    assert slack.posts[-1] == Posted("C1", "11.0", RATE_LIMITED)
    await handle_message(mention("m12", event_id="E12", ts="12.0"), slack, deps)
    assert len(slack.posts) == RATE_LIMIT + 1  # the 12th posts nothing
    assert len(slack.reactions) == RATE_LIMIT
    assert llm.calls == RATE_LIMIT

    # Another user is not affected.
    await handle_message(mention("me", event_id="EU2", user="U2", ts="20.0"), slack, deps)
    assert slack.posts[-1] == Posted("C1", "20.0", "ok")

    clock.advance(RATE_WINDOW)
    await handle_message(mention("m13", event_id="E13", ts="13.0"), slack, deps)
    assert slack.posts[-1] == Posted("C1", "13.0", "ok")
    assert llm.calls == RATE_LIMIT + 2


@pytest.mark.parametrize(
    ("channel", "text", "notice"),
    [("C9", "hi", NOT_ENABLED), ("C1", "", EMPTY_HINT)],
)
async def test_rate_limit_also_stops_notices(channel: str, text: str, notice: str) -> None:
    """The limit is checked first: mentions in a disabled channel or empty mentions can't make
    the bot post without bound either."""
    clock = FakeClock()
    llm = ScriptedLLM()
    slack = FakeSlack()
    deps = make_deps(llm, clock=clock)

    for i in range(RATE_LIMIT + 1):
        msg = mention(text, event_id=f"E{i}", channel=channel, ts=f"{i}.0")
        await handle_message(msg, slack, deps)
        clock.advance(1)

    assert slack.texts() == [notice] * RATE_LIMIT + [RATE_LIMITED]
    assert slack.posts[-1] == Posted(channel, f"{RATE_LIMIT}.0", RATE_LIMITED)
    await handle_message(mention(text, event_id="Elast", channel=channel), slack, deps)
    assert len(slack.posts) == RATE_LIMIT + 1  # warned once, then silent
    assert llm.calls == 0
    assert slack.reactions == []


# --- AC-5.1: two conversations at once, model calls serialized -------------------------


async def run_two_conversations(llm: LLM) -> tuple[FakeSlack, Deps]:
    slack = FakeSlack()
    deps = make_deps(llm)
    await asyncio.wait_for(
        asyncio.gather(
            handle_message(mention("alpha", event_id="E1", channel="C1", ts="1.0"), slack, deps),
            handle_message(dm("beta", event_id="E2"), slack, deps),
        ),
        TIMEOUT,
    )
    return slack, deps


async def test_two_conversations_without_serialization_overlap() -> None:
    inner = EchoLLM()
    await run_two_conversations(inner)
    assert inner.max_active == 2  # proves the next test can fail


async def test_two_conversations_get_own_answers_and_model_calls_never_overlap() -> None:
    inner = EchoLLM()
    slack, deps = await run_two_conversations(SerializedLLM(inner))

    assert inner.max_active == 1
    assert sorted(slack.posts, key=lambda p: p.channel) == [
        Posted("C1", "1.0", "re: alpha"),
        Posted("D1", None, "re: beta"),
    ]
    alpha = deps.store.get(("C1", "1.0")).conversation.messages
    beta = deps.store.get(("D1",)).conversation.messages
    assert [m["content"] for m in alpha] == ["alpha", "re: alpha"]
    assert [m["content"] for m in beta] == ["beta", "re: beta"]


# --- AC-5.2: two messages in one conversation ------------------------------------------


async def test_two_messages_in_one_conversation_run_in_order_and_both_are_kept() -> None:
    llm = EchoLLM(yields=5)
    slack = FakeSlack()
    deps = make_deps(llm)

    await asyncio.wait_for(
        asyncio.gather(
            handle_message(dm("first", event_id="E1", ts="1.0"), slack, deps),
            handle_message(dm("second", event_id="E2", ts="2.0"), slack, deps),
        ),
        TIMEOUT,
    )

    assert llm.max_active == 1  # the conversation lock, not the model lock
    assert slack.texts() == ["re: first", "re: second"]
    # The second turn saw the first one's history.
    assert [m["content"] for m in llm.requests[1][1:]] == ["first", "re: first", "second"]
    history = deps.store.get(("D1",)).conversation.messages
    assert [m["content"] for m in history] == ["first", "re: first", "second", "re: second"]


# --- AC-3.3: job notifications go to the thread that started them ----------------------


MONTHS = {"sep": "2025-09", "oct": "2025-10"}


class GenerateLLM:
    """User message → `generate_report` for the named month; tool result → "started"."""

    def __init__(self) -> None:
        self.calls = 0

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AssistantTurn:
        self.calls += 1
        await asyncio.sleep(0)
        last = messages[-1]
        if last["role"] == "tool":
            return turn("Started; the link will be posted here.")
        month = MONTHS[last["content"]]
        args = json.dumps({"report_type": "mbr", "month": month})
        return turn(None, (f"call_{self.calls}", "generate_report", args))


@pytest.fixture
def stub_pipeline(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, date, bool]]:
    claims: list[tuple[str, date, bool]] = []

    def no_existing_deck(fn: Callable[..., Any], *args: Any) -> None:
        return None

    def claim(
        key: str, month: date, *, replace: bool = True, origin: dict[str, Any] | None = None
    ) -> pipeline.Run:
        claims.append((key, month, replace))
        return pipeline.Run(
            run_id=len(claims), report_key=key, month=month, template_id="t", replace=replace
        )

    both_running = threading.Barrier(2, timeout=TIMEOUT)

    def execute(run: pipeline.Run) -> str:
        both_running.wait()  # both runs are in flight before either finishes
        return f"deck-{run.month:%Y-%m}"

    monkeypatch.setattr("agent.tools._query", no_existing_deck)
    monkeypatch.setattr("agent.tools.pipeline.claim_run", claim)
    monkeypatch.setattr("agent.jobs.pipeline.execute_run", execute)
    return claims


async def test_job_notifications_land_in_the_thread_that_started_them(
    stub_pipeline: list[tuple[str, date, bool]],
) -> None:
    slack = FakeSlack()
    jobs = JobRunner(notify=never_notify, max_concurrent=2)
    deps = make_deps(SerializedLLM(GenerateLLM()), jobs=jobs)

    await asyncio.wait_for(
        asyncio.gather(
            handle_message(mention("sep", event_id="E1", channel="C1", ts="1.0"), slack, deps),
            handle_message(mention("oct", event_id="E2", channel="C2", ts="2.0"), slack, deps),
        ),
        TIMEOUT,
    )
    # Both runs were submitted. Not `jobs.active == 2`: the stub runs end as soon as both
    # reach the barrier, so on a slow machine they can be finished already (CI saw 0).
    assert len(stub_pipeline) == 2
    await asyncio.wait_for(jobs.wait(), TIMEOUT)

    assert sorted(m for _, m, _ in stub_pipeline) == [date(2025, 9, 1), date(2025, 10, 1)]
    assert all(replace is False for _, _, replace in stub_pipeline)  # plain request
    by_thread: dict[tuple[str, str | None], list[str | None]] = {}
    for p in slack.posts:
        by_thread.setdefault((p.channel, p.thread_ts), []).append(p.text)
    assert set(by_thread) == {("C1", "1.0"), ("C2", "2.0")}
    sep, oct_ = by_thread[("C1", "1.0")], by_thread[("C2", "2.0")]
    assert sep[0] == oct_[0] == "Started; the link will be posted here."
    assert len(sep) == len(oct_) == 2
    assert sep[1] is not None and oct_[1] is not None
    assert sep[1].startswith("✅") and "September 2025 is ready" in sep[1]
    assert deck_url("deck-2025-09") in sep[1]
    assert oct_[1].startswith("✅") and "October 2025 is ready" in oct_[1]
    assert deck_url("deck-2025-10") in oct_[1]


async def test_thread_jobs_submits_with_its_own_notify(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent.jobs.pipeline.execute_run", lambda run: f"deck-{run.run_id}")
    texts: list[str] = []

    async def notify(text: str) -> None:
        texts.append(text)

    runner = JobRunner(notify=never_notify)
    ThreadJobs(runner, notify).submit(
        pipeline.Run(run_id=3, report_key="mbr", month=date(2025, 9, 1), template_id="t")
    )
    await asyncio.wait_for(runner.wait(), TIMEOUT)

    assert len(texts) == 1
    assert deck_url("deck-3") in texts[0]


# --- no confirmation buttons yet: replacing is always declined -------------------------


async def test_no_confirm_says_no() -> None:
    assert await no_confirm("Replace the deck?") is False


async def test_regenerate_of_existing_deck_is_declined_and_nothing_claimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def existing_deck(fn: Callable[..., Any], *args: Any) -> dict[str, Any]:
        return {"deck_id": "old-deck"}

    def claim(
        key: str, month: date, *, replace: bool = True, origin: dict[str, Any] | None = None
    ) -> pipeline.Run:
        raise AssertionError("nothing may be claimed without a yes")

    monkeypatch.setattr("agent.tools._query", existing_deck)
    monkeypatch.setattr("agent.tools.pipeline.claim_run", claim)
    args = json.dumps({"report_type": "mbr", "month": "2025-09", "regenerate": True})
    llm = ScriptedLLM([turn(None, ("c1", "generate_report", args)), turn("Kept the old deck.")])
    slack = FakeSlack()
    deps = make_deps(llm)

    await handle_message(mention("redo september"), slack, deps)

    assert slack.texts() == ["Kept the old deck."]
    tool_result = json.loads(llm.requests[1][0][-1]["content"])
    assert tool_result["status"] == "declined"
    assert tool_result["deck_url"] == deck_url("old-deck")
    assert deps.jobs.active == 0
