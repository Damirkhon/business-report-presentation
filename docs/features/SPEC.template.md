# <Feature title>

Branch: `feature/<id>-<slug>` · Plan phase: <link to docs/agent-plan.md section>

## Context
Why this feature, what exists today, what it unblocks. Link `docs/agent-plan.md` and
`CLAUDE.md` instead of copying them.

## Requirements
- **FR-1** <functional requirement>
  - **AC-1.1** <testable acceptance criterion>
- **NFR-1** <non-functional: async/blocking, cost guard, safety, latency>

## Design
- **Data model / migrations:** <tables, columns, indexes; `schema.sql` + `migrations/NNN_*.sql`>
- **Interfaces:** <new/changed functions, tool schemas, CLI/Slack behaviour>
- **Files:** <files to add/change, and which must *not* change>
- **Failure modes:** <what can go wrong and what the user / run record sees>
- **Testing:** <unit / integration (docker) / agent tests; eval cases if model-facing>

## Task breakdown
1. <small, verifiable step>

## Out of scope
- <explicitly not doing>

## Open questions
- <unresolved decisions>

## Definition of Done
- [ ] All AC-* covered by passing tests
- [ ] `make check` clean, `make test` green
- [ ] `schema.sql` and migrations equivalent (if DB changed)
- [ ] `CLAUDE.md` / `docs/agent-plan.md` updated if conventions or the plan changed
- [ ] Manually verified: <command or scenario>
