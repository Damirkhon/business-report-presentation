# slider-agent as an MCP server

Branch: `feature/p7-mcp-server` · Plan phase: [`docs/agent-plan.md` § Phase 7](../../agent-plan.md)

## Context
slider-agent has two conversational transports over one core: the terminal REPL
(`agent/cli.py`) and Slack (`slack_app.py`). Both drive qwen through `agent/loop.py`, and the
model calls the four tools in `agent/tools.py`. D1 deferred MCP: "a second transport over the
same `agent/tools.py`". This phase adds that transport.

What changes is **who the model is**. With MCP the client brings its own model (Claude in
Claude Desktop). So `agent/loop.py`, the qwen system prompt and `evals/` aren't used. The server
only exposes the tools, and the client's model decides when to call them. What must not
change: tool names, schemas and validation (D6); the code still asks a human before replacing a
deck (D5); and a run starts at once and finishes in the background (D4).

Decisions made in the interview:
- **Client:** Claude Desktop, launched as a local stdio server. *Changed during the manual
  check:* macOS blocks the processes Claude Desktop starts from reading `~/Desktop` and
  `~/Documents`, even with Claude's Desktop permission on, and this repo lives under `~/Desktop`.
  The check ran in **Claude Code** instead (`claude mcp add slider-agent -- …/scripts/mcp-server.sh`).
  Claude Desktop needs the repo outside those folders (for example `~/code`).
- **Confirmation:** use MCP *elicitation* in both protocol eras (see below). If the client
  doesn't support it, the tool returns an error (AC-3.5).
- **Config:** a committed wrapper script loads `.env`, so the client config holds no secrets.
- **Tools:** all four.

**Two protocol eras (found in task 1, `mcp` 2.3.0).** The client picks the protocol version
when it connects, and "ask the user" works differently in each:
- **Handshake era (≤ 2025-11-25):** the server sends `elicitation/create` *during* the tool
  call and waits for the answer. Our `ctx.confirm(question)` simply awaits it, as in the REPL
  and Slack.
- **Modern era (2026-07-28):** the server can't send requests mid-call. The tool returns an
  `InputRequiredResult` with the question. The client asks the user and calls the tool again
  with `input_responses` (and the echoed `request_state`), and the handler starts over.

This server supports both (decision A). The SDK's high-level `MCPServer` would handle both eras
too, but it builds tool schemas from type hints, which would be a second source of truth (D6).

Conventions: `CLAUDE.md`. Design decisions D1–D10: `docs/agent-plan.md` § 2.

## Requirements
- **FR-1 Same tools.** The server lists exactly the tools in `agent/tools.py`.
  - **AC-1.1** `list_tools` returns the names in `TOOL_SCHEMAS`. Each `inputSchema` is the
    `function.parameters` from `TOOL_SCHEMAS` and each `description` is the schema's
    description. Both are generated from `TOOL_SCHEMAS`, not copied (test compares them).
  - **AC-1.2** Each call goes through `execute_tool`, so validation and error text are the
    same as in the REPL and Slack. An invalid month gives the same `error` as `execute_tool`.
  - **AC-1.3** The result is the tool's dict as JSON text. A result with an `error` key sets
    `isError: true`.
- **FR-2 Context for the client's model (D10).** The server's MCP `instructions` are built in
  code when the server starts. They state today's date and the available month range
  (`FIRST_MONTH` to `latest_complete_month`), list the report types from `REPORTS`, and say:
  - `generate_report` starts the run and returns at once; ask `get_report_status` later for the
    link;
  - use `regenerate=true` only when the user asks to redo a report; the server asks the user to
    confirm;
  - `declined` means the user kept the existing deck, and nothing was generated.
  - **AC-2.1** The instructions contain every registered type's title and key, plus the latest
    complete month for a fixed `today`.
- **FR-3 Confirmation before replacing (D5).** `ToolContext.confirm` is implemented with MCP
  elicitation, chosen per request by the era the connection negotiated. The question is the
  text `generate_report` builds; the form is one required boolean, `replace`. Only "accept"
  with `replace = true` counts as yes, and then the run is claimed with `replace=True`.
  - **AC-3.1 Handshake era:** the server sends `elicitation/create` mid-call (with the related
    request id) and continues with the answer.
  - **AC-3.2 Modern era, first call:** `confirm` raises `ConfirmationRequired(question)`, and the
    call returns an `InputRequiredResult`. It holds one elicitation input request under a fixed
    key, and its `request_state` carries a fingerprint (hash) of the question. Nothing is
    claimed.
  - **AC-3.3 Modern era, retry:** if the retry's `input_responses` answer that key *and* the
    echoed fingerprint matches the question the handler builds now, `confirm` returns that
    answer. If the fingerprint doesn't match (for example, the deck changed between the calls),
    the server asks again with a new `InputRequiredResult` and never uses the old answer.
  - **AC-3.4** Decline, cancel, "accept" with no or with an invalid form, an error, or no answer
    within `CONFIRM_TIMEOUT` (120 s, as in Slack; handshake era) → `declined`, and nothing is
    claimed.
  - **AC-3.5** If the client didn't declare the form-elicitation capability, the server asks
    nothing, claims nothing, and returns a tool **error**: the client can't confirm, so
    regenerate from Slack or the terminal. (Changed during implementation: `declined` with its
    shared note, "the user chose to keep the existing deck", would be untrue, because nobody was
    asked.)
  - **AC-3.6** The REPL and Slack are unaffected: their `confirm` never raises
    `ConfirmationRequired`, and all their tests pass unchanged.
