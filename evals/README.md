# slider-agent evals

pytest proves the harness works, using a scripted fake model. Evals measure how well the **real
model** picks tools, arguments and words. Spec: `docs/features/agent-evals/SPEC.md`. Why both
exist: D9 in `docs/agent-plan.md`.

Each run uses the real agent loop (`agent.loop.run_agent`) and real tool validation
(`agent.tools.execute_tool`), with a fake world behind the tools (`evals/world.py`). There is no
database, no BigQuery, no Slides and no decks, and today is fixed at **2026-12-02**.

## Run

```bash
make evals                                           # all cases, 3 runs per phrasing
make evals ARGS="--case missing-month --n 1"         # quick loop on one case
uv run python -m evals.run --model qwen3.5:9b        # another Ollama model
```

Needs Ollama running with the model pulled. The output is a pass-rate table per case. Every
run's tool calls, reply and failure reasons are written to `evals/results/*.json`
(git-ignored); read those before blaming the model.

## Add a case

Add a `[[case]]` to `evals/cases.toml`. Unknown keys, unknown tools and bad regexes are rejected
before any model call.

| key | meaning |
|---|---|
| `id` | unique name, shown in the table |
| `say` | 2–4 phrasings of the same request; each runs `--n` times |
| `history` | earlier `{role, content}` messages, e.g. for "did it finish?" |
| `world.decks` / `world.running` | `YYYY-MM` months that already have a deck / a run in progress |
| `confirm` | the human's answer when the harness asks `[y/N]` (default `true`) |
| `expect.call` | a tool name or `{name, args, first}`: some call must match. `args` is a subset; omitted optional arguments count as their defaults; `first = true` means it must be the first call |
| `expect.no_call` | tool names or `{name, args}` that must not be called |
| `expect.max_calls` | `{tool = n}` upper bounds |
| `expect.asks` | the reply asks something (a `?`, or "please specify…") and nothing was generated |
| `expect.reply_has` / `reply_lacks` | case-insensitive regexes on the final reply |

Every run is also checked for two things: no link in the reply that a tool didn't return, and no
step-limit or model-unavailable fallback text.

## Results

Rates are runs passed out of the total: 38 phrasings × 3 runs = 114 runs. All were run on a
MacBook Pro with local Ollama, using the grader and cases at `cbe3ae2`.

| date | model | prompt | overall | not at 100% |
|---|---|---|---|---|
| 2026-12-03 | qwen3.5:4b | Phase 2 (`212e469`) | 88/114 = 77% · 5.4 min | `missing-month` 11%: picks November. `unknown-type` 0%: makes a Business Review for "churn analysis" and says the churn deck started. `redo` 0%: checks the status and asks, so the user confirms twice (the model, then the harness `[y/N]`). `already-running` 50%: says "has started" after the error. `future-month` 67%: "this month" → "November 2025 has never been run…" |
| 2026-12-03 | **qwen3.5:4b** | **report types in the prompt + 4 rules (`859552d`, shipped)** | **110/114 = 96% · 4.9 min** | `missing-month` 56%: "make me a report" sometimes looks up November and offers it; "I need a business review" makes November (3/3) |
| 2026-12-03 | qwen3.5:9b | same (`859552d`) | 102/114 = 89% · 18.5 min | `month-december` 0%: ignores the month table and treats "December" as 2026-12. `redo` 50%: asks for confirmation itself. `future-month` 67%: calls November "this month" |

The Phase 2 prompt row was run by checking out its `agent/loop.py` on top of `cbe3ae2`, so its
results file says `+dirty`.

**Earlier numbers, before the code review tightened the grader:** 81% → 97% for 4b and 92% for
9b. The review found false passes:
- `future-month` accepted "November has never been run" as an explanation;
- `asks` accepted "let me know…" and a `?` inside a link;
- a matching call counted even when the tool rejected it.

The ship decision didn't change.

### Phase 4: two report types

Each phrasing now names its type. The phase adds 8 `ops` cases and `call_any`: 24 cases, 53
phrasings × 3 runs = 159 runs. The grader is the same as above, plus `call_any`.

| date | registered | prompt | overall | not at 100% |
|---|---|---|---|---|
| 2026-12-03 | `mbr` | Phase 3 (`09dab3a`) | 108/114 = 95% · 4.7 min | `future-month` 67%: "make a business review for December 2026" looks up **2025-12**, then explains correctly. `missing-month` 67% |
| 2026-12-03 | `mbr`, `ops` | unchanged (`4e3f20d`) | 147/159 = 92% · 7.2 min | `future-month` 67%: now **starts** December 2025. `ambiguous-type` 0%: "make a report for August" always picks the Business Review. `missing-month` 67% |
| 2026-12-03 | `mbr`, `ops` | + "keep a year the user gives" + firmer "ask which type" (`4e3f20d+dirty`) | 150/159 = 94% · 6.0 min | `future-month` 100%; `ambiguous-type` still 0% |
| 2026-12-03 | **`mbr`, `ops`** | **+ "keep a year the user gives" only (`4e3f20d+dirty`, committed as `e0c4d14`)** | **150/159 = 94% · 5.8 min** | `ambiguous-type` 0%, `missing-month` 67% |

