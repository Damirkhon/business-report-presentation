# Agent core in the terminal

Branch: `feature/p2-agent-core` · Plan phase: [`docs/agent-plan.md` § Phase 2](../../agent-plan.md)

## Context
The pipeline is deterministic and callable in two halves (`pipeline.claim_run` → fast,
`pipeline.execute_run` → slow), with run tracking in Postgres (Phase 1). This feature adds
**slider-agent**: an async tool-calling loop that turns free-text requests ("create a business
review for September", "did it finish?") into validated tool calls over that pipeline, in a
terminal REPL. Slack (Phase 5) will reuse the same core with a different transport.

Design decisions D1–D9 in `docs/agent-plan.md` apply; conventions and layering in `CLAUDE.md`.
Decisions made for this spec:
- **LLM API:** OpenAI-compatible Chat Completions (`openai` SDK, `AsyncOpenAI`) pointed at
  Ollama's `/v1`. Replaces "`OllamaClient` via httpx" in D8; the `LLM` protocol is unchanged.
- **Model:** `qwen3.5:4b` (configurable, no other model planned).
- **Memory:** one conversation per REPL session, trimmed to the last ~20 messages.
- **Months:** complete months from `2019-01` up to the latest complete month.

## Requirements

**FR-1 LLM client** (`agent/llm.py`)
- `LLM` Protocol: `async def chat(messages: list[dict], tools: list[dict]) -> AssistantTurn`.
- `AssistantTurn` (frozen dataclass): `content: str`, `tool_calls: tuple[ToolCall, ...]`, and
  `message: dict` (the assistant message to append to history, OpenAI format).
- `ToolCall`: `id`, `name`, `arguments: dict | None`, `arguments_error: str | None` (raw JSON
  string failed to parse → error, never an exception).
- `OpenAICompatLLM`: `AsyncOpenAI(base_url=AGENT_BASE_URL, api_key="ollama")`, model
  `AGENT_MODEL` (default `qwen3.5:4b`), base URL default `http://127.0.0.1:11434/v1`,
  `temperature=0`, request timeout 120 s. Thinking disabled if Ollama's `/v1` supports it
  (verify in task 1; otherwise ignore any reasoning field).
  - **AC-1.1** A tool-call response becomes `ToolCall`s with parsed dict arguments.
  - **AC-1.2** Malformed argument JSON yields `arguments_error`, not an exception.

**FR-2 Tools** (`agent/tools.py`) — schemas built from `REPORTS`; the model chooses, code validates.

| Tool | Args | Returns |
|---|---|---|
| `list_report_types` | — | `{report_types: [{key, title, description}]}` |
| `get_report_status` | `report_type`, `month` | latest run `{status, step, deck_url?, error?, started_at, finished_at}` or `{status: "never_run"}` |
| `list_recent_reports` | `limit?` (default 5, clamped 1–20) | `{reports: [{report_type, month, status, deck_url?}]}` |
| `generate_report` | `report_type`, `month`, `regenerate?` (default false) | `{status: "started", run_id}` · `{status: "exists", deck_url}` · `{status: "declined"}` · `{error}` |

- `report_type` is a JSON-schema `enum` of `REPORTS` keys and re-checked in code.
- `parse_month("YYYY-MM") -> date`: rejects bad format, months before `FIRST_MONTH = 2019-01`,
  and months after the latest complete month (relative to `today`, injectable for tests).
- `execute_tool(call, ctx) -> dict` never raises (except `CancelledError`): unknown tool, bad
  or extra args, `arguments_error`, validation and pipeline errors all become
  `{"error": "<short message>"}` (type + message, ≤ 300 chars, no tracebacks).
- All DB/pipeline calls run via `asyncio.to_thread`.
  - **AC-2.1** `parse_month`: "2026-09" ok; "2026-9", "Sept", "2018-12", current month → error.
  - **AC-2.2** Unknown tool / extra arg / missing arg / malformed JSON → `{"error": ...}`.
  - **AC-2.3** `limit` 0 → 1, 500 → 20.
  - **AC-2.4** Datetimes/dates serialize to ISO strings; `deck_id` is exposed only as `deck_url`.

**FR-3 Generate flow** (D3–D5)
1. Validate args → 2. `db.latest_succeeded`; if a deck exists and `regenerate` is false →
   `exists` (no claim) → 3. if `regenerate` is true and a deck exists → `await ctx.confirm(text)`;
   no → `declined` → 4. `pipeline.claim_run` (errors such as "already running" → `{error}`) →
   5. `ctx.jobs.submit(run)` → `started`.
  - **AC-3.1** Existing deck + `regenerate=false` → `exists`, no run row created.
  - **AC-3.2** `regenerate=true` + confirm "no" → `declined`, no run row; "yes" → `started`.
  - **AC-3.3** Confirmation is asked by the harness (`ctx.confirm`), never inferred from the model.
  - **AC-3.4** A second generate while one runs → `{error: "... already running"}`.

**FR-4 Background jobs** (`agent/jobs.py`)
- `JobRunner(notify, max_concurrent=1)`: `submit(run)` creates a task held in a set until done;
  the task runs `pipeline.execute_run` via `to_thread` under a semaphore, then awaits
  `notify(text)` (async, so Slack's `chat_postMessage` fits later): success with deck URL; `NeedsReview` → "needs review"; other errors → short
  failure text. Exceptions never escape the task. `active` count and `wait()` for shutdown/tests.
  - **AC-4.1** Success, failure and needs-review each produce exactly one notification.
  - **AC-4.2** Two submits run one at a time; the event loop stays responsive meanwhile.

**FR-5 Agent loop** (`agent/loop.py`)
- Context is `agent.tools.ToolContext(jobs, confirm, today)` — defined in `tools.py` (not
  `loop.py`) because tools need it and `loop` imports `tools`. `Conversation` holds history
  (without system prompt).
- `async run_agent(conversation, user_text, ctx, llm) -> str`: prepends a fresh system prompt
  (today's date, latest complete month, rules), calls the LLM, executes tool calls in order,
  appends `tool` messages (`tool_call_id`), repeats until a text answer or `MAX_STEPS = 6`.
- History trimmed to the last 20 messages, never separating an assistant tool-call message
  from its tool results.
  - **AC-5.1** Tool call → result fed back → final text returned.
  - **AC-5.2** Step limit returns a fixed "stopped after too many steps" message.
  - **AC-5.3** Several tool calls in one assistant message are all executed and answered.
  - **AC-5.4** Trimming never leaves an orphan `tool` message at the start of history.

**FR-6 Terminal REPL** (`agent/cli.py`, `uv run python -m agent.cli`)
- `asyncio.run(main())`; stdin read by a **daemon thread** feeding an `asyncio.Queue`
  (changed from `to_thread(input)`, whose worker thread would keep the process alive after
  quit/Ctrl-C until Enter). Job notifications print above a waiting prompt and redraw it;
  `confirm` asks `[y/N]` from the same queue. End of input is sticky: every later read is EOF.
- Tool calls traced as `  → name(args)`; logging at INFO to `slider-agent.log`
  (`AGENT_LOG_FILE` overrides), not stderr: background jobs log while the prompt waits.
- `quit` / Ctrl-D exits; with jobs running it says so and waits (Ctrl-C abandons).
  - **AC-6.1** The prompt accepts input while a report is generating.

**NFR-1** No blocking call inside `async def` (CLAUDE.md § Async). **NFR-2** Layering: `agent/`
imports `pipeline`, `db`, `reports`, `slides.deck_url`; nothing below imports `agent/`.
**NFR-3** No secrets, tokens or tracebacks in model-visible tool results or replies.

## Design
- **Data model / migrations:** none. Uses `db.latest_run`, `latest_succeeded`, `recent_runs`.
- **Interfaces:** as in FR-1…FR-6. Env vars: `AGENT_BASE_URL`, `AGENT_MODEL` (plus existing
  `DATABASE_URL`, `SHEET_ID`, `MBR_TEMPLATE_ID`, `OLLAMA_URL`).
- **Files:** new `agent/{__init__,llm,tools,jobs,loop,cli}.py`, `tests/agent/*`; change
  `pyproject.toml`/`uv.lock` (`openai`), `Dockerfile` (`COPY agent/`), `CLAUDE.md` (layout,
  commands), `docs/agent-plan.md` (D8 wording, status). Must **not** change: `pipeline.py`,
  `reports/`, `insights.py`, `slides.py`, `db.py` (if they seem to need changes, raise it).
- **Failure modes:** Ollama down → loop returns "model unavailable" text, REPL continues;
  DB down → tool `{error}`; pipeline failure → failure notification + `failed` row;
  quitting mid-run → waits; Ctrl-C while waiting abandons, the worker thread can't be
  interrupted and the row is left to stale cleanup (known limitation, fixed by Phase 10 jobs).
  The same applies to a run still *queued* for a job slot when abandoned: it was claimed
  (`running`) but never executes.
- **Testing** (`tests/agent/`, no Docker, no network): `ScriptedLLM` returning canned
  `AssistantTurn`s; `db`/`pipeline` functions monkeypatched at `agent.tools`; `FakeJobs`
  recording submits. `JobRunner` tested with a stubbed `pipeline.execute_run` (incl. a
  blocking `time.sleep` stub to prove the loop stays responsive). `OpenAICompatLLM` tested by
  parsing a canned SDK response object, not via HTTP. Model quality → Phase 3 evals.

## Task breakdown
1. Add `openai`; `agent/llm.py` + a throwaway smoke call against local Ollama `/v1` to confirm
   tool calling and how to disable thinking. Unit tests for response parsing.
2. `agent/tools.py`: schemas, `parse_month`, four tools, `execute_tool`. Tests for AC-2.*, AC-3.*.
3. `agent/jobs.py` + tests (AC-4.*).
4. `agent/loop.py` + tests (AC-5.*).
5. `agent/cli.py`; manual run of the scenarios below.
6. Docs: `CLAUDE.md` layout/commands, `docs/agent-plan.md` D8 + status; `Dockerfile`.

Manual scenarios: "what reports can you make?" · "create a business review for September" →
started, link arrives later · "did the September report finish?" · "make a report for December"
→ its most recent complete December (2025-12 when today is 2026-12-02; the month-name → YYYY-MM
table in the system prompt is computed in code) · "make a report for December 2026" →
validation error explained · "make me a report" → asks which month · "redo September" →
exists → confirm prompt · two generate requests back-to-back → already running.

## Out of scope
Slack (Phase 5), evals (Phase 3), MCP, persistent conversations, streaming output, cancelling a
running report, a second report type, multi-user concurrency beyond the job semaphore.

## Open questions
- ~~Does Ollama's `/v1` accept a parameter to disable qwen3.5 thinking?~~ **Resolved (task 1):**
  `reasoning_effort="none"` — 1.2–2.0 s per turn vs 10.4 s, no reasoning output, same tool
  call. `extra_body={"think": False}` has no effect on `/v1` (4.3 s, still reasons).
- How reliably does `qwen3.5:4b` emit tool calls via `/v1`? Observed in task 5, measured in Phase 3.

## Definition of Done
- [x] AC-1.* … AC-6.* covered by passing tests (AC-6.1 manually)
- [x] `make check` clean, `make test` green
- [x] No changes to `pipeline.py`, `reports/`, `insights.py`, `slides.py`, `db.py`
- [x] `CLAUDE.md` and `docs/agent-plan.md` updated (D8 → OpenAI-compatible client, Phase 2 status)
- [x] Manually verified: the scenarios above (the "make me a report" clarification is a Phase 3 eval); the deck link arrives after "started"
