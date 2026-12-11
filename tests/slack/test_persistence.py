"""Phase 9 in slack_app: conversations restored after a restart (FR-2), retention (FR-3), run
origins (FR-4) and the startup notice for interrupted runs (FR-5), plus their trace events.

No Docker: the `ConversationRepo` is an in-memory fake; Slack, the model and the pipeline are
the fakes from test_slack_app.
"""

import asyncio
import copy
import json
import logging
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pytest

import obs
import pipeline
import slack_app
from agent.jobs import JobRunner
from agent.llm import LLM
from agent.loop import MAX_HISTORY
from slack_app import (
    CONVERSATION_RETENTION_DAYS,
    FAILED,
    INTERRUPTED_NOTICE,
    ConversationStore,
    Deps,
    handle_message,
    purge_forever,
    recover,
    storage_key,
)
from tests.agent.test_loop import ScriptedLLM, turn
from tests.slack.test_slack_app import (
    EchoLLM,
    FakeClock,
    FakeSlack,
    Posted,
    dm,
    make_deps,
    mention,
    never_notify,
)

TIMEOUT = 5.0  # seconds; only reached when something is broken
RETENTION = timedelta(days=CONVERSATION_RETENTION_DAYS)
THREAD = "slack:C1:1.0"  # storage key of mention(..., channel="C1", ts="1.0")

# --- fakes ---------------------------------------------------------------------------------


