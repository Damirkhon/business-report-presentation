# slider-agent — implementation plan

Goal: turn the deterministic report pipeline into something you can talk to
("@slider-agent create a report for September") without making the pipeline
itself agentic. **Agent at the edge, deterministic pipeline inside.**

---

## 0. Where the code is today

Step A (report-type registry) is done and works end to end. Before building on
it, these gaps need closing:

| # | Issue | Where | Why it matters |
|---|-------|-------|----------------|
| 1 | `client_secret.json` is **not** in `.gitignore` and nothing is committed yet | `.gitignore` | First `git add .` would commit an OAuth secret |
| 2 | `schema.sql` has no `report_type` column and still has the old index | `schema.sql` | A fresh `docker compose up` gives a DB that `db.start_run` can't write to |
| 3 | `Dockerfile` does `COPY *.py .` — the `reports/` package is not copied | `Dockerfile` | Container crashes on `from reports import ...` |
| 4 | `docker-compose.yml` still passes `TEMPLATE_ID`, not `MBR_TEMPLATE_ID` | `docker-compose.yml` | Containerised run fails at the template check |
| 5 | Two dependency lists that disagree; `mypy`/`ruff` are runtime deps; unused `src/` scaffold | `pyproject.toml`, `requirements.txt`, `src/` | Confusing; the image installs a different set than your venv |
| 6 | `run_report` is one blocking call: claim → build → insights → slides | `pipeline.py` | The agent can't say "started" and report back later, and can't tell "already running" apart from a crash mid-run |
| 7 | Regenerating a month silently trashes the previous deck | `slides.trash_existing` | Fine for a CLI you run yourself; not fine for a chat bot anyone in a channel can poke |
| 8 | `print()` for progress | `bq.py`, `slides.py`, `insights.py` | In a long-running bot you want log levels and run IDs, not stdout |
| 9 | `agent.py` exists but is empty | — | Step B not started |

---

## 1. Target architecture

```
          Terminal REPL            Slack (Socket Mode, AsyncApp)
                │                           │
                └──────────┬────────────────┘
                           ▼
                 agent/loop.py   run_agent(conversation, ctx)       ← async
                  │      │
                  │      └── agent/llm.py   OllamaClient.chat(messages, tools)  (httpx.AsyncClient)
                  ▼
                 agent/tools.py  — narrow, validated tool functions
                  ├── list_report_types()
                  ├── get_report_status(report_type, month)
                  ├── list_recent_reports(limit)
                  └── generate_report(report_type, month, regenerate=False)
                           │ claim_run()  (fast, sync, via to_thread)
                           ▼
                 agent/jobs.py   JobRunner.submit(run)  → asyncio task
                           │ execute_run()  (slow, sync, via to_thread)
                           ▼
                 pipeline.py → reports/* → bq / sheets / insights / slides
                           │
                           └── on finish: ctx.notify("✅ <deck link>")  → REPL print / Slack thread reply
```

Transport (terminal, Slack, later MCP) only knows `run_agent` and a `notify`
callback. Tools only know the pipeline and DB. Neither knows about the other.

---

## 2. Design decisions (and why)

**D1. Direct tool calling, no MCP for now.** One agent owns its tools. MCP comes
at the end as a second "transport" over the same `agent/tools.py`.

**D2. Async agent core, sync pipeline.**
- The agent loop spends its time waiting on Ollama and Slack → `async def`,
  `httpx.AsyncClient`.
- The pipeline (BigQuery, psycopg, Google APIs via `requests`) stays sync. It is
  only ever called through `await asyncio.to_thread(...)`, never directly from an
  `async def`. Rule of thumb: *every blocking call in an async function is a bug
  that freezes every other conversation.*
- Simpler alternative you could choose instead: keep the agent sync and have the
  Slack handler do `await asyncio.to_thread(run_agent, ...)`. It works, but you
  learn less, and you'd hold a thread for the whole conversation.

**D3. Split `run_report` into `claim_run` + `execute_run`.**
`claim_run` validates config and inserts the `running` row (unique index ⇒
"already running" comes back in milliseconds). `execute_run(run_id, ...)` does
the slow work and records the outcome. `run_report` stays as
`execute_run(claim_run(...))` so the CLI is unchanged.

**D4. `generate_report` is fire-and-forget from the model's point of view.**
It returns `{"status": "started", "run_id": 42}` immediately; a background task
runs the pipeline and calls `ctx.notify(...)` when done. The model never waits a
minute inside a tool call, and the Slack reply arrives as a new message in the
thread.

**D5. Human confirmation is enforced in code, not in the prompt.**
If a succeeded deck already exists, `generate_report` returns
`{"status": "exists", "deck_url": ...}`. Regenerating requires
`regenerate=True`, and the *harness* (not the model) asks the human: `input("y/n")`
in the REPL, a Yes/No button in Slack. A 4B model told "ask before
regenerating" will sometimes not ask; code always does.

