"""The agent loop: model ⇄ tools until the model answers in text or the step limit is hit.

Transport-agnostic: the REPL and (later) Slack each keep one `Conversation` and call
`run_agent` per user message.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import openai

import obs
from agent.llm import LLM, ToolCall
from agent.tools import FIRST_MONTH, TOOL_SCHEMAS, ToolContext, execute_tool, latest_complete_month
from reports import REPORTS

log = logging.getLogger(__name__)

MAX_STEPS = 6  # model turns per user message (D7)
MAX_HISTORY = 20  # messages kept between user messages (D7)

STEP_LIMIT_REPLY = "I stopped after too many steps without finishing. Please try rephrasing."
MODEL_UNAVAILABLE_REPLY = "I can't reach the language model right now. Please try again shortly."
EMPTY_REPLY = "Sorry, I don't have an answer to that. Could you rephrase?"


@dataclass
class Conversation:
    """History without the system prompt, which is rebuilt every turn (today's date moves)."""

    messages: list[dict[str, Any]] = field(default_factory=list)


def trim_history(messages: list[dict[str, Any]], max_messages: int) -> list[dict[str, Any]]:
    """Keep roughly the last `max_messages`, always starting at a user message.

    Starting at a user message guarantees the kept history never begins with a `tool` result
    or an assistant message whose tool results were cut off, which the API would reject.
    """
    if len(messages) <= max_messages:
        return messages
    start = len(messages) - max_messages
    for i in range(start, len(messages)):
        if messages[i]["role"] == "user":
            return messages[i:]
    # No user message in the window (one very long tool exchange): keep the latest turn whole.
    # Bounded in practice: one turn is at most ~2 * MAX_STEPS + 2 messages.
    users = [i for i, m in enumerate(messages) if m["role"] == "user"]
    return messages[users[-1] :] if users else []  # no user message at all: nothing valid


def month_names(today: date) -> dict[str, str]:
    """Month name → its most recent complete occurrence as YYYY-MM, e.g. December → 2025-12.

    Computed in code and handed to the model as a table: a 4B model gets this date arithmetic
    wrong when it has to infer it from examples.
    """
    month = latest_complete_month(today)
    names: dict[str, str] = {}
    while len(names) < 12:
        names.setdefault(f"{month:%B}", f"{month:%Y-%m}")
        month = (month.replace(day=1) - timedelta(days=1)).replace(day=1)
    return names


def system_prompt(today: date) -> str:
    latest = latest_complete_month(today)
    table = ", ".join(f"{name} = {ym}" for name, ym in month_names(today).items())
    # Computed from the registry (D10), so the model needn't call list_report_types first.
    types = "; ".join(
        f"{r.title} (report_type {r.key}): {r.description.rstrip('.')}" for r in REPORTS.values()
    )
    if len(REPORTS) == 1:
        unnamed = f"use {next(iter(REPORTS.values())).title}"
    else:
        # qwen3.5:4b ignores this and picks the first type (Phase 4 evals: 0/6, also with
        # firmer wording). Kept as the intended behaviour; see evals/README.md.
        unnamed = "ask which one"
    return f"""You are slider-agent. You create business report decks in Google Slides.
Today is {today:%Y-%m-%d}. Reports exist only for complete months from {FIRST_MONTH:%Y-%m} \
to {latest:%Y-%m}.

Report types (the only ones that exist): {types}.

Rules:
- Use tools to act and to check facts. Never invent links, statuses, numbers or report types.
- A month named without a year means exactly this month (copy it): {table}. If the user \
gives a year, keep that year exactly ("December 2026" is 2026-12), even if the month isn't \
available.
- "Last month" means {latest:%Y-%m}.
- If the user did not name a month (e.g. "make me a report"), call no tool: ask which month. \
Never choose a month for the user.
- If the user did not name a report type, {unnamed}. If they ask for a kind of report not \
listed above (marketing, churn, …), call no tool: say it isn't available and name the types \
that are. Never make a different type instead.
- generate_report returns at once with status "started": say it has started and that the \
link will be posted here when ready. Don't call get_report_status to wait for it.
- If generate_report returns "exists", share the link and ask whether to regenerate it. Only \
call it again with regenerate=true if the user says yes.
- If the user asks to redo, regenerate or replace a report, call generate_report with \
regenerate=true straight away: the system asks the user to confirm, so don't ask first.
- If generate_report returns "declined", the user said no: nothing was regenerated. Say the \
existing deck was kept and give its link. Don't offer to regenerate it.
- If a tool returns an error, nothing was started or changed: never say it started. Explain \
the error in plain words (e.g. that report is already being generated) and suggest what to do.
- Answer in one or two short sentences. Always give deck links in full."""


def _tool_message(call: ToolCall, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": call.id,
        "content": json.dumps(result, ensure_ascii=False, default=str),
    }


async def run_agent(
    conversation: Conversation,
    user_text: str,
    ctx: ToolContext,
    llm: LLM,
    on_tool_call: Callable[[ToolCall], None] | None = None,
) -> str:
    """Handle one user message; returns the reply text.

    The turn works on a copy of the history and only commits it when it ends normally, so an
    exception or cancellation (Ctrl-C mid tool call) can't leave tool calls without results —
    the next request would be rejected by the API.
    """
    history = [*trim_history(conversation.messages, MAX_HISTORY)]
    history.append({"role": "user", "content": user_text})
    stats = _TurnStats()
    elapsed = obs.timer()
    reply: str | None = None
    try:
        reply = await _turn(history, ctx, llm, on_tool_call, stats)
    except BaseException as e:
        stats.outcome = "cancelled" if isinstance(e, asyncio.CancelledError) else "error"
        raise
    finally:
        _log_turn(stats, user_text, reply, elapsed())
    conversation.messages = history
    return reply


@dataclass
class _TurnStats:
    """What one turn did, for its trace record (Phase 8)."""

    steps: int = 0  # model calls
    tools: list[str] = field(default_factory=list)
    model_ms: int = 0
    outcome: str = "reply"  # reply | empty | step_limit | model_unavailable | error | cancelled


def _log_turn(stats: _TurnStats, user_text: str, reply: str | None, ms: int) -> None:
    text: dict[str, Any]
    if obs.message_text_enabled():
        text = {"text": obs.truncate(user_text), "reply": obs.truncate(reply or "") or None}
    else:
        text = {"text_len": len(user_text), "reply_len": len(reply) if reply else None}
    obs.event(
        log,
        "turn",
        steps=stats.steps,
        tools=stats.tools,
        model_ms=stats.model_ms,
        outcome=stats.outcome,
        ms=ms,
        **text,
    )


async def _turn(
    history: list[dict[str, Any]],
    ctx: ToolContext,
    llm: LLM,
    on_tool_call: Callable[[ToolCall], None] | None,
    stats: _TurnStats,
) -> str:
    for _ in range(MAX_STEPS):
        prompt = {"role": "system", "content": system_prompt(ctx.today())}
        stats.steps += 1
        model_time = obs.timer()
        try:
            turn = await llm.chat([prompt, *history], TOOL_SCHEMAS)
        except (
            openai.APIConnectionError,
            openai.InternalServerError,
            openai.NotFoundError,
            openai.RateLimitError,
        ):
            # Unreachable, timed out (APITimeoutError is a connection error), 5xx, model not
            # pulled (404) or rate-limited (429). Anything else, e.g. 400, means our request is
            # wrong: a bug, so it propagates.
            log.warning("LLM call failed", exc_info=True)
            stats.model_ms += model_time()
            stats.outcome = "model_unavailable"
            return _reply(history, MODEL_UNAVAILABLE_REPLY)
        stats.model_ms += model_time()

        history.append(turn.message)
        if not turn.tool_calls:
            text = turn.content.strip()
            stats.outcome = "reply" if text else "empty"
            return text or EMPTY_REPLY

        for call in turn.tool_calls:  # in order; each gets exactly one result message
            if on_tool_call is not None:
                on_tool_call(call)
            stats.tools.append(call.name)
            result = await execute_tool(call, ctx)
            history.append(_tool_message(call, result))

    stats.outcome = "step_limit"
    return _reply(history, STEP_LIMIT_REPLY)


def _reply(history: list[dict[str, Any]], text: str) -> str:
    """A reply the harness writes itself, recorded so the history stays well-formed."""
    history.append({"role": "assistant", "content": text})
    return text