class FakeRepo:
    """Satisfies `slack_app.ConversationRepo`; stores deep copies, like a real database."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data: dict[str, Any] = copy.deepcopy(data or {})
        self.loads: list[str] = []
        self.saves: list[tuple[str, list[dict[str, Any]]]] = []
        self.purges: list[timedelta] = []
        self.load_error: Exception | None = None
        self.save_error: Exception | None = None
        self.purge_errors: list[Exception] = []  # raised by the next purges, one each
        self.purge_result = 0
        self.load_gate: asyncio.Event | None = None  # load waits for it when set
        self.save_gate: asyncio.Event | None = None  # save waits for it when set

    async def load(self, key: str) -> list[dict[str, Any]] | None:
        self.loads.append(key)
        if self.load_gate is not None:
            await self.load_gate.wait()
        if self.load_error is not None:
            raise self.load_error
        value: list[dict[str, Any]] | None = copy.deepcopy(self.data.get(key))
        return value

    async def save(self, key: str, messages: list[dict[str, Any]]) -> None:
        self.saves.append((key, copy.deepcopy(messages)))
        if self.save_gate is not None:
            await self.save_gate.wait()
        if self.save_error is not None:
            raise self.save_error
        self.data[key] = copy.deepcopy(messages)

    async def purge(self, older_than: timedelta) -> int:
        self.purges.append(older_than)
        if self.purge_errors:
            raise self.purge_errors.pop(0)
        return self.purge_result


def repo_deps(
    llm: LLM,
    repo: FakeRepo,
    *,
    clock: FakeClock | None = None,
    jobs: JobRunner | None = None,
) -> Deps:
    """Like `make_deps`, but the conversation store is backed by `repo` (a "process")."""
    clock = clock or FakeClock()
    deps = make_deps(llm, clock=clock, jobs=jobs)
    deps.store = ConversationStore(repo, clock=clock)
    return deps


def user_texts(messages: list[dict[str, Any]]) -> list[str]:
    return [m["content"] for m in messages if m["role"] == "user"]


def events(caplog: pytest.LogCaptureFixture, name: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == name]


def data_of(record: logging.LogRecord) -> dict[str, Any]:
    value: dict[str, Any] = getattr(record, "data")  # noqa: B009 - set dynamically by obs
    return value


def warnings(caplog: pytest.LogCaptureFixture, text: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.WARNING and text in r.getMessage()]


@pytest.fixture(autouse=True)
def capture_info(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


class Claims:
    def __init__(self) -> None:
        self.calls: list[tuple[str, date, bool]] = []
        self.origins: list[dict[str, Any] | None] = []


@pytest.fixture
def claims(monkeypatch: pytest.MonkeyPatch) -> Claims:
    """No deck on record; claims recorded with their origin; runs finish at once."""
    recorded = Claims()

    def no_deck(fn: Callable[..., Any], *args: Any) -> None:
        return None

    def claim(
        key: str, month: date, *, replace: bool = True, origin: dict[str, Any] | None = None
    ) -> pipeline.Run:
        recorded.calls.append((key, month, replace))
        recorded.origins.append(origin)
        return pipeline.Run(
            run_id=len(recorded.calls), report_key=key, month=month, template_id="t"
        )

    monkeypatch.setattr("agent.tools._query", no_deck)
    monkeypatch.setattr("agent.tools.pipeline.claim_run", claim)
    monkeypatch.setattr("agent.jobs.pipeline.execute_run", lambda run: f"deck-{run.run_id}")
    return recorded


def generate(month: str, call_id: str = "c1") -> Any:
    args = json.dumps({"report_type": "mbr", "month": month})
    return turn(None, (call_id, "generate_report", args))


# --- storage keys (AC-2.2) -------------------------------------------------------------------


def test_storage_key_format() -> None:
    assert storage_key(("C0123", "1765432100.000100")) == "slack:C0123:1765432100.000100"
    assert storage_key(("D1",)) == "slack:D1"
    assert storage_key(("D1", "2.0")) == "slack:D1:2.0"


@pytest.mark.parametrize(
    ("body", "key"),
    [
        (mention("hi", channel="C2", ts="7.0"), "slack:C2:7.0"),
        (mention("hi", channel="C2", ts="8.0", thread_ts="7.0"), "slack:C2:7.0"),
        (dm("hi", channel="D1", ts="3.0"), "slack:D1"),  # the whole DM
        (dm("hi", channel="D1", ts="3.0", thread_ts="2.0"), "slack:D1:2.0"),  # the DM's thread
    ],
)
async def test_turn_is_loaded_and_saved_under_its_storage_key(
    body: dict[str, Any], key: str
) -> None:
    repo = FakeRepo()
    await handle_message(body, FakeSlack(), repo_deps(ScriptedLLM([turn("ok")]), repo))

    assert repo.loads == [key]
    assert [k for k, _ in repo.saves] == [key]
    assert repo.saves[0][1] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "ok"},
    ]


# --- AC-2.1: a restart keeps the thread --------------------------------------------------


async def test_history_survives_a_restart(claims: Claims) -> None:
    repo = FakeRepo()
    slack = FakeSlack()
    jobs = JobRunner(notify=never_notify)
    llm1 = ScriptedLLM([generate("2025-10"), turn("Started; the link will be posted here.")])
    await handle_message(
        mention("make the business review for October 2025", event_id="E1", ts="1.0"),
        slack,
        repo_deps(llm1, repo, jobs=jobs),
    )
    await asyncio.wait_for(jobs.wait(), TIMEOUT)
    turn1 = repo.data[THREAD]
    assert [m["role"] for m in turn1] == ["user", "assistant", "tool", "assistant"]
    assert turn1[1]["tool_calls"][0]["function"]["name"] == "generate_report"

    # "Restart": a new store and new deps over the same repository.
    llm2 = ScriptedLLM([turn("Regenerate the October 2025 Business Review?")])
    deps2 = repo_deps(llm2, repo, jobs=JobRunner(notify=never_notify))
    await handle_message(mention("redo it", event_id="E2", ts="2.0", thread_ts="1.0"), slack, deps2)

    request = llm2.requests[0][0]
    assert request[0]["role"] == "system"
    assert request[1:] == [*turn1, {"role": "user", "content": "redo it"}]
    assert repo.loads == [THREAD, THREAD]  # once per "process"
    assert slack.texts()[-1] == "Regenerate the October 2025 Business Review?"
    assert user_texts(repo.data[THREAD]) == ["make the business review for October 2025", "redo it"]


async def test_entry_evicted_from_memory_is_reloaded_from_the_repo() -> None:
    """The in-memory TTL drops an entry; the DB stays the source of truth (FR-3)."""
    clock = FakeClock()
    repo = FakeRepo()
    llm = EchoLLM()
    deps = repo_deps(llm, repo, clock=clock)

    await handle_message(mention("one", event_id="E1"), FakeSlack(), deps)
    clock.advance(slack_app.CONVERSATION_TTL + 1)
    await handle_message(
        mention("two", event_id="E2", ts="2.0", thread_ts="1.0"), FakeSlack(), deps
    )

    assert repo.loads == [THREAD, THREAD]
    assert user_texts(llm.requests[1]) == ["one", "two"]


async def test_loaded_once_per_entry_not_per_turn() -> None:
    repo = FakeRepo()
    deps = repo_deps(EchoLLM(), repo)

    for i in range(3):
        body = mention(f"m{i}", event_id=f"E{i}", ts=f"{i + 1}.0", thread_ts="1.0")
        await handle_message(body, FakeSlack(), deps)

    assert repo.loads == [THREAD]
    assert len(repo.saves) == 3


# --- AC-2.2: threads never share history ------------------------------------------------


async def test_threads_do_not_see_each_other_after_restart() -> None:
    repo = FakeRepo()
    deps = repo_deps(EchoLLM(), repo)
    await handle_message(mention("alpha", event_id="E1", ts="1.0"), FakeSlack(), deps)
    await handle_message(mention("beta", event_id="E2", ts="2.0"), FakeSlack(), deps)
    await handle_message(dm("gamma", event_id="E3"), FakeSlack(), deps)

    llm = EchoLLM()
    deps2 = repo_deps(llm, repo)
    await handle_message(
        mention("alpha2", event_id="E4", ts="3.0", thread_ts="1.0"), FakeSlack(), deps2
    )
    await handle_message(
        mention("beta2", event_id="E5", ts="4.0", thread_ts="2.0"), FakeSlack(), deps2
    )
    await handle_message(dm("gamma2", event_id="E6", ts="5.0"), FakeSlack(), deps2)
    await handle_message(dm("delta", event_id="E7", ts="6.0", thread_ts="5.0"), FakeSlack(), deps2)

    assert [user_texts(r) for r in llm.requests] == [
        ["alpha", "alpha2"],
        ["beta", "beta2"],
        ["gamma", "gamma2"],  # the whole DM
        ["delta"],  # a thread in the DM is its own conversation
    ]
    assert set(repo.data) == {"slack:C1:1.0", "slack:C1:2.0", "slack:D1", "slack:D1:5.0"}


# --- AC-2.3: the database being down never fails a turn ------------------------------------


async def test_load_failure_still_replies_saves_nothing_and_retries_next_turn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stored = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "x"}]
    repo = FakeRepo({THREAD: stored})
    repo.load_error = RuntimeError("db down")
    llm = EchoLLM()
    slack = FakeSlack()
    deps = repo_deps(llm, repo)

    await handle_message(mention("first", event_id="E1"), slack, deps)

    assert slack.texts() == ["re: first"]
    assert repo.saves == []  # a short history must not overwrite the stored one
    assert repo.data[THREAD] == stored
    assert deps.store.get(("C1", "1.0")).loaded is False
    assert len(warnings(caplog, "could not load conversation")) == 1

    repo.load_error = None
    await handle_message(mention("second", event_id="E2", ts="2.0", thread_ts="1.0"), slack, deps)

    assert repo.loads == [THREAD, THREAD]  # retried
    assert slack.texts() == ["re: first", "re: second"]
    assert user_texts(llm.requests[1]) == ["earlier", "second"]  # the stored history won
    assert [k for k, _ in repo.saves] == [THREAD]
    assert user_texts(repo.data[THREAD]) == ["earlier", "second"]


async def test_save_failure_still_replies_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    repo = FakeRepo()
    repo.save_error = RuntimeError("db down")
    slack = FakeSlack()
    deps = repo_deps(EchoLLM(), repo)

    await handle_message(mention("hi", event_id="E1"), slack, deps)

    assert slack.texts() == ["re: hi"]
    assert len(repo.saves) == 1  # attempted
    assert len(warnings(caplog, "could not save conversation")) == 1

    # The memory still has the turn, and the entry stays loaded (no reload).
    repo.save_error = None
    await handle_message(mention("again", event_id="E2", ts="2.0", thread_ts="1.0"), slack, deps)
    assert repo.loads == [THREAD]
    assert user_texts(repo.data[THREAD]) == ["hi", "again"]


async def test_save_failure_logs_only_the_exception_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A DB error can quote the JSON document, i.e. the user's text: never log it."""
    repo = FakeRepo()
    repo.save_error = RuntimeError('invalid input syntax for type json: "my secret plan"')

    await handle_message(
        mention("my secret plan", event_id="E1"), FakeSlack(), repo_deps(EchoLLM(), repo)
    )

    [warning] = warnings(caplog, "could not save conversation")
    assert warning.exc_info is None
    assert warning.exc_text is None
    assert "RuntimeError" in warning.getMessage()
    assert "secret" not in warning.getMessage()
    assert not any("secret" in r.getMessage() for r in caplog.records if r.levelno >= 30)


