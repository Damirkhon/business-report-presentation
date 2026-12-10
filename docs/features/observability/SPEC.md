# Observability: one request, one searchable trail

Branch: `feature/p8-observability` · Plan phase: [`docs/agent-plan.md` § Phase 8](../../agent-plan.md)

## Context
There are three conversational transports: the REPL, Slack and MCP. They share `agent/` and
`pipeline.py`, but each logs its own way:
- **Destinations differ:** the REPL writes to `slider-agent.log` and MCP to
  `slider-agent-mcp.log`. Slack and `main.py` write to stderr.
- **All of them use plain text,** with no request or run id on the lines.
- **The pipeline logs almost nothing:** `pipeline.py` has no log calls.
- **Successful tool calls are invisible.** For example, when MCP started run #19 for the wrong
  month, only the traceback of the *failed* run showed it. Finding that took reading Python
  stack traces.

This phase makes every line say which conversation and which run it belongs to, and records
what happened at each step and how long it took. Each transport keeps its own file. A small
CLI then prints one request's timeline. It's also groundwork for Phase 10, where Cloud Run
collects structured logs from stderr.

Decisions from the interview:
- **Message text:** traces include the user's message and the reply, truncated to 200
  characters. The `LOG_MESSAGE_TEXT` flag controls it and is on by default.
- **Destination:** one file per transport, all in the same format.
- **Timings:** in logs only, with no schema change.
- **Reading:** a small viewer CLI.

Conventions: `CLAUDE.md`. Design decisions: `docs/agent-plan.md` § 2.

## Requirements
- **FR-1 Structured records.** Every log record written to a file is one JSON object per line
  with these keys:
  - `ts` (ISO 8601 UTC), `level`, `logger`, `msg`;
  - the context fields (FR-2), when set;
  - `event` and its fields, for the trace records (FR-3 to FR-6);
  - `exc`, the formatted traceback, when there is one.
  - **AC-1.1** Every line of every log file parses with `json.loads`, including lines that
    carry exceptions and non-ASCII text.
  - **AC-1.2** stderr output (Slack, `main.py`) stays human-readable text by default.
    `LOG_FORMAT=json` switches it to the same JSON (for Phase 10).
- **FR-2 Context on every line.** These fields are set once and carried on every record
  emitted within their scope, including in worker threads (`asyncio.to_thread`) and background
  job tasks:
  - `transport` (`cli` | `slack` | `mcp` | `batch`);
  - `conversation` (Slack `channel:thread_ts`, `cli`, or the MCP request id);
  - `run_id`, `report_type`, `month`, once a run is claimed.
  - **AC-2.1** A record logged inside `pipeline.execute_run`, running in a worker thread from
    a Slack turn, carries that turn's `transport` and `conversation` plus the run's `run_id`.
  - **AC-2.2** Context doesn't leak: after a scope ends, records no longer carry its fields.
    Two concurrent Slack conversations never get each other's fields.
- **FR-3 Tool calls.** `execute_tool` emits one `event: "tool_call"` record per call:
  - `tool`, `args` (the arguments as sent; they hold only report types, months, limits and
    flags);
  - `outcome` (the result's `status`, `"error"`, or `"input_required"` for MCP's
    `ConfirmationRequired`);
  - `error` (the `short(...)` text) when there is one, and `ms`.
  - **AC-3.1** One record per call on every path: success, `ToolError`, unexpected exception,
    `ConfirmationRequired`, invalid arguments and unknown tool.
- **FR-4 Agent turns.** `run_agent` emits one `event: "turn"` record per user message:
  - `steps` (model calls), `tools` (names in order), `model_ms` (total time in `llm.chat`),
    `ms` (total);
  - `outcome` (`reply` | `step_limit` | `model_unavailable` | `empty`);
  - `text` and `reply`, each truncated to `TRACE_TEXT_CHARS` (200) with "…", only when
    `LOG_MESSAGE_TEXT` is on (default on). With the flag off, `text_len` and `reply_len` only.
  - **AC-4.1** A turn that calls `generate_report` then replies produces exactly one turn
    record with `steps=2` and `tools=["generate_report"]`, plus one tool_call record. The
    user's and the model's text don't appear in any record when `LOG_MESSAGE_TEXT=0`.
  - **AC-4.2** A turn that raises (a bug) still emits its turn record, with `outcome: "error"`,
    before the exception propagates.
- **FR-5 Pipeline steps.**
  - `execute_run` binds the run's context fields itself, so `main.py` batch runs get them too.
  - It emits `event: "run_step"` when a step ends (`step`, `ms`).
  - It emits `event: "run_end"` (`status`, `deck_id` or `error_type`, `ms`).
  - `bq.run_query` logs `event: "bq_query"` with `bytes_scanned`, `rows` and `ms` (its own
    record rather than fields on the dry-run line, which stays as it is).
  - **AC-5.1** A succeeded run logs `run_step` for build, insights and slides, then one
    `run_end` with `status: "succeeded"`, all with the same `run_id`. A failed run logs
    `run_end` with `status: "failed"` and `error_type`.
