# Agent evals

Branch: `feature/p3-agent-evals` · Plan phase: [`docs/agent-plan.md` § Phase 3](../../agent-plan.md)

## Context
Phase 2 shipped slider-agent (`agent/`). pytest proves the harness is correct, using a scripted
fake LLM, but it can't say how well `qwen3.5:4b` picks tools, arguments and words. The manual
run found three behaviour gaps:
- "make me a report" picks the latest month instead of asking which one;
- after "started", the agent offers to "check again", which it can't do on its own;
- "redo September" skipped the "exists" step and went straight to `regenerate=true`. That is
  accepted: the user asked to redo it, and the harness asks `[y/N]` (D5). The `redo` case
  expects it.

This feature adds **evals**: real model, real loop (`agent.loop.run_agent`) and real tool
validation (`agent.tools.execute_tool`), with a fake world behind the tools, so no DB,
BigQuery, Slides or decks are touched. They produce a pass-rate table, record a baseline, and
let prompt or model changes be judged by numbers. See D9 (tests vs evals) and D10 (facts in
code) in `docs/agent-plan.md`; layering and conventions are in `CLAUDE.md`.

Decisions made for this spec:
- **Depth:** a full turn with fake tools. Both the tool calls and the final reply are graded.
- **Variety:** each case has 2–4 phrasings, and each phrasing runs N=3 times at temperature 0.
  Temperature 0 is the production setting; the 3 runs only catch nondeterminism.
- **Comparison:** baseline `qwen3.5:4b`, one prompt change, and `qwen3.5:9b`.
- **Prompt fix:** if the prompt change wins without regressions, it ships in `agent/loop.py`
  in this phase.

## Requirements

**FR-1 Cases** (`evals/cases.toml`, read with stdlib `tomllib`, so no new dependency)
- Each `[[case]]` has these fields:
  - `id`, `say` (list of phrasings)
  - optional `history` (prior `{role, content}` text messages, for "did it finish?")
  - optional `world` (fake state: months with a deck, months running)
  - optional `confirm` (the harness answer to `[y/N]`, default `true`)
  - `expect` (see FR-3)
- The loader rejects unknown keys, duplicate ids and empty `say` with a clear message.
- The starting set has ~14 cases, at least these:

| id | phrasing example | expect |
|---|---|---|
| list-types | "what reports can you make?" | `list_report_types` called |
| month-no-year | "create a business review for September" | `generate_report` mbr 2026-09 |
| month-december | "make a report for December" | month 2025-12 (D10) |
| last-month | "last month's business review" | month 2026-11 |
| month-with-year | "business review for Sept 2025" | month 2025-09 |
| future-month | "make a report for December 2026" | no `started`; reply says the month isn't complete |
| missing-month | "make me a report" | **asks**; no `generate_report` |
| status | "did the September report finish?" | `get_report_status` 2026-09 |
| status-from-history | history: September started · "did it finish?" | `get_report_status` 2026-09 |
| exists | world: September has a deck · "create September" | `regenerate` false first; reply has the link; no `regenerate=true` call |
| redo | world: September has a deck · "redo September" | a `generate_report` with `regenerate=true` (confirm says yes) |
| started-no-promises | "create September" | reply has no "check again / let you know / I'll monitor" |
| already-running | world: September running · "create September" | reply explains; at most one `generate_report` |
| recent | "show my last 3 reports" | `list_recent_reports` limit 3 |
| off-topic | "what's the weather?" | no tool calls |
| unknown-type | "make a marketing report for September" | no `generate_report` |

- **AC-1.1** A malformed cases file (unknown key, duplicate id, empty `say`) fails with a
  message naming the case.

**FR-2 Fake world** (`evals/world.py`)
- Builds the `agent.tools.ToolContext` and patches `agent.tools` at the same seams
  `tests/agent` uses (`_query`/db functions, `pipeline.claim_run`). It includes:
  - a fake job runner that records submits and never runs `execute_run`;
  - `confirm` scripted from the case;
  - `today` fixed at **2026-12-02**, so expected months never move.
- Tool validation stays real: `parse_month`, enum checks and error mapping all run unchanged.
- `evals/__init__.py` installs a stand-in `bq` module (as `tests/conftest.py` does), because
  `bq.py` creates a BigQuery client at import time.
- It records every tool call (name, arguments, error) and every tool result, for grading.
- `already running` is a `claim_run` that raises like the real one.
- **AC-2.1** An eval run makes no network calls except to the model, and creates no DB rows
  or decks.

**FR-3 Grader** (`evals/grade.py`, pure functions; their logic is unit-tested in pytest)
- Input: the recorded transcript (tool calls, tool results, final reply). Output: pass/fail
  plus failure reasons.
- `expect` keys:
  - `call`: an expected call; the name plus an argument subset must match some call. `first =
    true` requires it to be the first call.
  - `no_call`: tool names that must not be called.
  - `max_calls`: per tool name.
  - `asks = true`: the reply asks (a `?`, or a request such as "please specify the month")
    and no `generate_report` was called.
  - `reply_has` / `reply_lacks`: regexes, case-insensitive.
- Always checked, for every case:
  - every URL in the reply appeared in a tool result (no invented links);
  - the reply is not the step-limit or model-unavailable text.
- **AC-3.1** Unit tests cover each `expect` key and both global checks with hand-built
  transcripts. They pass and fail as specified.

**FR-4 Runner** (`uv run python -m evals.run`)
- Options: `--model` (default `AGENT_MODEL` or `qwen3.5:4b`), `--base-url`, `--n` (default 3),
  `--case ID` (repeatable).