async def test_reply_is_posted_before_the_save_finishes() -> None:
    """A slow DB delays only the save, not the answer; the next message in the thread still
    waits for the save (entry lock) and starts from the saved history."""
    repo = FakeRepo()
    repo.save_gate = asyncio.Event()
    slack = FakeSlack()
    llm = EchoLLM()
    deps = repo_deps(llm, repo)

    first = asyncio.create_task(handle_message(mention("one", event_id="E1"), slack, deps))
    second: asyncio.Task[None] | None = None
    try:
        async with asyncio.timeout(TIMEOUT):
            while not repo.saves:
                await asyncio.sleep(0)
        assert slack.texts() == ["re: one"]  # posted while the save is pending
        assert not first.done()

        second = asyncio.create_task(
            handle_message(mention("two", event_id="E2", ts="2.0", thread_ts="1.0"), slack, deps)
        )
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(llm.requests) == 1  # the second turn waits for the first one's save
    finally:
        repo.save_gate.set()
    await asyncio.wait_for(first, TIMEOUT)
    assert second is not None
    await asyncio.wait_for(second, TIMEOUT)

    assert slack.texts() == ["re: one", "re: two"]
    assert user_texts(llm.requests[1]) == ["one", "two"]
    assert user_texts(repo.data[THREAD]) == ["one", "two"]


