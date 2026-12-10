"""slider-agent as an MCP server: the third transport, after the REPL and Slack (Phase 7).

The client brings its own model (Claude in Claude Desktop), so `agent/loop.py` and the qwen
prompt aren't used here. The server only exposes the tools from `agent/tools.py`: the same
schemas (from `TOOL_SCHEMAS`, not re-derived from type hints) and the same validation
(`execute_tool`). Spec: `docs/features/mcp-server/SPEC.md`.

stdout carries the protocol: nothing here may print. Logs go to a file.
"""

import asyncio
import hashlib
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from datetime import date
from pathlib import Path
from typing import Any

import mcp_types as types
from mcp.server import Server
from mcp.server.context import ServerRequestContext
from mcp.server.request_state import RequestStateBoundary, RequestStateSecurity
from mcp.server.stdio import stdio_server
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

import obs
from agent.jobs import JobRunner
from agent.llm import ToolCall
from agent.tools import (
    FIRST_MONTH,
    TOOL_SCHEMAS,
    ConfirmationRequired,
    JobSubmitter,
    ToolContext,
    ToolError,
    execute_tool,
    latest_complete_month,
)
from reports import REPORTS

log = logging.getLogger(__name__)

SERVER_NAME = "slider-agent"

Confirm = Callable[[str], Awaitable[bool]]


def instructions(today: date) -> str:
    """Facts the client's model must get right, computed in code (D10).

    Built when the server starts; a server left running past a month end only describes the
    newest month wrongly, and `parse_month` still validates every request with today's date.
    """
    latest = latest_complete_month(today)
    types_ = "; ".join(
        f"{r.title} (report_type {r.key}): {r.description.rstrip('.')}" for r in REPORTS.values()
    )
    return f"""slider-agent creates business report decks in Google Slides.
Today is {today:%Y-%m-%d}. Reports exist only for complete months from {FIRST_MONTH:%Y-%m} \
to {latest:%Y-%m}; "last month" is {latest:%Y-%m}.
Report types (the only ones that exist): {types_}.
- generate_report starts the run and returns at once with status "started": tell the user it \
has started. The deck takes a few minutes; call get_report_status when the user asks for it.
- "exists" means a deck is already there: share its link. Use regenerate=true only when the \
user asks to redo or replace a report; the server then asks the user to confirm.
- "declined" means the user kept the existing deck and nothing was generated.
- A tool error means nothing was started or changed."""


def _tools() -> list[types.Tool]:
    """The MCP view of `TOOL_SCHEMAS`: one source of truth for names, descriptions, schemas."""
    return [
        types.Tool(
            name=s["function"]["name"],
            description=s["function"]["description"],
            input_schema=s["function"]["parameters"],
        )
        for s in TOOL_SCHEMAS
    ]


def _result(result: dict[str, Any]) -> types.CallToolResult:
    text = json.dumps(result, ensure_ascii=False, default=str)
    return types.CallToolResult(content=[types.TextContent(text=text)], is_error="error" in result)


STARTED_NOTE = (
    "Takes a few minutes. Nothing is posted when it's done: call get_report_status for the link."
)


async def _never_confirm(question: str) -> bool:
    return False


# --- D5: confirmation via elicitation, in both protocol eras -----------------------------

CONFIRM_KEY = "confirm_replace"  # the input-request key in the modern era
CONFIRM_TIMEOUT = 120.0  # seconds, as in Slack; handshake era only (the modern era doesn't wait)
CONFIRM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "replace": {
            "type": "boolean",
            "title": "Replace the deck",
            "description": "Generate a new deck and move the old one to the trash.",
        }
    },
    "required": ["replace"],
}
NO_ELICITATION = (
    "This client can't ask the user to confirm replacing a deck, so nothing was changed. "
    "The deck can be regenerated from Slack or the terminal."
)


def fingerprint(question: str) -> str:
    """What `request_state` carries: an answer only counts for the question it was given to."""
    return hashlib.sha256(question.encode()).hexdigest()


def supports_form_elicitation(caps: types.ClientCapabilities | None) -> bool:
    if caps is None or caps.elicitation is None:
        return False
    e = caps.elicitation
    return e.form is not None or e.url is None  # an empty `elicitation: {}` means form


def _said_yes(answer: object) -> bool:
    """Only an accepted form with `replace: true` is a yes (decline, cancel, junk: no)."""
    return (
        isinstance(answer, types.ElicitResult)
        and answer.action == "accept"
        and answer.content is not None
        and answer.content.get("replace") is True
    )


