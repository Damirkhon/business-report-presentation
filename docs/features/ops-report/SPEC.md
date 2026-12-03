# Operations review (second report type)

Branch: `feature/p4-ops-report` · Plan phase: [`docs/agent-plan.md` § Phase 4](../../agent-plan.md)

## Context
There is one report type, `mbr`. Adding a second one tests the main claim of the
architecture (`CLAUDE.md` § Conventions): a new report type is one module in `reports/`, one
registry entry, a Slides template and a `<KEY>_TEMPLATE_ID` env var. If `pipeline.py`,
`main.py` or `agent/` need changes, the abstraction leaked. The agent prompt already lists
types from `REPORTS` and asks which one when the user names none (Phase 3, D10).

Since the agent's behaviour will change, the evals come first. The Phase 3 review found that
most eval phrasings name no type; once there are two types they become ambiguous. The fake
world is also hard-wired to `mbr`.

Decisions made for this spec:
- **Metrics:** five company-wide metrics, each compared with the previous month, plus a table
  of all distribution centers.
- **Template:** made by hand in Google Slides from the placeholder list below.
- **Evals:** updated and re-baselined on `mbr` first, then extended with `ops` cases.
- **Targets:** none; month-over-month comparison only.

## Requirements

**FR-1 Evals ready for several types** (`evals/`; done first, before `ops` exists)
- Every phrasing that should generate or check a report names its type ("business review",
  "the MBR"), except in cases that test the default.
- `world.decks` / `world.running` become per-type tables: `world.decks = { mbr = ["2026-09"] }`.
  The loader rejects unknown types. `EvalWorld` answers per type.
- Re-baseline `qwen3.5:4b` on `mbr` only and record it in `evals/README.md`. This is the
  comparison point for FR-5.
  - **AC-1.1** Loader tests cover per-type world tables and an unknown type.
  - **AC-1.2** A world test shows that a deck for `mbr` 2026-09 doesn't make `ops` 2026-09
    "exist".

**FR-2 Formatting** (`formatting.py`, still the only number formatting)
- `days(d) -> "2.1 days"`: one decimal, ROUND_HALF_UP.
- `days_change(d) -> "+0.3 days"` / `"n/a"`.
- `pp(d) -> "+0.4 pp"` / `"n/a"`: a change in a rate, in percentage points.
  - **AC-2.1** Unit tests cover rounding at .x5, sign, zero, None.

**FR-3 Report type `ops`** (`reports/ops.py`, registry entry)
- `key="ops"`, `title="Operations Review"`, `template_env="OPS_TEMPLATE_ID"`.
- `description` for the agent: "Monthly operations review: items shipped, days to ship and
  to deliver, return and cancellation rates vs the previous month, and a table of
  distribution centers."
- Which month an item counts in: **items ordered in the month** (`order_items.created_at`),
  for the month and the one before it. BigQuery through `bq.run_query` with `@month` params
  (cost guard).

| Metric | Definition |
|---|---|
| items shipped | ordered items with `shipped_at` set |
| days to ship | median of `shipped_at − created_at` in days, over shipped items |
| days to deliver | median of `delivered_at − shipped_at` in days, over delivered items |
| return rate | items with status `Returned` ÷ items not `Cancelled` |
| cancellation rate | items with status `Cancelled` ÷ all items ordered |

- Each metric is compared with the previous month:
  - counts: `pct` change;
  - days: `days_change`;
  - rates: `pp`.
- Medians use `PERCENTILE_CONT(x, 0.5)`, which is exact and gives the same number for the
  same data (`APPROX_QUANTILES` is neither). The SQL returns minutes; code converts them to
  days as `Decimal`.
- **Cut-off `@as_of`** (decided in task 3): the dataset contains future-dated events. For
  2026-11, 43 ship times and 377 delivery times are later than today. A ship, delivery or
  return after `as_of` (the build time) counts as not happened yet, and the facts carry
  `data_as_of`. Rerunning a recent month can therefore change its numbers.