async def test_turn_that_raises_saves_nothing() -> None:
    repo = FakeRepo()
    slack = FakeSlack()
    llm = ScriptedLLM(error=ValueError("bug"))
    deps = repo_deps(llm, repo)

    await handle_message(mention("hi", event_id="E1"), slack, deps)

    assert slack.texts() == [FAILED.format("ValueError")]
    assert repo.loads == [THREAD]
    assert repo.saves == []

    llm.error = None
    llm.turns.append(turn("fine now"))
    await handle_message(mention("again", event_id="E2", ts="2.0", thread_ts="1.0"), slack, deps)
    assert repo.saves == [
        (
            THREAD,
            [{"role": "user", "content": "again"}, {"role": "assistant", "content": "fine now"}],
        )
    ]


async def test_save_trims_to_max_history() -> None:
    long = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
        for i in range(MAX_HISTORY + 10)
    ]
    repo = FakeRepo({THREAD: long})
    await handle_message(mention("new", event_id="E1"), FakeSlack(), repo_deps(EchoLLM(), repo))

    [(_, saved)] = repo.saves
    assert len(saved) <= MAX_HISTORY
    assert saved[0]["role"] == "user"
    assert saved[-2:] == [
        {"role": "user", "content": "new"},
        {"role": "assistant", "content": "re: new"},
    ]
    assert saved[:-2] == long[len(long) - len(saved) + 2 :]  # the newest of the old ones


