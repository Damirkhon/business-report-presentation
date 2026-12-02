---
description: Pre-PR gate — run make check + tests and verify the feature's Definition of Done before a PR into main.
allowed-tools: Bash(make:*), Bash(uv run:*), Bash(git diff:*), Bash(git log:*), Bash(git rev-parse:*), Read, Grep, Glob, Task
---

Run the pre-PR gate for the current feature branch. Do not commit or push — just report.

1. Confirm the branch: `git rev-parse --abbrev-ref HEAD`. If it is `main`/`master`, stop and
   warn — work belongs on a `feature/<id>-<slug>` branch (see CLAUDE.md § Git workflow).
2. Formatting / lint / types: run `make check`. If it fails, run `make format`, then
   `make check` again, and report what changed.
3. Tests: run `make test` if Docker is available; otherwise `make test-unit`. Summarize
   pass/fail counts and surface any failures.
4. Definition of Done: identify the feature from the branch name, open its
   `docs/features/<slug>/SPEC.md` (or the phase's "Done when" in `docs/agent-plan.md`),
   and check each DoD item against `git diff main...HEAD`. List met vs missing.
5. Summarize as a table: `gate | result | notes`, then give a clear **GO / NO-GO** for a PR.

For a deeper convention pass, delegate to the `code-reviewer` subagent.