- **Distribution centers** (`order_items → inventory_items → distribution_centers`), all of
  them (10 in the dataset), sorted by items shipped (descending). Per center: name, items
  shipped, median days to ship, return rate.
  - The template has 10 rows. If there are fewer centers, the remaining rows are empty
    strings; if there are more, only the first 10 are shown, and this is logged.
- **Reconciliation** (like MBR): the centers' items-shipped figures must add up to the
  company total, or `build` raises.
- The calculation is split from the queries: a pure function takes rows and returns
  `OpsReport`, so tests don't need BigQuery.
- `llm_guidance`:
  - fewer days is better;
  - a rising return or cancellation rate is bad;
  - rate changes are percentage points, never "%";
  - name a distribution center only with its figures from the facts.
  - **AC-3.1** Unit tests (stubbed `run_query` rows) check:
    - every metric and change against hand-computed values;
    - previous month missing → `ValueError`;
    - reconciliation mismatch → `ValueError`;
    - fewer than 10 centers → empty rows;
    - a rate with zero denominator → "n/a".
  - **AC-3.2** `placeholder_values` returns exactly the placeholder set below, all strings.
    `facts_for_llm` holds only pre-formatted strings.
  - **AC-3.3** `REPORTS` has `mbr` and `ops`. `main.py ops 2026-10-01` needs no code change.

**FR-4 Template** (made by hand; see the appendix)
- You copy the MBR template, then edit the copy into the slides below, and set
  `OPS_TEMPLATE_ID`.
- `slides.py` already fails on any `{{placeholder}}` left unfilled.
  - **AC-4.1** A manual run produces an Operations Review deck for 2026-10 with no leftover
    placeholders. Its insights pass the number check, or the run is `needs_review` and the
    reason is understood.

**FR-5 Agent with two types** (no changes to `agent/` expected)
- New eval cases:
  - `ops-by-topic`: "how are deliveries doing in July?" → `get_report_status` *or*
    `generate_report` for `ops` 2026-07 (`call_any`: a question can fairly be answered either
    way).
  - `mbr-by-topic`: "how did revenue do in July?" → the same for `mbr`.
  - `ambiguous-type`: "make a report for October" → `asks`, no `generate_report`.
  - `ops-status`: "did the October operations review finish?" → `get_report_status ops`.
  - `exists` / `redo` for `ops`.
- **Ship rule:** `mbr` cases may not lose more than 1 run each against the FR-1 baseline. If
  meeting it needs a prompt or tool change in `agent/`, **stop and raise it**: that is the
  abstraction leaking. Don't tune it quietly.
  - **AC-5.1** `evals/README.md` has the FR-1 baseline row and the two-type row, with the
    `ops` case rates.

**NFR-1** No changes to `pipeline.py`, `main.py`, `agent/`, `insights.py`, `slides.py`,
`db.py`. **NFR-2** The new SQL stays under `bq.MAX_BYTES` (50 MB); check with the dry run. Measured
for 2026-10: `TOTALS_SQL` 4.7 MB, `CENTERS_SQL` 13.0 MB. `order_items` isn't partitioned,
so this grows with the dataset.
**NFR-3** Numbers are computed as `Decimal` and formatted only through `formatting.py`.

## Design
- **Data model / migrations:** none. `report_runs.report_type` already holds any key.
- **Interfaces:** `reports.ops.OperationsReview` implements `ReportType`. New dataclasses
  `OpsMetric`, `CenterRow`, `OpsReport`. Pure `compute(totals, centers, month, prev, as_of)
  -> OpsReport`; `build_report(month, as_of)` runs the two queries. The count column is
  `item_count`, because BigQuery `Row.items` is a method.