- **FR-6 Transport events.**
  - Slack logs `event: "slack_event"` for each user message it accepts or ignores, with
    `reason`: `duplicate`, `rate_limited`, `not_allowed`, `empty` or `accepted`. It logs the
    Slack `user` and `channel` ids, not names. Bot messages and subtypes (edits, joins) are
    dropped without a record: in a DM that would log every reply the bot posts itself.
  - MCP logs `event: "mcp_call"` per `tools/call`, with `tool`, `protocol_version`,
    `outcome`, `ms`.
- **FR-7 Files.** Each transport writes to its own file through a `RotatingFileHandler`
  (10 MB × 3):
  - the REPL to `slider-agent.log`;
  - Slack to `slider-agent-slack.log`, and to stderr as before;
  - MCP to `slider-agent-mcp.log`;
  - `main.py` to stderr only.

  The files sit next to the repo root, or in `AGENT_LOG_DIR` if it is set. `AGENT_LOG_FILE`
  stays as the REPL's own override. (Changed after review: one variable shared by every
  transport would make two processes rotate one file.) There is one setup function for all
  of them.
- **FR-8 Viewer.** `python -m logview [FILES…] [--run N] [--conversation C] [--event E]
  [--since 10m] [--follow]` prints matching records as one readable line each:
  - time, transport, conversation, run, event, then the key fields;
  - `--run` also shows the `turn` record that started that run: the first turn in the same
    `conversation` logged after the run's `tool_call`. With `--follow`, filters apply record
    by record, so that turn isn't shown live.
  - By default it reads the three log files that exist.
  - **AC-8.1** On a fixture log with two interleaved conversations, `--conversation` returns
    only that conversation's lines, in order. `--run` returns the run's steps and the turn that
    started it. Malformed lines are skipped with a count on stderr, not a crash.
- **NFR-1 No secrets.**
  - No record contains env values, tokens or credentials.
  - Trace-record fields carry error *types* (`run_end`) or `short(...)` text (`tool_call`),
    never raw exception messages.
  - Full tracebacks go only into the `exc` key of WARNING-and-above records (a failed run or
    turn), in local files. That is the one place a library's error text may appear, and it's
    what makes a failed run debuggable.
  - The JSON formatter writes only known keys, never `record.__dict__` wholesale.
  - `tool_call.args` is what the model sent. With `LOG_MESSAGE_TEXT=0` a model could still
    put text there; the tools' arguments are enums, months, limits and flags, so it can't put
    much.
- **NFR-2 Cheap.** Logging adds no blocking I/O in `async def` beyond the existing file
  handlers. No new dependencies: stdlib `logging`, `json`, `contextvars`.
- **NFR-3 Stdout stays clean.** MCP's stdout carries only the protocol, and the REPL's stdout
  only the chat.

## Design
- **Data model / migrations:** none.
- **New module `obs.py`** (repo root, like `formatting.py`, so `pipeline.py` can use it
  without importing `agent/`):
  - `ContextVar`s and `bind(**fields)`: a context manager that sets fields and resets them on
    exit. `current()` returns the fields that are set.
  - `ContextFilter` copies the bound fields onto each record.
  - `JsonFormatter` writes `ts`, `level`, `logger`, `msg`, the context fields, `event`
    plus its fields from `extra={"event": ..., "data": {...}}`, and `exc`.
  - `event(logger, name, **fields)` is the one helper for trace records (level INFO).
  - `timer()` returns elapsed milliseconds (`time.perf_counter`).
  - `setup_logging(transport, *, file: str | None, stderr: bool)` replaces the three
    `basicConfig` calls. It also binds `transport` as the process-wide default.
  - `truncate(text, n)` and `message_text_enabled()` (reads `LOG_MESSAGE_TEXT`; off for
    `0`, `false`, `no`).
- **Context propagation:**
  - `contextvars` are copied into `asyncio.create_task` and `asyncio.to_thread`, so binding
    in the transport handler is enough for the agent and tools.
  - `JobRunner._run` binds the run fields as well. The task inherits the context from when
    `submit()` was called, but binding there doesn't rely on that.
  - `execute_run` binds the run fields too, for `main.py`.
- **Where records are emitted:**
  - `agent/tools.py`: `execute_tool`, a tool_call record in a `finally`.
  - `agent/loop.py`: `run_agent`, a turn record in a `finally`. The step and model-time
    counters are passed through `_turn`.
  - `pipeline.py`: `_set_step` closes the previous step's timer. `execute_run` emits
    `run_end` on every way out.
  - `bq.py`: a `bq_query` record with bytes scanned, rows and duration.
  - `slack_app.py`: `handle_message` binds `transport`/`conversation` around the turn and
    emits the `slack_event` reasons. The existing `_trace` stays as it is.
  - `mcp_server.py`: `call_tool` binds `conversation = mcp:<request id>` and emits `mcp_call`.
  - `agent/cli.py`: binds `conversation = "cli"`. Its on-screen trace stays.
