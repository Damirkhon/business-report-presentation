"""The only entry point into report generation.

A run has two halves so callers can react between them:
- `claim_run` is fast: it validates configuration and records a `running` row. A second
  claim for the same report type and month fails immediately ("already running").
- `execute_run` is slow (BigQuery, LLM, Slides) and records how the run ended.

`run_report` does both, for the CLI. The agent claims first, replies, then executes in
the background.
"""

import os
from dataclasses import dataclass
from datetime import date

import db
from insights import NeedsReview, generate_insights
from reports import get_report
from slides import create_deck


@dataclass(frozen=True)
class Run:
    run_id: int
    report_key: str
    month: date
    template_id: str


def claim_run(report_key: str, month: date) -> Run:
    """Validate configuration, then record a `running` run.

    Configuration errors raise before any row exists, so they never show up as failed runs.
    """
    report_type = get_report(report_key)  # ValueError on unknown types
    if month.day != 1:
        raise ValueError(f"month must be the first day of a month, got {month}")
    template_id = os.environ.get(report_type.template_env)
    if not template_id:
        raise RuntimeError(f"Set {report_type.template_env} to this report's template ID")

    with db.connect() as conn:
        run_id = db.start_run(conn, report_key, month)  # RuntimeError if already running
    return Run(run_id=run_id, report_key=report_key, month=month, template_id=template_id)


def execute_run(run: Run) -> str:
    """Build the report, write insights, create the deck. Returns the deck ID.

    Records `succeeded`, `failed` or `needs_review` and re-raises on failure.
    """
    report_type = get_report(run.report_key)
    with db.connect() as conn:
        try:
            db.set_step(conn, run.run_id, "build")
            report = report_type.build(run.month)

            db.set_step(conn, run.run_id, "insights")
            insights = generate_insights(
                report_type.facts_for_llm(report),
                report_type.title,
                report_type.llm_guidance,
                run.month.year,
            )

            db.set_step(conn, run.run_id, "slides")
            deck_id = create_deck(
                run.template_id,
                run.report_key,
                report_type.title,
                run.month,
                report_type.placeholder_values(report, insights),
            )
        except NeedsReview as e:
            db.finish(conn, run.run_id, "needs_review", error=str(e))
            raise
        except Exception as e:
            db.finish(conn, run.run_id, "failed", error=repr(e)[:1000])
            raise
        db.finish(conn, run.run_id, "succeeded", deck_id=deck_id)
    return deck_id


def run_report(report_key: str, month: date) -> str:
    """Claim and execute in one call. Returns the deck ID."""
    return execute_run(claim_run(report_key, month))
