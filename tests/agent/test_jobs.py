"""agent/jobs.py: background report runs and their notifications (FR-4, AC-4.1, AC-4.2).

No Docker, no network: `pipeline.execute_run` is stubbed. It runs in a worker thread via
`asyncio.to_thread`, so the stubs are plain sync functions; cross-thread coordination uses
`threading` primitives with generous timeouts so a broken test fails instead of hanging.
"""

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from datetime import date

import pytest

import pipeline
from agent.jobs import JobRunner, report_label
from agent.tools import MAX_ERROR_CHARS
from insights import NeedsReview
from reports import REPORTS
from slides import deck_url

SEP = date(2026, 9, 1)
TITLE = REPORTS["mbr"].title
TIMEOUT = 5.0  # seconds; only reached when something is broken


def make_run(run_id: int = 7, month: date = SEP) -> pipeline.Run:
    return pipeline.Run(run_id=run_id, report_key="mbr", month=month, template_id="tmpl-1")


class Recorder:
    """Async notifier that records every text it is given."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def __call__(self, text: str) -> None:
        self.texts.append(text)


@pytest.fixture
def stub_execute(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Callable[[pipeline.Run], str]], None]:
    def install(fake: Callable[[pipeline.Run], str]) -> None:
        monkeypatch.setattr("agent.jobs.pipeline.execute_run", fake)

    return install


async def run_one(
    stub_execute: Callable[..., None], fake: Callable[[pipeline.Run], str]
) -> list[str]:
    stub_execute(fake)
    notes = Recorder()
    runner = JobRunner(notes)
    runner.submit(make_run())
    await asyncio.wait_for(runner.wait(), TIMEOUT)
    return notes.texts


# --- AC-4.1: exactly one notification per outcome --------------------------------------


async def test_success_notifies_once_with_deck_url(stub_execute: Callable[..., None]) -> None:
    seen: list[pipeline.Run] = []

    def fake(run: pipeline.Run) -> str:
        seen.append(run)
        return "deck-123"

    texts = await run_one(stub_execute, fake)

    assert seen == [make_run()]
    assert len(texts) == 1
    text = texts[0]
    assert "ready" in text
    assert TITLE in text
    assert "September 2026" in text
    assert deck_url("deck-123") in text


async def test_needs_review_notifies_once_without_url(stub_execute: Callable[..., None]) -> None:
    def fake(run: pipeline.Run) -> str:
        raise NeedsReview("numbers not in facts: 999")

    texts = await run_one(stub_execute, fake)

    assert len(texts) == 1
    text = texts[0]
    assert "needs review" in text
    assert TITLE in text
    assert "September 2026" in text
    assert "run 7" in text
    assert "http" not in text


async def test_failure_notifies_once_with_type_and_run_id_only(
    stub_execute: Callable[..., None],
) -> None:
    def fake(run: pipeline.Run) -> str:
        raise RuntimeError("bq down")

    texts = await run_one(stub_execute, fake)

    assert texts == [
        f"❌ {TITLE} for September 2026 failed (RuntimeError); details are in the log (run 7)"
    ]
    assert "bq down" not in texts[0]
    assert "http" not in texts[0]


async def test_failure_message_internals_are_not_posted(
    stub_execute: Callable[..., None], caplog: pytest.LogCaptureFixture
) -> None:
    """NFR-3: the notification may land in a shared Slack thread; the message stays in the log."""

    def fake(run: pipeline.Run) -> str:
        raise RuntimeError("host=db.internal user=mbr")

    with caplog.at_level(logging.WARNING, logger="agent.jobs"):
        texts = await run_one(stub_execute, fake)

    assert len(texts) == 1
    text = texts[0]
    assert "RuntimeError" in text
    assert "run 7" in text
    assert "db.internal" not in text
    assert "user=mbr" not in text
    # The details are not lost: they are in the log, with the traceback.
    (record,) = [r for r in caplog.records if r.name == "agent.jobs"]
    assert record.exc_info is not None
    assert "host=db.internal user=mbr" in str(record.exc_info[1])


async def test_deck_exists_notifies_with_its_message(stub_execute: Callable[..., None]) -> None:
    """DeckExists is written for the user (how to replace the deck), so it is shown."""

    def fake(run: pipeline.Run) -> str:
        raise pipeline.DeckExists("A deck already exists; ask to regenerate it to replace it.")

    texts = await run_one(stub_execute, fake)

    message = "A deck already exists; ask to regenerate it to replace it."
    assert texts == [f"❌ {TITLE} for September 2026 not generated: {message} (run 7)"]


async def test_unregistered_report_key_still_notifies(stub_execute: Callable[..., None]) -> None:
    """Building the message must not raise, or the run would end without any notification."""

    def fake(run: pipeline.Run) -> str:
        return "deck-1"

    stub_execute(fake)
    texts: list[str] = []

    async def notify(text: str) -> None:
        texts.append(text)

    runner = JobRunner(notify)
    runner.submit(pipeline.Run(run_id=3, report_key="gone", month=SEP, template_id="t"))
    await asyncio.wait_for(runner.wait(), timeout=5)

    assert len(texts) == 1
    assert "gone" in texts[0] and "ready" in texts[0]


async def test_long_deck_exists_message_is_shortened(stub_execute: Callable[..., None]) -> None:
    def fake(run: pipeline.Run) -> str:
        raise pipeline.DeckExists("x" * 5000)

    texts = await run_one(stub_execute, fake)

    assert len(texts) == 1
    text = texts[0]
    error_part = text.split("not generated: ", 1)[1].rsplit(" (run ", 1)[0]
    assert error_part.startswith("xxx")
    assert len(error_part) == MAX_ERROR_CHARS
    assert error_part.endswith("…")
    assert text.endswith("(run 7)")


async def test_long_generic_error_text_is_not_posted(stub_execute: Callable[..., None]) -> None:
    def fake(run: pipeline.Run) -> str:
        raise RuntimeError("x" * 5000)

    texts = await run_one(stub_execute, fake)

    assert len(texts) == 1
    assert "xxx" not in texts[0]
    assert len(texts[0]) < MAX_ERROR_CHARS
    assert texts[0].endswith("(run 7)")


async def test_broken_notifier_does_not_escape_and_later_runs_notify(
    stub_execute: Callable[..., None],
) -> None:
    stub_execute(lambda run: f"deck-{run.run_id}")
    delivered: list[str] = []
    calls = 0

    async def flaky_notify(text: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("slack down")
        delivered.append(text)

    runner = JobRunner(flaky_notify)
    runner.submit(make_run(1))
    await asyncio.wait_for(runner.wait(), TIMEOUT)  # must not raise
    assert runner.active == 0
    assert delivered == []

    runner.submit(make_run(2))
    await asyncio.wait_for(runner.wait(), TIMEOUT)
    assert calls == 2
    assert len(delivered) == 1
    assert deck_url("deck-2") in delivered[0]


# --- Slack AC-2.1: per-run notification ------------------------------------------------


async def test_per_run_notify_goes_only_to_its_own_run(stub_execute: Callable[..., None]) -> None:
    stub_execute(lambda run: f"deck-{run.run_id}")
    default, thread_a, thread_b = Recorder(), Recorder(), Recorder()
    runner = JobRunner(default, max_concurrent=2)

    runner.submit(make_run(1), thread_a)
    runner.submit(make_run(2), notify=thread_b)
    runner.submit(make_run(3))
    await asyncio.wait_for(runner.wait(), TIMEOUT)

    assert len(thread_a.texts) == 1 and deck_url("deck-1") in thread_a.texts[0]
    assert len(thread_b.texts) == 1 and deck_url("deck-2") in thread_b.texts[0]
    assert len(default.texts) == 1 and deck_url("deck-3") in default.texts[0]


async def test_per_run_notify_also_gets_failures(stub_execute: Callable[..., None]) -> None:
    def fake(run: pipeline.Run) -> str:
        raise RuntimeError("bq down")

    stub_execute(fake)
    default, thread = Recorder(), Recorder()
    runner = JobRunner(default)
    runner.submit(make_run(5), thread)
    await asyncio.wait_for(runner.wait(), TIMEOUT)

    assert default.texts == []
    assert len(thread.texts) == 1
    assert "failed (RuntimeError)" in thread.texts[0] and "run 5" in thread.texts[0]
    assert "bq down" not in thread.texts[0]


# --- AC-4.2: concurrency and responsiveness --------------------------------------------


async def test_max_concurrent_one_runs_sequentially(stub_execute: Callable[..., None]) -> None:
    lock = threading.Lock()
    current = 0
    peak = 0

    def fake(run: pipeline.Run) -> str:
        nonlocal current, peak
        with lock:
            current += 1
            peak = max(peak, current)
        time.sleep(0.05)  # wide enough window for an overlap to show up if allowed
        with lock:
            current -= 1
        return f"deck-{run.run_id}"

    stub_execute(fake)
    notes = Recorder()
    runner = JobRunner(notes, max_concurrent=1)
    runner.submit(make_run(1))
    runner.submit(make_run(2))
    await asyncio.wait_for(runner.wait(), TIMEOUT)

    assert peak == 1
    assert len(notes.texts) == 2
    for run_id in (1, 2):
        assert sum(deck_url(f"deck-{run_id}") in t for t in notes.texts) == 1


async def test_max_concurrent_two_runs_overlap(stub_execute: Callable[..., None]) -> None:
    # Each stub waits for the other: only passes if both are inside execute_run at once.
    barrier = threading.Barrier(2, timeout=TIMEOUT)

    def fake(run: pipeline.Run) -> str:
        barrier.wait()
        return f"deck-{run.run_id}"

    stub_execute(fake)
    notes = Recorder()
    runner = JobRunner(notes, max_concurrent=2)
    runner.submit(make_run(1))
    runner.submit(make_run(2))
    await asyncio.wait_for(runner.wait(), TIMEOUT * 2)

    assert len(notes.texts) == 2
    assert all("ready" in t for t in notes.texts), notes.texts


async def test_event_loop_stays_responsive_during_run(stub_execute: Callable[..., None]) -> None:
    def fake(run: pipeline.Run) -> str:
        time.sleep(0.3)  # blocking, like BigQuery/LLM/Slides
        return "deck-1"

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticks_at_notify: list[int] = []

    async def notify(text: str) -> None:
        ticks_at_notify.append(ticks)

    stub_execute(fake)
    runner = JobRunner(notify)
    tick_task = asyncio.create_task(ticker())
    try:
        runner.submit(make_run())
        await asyncio.wait_for(runner.wait(), TIMEOUT)
    finally:
        tick_task.cancel()

    assert len(ticks_at_notify) == 1
    # ~30 expected; a blocked loop would give 0. A low bar keeps slow CI green.
    assert ticks_at_notify[0] >= 5


# --- active / wait ---------------------------------------------------------------------


async def test_active_counts_running_and_queued(stub_execute: Callable[..., None]) -> None:
    started = threading.Event()
    release = threading.Event()

    def fake(run: pipeline.Run) -> str:
        started.set()
        assert release.wait(TIMEOUT)
        return f"deck-{run.run_id}"

    stub_execute(fake)
    notes = Recorder()
    runner = JobRunner(notes, max_concurrent=1)
    assert runner.active == 0
    try:
        runner.submit(make_run(1))
        runner.submit(make_run(2))
        assert runner.active == 2
        assert await asyncio.to_thread(started.wait, TIMEOUT)
        assert runner.active == 2  # one running in a thread, one waiting for the slot
    finally:
        release.set()
    await asyncio.wait_for(runner.wait(), TIMEOUT)

    assert runner.active == 0
    await asyncio.sleep(0)  # done callbacks run one loop iteration after a task finishes
    assert runner._tasks == set()  # done tasks are discarded, not kept forever
    assert len(notes.texts) == 2


async def test_wait_with_nothing_submitted_returns_immediately() -> None:
    runner = JobRunner(Recorder())
    await asyncio.wait_for(runner.wait(), 0.5)
    assert runner.active == 0


async def test_wait_includes_runs_submitted_while_waiting(
    stub_execute: Callable[..., None],
) -> None:
    stub_execute(lambda run: f"deck-{run.run_id}")
    delivered: list[str] = []
    runner: JobRunner

    async def notify(text: str) -> None:
        delivered.append(text)
        if len(delivered) == 1:
            runner.submit(make_run(2))  # a follow-up run while wait() is in progress

    runner = JobRunner(notify)
    runner.submit(make_run(1))
    await asyncio.wait_for(runner.wait(), TIMEOUT)

    assert len(delivered) == 2
    assert deck_url("deck-1") in delivered[0]
    assert deck_url("deck-2") in delivered[1]
    assert runner.active == 0


# --- cancellation ----------------------------------------------------------------------


async def test_cancelled_queued_run_never_executes_or_notifies(
    stub_execute: Callable[..., None],
) -> None:
    started = threading.Event()
    release = threading.Event()
    executed: list[int] = []

    def fake(run: pipeline.Run) -> str:
        executed.append(run.run_id)
        started.set()
        assert release.wait(TIMEOUT)
        return f"deck-{run.run_id}"

    stub_execute(fake)
    notes = Recorder()
    runner = JobRunner(notes, max_concurrent=1)
    try:
        runner.submit(make_run(1))
        runner.submit(make_run(2))
        assert await asyncio.to_thread(started.wait, TIMEOUT)

        (queued,) = [t for t in runner._tasks if t.get_name() == "report-run-2"]
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert runner.active == 1
    finally:
        release.set()  # never leave the worker thread blocked
    await asyncio.wait_for(runner.wait(), TIMEOUT)

    assert executed == [1]
    assert len(notes.texts) == 1
    assert deck_url("deck-1") in notes.texts[0]
    assert runner.active == 0


@pytest.mark.timeout(5)
async def test_wait_returns_when_runs_finished_before_their_callbacks_ran() -> None:
    """Regression (hung CI): two runs finish in the same loop iteration, and `wait()` starts
    before their done callbacks have removed them from the set. Gathering only finished
    tasks never yields to the loop, so the old `while self._tasks` spun forever and even
    `asyncio.wait_for` couldn't fire. Only pytest-timeout ends it."""
    runner = JobRunner(Recorder())

    async def finished_run() -> None:
        return None

    for _ in range(2):
        task = asyncio.create_task(finished_run())
        await task  # finished, and its discard callback will never run
        runner._tasks.add(task)

    await runner.wait()
    assert runner.active == 0


# --- report_label: shared with slack_app's "interrupted by a restart" notice ---------------


def test_report_label_known_key_uses_the_title() -> None:
    assert report_label("mbr", SEP) == f"{TITLE} for September 2026"
    assert report_label("ops", date(2026, 1, 1)) == f"{REPORTS['ops'].title} for January 2026"


def test_report_label_unknown_key_falls_back_to_the_key() -> None:
    assert report_label("retired", date(2025, 12, 1)) == "retired for December 2025"