**D6. The model chooses, the code validates.** `report_type` is an enum built
from `REPORTS`; `month` is parsed in code (YYYY-MM, complete month, not before
the dataset starts); `limit` is clamped. Unknown tools and bad args come back to
the model as `{"error": ...}`, never as exceptions.

**D7. Hard limits.** `MAX_STEPS = 6` model turns per user message; history
trimmed to the last ~20 messages; at most N concurrent pipeline jobs
(`asyncio.Semaphore(1)` — local Ollama is the bottleneck anyway).

**D8. A thin LLM interface so the loop is testable.** `class LLM(Protocol):
async def chat(messages, tools) -> dict`. `OllamaClient` implements it; tests use
a `ScriptedLLM` that returns canned replies. Swapping to a bigger model (or a
hosted one) later is one class.

---

## 3. Phases

Each phase ends with something you can run. Rough sizes assume the pace of step A.

### Phase 0 — Housekeeping (≈1 h)
1. `.gitignore`: add `client_secret.json`, `.env`, `*.pyc`. Then make a first commit.
2. `schema.sql`: add `report_type TEXT NOT NULL`, replace the index with
   `one_running_run_per_type_month`. Rename it `migrations/001_init.sql`-style
   or keep both, but a fresh DB must match a migrated one.
3. `Dockerfile`: `COPY *.py reports/ ./` (or `COPY . .` with a `.dockerignore`).
4. `docker-compose.yml`: `MBR_TEMPLATE_ID`.
5. Pick one dependency source: `pyproject.toml` + `uv.lock`, with `mypy`,
   `ruff`, `pytest` under `[dependency-groups] dev`. Dockerfile installs via
   `uv sync --frozen --no-dev`. Delete `requirements.txt` and `src/`.
6. Swap `print` for `logging` (one `logging.basicConfig` in each entry point).

**Done when:** `docker compose down -v && docker compose up -d db` then
`python main.py mbr 2026-10-01` works, and so does the `app` container.

### Phase 1 — Pipeline seams for an agent (≈1–2 h)
1. `pipeline.py`:
   - `claim_run(report_key, month) -> Run` (dataclass: `run_id, report_key, month, template_id`)
   - `execute_run(run: Run) -> str` (deck ID; records `succeeded`/`failed`/`needs_review`)
   - `run_report` = `execute_run(claim_run(...))`
2. `db.py`:
   - `latest_succeeded(conn, report_type, month)` — for the "exists" check
   - `recent_runs(conn, limit)` — for `list_recent_reports`
3. `slides.py`: `deck_url(deck_id)` lives here, used by CLI and agent.

**Done when:** CLI behaves as before; you can call `claim_run` twice in two
shells and the second gets "already running".

### Phase 2 — Agent core in the terminal (≈3–4 h, the main learning step)
New package `agent/`:

| File | Contents |
|------|----------|
| `agent/llm.py` | `LLM` protocol, `OllamaClient` (httpx async, `tools=`, `think=False`, temp 0, timeout) |
| `agent/tools.py` | Tool JSON schemas built from `REPORTS`; `parse_month`; the four tool functions (async, blocking parts in `to_thread`); `execute_tool(name, args, ctx)` with the error-to-dict wrapper |
| `agent/jobs.py` | `JobRunner`: `submit(run, notify)` creates a task, keeps a reference in a `set` (otherwise it can be garbage-collected mid-run), semaphore for concurrency, catches and reports exceptions |
| `agent/loop.py` | `AgentContext` (notify callback, confirm callback, job runner); `system_prompt()`; `async run_agent(messages, ctx, llm) -> str` with step limit and tool-call dispatch |
| `agent/cli.py` | REPL: `asyncio.run(main())`, reads input without blocking the loop (`await asyncio.to_thread(input, "you> ")`) so job notifications can print while you're typing |

Tool contracts:

```
list_report_types()                         -> {report_types: [{key, title, description}]}
get_report_status(report_type, month)       -> {status, step, deck_url?, error?, started_at, finished_at} | {status: "never_run"}
list_recent_reports(limit=5)                -> {reports: [{report_type, month, status, deck_url?}]}
generate_report(report_type, month,
                regenerate=false)           -> {status: "started", run_id}
                                             | {status: "exists", deck_url}            (regenerate=false)
                                             | {status: "declined"}                    (human said no)
                                             | {error: "... already running"}
```

Try the five prompts from the chat transcript (list types, generate September,
status, December → validation, "make me a report" → clarification), plus:
- "redo September" → should hit `exists`, then the confirm prompt.
- Two generate requests for the same month back-to-back → "already running".

**Done when:** a September deck is generated from a natural-language request,
the link arrives as a notification after the agent already replied "started",
and the REPL stays responsive during the run.

### Phase 3 — Tests and evals (≈2–3 h)
Two different things, both worth having:

1. **Unit tests (`pytest`, `pytest-asyncio`)** — deterministic:
   - `parse_month`: formats, future month, current incomplete month.
   - `execute_tool`: unknown tool, bad args, tool raising → `{"error": ...}`.
   - `run_agent` with `ScriptedLLM`: tool call → result fed back → final text;
     step limit reached; parallel tool calls in one message.
   - `JobRunner`: success calls notify with link; failure calls notify with error.
   - DB tests against the compose Postgres: unique index blocks a second running row.
