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

Rates are runs passed / total, with 38 phrasings × 3 runs = 114 runs. Run on a MacBook Pro with
local Ollama.

| date | model | prompt (commit) | overall | notes |
|---|---|---|---|---|
| 2026-12-03 | qwen3.5:4b | Phase 2 prompt (`212e469`) | 92/114 = 81% · 7.5 min | `missing-month` 22%: picks November. `unknown-type` 0%: makes a Business Review for "churn analysis" and says the churn deck started. `redo` 0%: checks the status and asks, so with the harness `[y/N]` the user confirms twice. `already-running` 50%: says "has started" after the error |
| 2026-12-03 | qwen3.5:4b | report types in the prompt + 4 rules (`859552d`) | 111/114 = 97% · 6.5 min | every target case at 100% except `missing-month` 67%: "I need a business review" still picks November (3/3). No case lost runs, so the change shipped |
| 2026-12-03 | qwen3.5:9b | same as above (`d585feb`) | 105/114 = 92% · 18.4 min | `month-december` 0%: ignores the month table and treats "December" as 2026-12, then asks or offers November. `redo` 50%: asks for confirmation itself. Better than 4b at `missing-month` (100%). Raw score 96/114: the `list-types` case still required the tool call although the types are in the prompt now; case fixed, 9/9 on both models after |

### What moved the numbers

- **Facts in the prompt beat tool calls (D10 again).** Listing the report types from the
  registry fixed `unknown-type` (0 → 100%). The model had been calling `list_report_types`,
  seeing one type, and following "if there is only one type, use it" for any request. It also
  stopped calling `list_report_types` before every action, which saved about a second per turn.
- **Saying who confirms.** "The system asks the user to confirm, so don't ask first" fixed
  `redo` (0 → 100%). The model was being careful because it didn't know the harness was.
- **Spelling out what an error means.** "Nothing was started or changed: never say it
  started" fixed `already-running` (50 → 100%).
- **Asking for a month is the hardest.** A stronger rule took `missing-month` from 22% to 67%.
  "I need a business review" still picks the latest month every time. If it matters, it should
  be enforced in code (for example, `generate_report` requiring a month the user actually
  typed), not by more prompt.
- **Temperature 0 isn't fully deterministic** on Ollama: `missing-month` passed 1/9 in one run
  and 2/9 in the next, on the same prompt.
- **Two case fixes before blaming the model.** The first baseline (85/114) had two phrasings
  ("I need the September report", "last month's business review") that can mean *find* as well
  as *make*. The model checked the status and offered to generate, which is fair. They were
  reworded to ask clearly for a new report.
- **Bigger isn't better here.** `qwen3.5:9b` scored lower (92% vs 97%) and is about 3× slower
  (≈10–14 s vs ≈3–4 s per action). It is better at asking for a missing month, but trusts its
  own idea of "December" over the table it was given. The prompt was tuned on 4b, so part of the
  gap is overfitting to 4b. `qwen3.5:4b` stays the default.
- **A prompt change can make a case's expectation wrong.** Once the types were in the prompt,
  "what reports can you make?" no longer needed a tool. The 9b answered directly and failed a
  case that expected `list_report_types`. Cases should check the outcome, not a route the
  prompt made optional.
