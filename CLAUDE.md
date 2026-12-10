# CLAUDE.md — business-report-presentation

Learning project: monthly business-report decks (Google Slides) built from the public
`thelook_ecommerce` BigQuery dataset, with LLM-written insights, and an agent ("slider-agent")
you can ask for reports in plain language — terminal first, then Slack.

Roadmap and design decisions: `docs/agent-plan.md` (phases 0–10, decisions D1–D10).
Per-feature specs: `docs/features/<slug>/SPEC.md`.

## Architecture in one picture

```
transport (main.py CLI · agent/cli.py REPL · slack_app.py · mcp_server.py)  ← async where it waits on I/O
  → agent/ (loop, llm client, tools, jobs)       ← async; model picks tools (MCP: the client's model)
    → pipeline.py  claim_run / execute_run / run_report          ← sync, deterministic
      → reports/<type>.py  build · facts_for_llm · placeholder_values
        → bq.py · sheets.py · insights.py · slides.py · db.py
```

Each layer only calls the one below it. The pipeline never imports `agent/`; report types
never import `pipeline`, `db` or `agent/`.

## Layout

| Path | Role |
|---|---|
| `main.py` | Batch CLI: `python main.py <report_type> <YYYY-MM-01>` |
| `pipeline.py` | The only entry point into report generation; records runs in `report_runs` |
| `reports/` | `base.py` (`ReportType` Protocol), `__init__.py` (registry `REPORTS`), one module per type |
| `insights.py` | Generic LLM insights: facts dict → `Insights`, number check + retry, `NeedsReview` |
| `slides.py` | Copy template, tag with `appProperties`, fill `{{placeholders}}`, check leftovers |
| `bq.py` | `run_query` with dry-run cost guard (`MAX_BYTES`) |
| `sheets.py` | Revenue targets from Google Sheets |
| `db.py` | psycopg 3, autocommit; run tracking |
| `formatting.py` | `money` / `pct` / `share` — the only number formatting |
| `obs.py` | Logging: context fields (`bind`), trace records (`event`), JSON/text formatters, `setup_logging` |
| `logview.py` | `python -m logview`: filter the JSON logs by run / conversation / event, print a timeline |
| `schema.sql` + `migrations/NNN_*.sql` | Fresh DB = `schema.sql`; existing DB = migrations. Keep them equivalent |
| `agent/llm.py` | `LLM` protocol; `OpenAICompatLLM` (OpenAI SDK → Ollama `/v1`, `reasoning_effort="none"`) |
| `agent/tools.py` | Tool schemas + validation, `execute_tool` (errors become `{"error"}`; only `ConfirmationRequired` passes through), `ToolContext` |
| `agent/jobs.py` | `JobRunner`: background `execute_run`, one notification per run |
| `agent/persistence.py` | What a transport keeps in Postgres: `PgConversationRepo` (`agent_conversations`), `interrupt_runs` |
| `agent/loop.py` | `run_agent`: system prompt (month table computed in code), step limit, history trim |
| `agent/cli.py` | Terminal chat: `python -m agent.cli` |
| `slack_app.py` | Slack bot (Socket Mode): mentions in allow-listed channels + DMs, Yes/No buttons for D5, per-thread conversations (in memory 1 h, in Postgres 7 days idle); on startup reports runs a restart interrupted |
| `mcp_server.py` | MCP server (stdio) for Claude Desktop: the same 4 tools from `TOOL_SCHEMAS`, D5 via elicitation in both protocol eras; no qwen. Started by `scripts/mcp-server.sh` |
| `tests/`, `evals/` | pytest suite; model-behaviour evals (not part of pytest) |

Flat modules at the repo root, imported bare (`import db`, `from reports import REPORTS`).
No `src/`, no installable package.

## Conventions

- **Adding a report type** = one module in `reports/` + one entry in the registry + a Slides
  template + `<KEY>_TEMPLATE_ID` env var. If `pipeline.py`, `main.py` or `agent/` need
  changes for it, the abstraction leaked — fix that instead.
- **Numbers**: computed in code as `Decimal`, formatted only via `formatting.py`. The LLM
  only sees pre-formatted facts and may only repeat them (`insights.check_numbers`).
- **SQL**: BigQuery queries use `@params` and go through `bq.run_query` (cost guard);
  Postgres uses `%s` params. Never format user/LLM input into SQL.
- **Async**: anything in `agent/` or `slack_app.py` that waits on I/O is `async`. Blocking
  calls (pipeline, psycopg, BigQuery, Google APIs via `requests`) are only called via
  `await asyncio.to_thread(...)` — never directly inside `async def`. Keep a reference to
  every background task.
- **Agent tools**: narrow and validated in code (enums from `REPORTS`, months parsed and
  checked). Tool errors return `{"error": ...}` to the model, never raise. Side effects that
  replace existing work need human confirmation enforced by the harness, not the prompt.
- **Run statuses**: `running → succeeded | failed | needs_review`; at most one `running` row
  per `(report_type, month)`, enforced by a partial unique index. `origin` (JSONB) records
  who asked (Slack channel + thread), NULL from the REPL, MCP and `main.py`; never shown to
  the model.
