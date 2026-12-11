# slider-agent

Monthly business-report decks in Google Slides, built from BigQuery data, with insights
written by a local LLM, and an agent you can ask for them in plain language from a
terminal, Slack or Claude (MCP).

> "make the ops report for October" → a filled-in Google Slides deck, a link in the thread.

This is a learning project. It is built in small phases, each with a written spec, tests and
a review (see [`docs/agent-plan.md`](docs/agent-plan.md)), and aims to show how to put an LLM
agent on top of a deterministic pipeline without letting the model touch the numbers.

## What it does

- **Two report types:** a monthly *Business Review* (revenue, orders, AOV, revenue vs target,
  top categories, traffic sources) and an *Operations Review* (shipping and delivery times,
  return and cancellation rates, distribution centers). Data comes from Google's public
  [`thelook_ecommerce`](https://console.cloud.google.com/marketplace/product/bigquery-public-data/thelook-ecommerce)
  BigQuery dataset.
- **Numbers in code, words from the model.** Metrics are computed as `Decimal` and formatted
  in code. The LLM only sees pre-formatted facts and writes the commentary; if it uses a number
  that isn't in the facts, the insights are rejected and retried, and if they still
  fail, the run is marked `needs_review` and no deck is made.
- **An agent with narrow tools.** It can list report types, start a report, check its status
  and list recent runs. Arguments are validated in code, and replacing an existing deck always
  needs a human "yes": Slack buttons, or an MCP elicitation, enforced by the harness rather
  than the prompt.
- **Three ways in:** a terminal chat, a Slack bot (Socket Mode; threads, DMs, Yes/No buttons,
  conversations that survive restarts) and an MCP server for Claude Desktop / Claude Code.
- **Run tracking** in Postgres: every run's status and step, at most one running run per
  report and month, and interrupted runs reported back to the thread that asked.
- **Observability:** JSON logs with request/run context and a small viewer
  (`python -m logview --run 20`) that prints one run's timeline.

## How it works

```
transport   main.py (batch) · agent/cli.py (REPL) · slack_app.py · mcp_server.py
   ↓
agent/      loop, tools, jobs: the model picks a tool, code validates and runs it
   ↓
pipeline.py claim_run → execute_run: build → insights → slides, recorded in Postgres
   ↓
reports/    one module per report type: BigQuery queries, facts for the LLM, placeholders
   ↓
bq.py · insights.py · slides.py · sheets.py · db.py
```

Each layer only calls the one below it. The pipeline knows nothing about the agent, and
adding a report type means one module in `reports/` plus a Slides template. More detail in
[`CLAUDE.md`](CLAUDE.md) (conventions) and [`docs/agent-plan.md`](docs/agent-plan.md)
(phases and design decisions).

**Stack:** Python 3.12, uv, asyncio, BigQuery, Google Slides/Sheets/Drive APIs, Postgres
(psycopg 3), Ollama (`qwen3.5:4b`, via the OpenAI-compatible API), Slack Bolt, the MCP Python
SDK, pytest + testcontainers, ruff, mypy, GitHub Actions.

## Running it

### Prerequisites

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Docker (local Postgres, and the integration tests)
- [Ollama](https://ollama.com/) with the model pulled: `ollama pull qwen3.5:4b`
- A Google Cloud project with the BigQuery, Slides, Drive and Sheets APIs enabled. Querying
  the public dataset is billed to your project; each query is dry-run first and refused above
  50 MB, so a report costs next to nothing.

### 1. Google setup

1. Set your project ID in `bq.py` (`PROJECT_ID`).
2. Create an OAuth client (Desktop app) in the Cloud console, download it as
   `client_secret.json` into the repo root (git-ignored), and log in with the scopes the
   pipeline needs:
   ```bash
   gcloud auth application-default login --client-id-file=client_secret.json \
     --scopes=openid,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/presentations,https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/spreadsheets.readonly
   ```
   While the OAuth app is in "Testing", the token expires after 7 days.
3. Create a Google Sheet with a tab named `targets`: column A the month (`2026-10-01`),
   column B the revenue target. Its ID is `SHEET_ID`.
4. Create one Slides template per report type with `{{placeholder}}` text boxes. The names
   each report fills are in `placeholder_values` in `reports/mbr.py` and `reports/ops.py`;
   a deck with any placeholder left unfilled fails the run. The template IDs are
   `MBR_TEMPLATE_ID` and `OPS_TEMPLATE_ID`.

### 2. Configure

Copy `.env.example` to `.env` in the repo root (git-ignored) and fill it in:

```bash
DATABASE_URL=postgresql://mbr:mbr_local@127.0.0.1:5432/mbr   # the local db below
SHEET_ID=...
MBR_TEMPLATE_ID=...
OPS_TEMPLATE_ID=...

# optional: Ollama (defaults shown)
# OLLAMA_URL=http://127.0.0.1:11434/api/chat
# AGENT_MODEL=qwen3.5:4b
# AGENT_BASE_URL=http://127.0.0.1:11434/v1

# only for the Slack bot
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
SLACK_ALLOWED_CHANNELS=C0123456789   # comma-separated channel IDs

# optional: logging
# AGENT_LOG_DIR=...      # where log files go (default: the repo)
# LOG_FORMAT=json        # JSON on stderr too
# LOG_MESSAGE_TEXT=0     # keep user/model text out of the logs
```

Then load it into your shell (`set -a; source .env; set +a`) before the commands below.

### 3. Run

```bash
uv sync
docker compose up -d db                  # Postgres; schema.sql is applied on first start

uv run python main.py mbr 2026-10-01     # one report, no agent
uv run python -m agent.cli               # chat with the agent in the terminal
uv run python slack_app.py               # the Slack bot (one process at a time)
scripts/mcp-server.sh                    # the MCP server over stdio (sources .env itself)
uv run python -m logview --since 1h      # what happened, from the logs
```

An existing database is upgraded by applying each new file in `migrations/` once, in order:
`docker compose exec -T db psql -U mbr -d mbr < migrations/NNN_name.sql`.

**Slack:** create the app from the manifest in
[`docs/features/slack/SPEC.md`](docs/features/slack/SPEC.md#appendix-slack-app-manifest),
install it, invite it to a channel and put that channel's ID in `SLACK_ALLOWED_CHANNELS`.

**Claude Code / Claude Desktop (MCP):**
```bash
claude mcp add slider-agent -- /absolute/path/to/repo/scripts/mcp-server.sh
```
For Claude Desktop, add the same script under `mcpServers` in `claude_desktop_config.json`
(see [`docs/features/mcp-server/SPEC.md`](docs/features/mcp-server/SPEC.md)). On macOS,
Claude Desktop can't run scripts from `~/Desktop` or `~/Documents`, so keep the repo elsewhere.

## Development

```bash
make format      # ruff format + fixes
make check       # format check, lint, mypy
make test-unit   # fast: no Docker, no network
make test        # everything; Postgres tests start a container via testcontainers
make evals       # how well the real model picks tools (needs Ollama), see evals/README.md
```

Tests never call BigQuery, Google APIs or Ollama: those are faked at module seams. Model
behaviour is measured separately by `evals/` (25 cases run against the real local model),
since a scripted fake can't say how the model actually behaves. CI runs `make check` and
`make test` on every pull request.

New work follows the loop in [`docs/agent-plan.md`](docs/agent-plan.md): a spec in
`docs/features/<slug>/SPEC.md`, a `feature/<id>-<slug>` branch, tests, review, PR. The
`.claude/` folder holds the Claude Code setup used to build it (agents, commands, hooks).

## Status

Phases 0–9 are done: pipeline, agent, evals, second report type, Slack, CI, MCP,
observability and persistent conversations. Next is Phase 10: running it on Cloud Run with
the pipeline as a Cloud Run Job.
