"""The only entry point into report generation.

A run has two halves so callers can react between them:
- `claim_run` is fast: it validates configuration and records a `running` row. A second
  claim for the same report type and month fails immediately ("already running").
- `execute_run` is slow (BigQuery, LLM, Slides) and records how the run ended.

`run_report` does both, for the CLI. The agent claims first, replies, then executes in
the background.
"""

import logging
import os
from dataclasses import dataclass
from datetime import date
from typing import Any

import db
import obs
import slides
from insights import NeedsReview, generate_insights
from reports import get_report
from slides import create_deck

log = logging.getLogger(__name__)

DeckExists = slides.DeckExists  # re-exported: agent/ reaches only as far as pipeline


@dataclass(frozen=True)
class Run:
    run_id: int
    report_key: str
    month: date
    template_id: str
    # May an existing deck for the month be trashed? The batch CLI always replaces; the agent
    # only when the user asked to regenerate (and confirmed, if a deck was known to exist).
    replace: bool = True


def claim_run(
    report_key: str,
    month: date,
    *,
    replace: bool = True,
    origin: dict[str, Any] | None = None,
) -> Run:
    """Validate configuration, then record a `running` run.

    Configuration errors raise before any row exists, so they never show up as failed runs.
    `origin` records who asked (e.g. a Slack channel and thread) on the run row.
    """
    report_type = get_report(report_key)  # ValueError on unknown types
    if month.day != 1:
        raise ValueError(f"month must be the first day of a month, got {month}")
    template_id = os.environ.get(report_type.template_env)
    if not template_id:
        raise RuntimeError(f"Set {report_type.template_env} to this report's template ID")

    with db.connect() as conn:
        run_id = db.start_run(conn, report_key, month, origin)  # RuntimeError if running
    return Run(
        run_id=run_id,
        report_key=report_key,
        month=month,
        template_id=template_id,
        replace=replace,
    )


def _set_step(run: Run, step: str) -> None:
    # A short connection per write: nothing sits idle through a minute of BigQuery/LLM/Slides
    # work, and one failed connection doesn't prevent recording the outcome.
    with db.connect() as conn:
        db.set_step(conn, run.run_id, step)


def _finish(run: Run, status: str, deck_id: str | None = None, error: str | None = None) -> None:
    with db.connect() as conn:
        if not db.finish(conn, run.run_id, status, deck_id=deck_id, error=error):
            log.warning(
                "run %s was no longer running; its %s outcome was not recorded", run.run_id, status
            )


def run_fields(run: Run) -> dict[str, Any]:
    """The log context fields for one run (see `obs.bind`)."""
    return {"run_id": run.run_id, "report_type": run.report_key, "month": f"{run.month:%Y-%m}"}


class _Steps:
    """Records the current step in `report_runs` and logs how long each one took."""

    def __init__(self, run: Run) -> None:
        self._run = run
        self._step: str | None = None
        self._elapsed = obs.timer()

    def start(self, step: str) -> None:
        self.end()
        _set_step(self._run, step)
        self._step, self._elapsed = step, obs.timer()

    def end(self) -> None:
        if self._step is not None:
            obs.event(log, "run_step", step=self._step, ms=self._elapsed())
            self._step = None


def execute_run(run: Run) -> str:
    """Build the report, write insights, create the deck. Returns the deck ID.

    Records `succeeded`, `failed` or `needs_review` and re-raises on failure. Every way out,
    including Ctrl-C, ends the run, so a dead run never blocks a rerun of its month.

    Logs `run_step` per finished step and one `run_end`, all carrying the run's fields.
    """
    with obs.bind(**run_fields(run)):
        return _execute_run(run)


def _execute_run(run: Run) -> str:
    """Logs `run_end` from what `_run_and_record` actually returns or raises: a `_finish` that
    fails (DB down) reads as failed with its own type. Not `sys.exc_info()`, which would also
    see an exception the *caller* is handling. The type only: messages can carry internals."""
    elapsed = obs.timer()
    status, deck_id, error_type = "failed", None, None
    try:
        deck_id = _run_and_record(run)
        status = "succeeded"
        return deck_id
    except BaseException as e:
        status = "needs_review" if isinstance(e, NeedsReview) else "failed"
        error_type = type(e).__name__
        raise
    finally:
        obs.event(
            log, "run_end", status=status, deck_id=deck_id, error_type=error_type, ms=elapsed()
        )


def _run_and_record(run: Run) -> str:
    report_type = get_report(run.report_key)
    steps = _Steps(run)
    try:
        steps.start("build")
        report = report_type.build(run.month)

        steps.start("insights")
        insights = generate_insights(
            report_type.facts_for_llm(report),
            report_type.title,
            report_type.llm_guidance,
            run.month.year,
        )

        steps.start("slides")
        new_deck = create_deck(
            run.template_id,
            run.report_key,
            report_type.title,
            run.month,
            report_type.placeholder_values(report, insights),
            replace=run.replace,
        )
        steps.end()
    except NeedsReview as e:
        steps.end()
        _finish(run, "needs_review", error=str(e))
        raise
    except BaseException as e:  # BaseException: KeyboardInterrupt and task cancellation too
        steps.end()
        _finish(run, "failed", error=repr(e)[:1000])
        raise
    _finish(run, "succeeded", deck_id=new_deck)
    return new_deck


def run_report(report_key: str, month: date) -> str:
    """Claim and execute in one call. Returns the deck ID."""
    return execute_run(claim_run(report_key, month))
