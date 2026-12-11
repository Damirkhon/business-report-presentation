# Persistent conversations: Slack threads survive a restart

Branch: `feature/p9-persistent-conversations` · Plan phase: [`docs/agent-plan.md` § Phase 9](../../agent-plan.md)

## Context
Slack conversations live in `slack_app.ConversationStore`, a dict in memory: one entry per
thread, with an `asyncio.Lock` and a 1-hour idle TTL.
- **A restart forgets every thread.** "Redo it" in a thread that asked for October then has
  no idea what "it" is.
- **A run in progress during a restart is lost silently.**
  - Its row stays `running` until `db.start_run`'s stale cleanup marks it failed (30
    minutes later, and only once someone claims another run).
  - Nobody is told, because the run's thread is known only in process memory.

This phase:
- stores each Slack conversation in Postgres;
- records on every run who asked for it;
- has the bot tell the thread on startup when a restart interrupted its run.

It also prepares Phase 10: a separate job will need the run row to know where to post.

Scope is Slack only:
- MCP clients keep their own history.
- The REPL starts fresh on purpose.
- `main.py` has no conversation.

Decisions from the interview:
- **Storage:** one row per conversation (a snapshot of the trimmed history), not one per
  message, and no LangGraph.
- **Retention:** 7 days idle.
- **Interrupted runs:** on startup, the bot fails its interrupted runs and tells their
  threads.

Conventions: `CLAUDE.md`. Design decisions: `docs/agent-plan.md` § 2 (D5, D7).

## Requirements
- **FR-1 Table.** `agent_conversations` has these columns:
  - `key TEXT PRIMARY KEY`, e.g. `slack:C0123:1765432100.000100`;
  - `transport TEXT NOT NULL`;
  - `messages JSONB NOT NULL`, the `Conversation.messages` list as is (OpenAI chat format,
    including `tool_calls` and `tool` messages);
  - `updated_at TIMESTAMPTZ NOT NULL DEFAULT now()`, with an index.

  It's added by `migrations/004_agent_conversations.sql`, plus the same in `schema.sql`.
  - **AC-1.1** A fresh DB from `schema.sql` and a DB migrated 001→004 are equivalent (the
    existing migration test).
- **FR-2 Slack history persists.**
  - **Load:** the first message in a thread after a restart loads that thread's history from
    the DB.
  - **Save:** after every turn that ends normally, the history is saved, trimmed with
    `trim_history(..., MAX_HISTORY)`, so a row never grows past about one turn over the
    limit.
  - **Failed turns:** a turn that raises saves nothing, because `run_agent` commits history
    only on a normal end.
  - **AC-2.1** Turn 1 in thread T ("make the ops report for October"), then a new
    `ConversationStore`/`Deps` (simulating a restart), then turn 2 in T ("redo it"): turn 2's
    model request contains turn 1's messages.
  - **AC-2.2** Two threads never see each other's history. DM keys stay as today: the whole
    DM, or the DM's thread.
  - **AC-2.3** If the DB is down, loading falls back to an empty history and saving is
    skipped. Each logs one WARNING, and the user still gets their reply. A Slack turn never
    fails because of persistence.
- **FR-3 Retention.**
  - Conversations idle for more than 7 days (`CONVERSATION_RETENTION_DAYS`) are deleted:
    when the bot starts, and then every hour by a background task the bot keeps a reference
    to.
  - The in-memory cache keeps its 1-hour TTL, so memory stays bounded and the DB is the
    source of truth.
  - **AC-3.1** The purge deletes exactly the rows with `updated_at` older than the cutoff
    and returns the count, which is logged.
- **FR-4 Runs remember who asked.**
  - `report_runs` gains `origin JSONB` (nullable). It's set when a run is claimed:
    `{"transport": "slack", "channel": "C…", "thread_ts": "…" | null}` for Slack, and NULL
    otherwise.
  - The path:
    1. `ToolContext` gains `origin: dict | None = None`.
    2. `generate_report` passes it to `_claim`.
    3. `_claim` passes it to `pipeline.claim_run(..., origin=...)`.
    4. `claim_run` passes it to `db.start_run`.
  - **AC-4.1** A run started from a Slack thread has the thread's channel and `thread_ts`
    in `origin`. A run started from the REPL, MCP or `main.py` has NULL. `get_report_status`
    and `list_recent_reports` don't expose `origin` to the model.