- **FR-3b Replays are safe.** In the modern era `generate_report` runs again from the start on
  the retry. That is safe because nothing before `confirm` has side effects (only reads), and
  `_claim` still re-checks that the deck is the one confirmed.
  - **AC-3b.1** The first round of a modern-era regenerate claims nothing and submits no job.
    The retry with "yes" claims once and submits once.
- **FR-4 Runs finish in the background (D4).** `generate_report` returns `started` at once. The
  run executes in a `JobRunner` owned by the server (`max_concurrent=1`, the local LLM is
  shared).
  - **AC-4.1** When a run ends, the server logs one line that includes the deck URL or failure
    type. MCP can't post into the chat later, so the user asks again: "is it done?" →
    `get_report_status` → the link.
- **FR-5 Startup.** `scripts/mcp-server.sh` changes to the repo directory, loads `.env`, and
  runs `exec uv run python mcp_server.py`. The Claude Desktop config example in this spec points
  to the script and contains no env values.
- **NFR-1 stdout is the protocol.** Nothing but MCP messages may be written to stdout: logging
  goes to a file (`AGENT_LOG_FILE`, as in the REPL) and/or stderr, and nothing prints. Test: a
  tool call over the in-memory session leaves `capsys` stdout empty.
- **NFR-2 Async rules hold.** Blocking work runs only through the tool handlers, which already
  use `asyncio.to_thread`. The server adds no blocking calls in `async def`, and it keeps a
  reference to every task it starts.
- **NFR-3 No secrets out.** The wrapper script doesn't echo the environment, and the server
  logs no env values. Tool errors are the existing `short(...)` texts, the same as the REPL.

## Design
- **Data model / migrations:** none.
- **Interfaces:**
  - `mcp_server.py` (repo root, a transport like `slack_app.py`):
    - `build_server(jobs, today=date.today) -> Server`: registers `list_tools` and `call_tool`
      and sets the instructions.
    - `instructions(today) -> str`.
    - `make_confirm(request_ctx, params) -> Callable[[str], Awaitable[bool]]`: checks the
      form-elicitation capability, then works per era. Handshake era: `elicit_form` with a
      timeout. Modern era: if the retry carries a matching answer, return it; otherwise raise
      `ConfirmationRequired`.
    - In `call_tool`: catch `ConfirmationRequired`, then return `InputRequiredResult` with
      `input_requests={CONFIRM_KEY: <elicitation request>}` and
      `request_state=<fingerprint>`.
    - `main()`: logging, `JobRunner`, and stdio transport. On EOF it waits for in-flight runs,
      like `agent/cli.py`.
  - Use the MCP Python SDK's **low-level `Server`** (or FastMCP with tools registered from
    `TOOL_SCHEMAS`), not FastMCP's `@tool` decorators. Decorators derive schemas from Python type
    hints, which would make a second source of truth; the handlers take `object` arguments on
    purpose, because validation is in code (D6).
  - `call_tool(name, arguments)` → `execute_tool(ToolCall(id=<request id>, name=name,
    arguments=arguments), ctx)` with `ctx = ToolContext(jobs=jobs,
    confirm=elicit_confirm(session))`, built per request.
  - `agent/tools.py`, one small, transport-agnostic change: add
    `class ConfirmationRequired(Exception)`, which carries the question. `execute_tool`
    re-raises it (an `except ConfirmationRequired: raise` before the generic `except
    Exception`) instead of turning it into `{"error": ...}`. Its docstring says a `confirm` may
    raise it to mean "can't answer now; ask and call again". The `declined` note stays as it
    is: a client without elicitation gets a `ToolError` from `confirm` instead (AC-3.5).