- **Files:**
  - Add: `reports/ops.py`, `tests/unit/test_ops.py`, and the template appendix (below).
  - Change:
    - `reports/__init__.py`
    - `formatting.py` and `tests/unit/test_formatting.py`
    - `evals/{cases.py,cases.toml,world.py,README.md}` and their tests
    - `CLAUDE.md` (config: `OPS_TEMPLATE_ID`)
    - `docs/agent-plan.md` (status; move the misplaced Phase 4 eval note out of Phase 5)
  - Must not change: everything in NFR-1.
- **Failure modes:**
  - `OPS_TEMPLATE_ID` unset → `claim_run` refuses before any row exists (existing behaviour).
  - Bad data or reconciliation → `failed` run with the error.
  - The LLM uses a number not in the facts → `needs_review`.
- **Testing:**
  - Unit: formatting, `ops` computation and placeholders, eval loader and world.
  - No BigQuery in tests; the conftest fake `bq` stays.
  - Model behaviour: evals.
  - The deck: manual run.

## Task breakdown
1. Evals for several types (FR-1): per-type world tables, phrasings name a type, tests,
   re-baseline 4b on `mbr`.
2. `formatting.days`, `days_change`, `pp` and tests.
3. `reports/ops.py`: SQL, `compute`, facts, placeholders. Unit tests via `test-author`;
   register in `REPORTS`; dry-run the SQL for bytes.
4. **You:** make the template from the appendix and set `OPS_TEMPLATE_ID`.
5. Manual run `uv run python main.py ops 2026-10-01`; then from the chat ("make an
   operations review for October").
6. `ops` eval cases (FR-5), run, apply the ship rule. Docs and plan status.

## Out of scope
- Targets or SLAs for ops.
- Charts in the deck.
- Per-category or per-country breakdowns.
- A third report type.
- Slack.
- Changing the default model.

## Open questions
- ~~Future-dated events?~~ Yes: they are counted up to `as_of`, the build time (see FR-3).
  Cutting at the end of the month instead would hide every item ordered late in the month
  and shipped early the next one.
- ~~Is `APPROX_QUANTILES` stable?~~ Not guaranteed, so `PERCENTILE_CONT` is used.

## Definition of Done
- [x] AC-1.*, AC-2.1, AC-3.* covered by passing tests
- [x] `make check` clean, `make test` green
- [x] No changes to `pipeline.py`, `main.py`, `insights.py`, `slides.py`, `db.py`. **`agent/` changed:**
      one prompt sentence (keep a year the user gives), raised under the FR-5 ship rule and
      approved by the user
- [x] Operations Review deck generated from the CLI (2026-10) and from the chat (2026-09)
      (AC-4.1)
- [x] `evals/README.md` has the `mbr` re-baseline and the two-type run; ship rule applied
      (AC-5.1)
- [x] `docs/agent-plan.md` Phase 4 status updated. `CLAUDE.md` needed nothing: its
      `<KEY>_TEMPLATE_ID` config line already covers `OPS_TEMPLATE_ID`

## Appendix: template placeholders
Copy the MBR template ("Make a copy"), keep its look, and lay out four slides. Each
`{{name}}` must be typed exactly, with no spaces inside the braces.

1. **Title:** `{{month}}`, `{{headline}}`
2. **Key metrics.** Five tiles, each with a value and a change vs the previous month:
   - `{{items_shipped}}` `{{items_shipped_change}}`
   - `{{days_to_ship}}` `{{days_to_ship_change}}`
   - `{{days_to_deliver}}` `{{days_to_deliver_change}}`
   - `{{return_rate}}` `{{return_rate_change}}`
   - `{{cancel_rate}}` `{{cancel_rate_change}}`
3. **Distribution centers.** A table with 10 rows × 4 columns (center, items shipped, days
   to ship, return rate). For `N` = 1…10:
   `{{dc_N_name}}` `{{dc_N_shipped}}` `{{dc_N_days_to_ship}}` `{{dc_N_return_rate}}`
4. **Insights:** `{{insight_1}}`, `{{insight_2}}`, `{{insight_3}}`, `{{recommendation}}`