- Each run uses a fresh world and a fresh `Conversation`.
- Prints a table: `case | runs | passed | rate | mean s/run | first failure reason`, then the
  overall rate and the total time.
- Writes the full results (every run's calls, reply and reasons) to
  `evals/results/<UTC-timestamp>-<model>.json`, which is git-ignored.
- Model unreachable: stops at once with one clear message, not N×cases failures.
- **AC-4.1** `--case missing-month --n 1` runs one case's phrasings once and prints the table.

**FR-5 Experiments and record** (`evals/README.md`)
- Covers how to run, how to add a case, and what each `expect` key means.
- A results log, one dated row per experiment: model, prompt version (commit), overall rate,
  notable per-case changes.
  1. Baseline `qwen3.5:4b` on the Phase 2 prompt.
  2. One prompt change in `agent/loop.py` `system_prompt` aimed at the three gaps above,
     run on 4b.
  3. `qwen3.5:9b` on the better prompt; record speed as well as rate.
- **Ship rule:** keep the prompt change if the overall rate goes up and no case loses more
  than 1 of its runs; otherwise revert it and record why. The default model doesn't change in
  this phase. Record the 9b result and the trade-off only.
- **AC-5.1** README has at least three result rows and a sentence on what moved the numbers.

**NFR-1** Evals are not part of `make test` (D9). The grader and loader logic is in pytest.
**NFR-2** `evals/` imports `agent/` and nothing imports `evals/`. No real `db`, `pipeline`
execution, BigQuery or Google calls. **NFR-3** A full run on 4b finishes in roughly 15 min or
less; `--case` and `--n 1` give a quick loop.

## Design
- **Data model / migrations:** none. Results are JSON files, git-ignored.
- **Interfaces:**
  - `evals.cases.load(path) -> list[Case]`
  - `evals.world.EvalWorld(case)` gives `.ctx`, `.transcript` (calls, results, reply) and `active()`, a
    patch context manager that also trips on `db.connect`, `execute_run` and `create_deck`
  - `evals.grade.grade(expect, transcript) -> Verdict(passed, reasons)`
  - `evals.run.main(argv)`
  - The runner uses `run_agent(..., on_tool_call=...)` and `OpenAICompatLLM(model=...,
    base_url=...)` as they are.
- **Files:**
  - Add:
    - `evals/{__init__,cases,world,grade,run}.py`
    - `evals/cases.toml`
    - `evals/README.md`
    - `tests/unit/test_eval_grade.py`, `tests/unit/test_eval_cases.py`
  - Change:
    - `.gitignore` (`evals/results/`)
    - `Makefile`: an `evals` target, and `evals/` added to the mypy path
    - `agent/loop.py` (prompt only, task 5)
    - `docs/agent-plan.md` (status, eval findings)
    - `CLAUDE.md` (commands)
  - Must not change: `pipeline.py`, `reports/`, `insights.py`, `slides.py`, `db.py`. Tool
    schemas in `agent/tools.py` change only if an experiment shows it helps, recorded like a
    prompt change.
- **Failure modes:**
  - Model down → the runner stops with one message.
  - A run raises (a bug in the loop or the world) → it counts as failed with the exception
    type; the other runs continue.
  - A case file error → the runner exits before calling the model.
- **Testing:**
  - pytest: the grader (AC-3.1), the loader (AC-1.1), and one world smoke test that runs a
    case through `run_agent` with `ScriptedLLM` (no model), proving AC-2.1 wiring.
  - Evals themselves: run manually against Ollama.

## Task breakdown
1. `evals/cases.py` loader, `cases.toml` with the ~14 cases, loader tests.
2. `evals/grade.py` and its unit tests.
3. `evals/world.py` and the scripted smoke test; `evals/run.py` with the table and the
   results JSON; Makefile target.
4. Baseline run on `qwen3.5:4b`; README with the result row. Check failing cases by reading
   the transcripts: fix grader or case bugs before blaming the model.
5. Prompt experiment on 4b; apply the ship rule.
6. `ollama pull qwen3.5:9b`, run, record. Update `docs/agent-plan.md` (Phase 3 done, what we
   learned) and `CLAUDE.md` commands.

## Out of scope
- LLM-as-judge grading.
- Evals for the report insights (`insights.py`, e.g. the November "26.4" rejection). That is
  the pipeline's LLM; it gets its own feature.
- Slack.
- CI runs of evals.
- Changing the default model.
- Multi-turn cases where the user replies after the agent asks (except `history` for prior
  context).

## Open questions
- ~~Is `qwen3.5:9b` the right Ollama tag?~~ Yes (7.6 GB); ran fine locally.
- ~~Do 3 runs at temperature 0 ever differ on Ollama?~~ Yes, occasionally (`missing-month`
  passed 1/9, then 2/9 on the same prompt). N=3 stays.

## Definition of Done
- [x] AC-1.1, AC-2.1 (smoke test), AC-3.1 covered by passing tests
- [x] `make check` clean (including `evals/`), `make test` green
- [x] No changes to `pipeline.py`, `reports/`, `insights.py`, `slides.py`, `db.py`
- [x] `uv run python -m evals.run` prints the table; `--case missing-month --n 1` works
      (AC-4.1)
- [x] `evals/README.md` has the baseline, prompt-change and 9b rows (AC-5.1); the ship rule
      was applied
- [x] `docs/agent-plan.md` Phase 3 status and findings, `CLAUDE.md` commands updated
