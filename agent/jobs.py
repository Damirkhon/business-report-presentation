"""Background report runs: the agent replies "started" and the deck link arrives later (D4).

`execute_run` is slow and blocking (BigQuery, LLM, Slides), so it runs in a worker thread.
The event loop stays free for other conversations meanwhile.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date

import obs
import pipeline
from agent.tools import short
from reports import REPORTS
from slides import deck_url

log = logging.getLogger(__name__)

Notify = Callable[[str], Awaitable[None]]


def report_label(report_key: str, month: date) -> str:
    """ "Operations Review for October 2026". Must never raise: it builds the only message the
    user gets about a run (also the "interrupted by a restart" notice)."""
    report_type = REPORTS.get(report_key)
    title = report_type.title if report_type else report_key
    return f"{title} for {month:%B %Y}"


def _label(run: pipeline.Run) -> str:
    return report_label(run.report_key, run.month)


class JobRunner:
    """Runs claimed reports in the background, at most `max_concurrent` at a time.

    Every submitted run produces exactly one notification: ready, needs review, or failed.
    """

    def __init__(self, notify: Notify, max_concurrent: int = 1) -> None:
        self._notify = notify
        # One at a time by default: the local LLM is shared with the agent itself.
        self._slots = asyncio.Semaphore(max_concurrent)
        # Tasks are only weakly referenced by the event loop; without this set a running
        # task can be garbage-collected mid-run.
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def active(self) -> int:
        """Runs submitted and not yet finished (running or waiting for a slot)."""
        return sum(not t.done() for t in self._tasks)

    def submit(self, run: pipeline.Run, notify: Notify | None = None) -> None:
        """Start `run` in the background. `notify` overrides the runner's for this run only
        (Slack: report back to the thread that asked)."""
        task = asyncio.create_task(
            self._run(run, notify or self._notify), name=f"report-run-{run.run_id}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait(self) -> None:
        """Wait for every submitted run to finish (used on exit and in tests).

        Only unfinished tasks are awaited. A finished task leaves `_tasks` through its done
        callback, which runs a loop iteration later, and gathering only finished tasks never
        yields to the loop: `while self._tasks` would then spin forever (it hung CI).
        """
        while pending := [t for t in self._tasks if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _run(self, run: pipeline.Run, notify: Notify) -> None:
        # Cancellation (only at shutdown) is not caught: a queued run never starts (its row
        # stays `running` until the next Slack bot startup fails and reports it, or stale cleanup); a started run's thread can't be stopped, keeps
        # going and records its outcome via execute_run, but sends no notification, and its
        # slot is released early. Acceptable for a process that is exiting.
        with obs.bind(**pipeline.run_fields(run)):  # also on the notification's log lines
            await self._run_bound(run, notify)

    async def _run_bound(self, run: pipeline.Run, notify: Notify) -> None:
        async with self._slots:
            try:
                deck_id = await asyncio.to_thread(pipeline.execute_run, run)
            except pipeline.NeedsReview:  # via pipeline: agent/ doesn't reach past it
                text = (
                    f"⚠️ {_label(run)} needs review: the generated insights failed validation "
                    f"(run {run.run_id})."
                )
            except pipeline.DeckExists as e:  # written for the user: says how to replace it
                text = f"❌ {_label(run)} not generated: {short(str(e))} (run {run.run_id})"
            except Exception as e:  # execute_run already recorded the failure in report_runs
                # Only the type: the message can carry internals (API URLs, DB host) and this
                # text may land in a shared Slack thread (NFR-3). Details: log + report_runs.
                log.warning("report run %s failed", run.run_id, exc_info=True)
                text = f"❌ {_label(run)} failed ({type(e).__name__}); details are in the log (run {run.run_id})"
            else:
                text = f"✅ {_label(run)} is ready: {deck_url(deck_id)}"
        try:
            await notify(text)
        except Exception:  # a broken notifier must not kill the task or hide other runs
            log.exception("could not deliver notification for run %s: %s", run.run_id, text)