@pytest.mark.parametrize(
    "corrupt",
    [
        {"role": "user", "content": "not a list"},
        ["just", "strings"],
        "text",
        42,
        [None],
        [{"content": "x"}],  # no role
        [{"role": "user", "content": "ok"}, {"role": 1, "content": "x"}],  # role not a str
        [{"role": None, "content": "x"}],
    ],
)
async def test_corrupt_stored_value_is_ignored(
    caplog: pytest.LogCaptureFixture, corrupt: Any
) -> None:
    repo = FakeRepo({THREAD: corrupt})
    llm = EchoLLM()
    slack = FakeSlack()

    await handle_message(mention("hi", event_id="E1"), slack, repo_deps(llm, repo))

    assert slack.texts() == ["re: hi"]
    assert user_texts(llm.requests[0]) == ["hi"]  # treated as no history
    [warning] = warnings(caplog, "unexpected shape")
    assert "C1" in warning.getMessage() and "1.0" in warning.getMessage()  # names the key
    [load] = events(caplog, "conversation_load")
    assert data_of(load) == {"hit": "corrupt"}
    # The next save replaces it with a valid history.
    assert repo.data[THREAD] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "re: hi"},
    ]


async def test_restored_history_is_trimmed_to_start_at_a_user_message() -> None:
    """A stored list that begins mid-exchange (a `tool` result) would be rejected by the
    model API: restore trims it like a live conversation."""
    stored: list[dict[str, Any]] = [{"role": "tool", "tool_call_id": "c0", "content": "{}"}]
    stored += [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
        for i in range(MAX_HISTORY + 5)
    ]
    repo = FakeRepo({THREAD: stored})
    store = ConversationStore(repo)
    key = ("C1", "1.0")
    entry = store.get(key)

    assert await store.restore(key, entry) is True

    messages = entry.conversation.messages
    assert messages[0]["role"] == "user"
    assert len(messages) <= MAX_HISTORY
    assert messages == stored[len(stored) - len(messages) :]  # the newest, unchanged


async def test_restored_short_history_is_kept_whole() -> None:
    stored = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    store = ConversationStore(FakeRepo({THREAD: stored}))
    key = ("C1", "1.0")
    entry = store.get(key)

    await store.restore(key, entry)

    assert entry.conversation.messages == stored


async def test_concurrent_first_messages_load_once() -> None:
    repo = FakeRepo({THREAD: [{"role": "user", "content": "before"}]})
    repo.load_gate = asyncio.Event()
    llm = EchoLLM()
    slack = FakeSlack()
    deps = repo_deps(llm, repo)

    tasks = [
        asyncio.create_task(handle_message(mention("one", event_id="E1"), slack, deps)),
        asyncio.create_task(
            handle_message(mention("two", event_id="E2", ts="2.0", thread_ts="1.0"), slack, deps)
        ),
    ]
    for _ in range(20):  # both reach the store; the first blocks inside load
        await asyncio.sleep(0)
    repo.load_gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks), TIMEOUT)

    assert repo.loads == [THREAD]
    assert [user_texts(r) for r in llm.requests] == [["before", "one"], ["before", "one", "two"]]
    assert sorted(slack.texts(), key=str) == ["re: one", "re: two"]


# --- ConversationStore without a repo (unchanged behaviour) ------------------------------


async def test_store_without_repo_is_memory_only() -> None:
    store = ConversationStore()
    key = ("C1", "1.0")
    entry = store.get(key)

    assert await store.restore(key, entry) is True
    assert entry.loaded is True
    await store.save(key, entry)  # no-op
    assert await store.purge(RETENTION) == 0


