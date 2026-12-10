"""The agent's tools: narrow, validated, and never raising into the loop.

The model chooses a tool and its arguments; this module decides whether they are valid and
what actually happens. Every failure becomes `{"error": "..."}` for the model to explain.
All DB and pipeline calls are blocking, so they run in a worker thread (CLAUDE.md § Async).
"""

import asyncio
import dataclasses
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Protocol

import db
import obs
import pipeline
from agent.llm import ToolCall
from reports import REPORTS
from slides import deck_url

log = logging.getLogger(__name__)

FIRST_MONTH = date(2019, 1, 1)  # first complete month of data in thelook_ecommerce
DEFAULT_LIMIT, MAX_LIMIT = 5, 20
MAX_ERROR_CHARS = 300


class ToolError(Exception):
    """A problem with the request itself; the message is written for the model."""


class ConfirmationRequired(Exception):
    """Raised by a `ToolContext.confirm` that can't wait for the answer: "ask the human this,
    then call the tool again". `execute_tool` lets it through to the transport.

    Only the MCP server raises it (protocol 2026-07-28 can't ask mid-call; it returns the
    question and the client retries with the answer). The REPL and Slack wait instead.
    """

    def __init__(self, question: str) -> None:
        super().__init__(question)
        self.question = question


class JobSubmitter(Protocol):
    def submit(self, run: pipeline.Run) -> None: ...


@dataclass
class ToolContext:
    """What tools may use besides the pipeline. Supplied by the transport (REPL, Slack)."""

    jobs: JobSubmitter
    confirm: Callable[[str], Awaitable[bool]]  # asks the human; the model can't answer it
    today: Callable[[], date] = field(default=date.today)
    # Who asked, stored on the run row (Slack: channel + thread). Never shown to the model.
    origin: dict[str, Any] | None = None


# --- validation ------------------------------------------------------------------------


def latest_complete_month(today: date) -> date:
    return (today.replace(day=1) - timedelta(days=1)).replace(day=1)


def parse_month(text: object, today: date) -> date:
    """ "YYYY-MM" → first day of that month, if it's a complete month with data."""
    if not isinstance(text, str):
        raise ToolError(f"month must be a string like 2026-09, got {text!r}")
    parts = text.strip().split("-")
    if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
        raise ToolError(f"month must look like YYYY-MM, e.g. 2026-09; got {text!r}")
    try:
        month = date(int(parts[0]), int(parts[1]), 1)
    except ValueError:
        raise ToolError(f"{text!r} is not a valid month") from None

    latest = latest_complete_month(today)
    if month > latest:
        raise ToolError(
            f"{text} is not a complete month yet; the latest complete month is {latest:%Y-%m}"
        )
    if month < FIRST_MONTH:
        raise ToolError(f"no data before {FIRST_MONTH:%Y-%m}; got {text}")
    return month


def check_report_type(key: object) -> str:
    if not isinstance(key, str) or key not in REPORTS:
        available = ", ".join(sorted(REPORTS))
        raise ToolError(f"unknown report_type {key!r}; available: {available}")
    return key


def short(text: str) -> str:
    return text if len(text) <= MAX_ERROR_CHARS else text[: MAX_ERROR_CHARS - 1] + "…"


# --- blocking helpers (run via asyncio.to_thread) --------------------------------------


def _query[T](fn: Callable[..., T], *args: Any) -> T:
    with db.connect() as conn:
        return fn(conn, *args)


def _claim(
    key: str,
    month: date,
    replace: bool,
    confirmed: str | None,
    origin: dict[str, Any] | None = None,
) -> pipeline.Run:
    """Claim the run; allow replacing only the deck the user confirmed (or none was known).

    The check and the confirmation happen before the claim, and a confirmation can wait two
    minutes: another user's run may finish meanwhile with a new deck nobody agreed to trash.
    Once claimed, no other run for this month can start, so re-checking here is final.
    """
    run = pipeline.claim_run(key, month, replace=replace, origin=origin)
    if replace:
        try:
            latest = _query(db.latest_succeeded, key, month)
            changed = (latest["deck_id"] if latest is not None else None) != confirmed
        except Exception:  # the run is claimed now: never raise, take the safe side instead
            log.warning("re-check before replacing failed; not replacing", exc_info=True)
            changed = True
        if changed:
            run = dataclasses.replace(run, replace=False)  # the run then fails with DeckExists
    return run


