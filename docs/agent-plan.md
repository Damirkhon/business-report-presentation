# slider-agent — implementation plan

Goal: turn the deterministic report pipeline into something you can talk to
("@slider-agent create a report for September") without making the pipeline
itself agentic. **Agent at the edge, deterministic pipeline inside.**

Conventions, layering and test rules live in `CLAUDE.md`; this file is the roadmap and the
reasoning behind it.

---

## 0. Status

| Phase | Branch | Status |
|-------|--------|--------|
| 0 Housekeeping + project tooling | `main` (initial commit), `feature/p1-pipeline-seams` (tooling commit) | ✅ done |
| 1 Pipeline seams + DB test harness | `feature/p1-pipeline-seams` | ✅ done |
| 2 Agent core in the terminal | `feature/p2-agent-core` | ✅ done |
| 3 Agent evals | `feature/p3-agent-evals` | ✅ done |
| 4 Second report type (ops) | `feature/p4-ops-report` | ✅ done |
| 5 Slack | `feature/p5-slack` | ✅ done |
| 6 CI | `feature/p6-ci` | ✅ done |
| 7 MCP server | `feature/p7-mcp-server` | ✅ done |
| 8 Observability | `feature/p8-observability` | ✅ done |
| 9 Persistent conversations | `feature/p9-persistent-conversations` | ✅ done |
| 10 Production shape | `feature/p10-production` | ⏭ next |

Phase 0 delivered: secrets ignored in git and Docker; `schema.sql` matches the
`report_type` migration; one dependency source (`pyproject.toml` + `uv.lock`, dev group);
uv-based Dockerfile including `reports/`; logging instead of `print`; ruff/mypy clean.
Then the project tooling: `CLAUDE.md`, `.claude/` (git-branch guard and format hooks,
`code-reviewer` and `test-author` agents, `/plan-feature`, `/new-feature`, `/pr-check`),
`Makefile`, pytest + pytest-asyncio + testcontainers, `docs/features/SPEC.template.md`.

### Every phase follows the same loop

1. `/new-feature p<N> <slug>` — branch off the latest `main`.
2. The big phases (2, 5, 7, 9, 10): `/plan-feature` first → `docs/features/<slug>/SPEC.md`.
   Smaller phases use the "Done when" below as their spec.
3. Implement in small commits. **Tests ship in the same phase** (D9), written with or by
   the `test-author` agent.
4. `/pr-check` (make check + tests + DoD) → `code-reviewer` agent for a second read.
5. Push the branch, open a PR on GitHub, merge, delete the branch.

---

## 1. Target architecture