async def test_store_restore_skips_loaded_entry() -> None:
    repo = FakeRepo()
    store = ConversationStore(repo)
    key = ("C1", "1.0")
    entry = store.get(key)

    assert await store.restore(key, entry) is True
    assert await store.restore(key, entry) is True
    assert repo.loads == [THREAD]


async def test_store_purge_returns_count_and_logs_event(caplog: pytest.LogCaptureFixture) -> None:
    repo = FakeRepo()
    repo.purge_result = 3

    assert await ConversationStore(repo).purge(RETENTION) == 3

    assert repo.purges == [RETENTION]
    [record] = events(caplog, "conversation_purge")
    assert data_of(record) == {"deleted": 3}


# --- FR-4: the run remembers its Slack thread ----------------------------------------------


@pytest.mark.parametrize(
    ("body", "origin"),
    [
        (
            mention("go", channel="C2", ts="7.0"),
            {"transport": "slack", "channel": "C2", "thread_ts": "7.0"},
        ),
        (
            mention("go", channel="C2", ts="8.0", thread_ts="7.0"),
            {"transport": "slack", "channel": "C2", "thread_ts": "7.0"},
        ),
        (dm("go", channel="D1"), {"transport": "slack", "channel": "D1", "thread_ts": None}),
        (
            dm("go", channel="D1", ts="3.0", thread_ts="2.0"),
            {"transport": "slack", "channel": "D1", "thread_ts": "2.0"},
        ),
    ],
)
async def test_generate_claims_with_the_thread_as_origin(
    claims: Claims, body: dict[str, Any], origin: dict[str, Any]
) -> None:
    jobs = JobRunner(notify=never_notify)
    llm = ScriptedLLM([generate("2025-09"), turn("Started.")])

    await handle_message(body, FakeSlack(), make_deps(llm, jobs=jobs))
    await asyncio.wait_for(jobs.wait(), TIMEOUT)

    assert claims.calls == [("mbr", date(2025, 9, 1), False)]
    assert claims.origins == [origin]
    tool_result = llm.requests[1][0][-1]
    assert tool_result["role"] == "tool"
    assert "origin" not in tool_result["content"]


# --- FR-5: startup recovery ------------------------------------------------------------------


def interrupted(rows: list[dict[str, Any]]) -> Callable[[], Any]:
    async def fake() -> list[dict[str, Any]]:
        return rows

    return fake


class FailingFor(FakeSlack):
    """Posts to `channel` fail (e.g. an archived channel); others succeed."""

    def __init__(self, channel: str) -> None:
        super().__init__()
        self.failing = channel

    async def chat_postMessage(
        self, *, channel: str, text: str | None = None, thread_ts: str | None = None
    ) -> Any:
        await super().chat_postMessage(channel=channel, text=text, thread_ts=thread_ts)
        if channel == self.failing:
            raise RuntimeError("is_archived")
        return {"ok": True}


ROW_THREAD = {
    "id": 5,
    "report_type": "mbr",
    "month": date(2025, 10, 1),
    "origin": {"transport": "slack", "channel": "C1", "thread_ts": "1.0"},
}
ROW_DM = {
    "id": 6,
    "report_type": "ops",
    "month": date(2026, 1, 1),
    "origin": {"transport": "slack", "channel": "D1", "thread_ts": None},
}


async def test_recover_purges_with_retention_and_notifies_each_thread_once() -> None:
    """AC-5.2"""
    repo = FakeRepo()
    slack = FakeSlack()

    await recover(slack, ConversationStore(repo), interrupted([ROW_THREAD, ROW_DM]))

    assert repo.purges == [timedelta(days=7)]
    assert slack.posts == [
        Posted(
            "C1",
            "1.0",
            "❌ Business Review for October 2025 was interrupted by a restart (run 5). "
            "Ask again to retry.",
        ),
        Posted(
            "D1",
            None,
            INTERRUPTED_NOTICE.format(label="Operations Review for January 2026", run_id=6),
        ),
    ]