- **Logging**: `logging.getLogger(__name__)` in modules; `print` only for CLI output and
  `__main__` debug blocks. Processes call `obs.setup_logging(...)` (never `basicConfig`):
  files get JSON lines, stderr gets text. A transport binds who is asking with
  `obs.bind(transport=..., conversation=...)`, and runs bind `pipeline.run_fields(run)`; every
  record in scope carries them (threads and tasks inherit them). Something worth following
  later is an `obs.event(log, "name", **fields)` trace record, not a free-text line. Never log
  env values or tokens. Trace-record fields carry error types or `short(...)`, never raw
  exception messages; full tracebacks only via `exc_info` on WARNING+ records.
- **Config & secrets**: env vars only (`DATABASE_URL`, `SHEET_ID`, `<KEY>_TEMPLATE_ID`,
  `OLLAMA_URL`, `AGENT_MODEL`, `AGENT_BASE_URL`, `AGENT_LOG_DIR` (where the per-transport log
  files go; default the repo), `AGENT_LOG_FILE` (the REPL's own file), `LOG_FORMAT` (`json` for
  JSON on stderr), `LOG_MESSAGE_TEXT` (`0` keeps user/model text out of logs), `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_ALLOWED_CHANNELS` = comma-separated channel IDs). `.env` and `client_secret*.json` are git- and
  docker-ignored; never read, print or commit them.

## Commands

```bash
docker compose up -d db          # local Postgres (schema.sql applied on first start)
# existing DB: apply each new migration once, in order
docker compose exec -T db psql -U mbr -d mbr < migrations/NNN_name.sql
uv run python main.py mbr 2026-10-01
uv run python -m agent.cli       # chat with slider-agent (needs Ollama running)
uv run python slack_app.py       # slider-agent in Slack (needs Ollama + SLACK_* env; bot must be
                                 # invited to a channel to hear mentions there). ONE bot process
                                 # at a time: on startup it fails its runs still `running`
scripts/mcp-server.sh            # MCP server over stdio; Claude Desktop runs it (config in
                                 # docs/features/mcp-server/SPEC.md). Logs: slider-agent-mcp.log
uv run python -m logview --run 20  # log timeline; also --conversation C, --event turn,
                                 # --since 1h, --follow (reads slider-agent*.log)
make format                      # ruff format + ruff --fix
make check                       # format check + lint + mypy (must be clean)
make test-unit                   # tests without Docker/network
make test                        # all tests (testcontainers Postgres needs Docker)
make evals                       # model evals vs local Ollama; ARGS="--case ID --n 1"
```

## Testing

- Never call real BigQuery, Google APIs or Ollama from tests. `tests/conftest.py` installs a
  fake `bq` module; stub LLM/Slides/Sheets with `monkeypatch` at the module seam
  (`insights.call_llm`, `pipeline.create_deck`, `report_type.build`, …).
- `tests/unit/` — pure logic, no I/O. `tests/integration/` — real Postgres via
  testcontainers, marked `@pytest.mark.docker`. `tests/agent/` — agent loop with a scripted
  fake LLM (turns built through `agent.llm.parse_completion`). `tests/slack/` — `slack_app.py`
  with a fake Slack client that records posts, message updates and ephemeral notices.
  `tests/mcp/` — `mcp_server.py` through the SDK's in-process `Client`, in both protocol eras
  (`mode="legacy"` and `"auto"`; never pin `"2026-07-28"`, which skips discovery). Open the
  client inside the test, not in a fixture (its cancel scope must close in the same task).
- Before trusting a prompt or tool-schema change, run it against the real model too (the
  scripted fake can't tell you how qwen behaves) — and add the case to `evals/`.
- How well the model picks tools is measured by `evals/`, not asserted in pytest. After a
  prompt or tool-schema change, run `make evals` and record the result in `evals/README.md`.

## Working rules for Claude

- Edit code with the Edit/Write tools, not shell heredocs or `sed`, so the format hook runs.
  The hook runs `ruff check --fix`, which deletes unused imports: add an import in the same
  edit as its first use, never in a separate edit before it.
- Before saying a change is done: `make check` and the relevant tests, with the result stated.
- Follow the phase loop in `docs/agent-plan.md` § 0; delegate test writing to `test-author`
  and pre-PR review to `code-reviewer` when the change is more than a few lines.
- If a rule here conflicts with a request, say so instead of silently picking one.

## Git workflow

- `main` stays releasable. One branch per feature: `feature/<id>-<slug>`, where `<id>` is the
  plan phase or feature id (e.g. `feature/p1-pipeline-seams`). Use `/new-feature`.
- A hook blocks commits on `main` and pushes to `main`; merge via PR on GitHub.
- Commit subjects: imperative, feature-scoped. Commit `uv.lock` with dependency changes.
- Before a PR: `/pr-check`; for a deeper pass, the `code-reviewer` agent.
- CI (`.github/workflows/ci.yml`) runs `make check` + `make test` on every PR into `main`;
  merge only when it's green. It has no secrets, so a test that needs one is a bug.
