import os
from datetime import date

import db
from insights import NeedsReview, generate_insights
from reports import get_report
from slides import create_deck


def run_report(report_key: str, month: date) -> str:
    """Generate one report deck. Returns the deck ID."""
    report_type = get_report(report_key)  # fails fast on unknown types
    template_id = os.environ.get(report_type.template_env)
    if not template_id:
        raise RuntimeError(f"Set {report_type.template_env} to this report's template ID")

    with db.connect() as conn:
        run_id = db.start_run(conn, report_key, month)
        try:
            db.set_step(conn, run_id, "build")
            report = report_type.build(month)

            db.set_step(conn, run_id, "insights")
            insights = generate_insights(
                report_type.facts_for_llm(report),
                report_type.title,
                report_type.llm_guidance,
                month.year,
            )

            db.set_step(conn, run_id, "slides")
            deck_id = create_deck(
                template_id,
                report_key,
                report_type.title,
                month,
                report_type.placeholder_values(report, insights),
            )
        except NeedsReview as e:
            db.finish(conn, run_id, "needs_review", error=str(e))
            raise
        except Exception as e:
            db.finish(conn, run_id, "failed", error=repr(e)[:1000])
            raise
        db.finish(conn, run_id, "succeeded", deck_id=deck_id)
    return deck_id
