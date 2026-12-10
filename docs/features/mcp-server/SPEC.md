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
- **Client:** Claude Desktop, launched as a local stdio server.
- **Confirmation:** use MCP *elicitation*. If the client doesn't support it, the server answers
  `declined`.
- **Config:** a committed wrapper script loads `.env`, so the client config holds no secrets.
- **Tools:** all four.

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
  elicitation, bound to the session of the request that is being handled.
  - **AC-3.1** If the client declared the elicitation capability, the server asks a yes/no
    question with the same text `generate_report` builds. Only "accept" with yes = true counts as
    yes. Then the run is claimed with `replace=True`.
  - **AC-3.2** Decline, cancel, "accept" with no, an error, or no answer within
    `CONFIRM_TIMEOUT` (120 s, as in Slack) → `declined`, and nothing is claimed.
  - **AC-3.3** If the client did not declare elicitation, the server sends no elicitation
    request and returns `declined`. The `note` says the deck can be regenerated from Slack or the
    terminal.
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
    - `elicit_confirm(session) -> Callable[[str], Awaitable[bool]]`: checks the client's
      capability, then makes the elicitation request with a timeout.
    - `main()`: logging, `JobRunner`, and stdio transport. On EOF it waits for in-flight runs,
      like `agent/cli.py`.
  - Use the MCP Python SDK's **low-level `Server`** (or FastMCP with tools registered from
    `TOOL_SCHEMAS`), not FastMCP's `@tool` decorators. Decorators derive schemas from Python type
    hints, which would make a second source of truth; the handlers take `object` arguments on
    purpose, because validation is in code (D6).
  - `call_tool(name, arguments)` → `execute_tool(ToolCall(id=<request id>, name=name,
    arguments=arguments), ctx)` with `ctx = ToolContext(jobs=jobs,
    confirm=elicit_confirm(session))`, built per request.
  - `agent/tools.py`: only the `declined` note may change, so that it says *how* to
    regenerate when the client can't confirm (AC-3.3). A change there also affects the REPL and
    Slack, so keep it short and re-run the `redo-declined` eval case.
- **Files:**
  - Add: `mcp_server.py`, `scripts/mcp-server.sh` (executable), `tests/mcp/`.
  - Change: `pyproject.toml`/`uv.lock` (`mcp` dependency), `CLAUDE.md` (layout row,
    command, architecture picture), `docs/agent-plan.md` (status, Delivered note).
  - Must **not** change: `pipeline.py`, `reports/`, `insights.py`, `slides.py`, `db.py`,
    `agent/loop.py`. `agent/tools.py` changes only as described above.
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
  - Cover AC-3.x with a client elicitation callback that answers accept-yes, accept-no,
    decline, cancel, raises, or never answers (short timeout patched). A client without the
    elicitation callback must get `declined` and no request.
  - AC-4.1: a run is submitted, and its outcome is logged (`caplog`).
  - NFR-1: stdout stays empty.
  - No eval cases: the model is Claude, which the evals don't drive. The manual check covers
    behaviour.

## Task breakdown
1. Add `mcp` with `uv add`. Read the installed SDK's low-level `Server`, in-memory session and
   elicitation API, and confirm the capability check before writing code. Record anything
   surprising here.
2. `mcp_server.py`: `list_tools`/`call_tool` over `TOOL_SCHEMAS`/`execute_tool`, and
   `instructions`, with tests (via `test-author`).
3. Elicitation `confirm`: capability check, timeout, every answer mapped to a bool. The
   `declined` note wording. Tests.
4. `main()`, logging to a file, `scripts/mcp-server.sh`, the stdout test.
5. Manual check in Claude Desktop (DoD), then docs: `CLAUDE.md`, plan status, Delivered note.
   Record whether Claude Desktop supports elicitation.

## Out of scope
- Other clients (Claude Code, MCP Inspector), though the same stdio server should work with
  them.
- Remote or HTTP transport, auth, multiple users.
- Push notifications when a run finishes, MCP resources and prompts, and progress reporting.
- Evals for Claude's tool use.
- Changing the REPL or Slack behaviour (except the shared `declined` note).

## Open questions
- **Does Claude Desktop support elicitation?** If not, regenerate always declines over MCP. That
  was chosen, but it's worth knowing and recording in the Delivered note.
- **Should `get_report_status` mention that a run is still `running`?** Claude may call it
  repeatedly. Leave it as is unless the manual check shows polling loops.

## Definition of Done
- [ ] All AC-* covered by passing tests in `tests/mcp/`
- [ ] `make check` clean, `make test` green, CI green on the PR
- [ ] `CLAUDE.md` and `docs/agent-plan.md` updated (transport list, layout, command, status,
      Delivered note)
- [ ] `redo-declined` eval still passes (only needed if the `declined` note changed)
- [ ] Manually verified in Claude Desktop:
  - "make the ops report for October" → started;
  - "is it done?" → the deck link;
  - "redo it" → a confirmation (or `declined` with the note, if there's no elicitation);
  - "make a churn report" → explains the types available.
