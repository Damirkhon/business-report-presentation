# .claude/ — Claude Code setup for business-report-presentation

Adapted from another project's setup. Project conventions live in `../CLAUDE.md`.

- **settings.json** — permission allow/ask/deny lists (`.env`, `client_secret*.json`, `~/.ssh`
  are unreadable; `git push` and `curl` ask; force-push denied) + three hooks:
  - PreToolUse `hooks/guard-secrets.sh` — blocks any Bash command that mentions a `.env` file
    (except `.env.example`) or `client_secret`, closing the `cat .env` / `curl -d @.env` gap the
    Read deny rules leave open.
  - PreToolUse `hooks/guard-git-branch.sh` — blocks `git commit` on `main`/`master` and pushes
    to them (CLAUDE.md § Git workflow: one `feature/<id>-<slug>` branch per feature, PR into main).
  - PostToolUse `hooks/ruff-format.sh` — formats and lint-fixes edited `.py` files so
    `make check` stays green.
- **settings.local.json** — personal permissions; git-ignored.
- **agents/**
  - `code-reviewer` — read-only review against CLAUDE.md, `docs/agent-plan.md` and the DoD.
  - `test-author` — writes and runs tests (`tests/unit`, `tests/integration` via
    testcontainers, `tests/agent` with a scripted fake LLM).
- **commands/**
  - `/plan-feature "<desc>"` — interview, then write `docs/features/<slug>/SPEC.md` from
    `docs/features/SPEC.template.md`.
  - `/new-feature <id> <slug>` — cut `feature/<id>-<slug>` off latest `main`.
  - `/pr-check` — `make check` + tests + DoD check; GO / NO-GO.

## Notes
- The git guard matches command prefixes; chained/quoted commands can evade it. Pair it with
  branch protection on GitHub.
- The format hook needs `uv` on PATH; it is best-effort and never blocks an edit.