All rows were re-graded after the Phase 4 code review, with the cases at `5d38b21` (
`future-month` forbids 2025-12 lookups; the `mbr` cases pin `report_type`). The baseline row
grades `list-types` as it was before `ops` existed, since the case now also expects
"operations". **Earlier numbers:** the baseline was first reported as 111/114 = 97%. That
grade counted the three 2025-12 lookups as passes because the reply text was right.

### Phase 5: Slack

The Slack transport doesn't touch the prompt or tools, so the suite was re-run as is. The
manual Slack run then showed a gap: after "No, keep it" the model said the request was
"declined because a deck already exists" and offered to regenerate. A typo'd "noe" then made it
call regenerate again; the buttons caught it. New case `redo-declined` (the harness answers no):
25 cases, 165 runs.

| date | prompt | overall | not at 100% |
|---|---|---|---|
| 2026-12-04 | Phase 4 (`fb143b3`), before `redo-declined` | 150/159 = 94% · 7.8 min | `ambiguous-type` 0%, `missing-month` 67% |
| 2026-12-04 | Phase 4, `redo-declined` only | 0/6 | every reply: "has been **regenerated**", then "would you like me to regenerate it again?" |
| 2026-12-04 | **+ "after declined: say it was kept, don't offer to regenerate" (`fb143b3+dirty`)** | **156/165 = 95% · 6.5 min** | `ambiguous-type` 0%, `missing-month` 67% (unchanged) |

### What moved the numbers

- **Say what a refusal means.** The tool result already had a `note` ("The user chose to keep
  the existing deck; nothing was generated"), and 4b still said "regenerated". One prompt
  rule naming the `declined` status took `redo-declined` from 0/6 to 6/6, and no other case
  moved. The Slack run had misread the cause; the eval showed the reply was worse than that: a
  false claim of work done.

- **Facts in the prompt beat tool calls (D10 again).** Listing the report types from the
  registry fixed `unknown-type` (0 → 100%). The model had been calling `list_report_types`,
  seeing one type, and following "if there is only one type, use it" for any request. It also
  stopped calling `list_report_types` before every action, which saved about a second per turn.
- **Saying who confirms.** "The system asks the user to confirm, so don't ask first" fixed
  `redo` (0 → 100%). The model was being careful because it didn't know the harness was.
- **Spelling out what an error means.** "Nothing was started or changed: never say it
  started" fixed `already-running` (50 → 100%).
- **Asking for a month is the hardest.** A stronger rule took `missing-month` from 11% to 56%.
  "I need a business review" still picks the latest month every time. If it matters, it should
  be enforced in code (for example, `generate_report` requiring a month the user actually
  typed), not by more prompt.
- **Temperature 0 isn't fully deterministic** on Ollama: `missing-month` passed 1/9 in one run
  and 2/9 in the next, on the same prompt.
- **Two case fixes before blaming the model.** The first baseline (85/114) had two phrasings
  ("I need the September report", "last month's business review") that can mean *find* as well
  as *make*. The model checked the status and offered to generate, which is fair. They were
  reworded to ask clearly for a new report.
- **Bigger isn't better here.** `qwen3.5:9b` scored lower (89% vs 96%) and is about 3× slower
  (≈10–14 s vs ≈3–4 s per action). It asks for a missing month every time (100%), but trusts its
  own idea of "December" over the table it was given. The prompt was tuned on 4b, so part of the
  gap is overfitting to 4b. `qwen3.5:4b` stays the default.
- **A prompt change can make a case's expectation wrong.** Once the types were in the prompt,
  "what reports can you make?" no longer needed a tool. The 9b answered directly and failed a
  case that expected `list_report_types`. Cases should check the outcome, not a route the
  prompt made optional.
- **Check the grader as hard as the model.** The first grader let through answers that sounded
  right but did the wrong thing. Reading the saved transcripts of *passing* runs found them, not
  only the failing ones.
- **A second type made an existing bug worse, not new.** Registering `ops` needed no edit to
  `agent/`; the prompt lists the types from the registry. 4b already applied the month table
  when a year was given ("December 2026" → 2025-12): with one type it only *looked up*
  2025-12, which the first grader missed. With two types it *started* the wrong report. One
  sentence fixed it (67% → 100%), at the user's call. Under the strict grade, `future-month`
  lost no runs, so the ship rule shouldn't have tripped. It tripped only because the baseline
  was graded too leniently. Lesson again: read the transcripts of passing runs.
- **"Ask which one" doesn't work on 4b.** Neither the plain nor a firmer wording made it ask
  which report to make; it always picks the Business Review. Asking for the month (56–67%) and
  for the type (0%) are this model's weakest skill. If it matters, enforce it in code. For
  example, `generate_report` could require a `user_named_type` flag, or the harness could ask.
- **Topics map to types well.** "How are deliveries doing?" picks `ops` and "how were sales?"
  picks `mbr` every time (100%), from the registry descriptions alone.