async def test_recover_with_nothing_interrupted_posts_nothing() -> None:
    slack = FakeSlack()
    await recover(slack, ConversationStore(FakeRepo()), interrupted([]))
    assert slack.posts == []


@pytest.mark.parametrize(
    "origin",
    [None, {}, {"transport": "slack"}, {"transport": "slack", "channel": None}],
)
async def test_recover_row_without_channel_posts_nothing(origin: dict[str, Any] | None) -> None:
    slack = FakeSlack()
    await recover(slack, ConversationStore(), interrupted([{**ROW_THREAD, "origin": origin}]))
    assert slack.posts == []


async def test_recover_unknown_report_type_uses_its_key() -> None:
    slack = FakeSlack()
    row = {**ROW_THREAD, "report_type": "retired"}
    await recover(slack, ConversationStore(), interrupted([row]))
    assert slack.texts() == [INTERRUPTED_NOTICE.format(label="retired for October 2025", run_id=5)]


async def test_recover_failing_post_does_not_stop_the_others(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slack = FailingFor("C1")

    await recover(slack, ConversationStore(), interrupted([ROW_THREAD, ROW_DM]))

    assert [p.channel for p in slack.posts] == ["C1", "D1"]  # both attempted
    assert any("could not post to C1" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "bad",
    [
        {**ROW_THREAD, "origin": "C1"},  # origin not a dict
        {**ROW_THREAD, "origin": ["C1"]},
        {"id": 9, "origin": {"channel": "C1"}},  # no report_type / month
        {**ROW_THREAD, "month": "2025-10"},  # month not a date
    ],
)
async def test_recover_malformed_row_does_not_cost_the_others_their_notice(
    caplog: pytest.LogCaptureFixture, bad: dict[str, Any]
) -> None:
    slack = FakeSlack()

    await recover(slack, ConversationStore(), interrupted([bad, ROW_DM]))

    assert slack.posts == [
        Posted(
            "D1",
            None,
            INTERRUPTED_NOTICE.format(label="Operations Review for January 2026", run_id=6),
        )
    ]
    [warning] = warnings(caplog, "could not report interrupted run")
    assert str(bad["id"]) in warning.getMessage()


async def test_recover_survives_purge_failure(caplog: pytest.LogCaptureFixture) -> None:
    repo = FakeRepo()
    repo.purge_errors = [RuntimeError("db down")]
    slack = FakeSlack()

    await recover(slack, ConversationStore(repo), interrupted([ROW_THREAD]))

    assert len(warnings(caplog, "could not purge old conversations")) == 1
    assert [p.channel for p in slack.posts] == ["C1"]  # interrupted runs still handled


async def test_recover_survives_interrupt_failure(caplog: pytest.LogCaptureFixture) -> None:
    async def broken() -> list[dict[str, Any]]:
        raise RuntimeError("db down")

    slack = FakeSlack()
    await recover(slack, ConversationStore(FakeRepo()), broken)

    assert slack.posts == []
    assert len(warnings(caplog, "could not check for interrupted runs")) == 1


async def test_recover_events(caplog: pytest.LogCaptureFixture) -> None:
    repo = FakeRepo()
    repo.purge_result = 4

    await recover(FakeSlack(), ConversationStore(repo), interrupted([ROW_THREAD, ROW_DM]))

    [purge] = events(caplog, "conversation_purge")
    assert data_of(purge) == {"deleted": 4}
    runs = events(caplog, "run_interrupted")
    assert [obs.record_context(r).get("run_id") for r in runs] == [5, 6]
    assert [obs.record_context(r).get("report_type") for r in runs] == ["mbr", "ops"]
    assert [data_of(r).get("channel") for r in runs] == ["C1", "D1"]


# --- FR-3: the hourly purge ------------------------------------------------------------------


async def test_purge_forever_repeats_and_survives_errors(caplog: pytest.LogCaptureFixture) -> None:
    repo = FakeRepo()
    repo.purge_errors = [RuntimeError("db down")]  # the first purge fails
    task = asyncio.create_task(purge_forever(ConversationStore(repo), every=0.001))
    try:
        async with asyncio.timeout(TIMEOUT):
            while len(repo.purges) < 3:
                await asyncio.sleep(0.001)
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert set(repo.purges) == {RETENTION}
    assert len(warnings(caplog, "could not purge old conversations")) == 1


async def test_purge_forever_waits_before_the_first_purge() -> None:
    repo = FakeRepo()
    task = asyncio.create_task(purge_forever(ConversationStore(repo), every=60))
    for _ in range(5):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert repo.purges == []  # startup purges in `recover`; the loop waits first


# --- NFR-4: conversation_load events --------------------------------------------------------


async def test_conversation_load_events(caplog: pytest.LogCaptureFixture) -> None:
    stored = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    repo = FakeRepo({"slack:C1:2.0": stored})
    deps = repo_deps(EchoLLM(), repo)

    await handle_message(mention("new", event_id="E1", ts="1.0"), FakeSlack(), deps)
    await handle_message(mention("old", event_id="E2", ts="2.0"), FakeSlack(), deps)
    repo.load_error = RuntimeError("db down")
    await handle_message(mention("down", event_id="E3", ts="3.0"), FakeSlack(), deps)

    loads = events(caplog, "conversation_load")
    assert [data_of(r) for r in loads] == [
        {"hit": "new", "messages": 0},
        {"hit": "db", "messages": 2},
        {"hit": "error"},
    ]
    assert [obs.record_context(r).get("conversation") for r in loads] == [
        "C1:1.0",
        "C1:2.0",
        "C1:3.0",
    ]
    assert all(obs.record_context(r).get("transport") == "slack" for r in loads)


# --- main(): startup order ------------------------------------------------------------------


async def test_main_recovers_before_listening_and_runs_the_purger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import slack_bolt.adapter.socket_mode.async_handler as socket_mode

    repo = FakeRepo()
    transports: list[str] = []
    slack = FakeSlack()

    class App:
        def __init__(self) -> None:
            self.client = slack

    async def auth_test() -> dict[str, str]:
        return {"user_id": "UBOT"}

    slack.auth_test = auth_test  # type: ignore[attr-defined]

    def make_repo(transport: str) -> FakeRepo:
        transports.append(transport)
        return repo

    async def fake_interrupt(transport: str) -> list[dict[str, Any]]:
        transports.append(f"interrupt:{transport}")
        return [ROW_THREAD]

    seen_at_start: dict[str, Any] = {}

    class Handler:
        def __init__(self, app: Any, token: str) -> None:
            assert token == "xapp-test"

        async def start_async(self) -> None:
            await asyncio.sleep(0)
            seen_at_start["purges"] = list(repo.purges)
            seen_at_start["posts"] = list(slack.posts)
            seen_at_start["purger"] = [
                t
                for t in asyncio.all_tasks()
                if getattr(t.get_coro(), "__name__", "") == "purge_forever"
            ]

    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    monkeypatch.setattr(slack_app, "OpenAICompatLLM", lambda: ScriptedLLM())
    monkeypatch.setattr(slack_app, "PgConversationRepo", make_repo)
    monkeypatch.setattr(slack_app, "interrupt_runs", fake_interrupt)
    monkeypatch.setattr(slack_app, "build_app", lambda deps, token: App())
    monkeypatch.setattr(socket_mode, "AsyncSocketModeHandler", Handler)

    await asyncio.wait_for(slack_app.main(), TIMEOUT)

    assert transports == ["slack", "interrupt:slack"]
    assert seen_at_start["purges"] == [RETENTION]
    assert [p.channel for p in seen_at_start["posts"]] == ["C1"]
    [purger] = seen_at_start["purger"]
    await asyncio.sleep(0)
    assert purger.cancelled()  # stopped when the handler returns