```
          Terminal REPL            Slack (Socket Mode, AsyncApp)
                │                           │
                └──────────┬────────────────┘
                           ▼
                 agent/loop.py   run_agent(conversation, ctx)       ← async
                  │      │
                  │      └── agent/llm.py   OpenAICompatLLM.chat(messages, tools)  (AsyncOpenAI → Ollama /v1)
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
  `AsyncOpenAI`.
- The pipeline (BigQuery, psycopg, Google APIs via `requests`) stays sync. It is
  only ever called through `await asyncio.to_thread(...)`, never directly from an
  `async def`. Rule of thumb: *every blocking call in an async function is a bug
  that freezes every other conversation.*
- Simpler alternative: keep the agent sync and have the Slack handler do
  `await asyncio.to_thread(run_agent, ...)`. It works, but you learn less, and you'd
  hold a thread for the whole conversation.

**D3. Split `run_report` into `claim_run` + `execute_run`.**
`claim_run` validates config and inserts the `running` row (unique index ⇒
"already running" comes back in milliseconds). `execute_run(run)` does the slow work
and records the outcome. `run_report` stays as `execute_run(claim_run(...))` so the
CLI is unchanged.

**D4. `generate_report` is fire-and-forget from the model's point of view.**
It returns `{"status": "started", "run_id": 42}` immediately; a background task
runs the pipeline and calls `ctx.notify(...)` when done. The model never waits a
minute inside a tool call, and the Slack reply arrives as a new message in the thread.

**D5. Human confirmation is enforced in code, not in the prompt.**
If a succeeded deck already exists, `generate_report` returns
`{"status": "exists", "deck_url": ...}`. Regenerating requires `regenerate=True`, and
the *harness* (not the model) asks the human: `input("y/n")` in the REPL, Yes/No
buttons in Slack that only the requester can press (no answer in 120 s = no). The run itself
is claimed with `replace=regenerate`, so a plain request never trashes a deck, even one that
appears while the request is being handled. A 4B model told "ask before regenerating" will sometimes not ask;
code always does.

**D6. The model chooses, the code validates.** `report_type` is an enum built
from `REPORTS`; `month` is parsed in code (YYYY-MM, complete month, not before
the dataset starts); `limit` is clamped. Unknown tools and bad args come back to
the model as `{"error": ...}`, never as exceptions.

**D7. Hard limits.** `MAX_STEPS = 6` model turns per user message; history
trimmed to the last ~20 messages; at most N concurrent pipeline jobs
(`asyncio.Semaphore(1)` — local Ollama is the bottleneck anyway).

**D8. A thin LLM interface so the loop is testable.** `class LLM(Protocol):
async def chat(messages, tools) -> AssistantTurn`. `OpenAICompatLLM` implements it with
the OpenAI SDK against Ollama's OpenAI-compatible `/v1` (chosen in the Phase 2 spec, so the
same client can later point at any compatible server); tests use a `ScriptedLLM` that
returns canned turns. `reasoning_effort="none"` turns off qwen3.5 thinking: ~1.5 s per turn
instead of ~10 s.

**D10. Facts the model must get right are computed in code.** Learned in Phase 2: with
examples alone, `qwen3.5:4b` resolved "October" to the wrong year; given a month-name →
YYYY-MM table built in Python, it got every month right. Same idea as the insights step
(pre-formatted numbers): don't ask a small model to do arithmetic you can hand it.

**D9. Tests ship with the code, evals are separate.** Each phase's DoD includes its
tests (unit / integration / agent, per `CLAUDE.md` § Testing). Model *behaviour* — does
qwen pick the right tool? — is not a pass/fail unit test; it's measured by evals
(Phase 3) and tracked as pass rates.

---

## 3. Phases

### Phase 0 — Housekeeping + tooling ✅
See § 0.

### Phase 1 — Pipeline seams + DB test harness (`feature/p1-pipeline-seams`)
1. `migrations/001_init.sql` — the original schema (before `report_type`), so the
   migration chain `001 → 002` is complete and testable.
2. `pipeline.py`:
   - `Run` frozen dataclass: `run_id, report_key, month, template_id`
   - `claim_run(report_key, month) -> Run` — config checks (unknown type, missing template
     env var) raise **before** any row exists; then `db.start_run`.
   - `execute_run(run) -> str` — build → insights → slides; records
     `succeeded` / `failed` / `needs_review`; returns the deck ID.
   - `run_report` = `execute_run(claim_run(...))`.
3. `db.py`:
   - `latest_succeeded(conn, report_type, month)` — for the "exists" check (D5).
   - `recent_runs(conn, limit)` — for `list_recent_reports`.
4. `slides.deck_url(deck_id)`; `main.py` uses it.
5. Tests:
   - `tests/integration/conftest.py`: session-scoped `PostgresContainer`, `schema.sql`
     applied, table truncated per test, `DATABASE_URL` set via `monkeypatch`.
   - `db`: unique index blocks a second `running` claim; other type same month allowed;
     stale-run cleanup; `finish`, `latest_run`, `latest_succeeded`, `recent_runs`.
   - `pipeline`: status transitions with stubbed build / insights / deck; config errors
     create no row; `run_report` still returns the deck ID.
   - Migrations `001 + 002` produce the same columns and indexes as `schema.sql`.
   - Unit tests for the pure parts of `reports/mbr.py`, `formatting.py`,
     `insights.check_numbers` (cheap to add now; the reviewer will ask for them anyway).

**Done when:** `make check` clean, `make test` green, `uv run python main.py mbr 2026-10-01`
produces the same deck as before.

*Delivered:* also `migrations/003` (drops the backfill default so migrations end at
`schema.sql`, apply by hand to existing DBs), and two fixes found by the new tests — a zero
target/attainment shown as "n/a", and `money`/`pct` rounding half-to-even.

### Phase 2 — Agent core in the terminal (`feature/p2-agent-core`, SPEC first) ✅
New package `agent/`:

| File | Contents |
|------|----------|
| `agent/llm.py` | `LLM` protocol, `OpenAICompatLLM` (`AsyncOpenAI` → Ollama `/v1`, `reasoning_effort="none"`, temp 0, timeout) |
| `agent/tools.py` | Tool JSON schemas built from `REPORTS`; `parse_month`; the four tool functions (async, blocking parts in `to_thread`); `ToolContext` (jobs, confirm, today); `execute_tool(call, ctx)` with the error-to-dict wrapper |
| `agent/jobs.py` | `JobRunner(notify)`: `submit(run)` creates a task, keeps a reference in a `set`, semaphore for concurrency, catches and reports exceptions |
| `agent/loop.py` | `Conversation`; `system_prompt(today)` with the month table; `async run_agent(conversation, text, ctx, llm) -> str` with step limit, tool-call dispatch, history trim |
| `agent/cli.py` | REPL: `asyncio.run(main())`, stdin read by a daemon thread into an `asyncio.Queue` so job notifications print while you type; logs to a file |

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

Tests (`tests/agent/`, `tests/unit/`): `parse_month`; `execute_tool` error mapping;
`run_agent` with `ScriptedLLM` (tool → result → answer, step limit, several calls in one
message); `JobRunner` notify on success/failure; regeneration goes through `confirm`.

Manual check: the five prompts from the original chat (list types, generate September,
status, December → validation, "make me a report" → clarification), plus "redo September"
→ `exists` → confirm prompt, and two generate requests back-to-back → "already running".

**Done when:** a September deck is generated from a natural-language request, the link
arrives as a notification after the agent already replied "started", the REPL stays
responsive during the run, and tests are green.

*Delivered:* spec at `docs/features/agent-core/SPEC.md`. Learned on the way: `/v1` disables
qwen thinking with `reasoning_effort="none"` (~1.5 s per turn instead of ~10 s); the model
mapped "October" to the wrong year until the month table was computed in code (D10); console
logs broke the chat, so the REPL logs to a file. Known gaps, moved to Phase 3 evals: "make me
a report" picks the latest month instead of asking; the model offers to "check again" on its
own. For Phase 5: the deck check and the claim aren't atomic, and concurrent turns on one
`Conversation` would need a lock.

### Phase 3 — Agent evals (`feature/p3-agent-evals`) ✅
`evals/cases.yaml` + `evals/run.py`, run against the real model with generation tools
stubbed (no decks created). Each case: user text → expected first tool + args, or
"expects a clarifying question". Run each case N=5 times, print pass rate per case and
overall. Baseline `qwen3.5:4b`; then try one prompt change and one bigger model, and write
down what moved the numbers.

**Done when:** `uv run python evals/run.py` prints a table, and the baseline is recorded
in `evals/README.md`.

*Delivered:* spec at `docs/features/agent-evals/SPEC.md`. Changed on the way:
- cases are in TOML (stdlib `tomllib`), and the runner is `uv run python -m evals.run` /
  `make evals`;
- each case has 2–4 phrasings × 3 runs instead of N=5 identical runs;
- grading is rule-based (calls, arguments, regexes, no invented links).

Results (`evals/README.md`):
- the Phase 2 prompt scored 77% on `qwen3.5:4b`;
- listing the report types in the prompt (D10) plus four rules raised it to **96%**;
- `qwen3.5:9b` scored 89% and is about 3× slower, so 4b stays the default.

Open: "I need a business review" still picks the latest month. If that matters, enforce it in
code rather than in the prompt.

### Phase 4 — Second report type (`feature/p4-ops-report`) ✅
`reports/ops.py` (orders, inventory_items, distribution_centers: shipping and delivery
times, return rate) with its own template and `OPS_TEMPLATE_ID`. No changes to
`pipeline.py`, `main.py` or `agent/` — if any are needed, the abstraction leaked. Unit tests
for its calculations and placeholders; eval cases like "how are deliveries doing in
October?" → `ops`, "how did October go?" → `mbr`.

Evals first (from the Phase 3 review): with two types the prompt says "ask which one" when
no type is named, so many eval phrasings ("make a report for December") become ambiguous.
Make every phrasing name a type, add an `ambiguous-type` case that expects `asks`, key
`world.decks` / `world.running` by type in `evals/world.py`, then re-baseline.

*Delivered:* spec at `docs/features/ops-report/SPEC.md`. Adding the report took one module
(`reports/ops.py`), one registry line, a template and `OPS_TEMPLATE_ID`. There were no changes
to `pipeline.py`, `main.py`, `slides.py`, `db.py` or `insights.py`, so the abstraction held
for code.

It did not hold for agent behaviour (`evals/README.md`):
- qwen3.5:4b already swapped a year the user gave ("December 2026" → 2025-12); the
  first baseline grade hid it. With two types it started the wrong report. One sentence in
  `agent/loop.py` fixed it, at the user's call.
- "Make a report for August" still picks the Business Review instead of asking which one.
  This is a known gap; enforce it in code if it matters.

The data has future-dated events, so ops counts events only up to the build time
(`data_as_of`). Eval results: 95% with one type, 94% with two (`evals/README.md`).

### Phase 5 — Slack (`feature/p5-slack`, SPEC first) ✅
1. Free Slack workspace; app with Socket Mode, scopes `app_mentions:read`, `chat:write`,
   `im:history`, `reactions:write` (manifest in the Phase 5 spec). `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` in `.env`.
2. `slack_app.py`: `AsyncApp` + `AsyncSocketModeHandler` (`slack-bolt`, `aiohttp`).
3. `@app.event("app_mention")`: Bolt acks for you — never block the loop; strip the mention;
   conversation key = `thread_ts or ts`; ignore retries (`event_id` seen) and bot messages;
   post "👀 on it", run `run_agent`, reply in thread; `notify` = `chat_postMessage` in thread.
4. Confirmation (D5): Yes/No buttons; `@app.action(...)` resolves a pending
   `asyncio.Future` the tool awaits (timeout → `declined`).
5. Guard rails: channel allow-list; per-user rate limit; in-memory conversation store with
   TTL (lost on restart — documented).
6. Tests: handler logic with a fake Slack client (dedup, mention stripping, thread keys,
   button → future resolution).

**Done when:** a mention in a channel gets an immediate acknowledgement and, a minute
later, the deck link in the same thread; two users asking at once both get correct answers.

*Delivered:* spec at `docs/features/slack/SPEC.md`. `slack_app.py` is the second transport;
`agent/` gained only `SerializedLLM` and a per-run `notify` on `JobRunner.submit`, so the core
stayed transport-agnostic. Two open items from Phase 2 were closed:
- **Unconfirmed replace:** runs are claimed with `replace=regenerate`, and `slides.create_deck`
  raises `DeckExists` instead of trashing when replace isn't allowed.
- **Concurrent turns:** there is one lock per conversation.

What the manual run in a real workspace showed:
- Slack only sends mentions from channels the bot is a member of, so the "not enabled here"
  notice only reaches channels the bot was invited to.
- After "No, keep it", 4b claimed the deck "has been regenerated". One prompt rule and the
  `redo-declined` case fixed it.

Evals: 156/165 = 95% (`evals/README.md`).

Phases 6–10 extend the working system. The order is deliberate: CI first so every later PR
is checked; observability and persistent conversations before production, because
production needs both (logs you can search, and state that survives a restart or a second
instance).

### Phase 6 — CI (`feature/p6-ci`)
1. `.github/workflows/ci.yml` on every pull request into `main` and on pushes to `main`:
   install uv, `uv sync` (locked), then `make check` and `make test`. Ubuntu runners have
   Docker, so the testcontainers Postgres tests run as they do locally.
2. No secrets: tests never call BigQuery, Google APIs, Ollama or Slack (`CLAUDE.md` §
   Testing). If a test needs one, the test is wrong. `make evals` stays local (needs Ollama).
3. Cache the uv download cache keyed on `uv.lock`.
4. Branch protection on `main` (GitHub settings, by hand): require the CI check to pass.

**Done when:** a PR shows a green check from `make check` + `make test`, a PR with a lint
error or failing test shows red, and `main` can't be merged into while it's red.

*Delivered:* `.github/workflows/ci.yml` runs `uv sync` with `UV_LOCKED=1` (a stale `uv.lock`
fails), then `make check` and `make test`, with no secrets. The whole suite passed locally
with an empty environment first.

CI found a real bug on its first run: the suite hung after 288 tests, but only sometimes.
`pytest-timeout` (60 s, thread method) turned the hang into a failure with every thread's
stack, which pointed at `JobRunner.wait()`. When runs finished before their done callbacks
removed them from `_tasks`, `gather()` of finished tasks never yielded to the loop, so the
callbacks never ran and `wait()` spun forever. It now waits on unfinished tasks only, and a
regression test reproduces the timing. A fast laptop almost never hits that window; a 2-core
runner does.

The repo is private on a free plan, so GitHub doesn't enforce the "require CI" rule on `main`.
Merging only when the check is green is a convention (`CLAUDE.md` § Git workflow).

### Phase 7 — MCP server (`feature/p7-mcp-server`, SPEC first)
1. `mcp_server.py`: a third transport. `FastMCP` (stdio) exposes the same tools as
   `agent/tools.py`; schemas and validation are reused, not copied. Claude Desktop is the
   client (config snippet in the spec).
2. The model is the client's (Claude), not qwen, so `agent/loop.py` and the system prompt
   aren't used. Tool descriptions must carry what the prompt rules say today (month table,
   report types, what "declined" and "exists" mean).
3. Confirmation (D5) stays harness-enforced: `regenerate=true` asks the user through MCP
   elicitation; a client without elicitation gets `declined`, never a silent replace.
4. Notifications: MCP has no "post in thread later", so a started run returns its run id and
   `get_report_status` gives the link. Background jobs use the shared `JobRunner`.
5. Tests: tools listed with the right schemas; a call validates and returns the same
   result as `execute_tool`; `regenerate` without confirmation declines.

**Done when:** in Claude Desktop, "make the ops report for October" starts a run, "is it
done?" returns the deck link, and "redo it" asks before replacing.

*Delivered:* spec at `docs/features/mcp-server/SPEC.md`. `mcp_server.py` is the third
transport.
- **Tools:** built from `TOOL_SCHEMAS` and called through `execute_tool`, so validation and
  errors are the same as in the REPL and Slack.
- **Instructions:** built in code from `REPORTS` and today's date (D10).
- **Unchanged:** `agent/loop.py` and the qwen prompt; the client brings its own model.
- **`agent/` changes:** only `ConfirmationRequired`, which `execute_tool` lets through.

What was learned:
- **The SDK (`mcp` 2.3.0) speaks two protocol eras, and D5 had to work in both.**
  - Up to 2025-11-25, the server asks with elicitation in the middle of the tool call.
  - In 2026-07-28 it can't. The tool returns `InputRequiredResult`, and the client calls again
    with the answer, which re-runs `generate_report` from the start. That is safe because
    nothing before `confirm` has side effects.
  - The answer only counts if a hash of the question (`request_state`) still matches, so an
    answer about an older deck is never used.
  - A client without elicitation gets an error, not `declined`: nobody chose to keep the deck.
- **Claude Desktop couldn't run the server.** macOS blocks the processes it starts from
  reading `~/Desktop` and `~/Documents`, even with Claude's Desktop permission on. The manual
  check ran in Claude Code instead. Claude Desktop needs the repo elsewhere, such as `~/code`.
  Its log did show the older ("legacy") protocol era.
- **The manual check in Claude Code passed.**
  - Start, status, link: Claude polled `get_report_status` on its own when asked.
  - Redo: the server got an accepted elicitation, and only then claimed the run with
    `replace=True`.
  - An unknown report type was refused.
  - One run failed first on an expired Google sign-in (`RefreshError`, unrelated to MCP).
- **Nothing is pushed when a run ends.** The result goes to `slider-agent-mcp.log`, and the user
  asks for the status. A real run took about 3½ minutes, not the "about a minute" the notes
  say.

### Phase 8 — Observability (`feature/p8-observability`)
1. Structured (JSON) logs behind a flag (`LOG_FORMAT=json`); plain text stays the default
   locally.
2. Context fields set once via `contextvars`, so every log line in a request carries them:
   `conversation` (Slack channel + thread, or `cli`/`mcp`), `run_id` once a run is claimed,
   `report_type`, `month`.
3. One trace record per agent turn: user text length, each tool call with arguments, result
   status and duration, model latency, step count. No message text or tokens in logs.
4. The pipeline logs its steps (BigQuery, insights, Slides) with `run_id` and duration.
5. Tests: context fields reach records (caplog); a turn emits exactly one trace record.

**Done when:** grepping one `run_id` (or one Slack thread) in the log shows the whole path
from the user's message to the deck link, with timings per step.

*Delivered:* spec at `docs/features/observability/SPEC.md`.
- **`obs.py`:** `contextvars` fields (`transport`, `conversation`, `run_id`, `report_type`,
  `month`) are bound once per request or run. Worker threads and job tasks inherit them, so a
  run executing in a background thread still says which Slack thread asked for it.
- **Files:** JSON lines, one rotating file per transport. stderr stays text unless
  `LOG_FORMAT=json`.
- **Trace records:** `tool_call`, `turn` (the user's text and the reply truncated to 200
  characters; `LOG_MESSAGE_TEXT=0` keeps only lengths), `run_step`/`run_end` (the error type,
  never the message), `bq_query`, `slack_event`, `mcp_call`.
- **Viewer:** `python -m logview` filters by run, conversation, event and time, and follows.
- **Unchanged:** prompts, tools and replies, so there was nothing to re-run in `evals/`.

What the first real Slack run (run 22, a confirmed regenerate) showed:
- **The run took 129 s, and Slides took 112 s of it (87%).**
  - Build took 11 s: two BigQuery queries, 9.0 s cold and then 2.3 s, scanning 18.6 MB.
  - Insights took 6 s.
  - "About a minute" in the tool note is wrong, and the slow part is `slides.py`'s API calls.
    That's the place to optimise if run time ever matters.
- **A tool call's `ms` includes the human.** The regenerate call took 7.9 s, almost all of
  it waiting for the Yes button. A turn's `ms` is model time plus tool time, waiting
  included.
- **The first model call of a session is slow:** 10 s for two steps (the model loading),
  then about 3 s per step.
- **Writing the tests found a gap:** a duplicate Slack event was logged without its user,
  channel or conversation. Fixed and tested.

### Phase 9 — Persistent conversations (`feature/p9-persistent-conversations`, SPEC first) ✅
1. `agent_messages` table keyed by conversation (transport + channel + thread), one row per
   message in order; `migrations/NNN_agent_messages.sql` and `schema.sql`, kept equivalent.
2. `ConversationStore` reads and writes through it (`asyncio.to_thread`); the per-
   conversation lock stays in memory. History is still trimmed by `MAX_HISTORY`; old rows are
   deleted after a retention period.
3. Store the Slack `channel`/`thread_ts` on the run row, so a run's notification target
   doesn't depend on process memory (Phase 10 needs this).
4. Pending Yes/No confirmations stay in memory: after a restart the buttons answer "expired".
5. Tests: store round trip against real Postgres (testcontainers); a conversation survives
   a new `Deps`/store instance.

**Done when:** restart the bot, reply in an existing thread, and the agent still knows the
earlier messages ("redo it" redoes the right report).

*Delivered:* spec at `docs/features/persistent-conversations/SPEC.md`. It differs from the
plan above in three ways:
- **One row per conversation, not one per message.** `agent_conversations` holds a thread's
  trimmed history as JSONB, so a save is one upsert and the trim stays in code.
- **Retention:** 7 days idle. The bot purges hourly.
- **Interrupted runs are reported.** `report_runs.origin` (JSONB) records who asked: the
  Slack channel and thread, or NULL from the REPL, MCP and `main.py`. On startup the bot
  fails its own runs still `running` and posts "❌ … was interrupted by a restart (run N)" in
  each run's thread. This assumes one bot process at a time; Phase 10 revisits it for
  rolling deploys.

Other details:
- **Memory first, then the database.** A thread's history is kept in memory for 1 h and
  loaded from the database on its first message after a restart.
- **A database failure never breaks a reply.** If the load fails, the bot answers without
  history and doesn't save that turn, so the stored history isn't overwritten.
- **Transports still never import `db`.** `agent/persistence.py` holds the Postgres repo.

Manual check: the October thread survived a restart, and "yes" brought up the replace
buttons. Run 25 was restarted mid-run, got the notice in its thread and is `failed` in the
database. A Yes pressed again after the question was answered says "expired", as designed.

### Phase 10 — Production shape (`feature/p10-production`, SPEC first)
1. Bot on Cloud Run: Socket Mode needs an always-on instance (min instances 1, CPU always
   allocated). Secrets in Secret Manager; Postgres on Cloud SQL.
2. Pipeline as a Cloud Run Job: the bot claims the run and publishes to Pub/Sub; the job
   executes it and posts the result back to Slack using the `channel`/`thread_ts` on the run
   row (Phase 9). A bot restart no longer loses a run or its notification.
3. The model: Ollama doesn't come with Cloud Run. Decide in the spec between a GPU Cloud Run
   service with Ollama and a hosted OpenAI-compatible endpoint (`AGENT_BASE_URL`); re-run
   `make evals` on whatever is chosen.
4. Deploy from CI (Phase 6) on merge to `main`, or by hand at first.

**Done when:** a mention in Slack produces a deck with no laptop involved, and restarting the
bot mid-run still delivers the link to the thread.

---

## 4. Final layout

```
agent/          llm.py · tools.py · jobs.py · loop.py · cli.py
slack_app.py    Slack transport
pipeline.py     claim_run / execute_run / run_report
reports/        registry + report types (mbr, ops, …)
evals/          cases.toml · run.py · README.md
tests/          unit/ · integration/ · agent/ · slack/
migrations/     001_init.sql · 002_report_type.sql · …
docs/           agent-plan.md · features/<slug>/SPEC.md
.claude/        agents · commands · hooks · settings.json
CLAUDE.md · Makefile
```

`main.py` (batch CLI), `python -m agent.cli` (chat), `python slack_app.py` (bot) are three
entry points over the same core.

---

## 5. Risks and open questions

- **Small-model tool use.** `qwen3.5:4b` may pick wrong args, skip clarifications, or
  answer without calling tools. Phase 3 measures it; mitigations in order: tighter tool
  descriptions, fewer tools, few-shot examples, a bigger local model.
- **Ollama contention.** The agent and the insights step share one local model; the
  semaphore keeps it to one report at a time.
- **Restart mid-run.** In-process jobs die with the bot; stale-run cleanup marks them
  failed after 30 min, but nobody is notified. Phase 10's job-based design fixes it.
- **Dataset dates.** `thelook_ecommerce` is synthetic and keeps moving; decide in Phase 2
  whether `parse_month` rejects months before the data starts.
- **Prompt injection.** The tool surface is four narrow, validated functions and
  regeneration needs a human click, so the worst case is an unwanted report request.
- **Insights number check ignores signs.** `insights.numbers_in` reads "-6.3%" as `6.3`, so
  "+6.3%" passes when the facts say "-6.3%" — a growth/decline flip can slip through. Not a
  one-liner: "revenue fell 6.3%" is correct without a sign. Options: compare signed numbers
  only where the text has an explicit sign, or check direction words against the fact's sign.
  Own small task; `tests/unit/test_insights.py::test_numbers_in_ignores_sign` documents today's
  behaviour.
- **Guardrails are partly soft.** Hooks and permissions are enforced by the harness;
  `CLAUDE.md` is guidance. Rules that must never break get a hook, a test, or a
  `make check` step.
