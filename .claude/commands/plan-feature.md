---
description: Plan a new feature — interview, then write docs/features/<slug>/SPEC.md (requirements + design + task breakdown) before implementation. Best run in Cowork with Opus.
argument-hint: "<feature description>"
allowed-tools: Read, Grep, Glob, Write, Edit, Bash(git status:*), Bash(ls:*), Bash(find:*)
---

Plan the feature described in $ARGUMENTS. Produce a single spec artifact — do **not** write
implementation code.

1. Derive a short kebab-case `<slug>` from the description (it will match the
   `feature/<id>-<slug>` branch used to implement it).
2. Ground yourself: read `CLAUDE.md` (layering, conventions, testing layers),
   `docs/agent-plan.md` (phases, design decisions D1–D8), and the relevant code via
   Read/Grep/Glob. Reuse existing patterns (report-type registry, run tracking, tool
   validation) rather than inventing new ones.
3. Interview: ask 2–5 clarifying questions on anything material (scope, data model, API shape,
   edge cases, async/blocking, LLM safety, cost). Don't guess on consequential choices.
4. Write `docs/features/<slug>/SPEC.md` from `docs/features/SPEC.template.md`: Context;
   Requirements (FR-/AC- with IDs); Design (data-model, API, files, testing strategy);
   Task breakdown; Out of scope; Open questions; Definition of Done. Link `docs/agent-plan.md`
   and `CLAUDE.md` instead of copying them.
5. Summarize and hand off:
   "Spec ready at `docs/features/<slug>/SPEC.md`. Implement:
   `/new-feature <id> <slug>`, build against the spec, then `/pr-check`."

Keep the spec self-contained and small — it is the only handoff to the implementer.