- **FR-5 Interrupted runs are reported on startup.**
  - Before it starts listening, the bot runs `db.interrupt_runs(conn, transport="slack")`.
    That is one `UPDATE … SET status='failed', error='interrupted: the bot restarted',
    finished_at=now() WHERE status='running' AND origin->>'transport' = 'slack' RETURNING
    id, report_type, month, origin`.
  - For each returned row, the bot posts to `origin.channel`/`thread_ts`:
    "❌ {title} for {Month YYYY} was interrupted by a restart (run N). Ask again to retry."
  - Posting failures are logged and skipped.
  - **AC-5.1** Only `running` runs whose origin is Slack are touched. A running run with
    NULL origin, or from another transport, is untouched.
  - **AC-5.2** Each interrupted run gets exactly one notice, in its own thread. A second
    startup finds nothing left to interrupt.
- **NFR-1 Async rules.** Every DB call from `slack_app.py` goes through `asyncio.to_thread`.
  The per-thread `asyncio.Lock` stays in memory.
- **NFR-2 One bot process.** The startup step in FR-5 assumes at most one Slack bot process
  runs at a time: a second one would fail the first one's runs. This is documented in
  `CLAUDE.md` and the run command. Phase 10 has to revisit it, because a rolling deploy
  overlaps two instances.