- **Files:**
  - Add: `mcp_server.py`, `scripts/mcp-server.sh` (executable), `tests/mcp/`.
  - Change: `pyproject.toml`/`uv.lock` (`mcp` dependency), `CLAUDE.md` (layout row,
    command, architecture picture), `docs/agent-plan.md` (status, Delivered note).
  - Must **not** change: `pipeline.py`, `reports/`, `insights.py`, `slides.py`, `db.py`,
    `agent/loop.py`, `agent/cli.py`, `slack_app.py`. `agent/tools.py` changes only as described
    above.
- **Claude Desktop config** (`claude_desktop_config.json`, documented, not committed):
  `{"mcpServers": {"slider-agent": {"command": "/abs/path/to/repo/scripts/mcp-server.sh"}}}`.
  GUI apps don't get your shell `PATH`, so the script calls `uv` by absolute path or through a
  login shell.
- **Failure modes:**
  - Ollama is down: runs fail with the usual failure log line, and status shows `failed`.
  - DB is down: tool `{error}`, `isError`.
  - The client quits mid-run: the process is killed and the row is left to stale cleanup
    (known limitation; Phase 10 fixes it).
  - The user never answers the elicitation: after 120 s the answer is `declined`.
  - `.env` is missing: the script exits non-zero, and Claude Desktop shows the server as failed.
- **Testing** (`tests/mcp/`, no Docker, no network):
  - Use the SDK's in-memory client/server session pair, with `db`/`pipeline` stubbed at the
    `agent.tools` seams as in `tests/agent/`.
  - Cover AC-1.x (list and compare to `TOOL_SCHEMAS`, a validation error, `isError`).
  - Cover AC-2.1 with a fixed `today`.
  - Cover AC-3.x in **both eras**. Connect the client at a handshake version and at 2026-07-28.
    - Handshake era: an elicitation callback that answers accept-yes, accept-no, decline,
      cancel, raises, or never answers (short timeout patched).
    - Modern era: the first call returns `InputRequiredResult`. The retry with yes, no, decline,
      or a stale fingerprint gives started / declined / declined / asked again.
    - Count claims and submits for AC-3b.1.
    - A client without the elicitation capability gets the `NO_ELICITATION` tool error and no request.
  - AC-3.6: a test in `tests/agent/` that `execute_tool` re-raises `ConfirmationRequired`.
    The existing REPL and Slack tests pass unchanged.
  - AC-4.1: a run is submitted, and its outcome is logged (`caplog`).
  - NFR-1: stdout stays empty.
  - No eval cases: the model is Claude, which the evals don't drive. The manual check covers
    behaviour.

## Task breakdown
1. ✅ Add `mcp` (2.3.0) with `uv add`, and read the SDK. Found the two protocol eras (see
   Context), which led to decision A.
2. `mcp_server.py`: `list_tools`/`call_tool` over `TOOL_SCHEMAS`/`execute_tool`, and
   `instructions`, with tests (via `test-author`).
3. `ConfirmationRequired` in `agent/tools.py`, plus its `execute_tool` test.
4. Elicitation `confirm` for both eras: capability check, timeout, fingerprint,
   `InputRequiredResult`, every answer mapped to a bool, and a `ToolError` without elicitation. Tests
   in both eras.
5. `main()`, logging to a file, `scripts/mcp-server.sh`, the stdout test.
6. Manual check in Claude Desktop (DoD), then docs: `CLAUDE.md`, plan status, Delivered note.
   Record which era Claude Desktop negotiated and whether it supports elicitation.

## Out of scope
- Other clients (Claude Code, MCP Inspector), though the same stdio server should work with
  them.
- Remote or HTTP transport, auth, multiple users.
- Push notifications when a run finishes, MCP resources and prompts, and progress reporting.
- Evals for Claude's tool use.
- Changing the REPL or Slack behaviour.

## Open questions
- **Which era does Claude Desktop negotiate, and does it support elicitation?** Without
  elicitation, regenerate always returns the no-elicitation error over MCP. That was chosen, but it's worth knowing
  and recording in the Delivered note.
- **Is `request_state` trusted?** No. The client echoes it, and it only carries a fingerprint of
  the question, so a mismatch means "ask again". The answer itself always comes from the client,
  as in every era. `_claim` still guards the actual replace.
- **Should `get_report_status` mention that a run is still `running`?** Claude may call it
  repeatedly. Leave it as is unless the manual check shows polling loops.

## Definition of Done
- [x] All AC-* covered by passing tests in `tests/mcp/`
- [ ] `make check` clean, `make test` green, CI green on the PR
- [x] `CLAUDE.md` and `docs/agent-plan.md` updated (transport list, layout, command, status,
      Delivered note)
- [x] Manually verified in Claude Code (Claude Desktop couldn't read the repo, see Context),
      asking for March instead of October:
  - "make the ops report for October" → started;
  - "is it done?" → the deck link;
  - "redo it" → a confirmation (or the no-elicitation error, if the client can't ask);
  - "make a churn report" → explains the types available.