def _iso(value: date | datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _run_view(row: dict[str, Any]) -> dict[str, Any]:
    """A run row as the model sees it: JSON-safe, deck as a URL, errors shortened."""
    view: dict[str, Any] = {"status": row["status"]}
    for key in ("report_type", "step"):
        if row.get(key) is not None:
            view[key] = row[key]
    if row.get("month") is not None:
        view["month"] = f"{row['month']:%Y-%m}"
    if row.get("deck_id"):
        view["deck_url"] = deck_url(row["deck_id"])
    if row.get("error"):
        view["error"] = short(row["error"])
    for key in ("started_at", "finished_at"):
        if key in row:
            view[key] = _iso(row[key])
    return view


# --- tools -----------------------------------------------------------------------------


async def list_report_types(ctx: ToolContext) -> dict[str, Any]:
    return {
        "report_types": [
            {"key": r.key, "title": r.title, "description": r.description} for r in REPORTS.values()
        ]
    }


async def get_report_status(ctx: ToolContext, report_type: object, month: object) -> dict[str, Any]:
    key = check_report_type(report_type)
    m = parse_month(month, ctx.today())
    row = await asyncio.to_thread(_query, db.latest_run, key, m)
    if row is None:
        return {"report_type": key, "month": f"{m:%Y-%m}", "status": "never_run"}
    return {"report_type": key, "month": f"{m:%Y-%m}", **_run_view(row)}


async def list_recent_reports(ctx: ToolContext, limit: object = DEFAULT_LIMIT) -> dict[str, Any]:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ToolError(f"limit must be an integer, got {limit!r}")
    clamped = max(1, min(limit, MAX_LIMIT))
    rows = await asyncio.to_thread(_query, db.recent_runs, clamped)
    return {"reports": [_run_view(r) for r in rows]}


async def generate_report(
    ctx: ToolContext, report_type: object, month: object, regenerate: object = False
) -> dict[str, Any]:
    key = check_report_type(report_type)
    m = parse_month(month, ctx.today())
    if not isinstance(regenerate, bool):
        raise ToolError(f"regenerate must be true or false, got {regenerate!r}")
    base = {"report_type": key, "month": f"{m:%Y-%m}"}

    existing = await asyncio.to_thread(_query, db.latest_succeeded, key, m)
    confirmed = existing["deck_id"] if existing is not None else None
    if existing is not None:
        url = deck_url(existing["deck_id"])
        if not regenerate:
            return {**base, "status": "exists", "deck_url": url}
        # D5: replacing a deck needs a human yes, asked by the harness, not the model.
        # "move the old deck to the trash" is what slides.create_deck does (trash_existing).
        question = (
            f"A {REPORTS[key].title} for {m:%B %Y} already exists ({url}). "
            "Generate a new one and move the old deck to the trash?"
        )
        if not await ctx.confirm(question):
            return {
                **base,
                "status": "declined",
                "deck_url": url,
                # Spelled out: without it the 4B model reported "declined because it exists".
                "note": "The user chose to keep the existing deck; nothing was generated.",
            }

    # replace=regenerate: a plain request never trashes a deck, even one that appears while
    # this run is working (another user's run); a known deck was confirmed above (D5).
    run = await asyncio.to_thread(  # may raise "running"
        _claim, key, m, regenerate, confirmed, ctx.origin
    )
    ctx.jobs.submit(run)
    return {
        **base,
        "status": "started",
        "run_id": run.run_id,
        "note": "Takes about a minute; the deck link is posted when it is ready.",
    }


# --- registry & dispatch ---------------------------------------------------------------

_MONTH = {
    "type": "string",
    "description": (
        f"Month as YYYY-MM, e.g. 2026-09. Must be a complete month, {FIRST_MONTH:%Y-%m} or later."
    ),
}


def _report_type_schema() -> dict[str, Any]:
    return {
        "type": "string",
        "enum": sorted(REPORTS),
        "description": "Report type key; see list_report_types.",
    }


def _function(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


TOOL_SCHEMAS: list[dict[str, Any]] = [
    _function(
        "list_report_types",
        "List the report types that can be generated and what each one contains.",
        {},
        [],
    ),
    _function(
        "get_report_status",
        "Get the latest run of a report for a month: running, succeeded (with deck link), "
        "failed, needs_review, or never_run.",
        {"report_type": _report_type_schema(), "month": _MONTH},
        ["report_type", "month"],
    ),
    _function(
        "list_recent_reports",
        "List the most recent report runs across all report types, newest first.",
        {
            "limit": {
                "type": "integer",
                "description": f"How many runs to return, 1-{MAX_LIMIT}. Default {DEFAULT_LIMIT}.",
            }
        },
        [],
    ),
    _function(
        "generate_report",
        "Start generating a report as a Google Slides deck for one complete month. Returns "
        "immediately with status 'started' (link posted later), 'exists' (a deck already "
        "exists; its link is returned), 'declined', or an error.",
        {
            "report_type": _report_type_schema(),
            "month": _MONTH,
            "regenerate": {
                "type": "boolean",
                "description": "true only if the user explicitly asks to redo or regenerate an "
                "existing report. The user will be asked to confirm.",
            },
        },
        ["report_type", "month"],
    ),
]

HANDLERS: dict[str, Callable[..., Awaitable[dict[str, Any]]]] = {
    "list_report_types": list_report_types,
    "get_report_status": get_report_status,
    "list_recent_reports": list_recent_reports,
    "generate_report": generate_report,
}


async def execute_tool(call: ToolCall, ctx: ToolContext) -> dict[str, Any]:
    """Run one tool call. Failures become {"error": ...}; it raises only on cancellation and
    `ConfirmationRequired` (which the REPL and Slack never trigger).

    Logs exactly one `tool_call` trace record per call, on every path (Phase 8)."""
    elapsed = obs.timer()
    outcome, result = "error", None  # anything unexpected that escapes is an error
    try:
        result = await _execute(call, ctx)
        outcome = "error" if "error" in result else str(result.get("status", "ok"))
        return result
    except ConfirmationRequired:
        outcome = "input_required"
        raise
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        obs.event(
            log,
            "tool_call",
            tool=call.name,
            args=call.arguments,  # report types, months, limits, flags: nothing sensitive
            outcome=outcome,
            error=result.get("error") if result else None,
            run_id=result.get("run_id") if result else None,
            ms=elapsed(),
        )


async def _execute(call: ToolCall, ctx: ToolContext) -> dict[str, Any]:
    handler = HANDLERS.get(call.name)
    if handler is None:
        return {"error": short(f"unknown tool {call.name!r}; available: {', '.join(HANDLERS)}")}
    if call.arguments is None:
        return {"error": short(call.arguments_error or "arguments could not be read")}
    try:
        inspect.signature(handler).bind(ctx, **call.arguments)
    except TypeError as e:  # missing, unexpected or duplicated arguments
        return {"error": short(f"invalid arguments for {call.name}: {e}")}

    try:
        return await handler(ctx, **call.arguments)
    except ToolError as e:
        return {"error": short(str(e))}
    except ConfirmationRequired:  # not a failure: the transport asks and the call is retried
        raise
    except Exception as e:  # pipeline/DB failures: report, don't crash the conversation
        error = short(f"{type(e).__name__}: {e}")
        log.warning("tool %s failed: %s", call.name, error)  # one line in the chat terminal
        log.debug("tool %s traceback", call.name, exc_info=True)
        return {"error": error}