- **NFR-3 Privacy.** Stored messages contain users' text. They are deleted after 7 idle
  days (FR-3), are never logged in full (P8's truncation rules still apply), and `origin`
  holds ids only.
- **NFR-4 Observability.**
  - `event: "conversation_load"` with `hit` (from DB / new) and `messages`;
  - `event: "conversation_purge"` with `deleted`;
  - `event: "run_interrupted"` per interrupted run (with `run_id`);
  - all with the usual P8 context.

## Design
- **Data model:** `migrations/004_agent_conversations.sql`:
  - `CREATE TABLE agent_conversations (…)` and `CREATE INDEX … ON agent_conversations
    (updated_at)`;
  - `ALTER TABLE report_runs ADD COLUMN origin JSONB`.

  `schema.sql` gets the same.
- **`db.py`** (sync, psycopg, `%s` parameters, JSON via `psycopg.types.json.Jsonb`):
  - `load_conversation(conn, key) -> list[dict] | None`;
  - `save_conversation(conn, key, transport, messages) -> None` (upsert, `updated_at = now()`);
  - `purge_conversations(conn, older_than: timedelta) -> int`;
  - `start_run(conn, report_type, month, origin=None)`;
  - `interrupt_runs(conn, transport) -> list[dict]`.
- **`pipeline.claim_run(report_key, month, *, replace=True, origin=None)`:** `origin` is
  passed straight to `db.start_run`. `Run` doesn't need it.
- **`agent/tools.py`:** `ToolContext.origin`, and `_claim(key, month, replace, confirmed,
  origin)`. Neither the tool schema nor the results change, so no eval re-run is needed.
- **`slack_app.py`:**
  - A `ConversationRepo` Protocol (`load`, `save`, `purge`, all async). Tests pass an
    in-memory fake, so `tests/slack/` needs no Docker. The Postgres implementation is
    `PgConversationRepo` in **`agent/persistence.py`**, along with `interrupt_runs(transport)`:
    a transport reaches `db` only through `agent/` (CLAUDE.md layering).
  - `ConversationStore(repo=None, ttl, clock)`. Without a repo it keeps conversations in
    memory only, as before:
    - `get(key) -> Entry` stays synchronous.
    - `async restore(key, entry) -> bool`, called under `entry.lock` so concurrent first
      messages load once, loads the stored history into a new entry once. It returns whether
      this turn may save. A failed load (DB down) returns False and isn't marked loaded, so
      the next turn retries. That way a short history never overwrites the stored one.
    - `async save(key, entry)` trims and saves; an error logs a warning.
    - `async purge(older_than)`.
    - The key string is `slack:` + `":".join(conversation_key(event))`.
  - `handle_message`: under `entry.lock`, `may_save = await store.restore(...)`, then run the
    turn, then save if `may_save` and the turn didn't raise.
  - The `ToolContext` gets `origin={"transport": "slack", "channel": channel, "thread_ts":
    thread}`.
  - In `main()`, before `handler.start_async()`:
    1. purge;
    2. `interrupt_runs`;
    3. post the notices;
    4. start the hourly purge task, keeping a reference to it.
- **Files:**
  - Add: `migrations/004_agent_conversations.sql`, `agent/persistence.py`.
  - Change: `schema.sql`, `db.py`, `pipeline.py`, `agent/tools.py`, `slack_app.py`,
    `evals/world.py` (its fake `claim_run` takes `origin`),
    `CLAUDE.md` (layout row, one bot process, retention), `docs/agent-plan.md`.
  - Must **not** change: `agent/loop.py` (`run_agent` already commits only on success),
    `agent/cli.py`, `mcp_server.py` behaviour, tool schemas and the prompt.
- **Failure modes:**
  - The DB is down at startup: purge and interrupt each log a warning, and the bot still
    starts.
  - The DB is down mid-conversation: AC-2.3.
  - A corrupt JSON row (unexpected shape): treat it as no history, and log a warning with the
    key.
  - Slack refuses an interrupt notice (channel archived, bot removed): log and continue.
- **Testing:**
  - `tests/integration/test_db.py` (Docker): load/save round trip with `tool_calls` and
    unicode; upsert replaces; purge by age (set `updated_at` directly); `start_run` with and
    without origin; `interrupt_runs` touches only running Slack-origin rows and returns them
    (AC-5.1).
  - `tests/integration/test_migrations.py`: AC-1.1, extending the existing equivalence check.
  - `tests/agent/`: `origin` flows from `ToolContext` to `claim_run` (stub). The default
    `None` path is unchanged. Results don't contain `origin`.
  - `tests/slack/` (fake repo, no Docker):
    - AC-2.1 with a new store over the same fake repo;
    - AC-2.2;
    - AC-2.3 with a repo that raises;
    - the save trims;
    - no double load under concurrent first messages;
    - the startup step posts one notice per interrupted run to the right thread and survives
      a failing post (AC-5.2 with a fake `interrupt_runs`).

## Task breakdown
1. Migration 004, `schema.sql`, and the `db.py` functions, with integration tests.
2. `origin` through `ToolContext` → `_claim` → `claim_run` → `start_run`, with tests.
3. `ConversationRepo`, `PgConversationRepo`, the async `ConversationStore` and the
   `handle_message` wiring, with Slack tests.
4. Bot startup: purge, interrupted runs and notices, the hourly purge task. Tests.
5. Manual check (DoD), then docs: `CLAUDE.md`, plan status and the Delivered note. Apply
   migration 004 to the local DB.

## Out of scope
- Persisting pending Yes/No confirmations. After a restart the buttons still answer
  "expired"; the user asks again.
- Persisting REPL or MCP history.
- Several bot instances, or locking across processes (Phase 10).
- Resuming an interrupted run. It's reported, not retried.
- LangGraph and its checkpointer.

## Open questions
- **Phase 10, a rolling deploy:** two bot instances overlap, so FR-5 must not fail a run the
  old instance is still finishing. Once runs execute as Cloud Run Jobs this startup step
  probably goes away. Decide there.
- **Should a thread's history be dropped once its deck is replaced?** No for now: the history
  is what makes "redo it" work.

## Definition of Done
- [x] All AC-* covered by passing tests
- [ ] `make check` clean, `make test` green, CI green on the PR (local gates done; CI pending)
- [x] `schema.sql` and migrations equivalent, and migration 004 applied to the local DB
- [x] `CLAUDE.md` / `docs/agent-plan.md` updated (layout, one bot process, retention, status,
      Delivered note)
- [x] Manually verified in Slack:
  - In a thread, "make the ops report for October", then restart the bot, then "redo it" in
    the same thread: the bot knows which report and asks to confirm.
  - Start a report, restart the bot before it finishes: the thread gets the "interrupted by a
    restart" notice, and the run row is `failed`.