- **New `logview.py`** (repo root, stdlib only). Its parse/filter/format functions are pure
  and unit-tested; `--follow` polls the files.
- **Files:**
  - Add: `obs.py`, `logview.py`, `tests/unit/test_obs.py`, `tests/unit/test_logview.py`.
  - Change: `agent/tools.py`, `agent/loop.py`, `agent/jobs.py`, `agent/cli.py`, `pipeline.py`,
    `bq.py`, `slack_app.py`, `mcp_server.py`, `main.py`, `CLAUDE.md` (logging convention, the
    viewer command, `LOG_FORMAT`/`LOG_MESSAGE_TEXT`), `docs/agent-plan.md`.
  - Must **not** change: tool schemas, the system prompt, tool results, Slack/MCP replies.
    This is observation only, so `evals/` don't need re-running.
- **Failure modes:**
  - **A log handler raises** (disk full): `logging` already prints to stderr and carries on,
    so it never breaks a turn.
  - **A record has unknown extra fields:** ignored.
  - **A run in a thread keeps going after its turn's scope has ended:** it still carries its
    fields, because the context was copied when the thread started.
- **Testing** (no Docker needed except the existing integration tests):
  - `tests/unit/test_obs.py`: JSON round trip with exceptions and non-ASCII (AC-1.1); `bind`
    nesting and reset (AC-2.2); fields reach records in `to_thread` and in tasks created
    inside a scope (AC-2.1, with `caplog`); `truncate`; flag parsing.
  - `tests/agent/`:
    - `execute_tool` emits exactly one tool_call record on each path (AC-3.1);
    - the turn record from a scripted turn has its counts, outcome and text, and no text with
      the flag off (AC-4.1, AC-4.2);
    - `JobRunner` records carry `run_id`.
  - `tests/integration/test_pipeline.py`: `run_step` and `run_end` records for succeeded and
    failed runs (AC-5.1), using the existing stubs.
  - `tests/slack/`: `slack_event` reasons. Two concurrent conversations don't mix fields
    (AC-2.2).
  - `tests/mcp/`: one `mcp_call` record per call, with `protocol_version`.
  - `tests/unit/test_logview.py`: the filters on a fixture file (AC-8.1).
  - Assert on records through `caplog` plus `obs.JsonFormatter`, not on formatted strings
    where avoidable.

## Task breakdown
1. `obs.py` (context, filter, JSON formatter, `setup_logging`, `event`, `timer`) and its unit
   tests.
2. Switch the transports to `setup_logging` (Slack gets its file, `main.py` stays on stderr).
   Bind `transport` and `conversation` in each.
3. The tool_call record in `execute_tool` and the turn record in `run_agent`, with tests.
4. Run context and records in the pipeline: `JobRunner`, `execute_run`, `_set_step`,
   `run_end`, `bq` timing. Tests.
5. The Slack `slack_event` and MCP `mcp_call` records, with tests.
6. `logview.py` and its tests.
7. Manual check (DoD), then docs: `CLAUDE.md`, plan status and the Delivered note.

## Out of scope
- Metrics and dashboards (Prometheus, OpenTelemetry export), distributed tracing across
  processes, log shipping, and log retention beyond rotation.
- Storing timings or traces in Postgres; that was decided against.
- Changing what users see: replies, notifications, tool results. That includes the "about a
  minute" note in `agent/tools.py`, which the logs will now let us measure. Fixing that text
  is a prompt change, which needs evals.
- Logging model token usage or the system prompt.

## Open questions
- **Should `LOG_MESSAGE_TEXT` default off on Phase 10 (Cloud Run)?** Probably yes; decide
  there.
- **Does an MCP request id make a good `conversation`?** It groups only one call. MCP has no
  thread id over stdio, so the request id is the best key available. Revisit if it makes the
  viewer awkward.

## Definition of Done
- [x] All AC-* covered by passing tests
- [ ] `make check` clean, `make test` green, CI green on the PR
- [x] `CLAUDE.md` and `docs/agent-plan.md` updated (logging convention, viewer command, env
      flags, status, Delivered note)
- [x] Manually verified in a Slack DM (run 22). The `LOG_MESSAGE_TEXT=0` item is covered by
      tests (AC-4.1), not by hand:
  - one Slack request ("make the ops report for October"), then
    `python -m logview --conversation <channel:thread>` shows the event, the turn, the
    tool call and the run's steps with timings, through to `run_end`;
  - `--run N` shows the same run;
  - with `LOG_MESSAGE_TEXT=0`, the user's text appears nowhere in the file.