def make_confirm(ctx: ServerRequestContext[Any], params: types.CallToolRequestParams) -> Confirm:
    """`ToolContext.confirm` for one tools/call request, by the era the client negotiated."""

    async def confirm(question: str) -> bool:
        if not supports_form_elicitation(ctx.session.client_capabilities):
            raise ToolError(NO_ELICITATION)  # an error, not "declined": nobody was asked

        if ctx.protocol_version in MODERN_PROTOCOL_VERSIONS:
            # Can't ask mid-call: the first round returns the question (InputRequiredResult),
            # and the client retries with the answer. The handler runs again from the start,
            # which is safe because nothing before confirm() has side effects.
            answer = (params.input_responses or {}).get(CONFIRM_KEY)
            if answer is not None and params.request_state == fingerprint(question):
                return _said_yes(answer)
            raise ConfirmationRequired(question)  # first round, or the question changed

        try:
            answer = await asyncio.wait_for(
                ctx.session.elicit_form(
                    question, CONFIRM_SCHEMA, related_request_id=ctx.request_id
                ),
                CONFIRM_TIMEOUT,
            )
        except Exception:  # timeout, client error, bad reply: no answer is a no (D5)
            log.warning("confirmation got no usable answer; treating it as no", exc_info=True)
            return False
        return _said_yes(answer)

    return confirm


def _ask(question: str) -> types.InputRequiredResult:
    request = types.ElicitRequest(
        params=types.ElicitRequestFormParams(message=question, requested_schema=CONFIRM_SCHEMA)
    )
    return types.InputRequiredResult(
        input_requests={CONFIRM_KEY: request}, request_state=fingerprint(question)
    )


def build_server(
    jobs: JobSubmitter,
    today: Callable[[], date] = date.today,
    make_confirm: Callable[[ServerRequestContext[Any], types.CallToolRequestParams], Confirm]
    | None = None,
) -> Server[Any]:
    """The MCP server over `agent/tools.py`. `make_confirm` builds `ToolContext.confirm` for one
    request; without it every confirmation is "no" (a deck is never replaced)."""

    async def list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=_tools())

    async def call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult | types.InputRequiredResult:
        # MCP over stdio has no thread id: one tools/call is the unit a log reader can follow.
        with obs.bind(transport="mcp", conversation=f"mcp:{ctx.request_id}"):
            elapsed = obs.timer()
            outcome = "cancelled"
            try:
                response = await _call(ctx, params)
                outcome = (
                    "input_required"
                    if isinstance(response, types.InputRequiredResult)
                    else "error"
                    if response.is_error
                    else "ok"
                )
                return response
            finally:
                obs.event(
                    log,
                    "mcp_call",
                    tool=params.name,
                    protocol_version=ctx.protocol_version,
                    outcome=outcome,
                    ms=elapsed(),
                )

    async def _call(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult | types.InputRequiredResult:
        confirm = make_confirm(ctx, params) if make_confirm is not None else _never_confirm
        tool_ctx = ToolContext(jobs=jobs, confirm=confirm, today=today)
        call = ToolCall(id=str(ctx.request_id), name=params.name, arguments=params.arguments or {})
        try:
            result = await execute_tool(call, tool_ctx)
        except ConfirmationRequired as e:  # modern era: ask, and the client calls again
            return _ask(e.question)
        if result.get("status") == "started":  # the shared note says "posted": not over MCP
            result["note"] = STARTED_NOTE
        return _result(result)

    server: Server[Any] = Server(
        SERVER_NAME,
        instructions=instructions(today()),
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    # The client echoes requestState back, so it is attacker-controlled (spec). The SDK's
    # boundary seals what we send and verifies the echo: an expiry (600 s), bound to this tool
    # and arguments, and the handler only sees the fingerprint we minted. MCPServer installs
    # it by default; the lowlevel Server needs it added. Keys are per process: a restart
    # invalidates pending questions (the client gets "Invalid or expired requestState").
    server.middleware.append(
        RequestStateBoundary(RequestStateSecurity.ephemeral(), default_audience=SERVER_NAME)
    )
    return server


# --- process -----------------------------------------------------------------------------

# Next to this file, not the working directory; AGENT_LOG_FILE overrides.
LOG_FILE = str(Path(__file__).resolve().parent / "slider-agent-mcp.log")


async def _log_outcome(text: str) -> None:
    """MCP can't post into the chat later (FR-4): the outcome goes to the log, and the user
    asks get_report_status for the link."""
    log.info("run finished: %s", text)


async def main() -> None:
    jobs = JobRunner(_log_outcome)  # one run at a time: the local LLM is shared
    server = build_server(jobs, make_confirm=make_confirm)
    log.info("MCP server starting")
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
    if jobs.active:  # stdin closed (client quit): let started runs record their outcome
        log.info("client gone; waiting for %d run(s) to finish", jobs.active)
        await jobs.wait()
    log.info("MCP server stopped")


def run() -> None:
    # stdout is the protocol: logs go to a file, never to stdout.
    obs.setup_logging("mcp", file=os.environ.get("AGENT_LOG_FILE") or LOG_FILE)
    if not os.environ.get("DATABASE_URL"):
        sys.exit("Set DATABASE_URL first (scripts/mcp-server.sh loads .env).")  # to stderr
    asyncio.run(main())


if __name__ == "__main__":
    run()
