"""The fake world behind the tools during an eval run.

Tool validation stays real (`agent.tools.execute_tool`, `parse_month`, enums); only the
seams `tests/agent` also patch are replaced: `agent.tools._query` (the DB) and
`pipeline.claim_run`. Jobs are recorded, never executed, so no deck is ever created.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import patch

import db
import pipeline
import slides
from agent import loop
from agent.llm import ToolCall
from agent.tools import ToolContext, execute_tool
from evals.cases import Case
from evals.grade import RecordedCall, Transcript

TODAY = date(2026, 12, 2)  # fixed, so expected months never move
_STARTED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
_FINISHED = datetime(2026, 12, 1, 9, 1, tzinfo=UTC)


def _forbidden(name: str) -> Callable[..., Any]:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"eval world: evals must not call {name}")

    return boom


def deck_id(report_type: str, month: str) -> str:
    return f"eval-deck-{report_type}-{month}"


def _month(d: date) -> str:
    return f"{d:%Y-%m}"


class EvalWorld:
    """One run's state: what exists, what the model asked for, and what the tools returned."""

    def __init__(self, case: Case, today: date = TODAY) -> None:
        self.case = case
        self.transcript = Transcript()
        self.submitted: list[pipeline.Run] = []
        self.questions: list[str] = []  # confirmations the harness asked
        self.ctx = ToolContext(jobs=self, confirm=self._confirm, today=lambda: today)

    # ToolContext.jobs
    def submit(self, run: pipeline.Run) -> None:
        self.submitted.append(run)

    async def _confirm(self, question: str) -> bool:
        self.questions.append(question)
        return self.case.confirm

    # --- the DB, as `agent.tools._query` sees it -----------------------------------------

    def _row(self, report_type: str, month: str, status: str, run_id: int) -> dict[str, Any]:
        done = status == "succeeded"
        return {
            "id": run_id,
            "report_type": report_type,
            "month": date.fromisoformat(f"{month}-01"),
            "status": status,
            "step": None if done else "insights",
            "deck_id": deck_id(report_type, month) if done else None,
            "error": None,
            "started_at": _STARTED,
            "finished_at": _FINISHED if done else None,
        }

    def _rows(self) -> list[dict[str, Any]]:
        world = self.case.world
        running = [(t, m, "running") for t, ms in world.running.items() for m in ms]
        decks = [(t, m, "succeeded") for t, ms in world.decks.items() for m in ms]
        # Running rows first: they are newer.
        return [self._row(t, m, st, i) for i, (t, m, st) in enumerate(running + decks, 1)]

    def _query(self, fn: Callable[..., Any], *args: Any) -> Any:
        if fn is db.latest_succeeded:
            key, month = args
            m = _month(month)
            if self.case.world.has_deck(key, m):
                return {"id": 50, "deck_id": deck_id(key, m), "finished_at": _FINISHED}
            return None
        if fn is db.latest_run:
            key, month = args
            m = _month(month)
            rows = [r for r in self._rows() if r["report_type"] == key and _month(r["month"]) == m]
            return rows[0] if rows else None
        if fn is db.recent_runs:
            (limit,) = args
            return self._rows()[:limit]
        raise AssertionError(f"eval world: unexpected db call {fn!r}")

    def _claim(
        self,
        key: str,
        month: date,
        *,
        replace: bool = True,
        origin: dict[str, Any] | None = None,  # same signature as pipeline.claim_run
    ) -> pipeline.Run:
        m = _month(month)
        if self.case.world.is_running(key, m):
            raise RuntimeError(f"A {key} report for {m} is already running")
        return pipeline.Run(
            run_id=100 + len(self.submitted),
            report_key=key,
            month=month,
            template_id="eval",
            replace=replace,
        )

    # --- recording ---------------------------------------------------------------------

    async def _execute(self, call: ToolCall, ctx: ToolContext) -> dict[str, Any]:
        result = await execute_tool(call, ctx)
        self.transcript.calls.append(RecordedCall(call.name, call.arguments))
        self.transcript.results.append(result)
        return result

    @contextmanager
    def active(self) -> Iterator["EvalWorld"]:
        """Patch the tool seams for the duration of one run."""
        with (
            patch("agent.tools._query", self._query),
            patch("agent.tools.pipeline.claim_run", self._claim),
            patch.object(loop, "execute_tool", self._execute),
            # Tripwires for paths no tool uses today, so a future tool can't reach real
            # Postgres, BigQuery or Google from an eval (AC-2.1).
            patch.object(db, "connect", _forbidden("db.connect")),
            patch.object(pipeline, "execute_run", _forbidden("pipeline.execute_run")),
            patch.object(pipeline, "create_deck", _forbidden("pipeline.create_deck")),
            patch.object(slides, "create_deck", _forbidden("slides.create_deck")),
        ):
            yield self