2. **Agent evals (`evals/cases.yaml` + `evals/run.py`)** — against the real model:
   each case = user text → expected first tool + args, or "expects a clarifying
   question". Run each case N=5 times and print a pass rate per case. This is
   how you find out whether `qwen3.5:4b` is good enough, and whether a prompt
   change helped or hurt. Generation tools are stubbed in evals so they don't
   create decks.

**Done when:** `pytest` is green, and you have a baseline eval table for the
current model and prompt.

### Phase 4 — Second report type (≈2–3 h)
Add `reports/ops.py` (orders, inventory_items, distribution_centers: shipping and
delivery times, return rate) with its own template and `OPS_TEMPLATE_ID`. No
changes to `pipeline.py`, `main.py` or `agent/` should be needed — if any are,
the abstraction leaked. Add eval cases like "how are deliveries doing in
October?" → `ops`, and "how did October go?" → `mbr`.

### Phase 5 — Slack (≈3–4 h)
1. Free Slack workspace; create an app with Socket Mode, scopes
   `app_mentions:read`, `chat:write`, `channels:history` (for thread context).
   Tokens `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` in `.env` (git-ignored).
2. `slack_app.py`: `slack_bolt.async_app.AsyncApp` +
   `AsyncSocketModeHandler` (needs `slack-bolt`, `aiohttp`).
3. `@app.event("app_mention")`:
   - Bolt acks the event for you; your job is to never block the loop.
   - Strip the `<@BOT_ID>` mention, key the conversation by `thread_ts or ts`.
   - Ignore retries (`event_id` already seen) and messages from bots.
   - Post "👀 on it" immediately, run `run_agent`, post the answer in the thread.
   - `notify` for `JobRunner` = `client.chat_postMessage(channel, thread_ts, text)`.
4. Confirmation (D5): `generate_report(..., regenerate=True)` posts a message
   with Yes/No buttons; `@app.action("confirm_regenerate")` resolves a pending
   `asyncio.Future` the tool is awaiting (with a timeout → `declined`).
5. Guard rails: allow-list of channel IDs; per-user rate limit (e.g. 5 requests
   / 10 min); conversation store is an in-memory `dict[thread_ts, list]` with
   TTL — documented as lost on restart.

**Done when:** "@slider-agent create a business review for September" in a
channel produces an immediate acknowledgement and, a minute later, the deck
link in the same thread; two users asking at once both get correct answers.

### Phase 6 — Optional extensions (pick by interest)
- **MCP server**: `mcp_server.py` exposing the same `agent/tools.py` functions via
  the official Python SDK (`FastMCP`), connect it to Claude Desktop. Write down
  when you'd choose this over direct tool calling.
- **Persistent conversations**: `agent_messages` table keyed by thread.
- **Production shape**: bot on Cloud Run (always-on, min instances 1); pipeline
  as a Cloud Run Job triggered via Pub/Sub; the job posts back to Slack using
  `channel`/`thread_ts` stored on the `report_runs` row. The bot never runs
  BigQuery itself, so a crashed job can't take the bot down.
- **Observability**: structured logs with `run_id` and `thread_ts`; a
  per-conversation trace of tool calls (useful for debugging the 4B model).

---

## 4. Final layout

```
agent/
  __init__.py
  llm.py        # LLM protocol + OllamaClient
  tools.py      # schemas, validation, tool functions, execute_tool
  jobs.py       # JobRunner: background pipeline runs + notify
  loop.py       # AgentContext, system_prompt, run_agent
  cli.py        # terminal REPL
slack_app.py    # Slack transport
pipeline.py     # claim_run / execute_run / run_report
reports/        # registry + report types (mbr, ops, …)
evals/          # cases.yaml, run.py
tests/
migrations/
docs/agent-plan.md
```

`main.py` (batch CLI), `python -m agent.cli` (chat), `python slack_app.py` (bot)
are three entry points over the same core.

---

## 5. Risks and open questions

- **Small-model tool use.** `qwen3.5:4b` may pick wrong args, skip
  clarifications, or answer without calling tools. Phase 3 evals measure this;
  mitigations in order: tighter tool descriptions, fewer tools, few-shot
  examples in the system prompt, a bigger local model.
- **Ollama contention.** The agent and the insights step share one local model;
  a running report makes the chat slower. The semaphore keeps it to one report
  at a time.
- **Restart mid-run.** In-process jobs die with the bot; the stale-run cleanup in
  `db.start_run` marks them failed after 30 min, but nobody is notified. Fine
  locally; Phase 6's job-based design fixes it.
- **Dataset dates.** `thelook_ecommerce` is synthetic and keeps moving; decide
  whether `parse_month` should also reject months before the data starts.
- **Prompt injection.** User text and tool results go to the model, but the
  tool surface is four narrow, validated functions and regeneration needs a
  human click, so the worst case is an unwanted report request.
